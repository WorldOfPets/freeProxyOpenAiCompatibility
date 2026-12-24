"""Open a detached system terminal for the FreeProxyAPI OpenCode launcher."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import paths

_LAUNCH_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMDATA",
        "TEMP",
        "TMP",
        "TMPDIR",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
        "XAUTHORITY",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "SHELL",
        "TERM",
        "COLORTERM",
        "USER",
        "USERNAME",
        "LOGNAME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "FP_HOME",
        "FP_STATE_DIR",
        "FP_HOST",
        "FP_PORT",
        "FP_ALLOW_ANONYMOUS",
        "FP_PROVIDERS_FILE",
        "FP_AUTH_BROWSER_CHANNEL",
        "FP_AUTH_CHROME_PATH",
    }
)


class OpenCodeLaunchError(Exception):
    """Internal terminal-launch failure (mapped to ``opencode_launch_failed``)."""


def launcher_command(plan: Mapping[str, Any]) -> list[str]:
    """Build the Python module command shown in ``opencode launch-plan``."""
    python = plan.get("python")
    workspace = plan.get("workspace")
    launcher_args = plan.get("launcher_args")
    if not isinstance(python, str) or not python:
        raise OpenCodeLaunchError("launch plan has no Python executable")
    if not isinstance(workspace, str) or not workspace:
        raise OpenCodeLaunchError("launch plan has no workspace")
    if not isinstance(launcher_args, list) or not all(
        isinstance(item, str) for item in launcher_args
    ):
        raise OpenCodeLaunchError("launch plan has invalid launcher arguments")
    return [
        python,
        "-I",
        "-m",
        "freeproxy.opencode",
        "--allow-non-tty",
        *launcher_args,
    ]


def _plan_portable(plan: Mapping[str, Any]) -> bool:
    portable = plan.get("portable")
    if isinstance(portable, bool):
        return portable
    workspace = plan.get("workspace")
    if not isinstance(workspace, str) or not workspace:
        return False
    try:
        app_home = paths.app_home().resolve()
        return paths.working_dir().resolve() == app_home and Path(workspace).resolve() == app_home
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def _powershell_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _powershell_script(plan: Mapping[str, Any]) -> str:
    command = launcher_command(plan)
    workspace = str(plan["workspace"])
    python = command[0]
    tail = " ".join(_powershell_quote(item) for item in command[5:])
    portable_prefix = (
        f"$env:FP_HOME = {_powershell_quote(workspace)}; " if _plan_portable(plan) else ""
    )
    statement = (
        f"Set-Location -LiteralPath {_powershell_quote(workspace)}; "
        f"{portable_prefix}& {_powershell_quote(python)} -I -m freeproxy.opencode --allow-non-tty"
    )
    return f"{statement} {tail}" if tail else statement


def fallback_command(plan: Mapping[str, Any], *, platform_name: str | None = None) -> str:
    """Return a copy-pasteable command that starts the Python module launcher."""
    current = (platform_name if platform_name is not None else sys.platform).lower()
    if current.startswith("win"):
        return _powershell_script(plan)
    command = launcher_command(plan)
    workspace = str(plan["workspace"])
    portable_prefix = f"FP_HOME={shlex.quote(workspace)} " if _plan_portable(plan) else ""
    return f"cd {shlex.quote(workspace)} && {portable_prefix}{shlex.join(command)}"


def _terminal_env(plan: Mapping[str, Any]) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key.upper() in _LAUNCH_ENV_NAMES}
    if _plan_portable(plan):
        for key in list(env):
            if key.upper() == "FP_HOME":
                env.pop(key, None)
        env["FP_HOME"] = str(plan["workspace"])
    return env


def _spawn(
    argv: Sequence[str],
    *,
    plan: Mapping[str, Any],
    platform_name: str,
    popen: Callable[..., Any],
) -> bool:
    kwargs: dict[str, Any] = {
        "cwd": str(plan["workspace"]),
        "env": _terminal_env(plan),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if platform_name.startswith("win"):
        kwargs["creationflags"] = int(getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
    else:
        kwargs["start_new_session"] = True
    try:
        popen(list(argv), **kwargs)
    except OSError:
        return False
    return True


def _launch_linux(
    plan: Mapping[str, Any],
    *,
    which: Callable[[str], str | None],
    popen: Callable[..., Any],
) -> dict[str, Any]:
    command = launcher_command(plan)
    candidates: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("xdg-terminal-exec", ("--",)),
        ("x-terminal-emulator", ("-e",)),
        ("gnome-terminal", ("--",)),
        ("ptyxis", ("--",)),
        ("konsole", ("-e",)),
        ("xfce4-terminal", ("-x",)),
        ("alacritty", ("-e",)),
        ("foot", ("--",)),
        ("kitty", ("--",)),
    )
    tried: list[str] = []
    for name, flags in candidates:
        executable = which(name)
        if not executable:
            continue
        tried.append(name)
        argv = [executable, *flags, *command]
        if _spawn(argv, plan=plan, platform_name="linux", popen=popen):
            return {"opened": True, "terminal": name}
    reason = (
        "no supported terminal could be started" if tried else "no supported terminal found on PATH"
    )
    return {
        "opened": False,
        "fallback_command": fallback_command(plan, platform_name="linux"),
        "reason": reason,
    }


def _launch_windows(
    plan: Mapping[str, Any],
    *,
    which: Callable[[str], str | None],
    popen: Callable[..., Any],
) -> dict[str, Any]:
    script = _powershell_script(plan)
    tried: list[str] = []
    wt = which("wt.exe")
    if wt:
        tried.append("wt.exe")
        argv = [
            wt,
            "new-tab",
            "--",
            "powershell.exe",
            "-NoLogo",
            "-NoExit",
            "-NoProfile",
            "-Command",
            script,
        ]
        if _spawn(argv, plan=plan, platform_name="win32", popen=popen):
            return {"opened": True, "terminal": "wt.exe"}
    powershell = which("powershell.exe")
    if powershell:
        tried.append("powershell.exe")
        argv = [
            powershell,
            "-NoLogo",
            "-NoExit",
            "-NoProfile",
            "-Command",
            script,
        ]
        if _spawn(argv, plan=plan, platform_name="win32", popen=popen):
            return {"opened": True, "terminal": "powershell.exe"}
    reason = (
        "no supported terminal could be started" if tried else "no supported terminal found on PATH"
    )
    return {
        "opened": False,
        "fallback_command": fallback_command(plan, platform_name="win32"),
        "reason": reason,
    }


def launch_in_terminal(
    plan: Mapping[str, Any],
    *,
    platform_name: str | None = None,
    which: Callable[[str], str | None] | None = None,
    popen: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Open a detached terminal for *plan*, or return a copy-paste fallback."""
    current = (platform_name if platform_name is not None else sys.platform).lower()
    find = shutil.which if which is None else which
    spawn = subprocess.Popen if popen is None else popen
    if current.startswith("linux"):
        return _launch_linux(plan, which=find, popen=spawn)
    if current.startswith("win"):
        return _launch_windows(plan, which=find, popen=spawn)
    return {
        "opened": False,
        "fallback_command": fallback_command(plan, platform_name=current),
        "reason": "no supported terminal for this platform",
    }
