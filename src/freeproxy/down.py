"""Stop the background gateway started by ``freeproxy-up``.

Safety rules:

- only a PID recorded in the state ``gateway.pid`` (or, with ``--force``, the
  PID that listens on the configured port) is considered;
- the process must be a Python interpreter launched as ``-m freeproxy``, its
  ``freeproxy`` console script, or ``-m uvicorn freeproxy.main:app``; unrelated
  mentions of these strings do not qualify;
- the PID file is removed only when it still records the PID that was stopped.

``--dry-run`` prints the action without sending a signal. ``--json`` prints
``{"running", "pid", "action", "stopped", "error"?}`` on success and
``{"ok": false, "error": ...}`` on failure.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx
from dotenv import dotenv_values

from . import paths, state
from .cli_io import (
    JsonErrorArgumentParser,
    emit_json_error,
    json_dumps,
    make_output_robust,
)
from .config import env_value
from .ports import parse_port

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
TERM_TIMEOUT_SECONDS = 10.0
KILL_TIMEOUT_SECONDS = 2.0
POLL_INTERVAL_SECONDS = 0.1
_NETWORK_TIMEOUT_SECONDS = 3.0
_PROCESS_PROBE_TIMEOUT_SECONDS = 5.0
_WILDCARD_HOSTS = {"0.0.0.0", "::", "*"}
_DEFAULT_PROC_ROOT = Path("/proc")
PROC_ROOT = _DEFAULT_PROC_ROOT
_LSOF_FALLBACKS = ("/usr/sbin/lsof", "/usr/bin/lsof")

# Flat `ps -o command=` text has no quoting, so paths with spaces cannot be
# split reliably with shlex. A ps-fallback process is only trusted when
# `ps -o comm=` reports a real python/pythonX.Y or freeproxy(.exe) executable;
# these anchored patterns then validate the Python arguments. Relative paths
# are accepted for the executable, while script paths reject ambiguous
# whitespace-separated argument text. Whitespace directly before `/`, `./` or
# `../` is rejected so `cat /path/...` is never read as one command path.
_COMMAND_FREEPROXY = r"freeproxy(?:\.exe)?"
_COMMAND_PYTHON = r"python(?:[0-9]+(?:\.[0-9]+)*)?"
_COMMAND_PATH_PREFIX = r"(?:(?!\s(?:\.{1,2})?/)[^\n])*?/"
_COMMAND_SCRIPT_PATH_PREFIX = (
    r"(?:(?:/|\.{1,2}/)(?:(?!\s(?:\.{1,2})?/)[^\n])*?/|[^\s/]+(?:/[^\s/]+)*/)"
)
_SCRIPT_COMMAND_PATTERN = re.compile(
    rf"^(?:{_COMMAND_SCRIPT_PATH_PREFIX})?{_COMMAND_FREEPROXY}(?:\s|$)",
    re.IGNORECASE,
)
_PYTHON_COMMAND_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        rf"^{_COMMAND_PYTHON}\s+-m\s+freeproxy(?:\.__main__)?(?:\s|$)",
        rf"^{_COMMAND_PATH_PREFIX}{_COMMAND_PYTHON}\s+-m\s+"
        r"freeproxy(?:\.__main__)?(?:\s|$)",
        rf"^{_COMMAND_PYTHON}\s+-m\s+uvicorn\s+[^\n]*?"
        r"(?<!\S)freeproxy\.main:app(?:\s|$)",
        rf"^{_COMMAND_PATH_PREFIX}{_COMMAND_PYTHON}\s+-m\s+uvicorn\s+[^\n]*?"
        r"(?<!\S)freeproxy\.main:app(?:\s|$)",
        rf"^{_COMMAND_PYTHON}\s+(?:{_COMMAND_SCRIPT_PATH_PREFIX})?"
        rf"{_COMMAND_FREEPROXY}(?:\s|$)",
        rf"^{_COMMAND_PATH_PREFIX}{_COMMAND_PYTHON}\s+"
        rf"(?:{_COMMAND_SCRIPT_PATH_PREFIX})?{_COMMAND_FREEPROXY}(?:\s|$)",
    )
)
_TERM_SIGNAL = getattr(signal, "SIGTERM", 15)
if sys.platform == "win32":
    # Internal selector: Windows has no SIGKILL and os.kill maps both common
    # signal values to TerminateProcess. The sentinel selects taskkill /F.
    _KILL_SIGNAL = -1
    _TERM_LABEL = "terminate"
    _KILL_LABEL = "force terminate"
else:
    _KILL_SIGNAL = getattr(signal, "SIGKILL", _TERM_SIGNAL)
    _TERM_LABEL = "SIGTERM"
    _KILL_LABEL = "SIGKILL"


class DownError(Exception):
    """A user-facing failure with an optional actionable hint."""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


@dataclass(frozen=True)
class DownResult:
    running: bool
    pid: int | None
    action: str
    stopped: bool
    error: str | None = None
    detail: str = ""

    def payload(self) -> dict[str, object]:
        data: dict[str, object] = {
            "running": self.running,
            "pid": self.pid,
            "action": self.action,
            "stopped": self.stopped,
        }
        if self.error is not None:
            data["error"] = self.error
        return data


def pid_path() -> Path:
    """Default PID file; kept as a wrapper so tests can redirect it."""
    return state.pid_path()


# ---------------------------------------------------------------------------
# Process inspection


def _cmdline_windows(pid: int) -> list[str] | None:
    """Return ``argv`` for *pid* through the Windows process inventory.

    ``Win32_Process.CommandLine`` needs no extra package and works on Windows
    PowerShell 5.1 and 7.  The result is only used to match the gateway marker;
    it is never executed.
    """
    script = (
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "$p = Get-CimInstance Win32_Process -Filter "
        f"'ProcessId = {int(pid)}' -ErrorAction SilentlyContinue; "
        "if ($p) { [Console]::Out.Write($p.CommandLine) }"
    )
    try:
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                script,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    text = completed.stdout.strip()
    if not text:
        return None

    # Win32_Process.CommandLine is a single Windows command-line string, not a
    # shell string; splitting on whitespace breaks executable paths with spaces.
    import ctypes

    argc = ctypes.c_int()
    # Linux typeshed stubs omit Windows-only ctypes attributes; look them up dynamically.
    if sys.platform == "win32":
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    else:
        shell32 = getattr(ctypes, "WinDLL")("shell32", use_last_error=True)  # noqa: B009
    parse = shell32.CommandLineToArgvW
    parse.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    parse.restype = ctypes.POINTER(ctypes.c_wchar_p)
    argv = parse(text, ctypes.byref(argc))
    if not argv:
        return None
    try:
        return [argv[index] for index in range(argc.value)]
    finally:
        if sys.platform == "win32":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        else:
            kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)  # noqa: B009
        local_free = kernel32.LocalFree
        local_free.argtypes = [ctypes.c_void_p]
        local_free.restype = ctypes.c_void_p
        local_free(ctypes.cast(argv, ctypes.c_void_p))


def _ps_fallback_enabled(root: Path) -> bool:
    """Whether POSIX ``ps``/``lsof`` fallbacks should be used.

    macOS has no ``/proc``; other non-Windows POSIX systems without it get
    the same best-effort fallback.
    """
    if sys.platform == "win32":
        return False
    return sys.platform == "darwin" or not root.exists()


def _ps_field(pid: int, field: str) -> str | None:
    """Return one ``ps`` output field for *pid* (macOS fallback)."""
    try:
        completed = subprocess.run(
            ["ps", "-ww", "-p", str(pid), "-o", f"{field}="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_PROCESS_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if getattr(completed, "returncode", 0) != 0:
        return None
    text = completed.stdout.strip()
    return text or None


def _ps_command_line(pid: int) -> str | None:
    """Return the flat ``ps`` command line for *pid* (macOS fallback)."""
    return _ps_field(pid, "command")


def _ps_executable(pid: int) -> str | None:
    """Return the real executable path reported by ``ps -o comm=``."""
    return _ps_field(pid, "comm")


def _split_ps_command(text: str) -> list[str]:
    try:
        argv = shlex.split(text)
    except ValueError:
        argv = text.split()
    return argv


def _cmdline_ps(pid: int) -> list[str] | None:
    """Return ``argv`` for *pid* through ``ps`` (macOS / non-``/proc``)."""
    text = _ps_command_line(pid)
    if not text:
        return None
    return _split_ps_command(text) or None


def _cmdline_with_text(
    pid: int, proc_root: Path | None = None
) -> tuple[list[str] | None, str | None]:
    """Return ``(argv, flat_ps_text)``; only the ps fallback has text."""
    root = PROC_ROOT if proc_root is None else proc_root
    try:
        raw = (root / str(pid) / "cmdline").read_bytes()
    except OSError:
        raw = None
    if raw is not None:
        if not raw:
            return [], None
        return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part], None
    if proc_root is None:
        if sys.platform == "win32":
            return _cmdline_windows(pid), None
        if _ps_fallback_enabled(root):
            text = _ps_command_line(pid)
            if not text:
                return None, None
            return _split_ps_command(text) or None, text
    return None, None


def _cmdline(pid: int, proc_root: Path | None = None) -> list[str] | None:
    """Return ``argv`` for *pid* or ``None`` when it cannot be inspected."""
    return _cmdline_with_text(pid, proc_root)[0]


def _executable_name(value: str) -> str:
    name = Path(value.replace("\\", "/")).name.lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name


def _is_python_executable_name(name: str) -> bool:
    return bool(re.fullmatch(_COMMAND_PYTHON, name))


def _looks_like_gateway(argv: Sequence[str]) -> bool:
    if not argv:
        return False
    executable = _executable_name(argv[0])
    if executable == "freeproxy":
        return True
    if not _is_python_executable_name(executable):
        return False

    if len(argv) < 2:
        return False
    if argv[1] != "-m":
        # POSIX console entry points are Python scripts named `freeproxy`;
        # Windows launchers may also expose that exact executable name.
        return _executable_name(argv[1]) == "freeproxy"
    if len(argv) < 3:
        return False
    module = argv[2].lower()
    if module in {"freeproxy", "freeproxy.__main__"}:
        return True
    return module == "uvicorn" and "freeproxy.main:app" in argv[3:]


def _looks_like_python_gateway_command(text: str) -> bool:
    """Validate Python arguments once ``ps -o comm=`` confirmed the executable."""
    argv = _split_ps_command(text)
    if argv and _is_python_executable_name(_executable_name(argv[0])):
        if _looks_like_gateway(argv):
            return True
        # shlex splits a script path with spaces into extra arguments. Accept
        # only an unambiguous absolute, dot-relative or space-free script path.
        first_token = text.split(None, 1)[0]
        if _executable_name(first_token) == _executable_name(argv[0]):
            rest = text[len(first_token) :].lstrip()
            return bool(rest and _SCRIPT_COMMAND_PATTERN.match(rest))
        return False
    return any(pattern.match(text) for pattern in _PYTHON_COMMAND_PATTERNS)


def _looks_like_gateway_command(text: str, executable: str | None = None) -> bool:
    """Recognise a ps command line using its real executable path.

    The flat ``ps -o command=`` text is untrusted: tail/git/editors can mention
    relative paths such as ``logs/freeproxy``. ``executable`` comes from
    ``ps -o comm=`` and decides whether the process may be a gateway at all.
    """
    if executable is None or any(char in executable for char in "\r\n\0"):
        return False
    executable_name = _executable_name(executable)
    if not executable_name:
        return False
    stripped = text.strip()
    if not stripped or any(char in stripped for char in "\r\n\0"):
        return False
    if executable_name == "freeproxy":
        return True
    if not _is_python_executable_name(executable_name):
        return False
    return _looks_like_python_gateway_command(stripped)


def _is_gateway_process(pid: int) -> bool:
    argv, ps_text = _cmdline_with_text(pid)
    if ps_text is not None:
        # Flat ps command lines have no quoting; never infer the executable
        # from arbitrary argument text.
        return _looks_like_gateway_command(ps_text, _ps_executable(pid))
    return bool(argv and _looks_like_gateway(argv))


def _ps_state(pid: int) -> str | None:
    """Return the first ``ps`` STAT column character for *pid*, if available."""
    try:
        completed = subprocess.run(
            ["ps", "-ww", "-p", str(pid), "-o", "stat="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_PROCESS_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if getattr(completed, "returncode", 0) != 0:
        return None
    text = completed.stdout.strip()
    return text.split()[0] if text else None


def _exited(pid: int) -> bool:
    """True when *pid* is gone or is a zombie (already finished)."""
    if not state.pid_alive(pid):
        return True
    if sys.platform == "win32":
        # Windows has no zombies: a live handle means a live process.
        return False
    try:
        stat_text = (PROC_ROOT / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        # Existing fake /proc trees in tests stop here; real macOS has no
        # /proc at all, so consult `ps` for the zombie state there.
        if (PROC_ROOT == _DEFAULT_PROC_ROOT or not PROC_ROOT.exists()) and _ps_fallback_enabled(
            PROC_ROOT
        ):
            status = _ps_state(pid)
            return status is not None and status.startswith("Z")
        return False
    close = stat_text.rfind(")")
    fields = stat_text[close + 1 :].split()
    return bool(fields) and fields[0] == "Z"


def _send_signal(pid: int, sig: int) -> None:
    if sys.platform == "win32":
        if sig == _TERM_SIGNAL:
            command = ["taskkill", "/PID", str(pid)]
        elif sig == _KILL_SIGNAL:
            command = ["taskkill", "/PID", str(pid), "/F"]
        else:
            raise DownError(f"unsupported Windows process action for PID {pid}.")
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="ascii",
                errors="replace",
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            if _exited(pid):
                return
            if sig == _TERM_SIGNAL:
                return
            raise DownError(
                f"cannot stop PID {pid} ({getattr(exc, 'strerror', None) or type(exc).__name__}).",
                "Check that taskkill is available and the process is owned by this user.",
            ) from None
        if completed.returncode == 0 or _exited(pid):
            return
        if sig == _TERM_SIGNAL:
            # A graceful taskkill request may not close a console process. Let
            # _stop wait for its timeout and make a distinct /F attempt.
            return
        raise DownError(
            f"cannot force-stop PID {pid}.",
            "Check that the process is owned by this user.",
        )

    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        return
    except PermissionError:
        raise DownError(
            f"not permitted to signal PID {pid}.",
            "Re-run as the user that owns the gateway process.",
        ) from None
    except OSError as exc:
        raise DownError(
            f"cannot signal PID {pid} ({exc.strerror or type(exc).__name__}).",
            "Check the process state and try again.",
        ) from None


def _wait_for_exit(pid: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _exited(pid):
            return True
        time.sleep(POLL_INTERVAL_SECONDS)
    return _exited(pid)


def _stop(pid: int) -> tuple[bool, str]:
    """Ask the process to exit, wait, then force it; return the action used."""
    _send_signal(pid, _TERM_SIGNAL)
    if _wait_for_exit(pid, TERM_TIMEOUT_SECONDS):
        return True, _TERM_LABEL
    # The PID may have been reused while we waited for SIGTERM. Never send
    # SIGKILL to a process that no longer looks like the gateway.
    if not _is_gateway_process(pid):
        raise DownError(
            f"PID {pid} no longer looks like a FreeProxyAPI gateway; refusing to force-stop it.",
            "The PID may have been reused; inspect the process and remove "
            "the stale PID file if the gateway is not running.",
        )
    _send_signal(pid, _KILL_SIGNAL)
    if _wait_for_exit(pid, KILL_TIMEOUT_SECONDS):
        return True, _KILL_LABEL
    return False, ""


# ---------------------------------------------------------------------------
# Port fallback


def _dotenv(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        values = dotenv_values(path)
    except (OSError, UnicodeError):
        return {}
    return {str(key): str(value) for key, value in values.items() if value is not None}


def _configured_target() -> tuple[str, int]:
    values: Mapping[str, str] = _dotenv(paths.env_file())
    merged = dict(values)
    merged.update(os.environ)
    host = (env_value(merged, "FP_HOST") or "").strip() or DEFAULT_HOST
    try:
        port = parse_port(env_value(merged, "FP_PORT"))
    except ValueError:
        # Stop is best-effort and must still work with a broken .env; the
        # invalid value itself is surfaced by up/init/status.
        port = DEFAULT_PORT
    return host, port


def _origin(host: str, port: int) -> str:
    if host in _WILDCARD_HOSTS:
        host = DEFAULT_HOST
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}"


def _new_client() -> httpx.Client:
    return httpx.Client(
        timeout=_NETWORK_TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
    )


def _health_payload(origin: str) -> dict[str, object] | None:
    client = _new_client()
    try:
        response = client.get(f"{origin}/health")
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, UnicodeError):
        return None
    finally:
        client.close()
    if not 200 <= response.status_code < 300:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _is_freeproxy_payload(payload: Mapping[str, object]) -> bool:
    """Recognise the gateway's ``/health`` body without trusting other services."""
    if payload.get("status") != "ok":
        return False
    service = str(payload.get("service") or "").lower()
    if "freeproxy" in service:
        return True
    return "uptime_seconds" in payload and "providers" in payload


def _listener_inodes(port: int, proc_root: Path | None = None) -> set[str]:
    root = PROC_ROOT if proc_root is None else proc_root
    inodes: set[str] = set()
    for name in ("tcp", "tcp6"):
        try:
            lines = (root / "net" / name).read_text(encoding="utf-8").splitlines()[1:]
        except (OSError, UnicodeError):
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 10:
                continue
            try:
                local_port = int(fields[1].rsplit(":", 1)[1], 16)
            except (IndexError, ValueError):
                continue
            if local_port != port or fields[3] != "0A":
                continue
            if fields[9] != "0":
                inodes.add(fields[9])
    return inodes


def _wildcard_endpoint(endpoint: str) -> bool:
    """Recognise netstat's invariant wildcard foreign endpoint for a listener."""
    if not endpoint.endswith(":0"):
        return False
    address = endpoint.rsplit(":", 1)[0].strip("[]").lower()
    return address in {"0.0.0.0", "::", "*"}


def _listener_pid_windows(port: int) -> int | None:
    """Return the listener PID without parsing localized netstat state text."""
    try:
        completed = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            text=True,
            encoding="ascii",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    for line in completed.stdout.splitlines():
        fields = line.split()
        if len(fields) < 5 or fields[0].upper() != "TCP":
            continue
        try:
            local_port = int(fields[1].rsplit(":", 1)[1])
        except (IndexError, ValueError):
            continue
        if local_port != port or not _wildcard_endpoint(fields[2]):
            continue
        try:
            pid = int(fields[4])
        except ValueError:
            continue
        return pid if pid > 0 else None
    return None


def _lsof_command() -> str | None:
    found = shutil.which("lsof")
    if found:
        return found
    for candidate in _LSOF_FALLBACKS:
        if Path(candidate).is_file():
            return candidate
    return None


def _listener_pid_lsof(port: int) -> int | None:
    """Return the listening PID for *port* through ``lsof`` (macOS fallback)."""
    command = _lsof_command()
    if command is None:
        return None
    try:
        completed = subprocess.run(
            [command, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fp"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_PROCESS_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if getattr(completed, "returncode", 0) != 0:
        return None
    for line in completed.stdout.splitlines():
        text = line.strip()
        if not text.startswith("p"):
            continue
        value = text[1:]
        if value.isdigit():
            pid = int(value)
            if pid > 0:
                return pid
    return None


def _listener_pid(port: int, proc_root: Path | None = None) -> int | None:
    """Best-effort PID owning the listening socket for *port*."""
    root = PROC_ROOT if proc_root is None else proc_root
    targets = {f"socket:[{inode}]" for inode in _listener_inodes(port, proc_root)}
    if targets:
        try:
            entries = list(root.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                fds = list((entry / "fd").iterdir())
            except OSError:
                continue
            for fd in fds:
                try:
                    link = os.readlink(fd)
                except OSError:
                    continue
                if link in targets:
                    return int(entry.name)
    if proc_root is None:
        if sys.platform == "win32":
            return _listener_pid_windows(port)
        if _ps_fallback_enabled(root):
            return _listener_pid_lsof(port)
    return None


# ---------------------------------------------------------------------------
# Commands


def _render(result: DownResult) -> None:
    pid_file = pid_path()
    if result.action == "none":
        print(f"Gateway is not running (no live PID file at {pid_file}).")
        return
    if result.action == "removed-stale":
        print(f"Removed stale PID file {pid_file}; the gateway was not running.")
        return
    if result.action == "would-remove-stale":
        print(f"Would remove stale PID file {pid_file}.")
        return
    if result.action == "would-stop":
        print(
            f"Would stop gateway PID {result.pid} "
            f"({_TERM_LABEL}, then {_KILL_LABEL} after {TERM_TIMEOUT_SECONDS:g}s)."
        )
        return
    if result.action == "stop" and result.stopped:
        print(f"Stopped gateway PID {result.pid} ({result.detail or 'signal'}).")
        return
    if result.action == "refused":
        print(f"freeproxy-down: error: {result.error}", file=sys.stderr)
        print(
            "  hint: the PID file may be stale or point at another process; "
            f"inspect {pid_file} and remove it if the gateway is not running.",
            file=sys.stderr,
        )
        return
    if result.action == "manual":
        print(f"freeproxy-down: error: {result.error}", file=sys.stderr)
        print("  hint: stop the listener manually, for example:", file=sys.stderr)
        if sys.platform == "win32":
            print(
                "        netstat -ano | findstr :<port>   # then: taskkill /PID <pid>",
                file=sys.stderr,
            )
        else:
            print(
                "        ss -ltnp | grep <port>   # or: lsof -iTCP:<port> -sTCP:LISTEN",
                file=sys.stderr,
            )
        return
    print(f"freeproxy-down: error: {result.error}", file=sys.stderr)


def _remove_stale(path: Path) -> str | None:
    try:
        path.unlink()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"cannot remove stale PID file {path} ({exc.strerror or type(exc).__name__})."
    return None


def _stop_verified(pid: int, *, pid_file: Path | None) -> DownResult:
    if not _is_gateway_process(pid):
        return DownResult(
            True,
            pid,
            "refused",
            False,
            f"PID {pid} is running but its command line does not look like a "
            "FreeProxyAPI gateway (no recognized module or console-script marker); "
            "refusing to signal it.",
        )
    try:
        stopped, detail = _stop(pid)
    except DownError as exc:
        return DownResult(True, pid, "stop", False, exc.message)
    if not stopped:
        return DownResult(
            True,
            pid,
            "stop",
            False,
            f"PID {pid} did not exit after {_TERM_LABEL} and {_KILL_LABEL}.",
        )
    if pid_file is not None:
        state.remove_pid_file(pid_file, pid)
    return DownResult(True, pid, "stop", True, detail=detail)


def _force_fallback(*, dry_run: bool) -> DownResult:
    host, port = _configured_target()
    origin = _origin(host, port)
    payload = _health_payload(origin)
    if payload is None or not _is_freeproxy_payload(payload):
        return DownResult(False, None, "none", False)
    pid = _listener_pid(port)
    if pid is None:
        return DownResult(
            False,
            None,
            "manual",
            False,
            f"a FreeProxyAPI gateway answers {origin}, but its listening PID "
            "could not be determined.",
        )
    if dry_run:
        if not _is_gateway_process(pid):
            return DownResult(
                True,
                pid,
                "refused",
                False,
                f"PID {pid} listens on port {port} but does not look like a "
                "FreeProxyAPI gateway; refusing to signal it.",
            )
        return DownResult(True, pid, "would-stop", False)
    return _stop_verified(pid, pid_file=None)


def stop_gateway(*, force: bool = False, dry_run: bool = False) -> tuple[DownResult, int]:
    """Stop the background gateway; shared by the CLI and the desktop contract."""
    path = pid_path()
    pid = state.read_pid(path)

    if pid is not None and not state.pid_alive(pid):
        # Stale PID file: the process is gone.
        if force:
            fallback = _force_fallback(dry_run=dry_run)
            if fallback.action != "none":
                return fallback, _exit_code(fallback)
        if dry_run:
            return DownResult(False, pid, "would-remove-stale", False), 0
        error = _remove_stale(path)
        if error is not None:
            return DownResult(False, pid, "error", False, error), 1
        return DownResult(False, pid, "removed-stale", False), 0

    if pid is None:
        if path.exists():
            if force:
                fallback = _force_fallback(dry_run=dry_run)
                if fallback.action != "none":
                    return fallback, _exit_code(fallback)
            if dry_run:
                return DownResult(False, None, "would-remove-stale", False), 0
            error = _remove_stale(path)
            if error is not None:
                return DownResult(False, None, "error", False, error), 1
            return DownResult(False, None, "removed-stale", False), 0
        if force:
            fallback = _force_fallback(dry_run=dry_run)
            return fallback, _exit_code(fallback)
        return DownResult(False, None, "none", False), 0

    if dry_run:
        if not _is_gateway_process(pid):
            return (
                DownResult(
                    True,
                    pid,
                    "refused",
                    False,
                    f"PID {pid} from {path} does not look like a FreeProxyAPI "
                    "gateway; refusing to signal it.",
                ),
                1,
            )
        return DownResult(True, pid, "would-stop", False), 0

    result = _stop_verified(pid, pid_file=path)
    return result, _exit_code(result)


def _run(args: argparse.Namespace) -> tuple[DownResult, int]:
    return stop_gateway(force=args.force, dry_run=args.dry_run)


def _exit_code(result: DownResult) -> int:
    if result.action in {"none", "removed-stale", "would-stop", "would-remove-stale"}:
        return 0
    return 0 if result.stopped else 1


def build_parser() -> argparse.ArgumentParser:
    parser = JsonErrorArgumentParser(
        prog="freeproxy-down",
        description="Stop the background gateway started by freeproxy-up.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would happen without sending a signal",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help=(
            "print {running, pid, action, stopped} on success; "
            'failures use {"ok": false, "error": ...}'
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="without a PID file, stop a gateway answering /health on the configured port",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    make_output_robust()
    args = build_parser().parse_args(argv)
    try:
        if args.dry_run:
            result, code = _run(args)
        else:
            lock_dir = pid_path().parent
            with state.gateway_lock(
                timeout_seconds=state.DEFAULT_GATEWAY_LOCK_TIMEOUT,
                directory=lock_dir,
                create_directory=False,
            ):
                result, code = _run(args)
    except state.GatewayLockTimeoutError as error:
        if args.json:
            return emit_json_error(str(error), code=1)
        print(f"freeproxy-down: error: {error}", file=sys.stderr)
        print("  hint: another freeproxy-up/down is running; retry later.", file=sys.stderr)
        return 1
    except (state.GatewayLockError, OSError) as error:
        if args.json:
            return emit_json_error(str(error), code=1)
        print(f"freeproxy-down: error: {error}", file=sys.stderr)
        return 1
    except DownError as error:
        if args.json:
            return emit_json_error(error.message, code=1)
        print(f"freeproxy-down: error: {error.message}", file=sys.stderr)
        if error.hint:
            print(f"  hint: {error.hint}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        if args.json:
            return emit_json_error("interrupted", code=1)
        print("freeproxy-down: interrupted", file=sys.stderr)
        return 1
    if args.json:
        if code != 0:
            message = result.error or f"freeproxy-down failed (action: {result.action})"
            return emit_json_error(message, code=code)
        print(json_dumps(result.payload()))
    else:
        _render(result)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
