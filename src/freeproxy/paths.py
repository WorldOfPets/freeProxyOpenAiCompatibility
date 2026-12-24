"""Portable and per-user locations used by the command-line tools.

A checkout keeps the historical behaviour: ``.env``, ``config/providers.json``,
``secrets/`` and the gateway state live in (or below) the current directory.

A portable install sets ``FP_HOME`` to its data directory.  In that mode every
mutable file is kept below that directory, so the application can run from a
read-only location such as a ZIP that was extracted into ``Program Files`` or
from a shared drive.  The launchers shipped in the portable archive set
``FP_HOME`` automatically; the Python code only provides the defaults.

``FP_STATE_DIR`` overrides just the state directory (PID and log files).  The
POSIX ``XDG_*`` variables are still honoured, which keeps existing Linux
installs and scripts working.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Mapping
from pathlib import Path

from .auth.fslinks import is_link_like

APP_DIR_NAME = "FreeProxyAPI"
POSIX_APP_NAME = "freeproxy"

HOME_ENV = "FP_HOME"
STATE_ENV = "FP_STATE_DIR"

AUTH_STORE_RELATIVE = Path("secrets") / "tokens.json"
AUTH_BROWSER_RELATIVE = Path("secrets") / "browser"
RUNTIME_MANIFEST = "runtime_manifest.json"
RUNTIME_MANIFEST_MAX_BYTES = 64 * 1024


def _source(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _value(env: Mapping[str, str] | None, name: str) -> str:
    return (_source(env).get(name) or "").strip()


def is_portable(env: Mapping[str, str] | None = None) -> bool:
    """True when the portable ``FP_HOME`` layout is active."""
    return bool(_value(env, HOME_ENV))


def app_home(env: Mapping[str, str] | None = None) -> Path:
    """Return the writable application directory for a portable install.

    Explicit ``FP_HOME`` always wins.  Without it Windows uses
    ``%LOCALAPPDATA%\\FreeProxyAPI`` and POSIX uses
    ``$XDG_DATA_HOME/freeproxy`` (``~/.local/share/freeproxy`` by default).
    """
    explicit = _value(env, HOME_ENV)
    if explicit:
        return Path(explicit).expanduser()

    if sys.platform == "win32":
        local = _value(env, "LOCALAPPDATA")
        root = Path(local).expanduser() if local else Path.home() / "AppData" / "Local"
        return root / APP_DIR_NAME

    data = _value(env, "XDG_DATA_HOME")
    root = Path(data).expanduser() if data else Path.home() / ".local" / "share"
    return root / POSIX_APP_NAME


def state_dir(env: Mapping[str, str] | None = None) -> Path:
    """Return the directory holding ``gateway.pid`` and ``gateway.log``.

    ``FP_STATE_DIR`` is an explicit override.  Portable installs keep state
    below ``FP_HOME``; Windows keeps it below ``%LOCALAPPDATA%\\FreeProxyAPI``.
    On POSIX the historical ``$XDG_STATE_HOME/freeproxy`` location is kept.
    """
    explicit = _value(env, STATE_ENV)
    if explicit:
        return Path(explicit).expanduser()

    if is_portable(env):
        return app_home(env) / "state"

    xdg = _value(env, "XDG_STATE_HOME")
    if xdg:
        return Path(xdg).expanduser() / POSIX_APP_NAME

    if sys.platform == "win32":
        return app_home(env) / "state"

    return Path.home() / ".local" / "state" / POSIX_APP_NAME


def working_dir(env: Mapping[str, str] | None = None) -> Path:
    """Return the directory a portable command should treat as its root."""
    if is_portable(env):
        return app_home(env)
    return Path.cwd()


def env_file(base: Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    """Return the ``.env`` path for the active layout."""
    return (base if base is not None else working_dir(env)) / ".env"


def auth_store_path(env: Mapping[str, str] | None = None) -> Path:
    """Default token store for the active layout."""
    if is_portable(env):
        return app_home(env) / AUTH_STORE_RELATIVE
    return AUTH_STORE_RELATIVE


def auth_browser_dir(env: Mapping[str, str] | None = None) -> Path:
    """Default browser profile directory for the active layout."""
    if is_portable(env):
        return app_home(env) / AUTH_BROWSER_RELATIVE
    return AUTH_BROWSER_RELATIVE


def _runtime_manifest_valid(root: Path) -> bool:
    manifest = root / RUNTIME_MANIFEST
    try:
        if is_link_like(manifest):
            return False
        info = os.lstat(manifest)
        if not stat.S_ISREG(info.st_mode) or info.st_size > RUNTIME_MANIFEST_MAX_BYTES:
            return False
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(manifest, flags)
        with os.fdopen(descriptor, "rb") as handle:
            data = handle.read(RUNTIME_MANIFEST_MAX_BYTES + 1)
    except OSError:
        return False
    if len(data) > RUNTIME_MANIFEST_MAX_BYTES:
        return False
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError):
        return False
    if not isinstance(parsed, dict):
        return False
    if type(parsed.get("schema_version")) is not int or parsed.get("schema_version") != 1:
        return False
    for key in ("entrypoint", "platform"):
        value = parsed.get(key)
        if not isinstance(value, str) or not value.strip():
            return False
    entrypoint = parsed["entrypoint"]
    if "\\" in entrypoint or entrypoint.startswith("/") or ":" in entrypoint:
        return False
    if ".." in Path(entrypoint).parts:
        return False
    for key in ("python_version", "freeproxy_version", "built_at"):
        if key in parsed and (not isinstance(parsed[key], str) or not parsed[key].strip()):
            return False
    return True


def runtime_root() -> Path | None:
    """Return the extracted bundled runtime root, or ``None`` for a checkout.

    The desktop runtime archive keeps the interpreter under ``python/`` next to
    a regular, non-link ``runtime_manifest.json`` and read-only assets
    (``config/providers.json``, ``.env.example``, ``examples/``).  ``sys.prefix``
    is ``<runtime>/python``, so only a prefix whose parent has a valid manifest
    is treated as a runtime; source checkouts, editable installs and portable
    archives keep their historical lookup order.
    """
    try:
        candidate = Path(os.path.abspath(sys.prefix)).parent
        if is_link_like(candidate) or not candidate.is_dir():
            return None
    except (OSError, TypeError, ValueError):
        return None
    return candidate if _runtime_manifest_valid(candidate) else None


def runtime_asset(*parts: str) -> Path | None:
    """Locate a read-only template or example shipped inside the runtime.

    Every path component is checked for links/junctions and the resolved file
    must stay inside the resolved runtime root.
    """
    root = runtime_root()
    if root is None or not parts:
        return None
    for part in parts:
        if not part or part in {".", ".."} or "/" in part or "\\" in part:
            return None
    try:
        root_resolved = root.resolve(strict=True)
    except OSError:
        return None
    current = root
    for index, part in enumerate(parts):
        current = current / part
        if is_link_like(current):
            return None
        try:
            info = os.lstat(current)
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode):
            return None
        last = index == len(parts) - 1
        if last and not stat.S_ISREG(info.st_mode):
            return None
        if not last and not stat.S_ISDIR(info.st_mode):
            return None
    try:
        resolved = current.resolve(strict=True)
    except OSError:
        return None
    if resolved == root_resolved or root_resolved not in resolved.parents:
        return None
    return current
