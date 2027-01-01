"""One-shot UX command: prepare ``.env``, diagnose, start and connect.

``freeproxy-up`` is the "just make it work" entry point. Every step is
idempotent and safe to re-run:

1. create ``.env`` (0600) with generated client and admin keys when it is
   missing; for fresh or keyless installs the generated/empty admin key is
   cleared in the safe loopback case and ``FP_LOCAL_UI=1`` is set. An existing
   real ``FP_ADMIN_API_KEY`` is preserved unless ``--keyless-ui`` is passed
   (with a backup for existing files);
2. run the read-only doctor and stop on blocking ERROR findings;
3. install the GigaChat CA bundle when credentials are set but the bundle is
   missing or unloadable (never silently: ``--yes`` is required when the
   terminal is non-interactive);
4. reuse a healthy gateway or start one in the background with a log and PID
   file, then verify ``/v1/models`` with the first client key;
5. print the summary and open ``{origin}/ui`` in the browser;
6. with ``--opencode``, launch OpenCode through :mod:`freeproxy.opencode` when
   both stdin and stdout are terminals (otherwise print the summary and skip);
   OpenCode is not launched by default, and ``--no-opencode`` is kept as an
   explicit compatibility alias for the skip.

The command never prints key values. Keys live only in ``.env`` (mode 0600)
and the child environment. ``--dry-run`` changes nothing: no file writes, no
CA download, no processes, no browser, no OpenCode launch.
"""

from __future__ import annotations

import argparse
import errno
import io
import math
import os
import re
import secrets
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import webbrowser
from collections import deque
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Literal
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values

from . import down, opencode, paths, state
from .auth.store import AuthStoreError, TokenStore
from .ca import CAError, resolve_install_dir
from .ca import install as install_ca
from .cli_io import make_output_robust
from .config import (
    ConfigurationError,
    env_flag,
    env_value,
    is_loopback_host,
    is_placeholder_key,
    load_proxy_config,
    parse_env_bool,
    resolve_auth_store_path_layers,
    resolve_giga_env,
)
from .doctor import ERROR, Finding, render, run_checks
from .http_safety import InsecureHTTPError, check_http_key_safety
from .ports import DEFAULT_PORT, parse_port, port_is_free
from .tty import can_launch_tui

DEFAULT_HOST = "127.0.0.1"
DEFAULT_TIMEOUT = 30.0
POLL_INTERVAL_SECONDS = 1.0
LOG_TAIL_LINES = 15
STOP_TIMEOUT_SECONDS = 5.0
_NETWORK_TIMEOUT_SECONDS = 3.0
_WILDCARD_HOSTS = {"0.0.0.0", "::", "*"}
_LOCAL_HOSTS = _WILDCARD_HOSTS | {"localhost", "127.0.0.1", "::1"}


FALLBACK_ENV = """\
# FreeProxyAPI gateway settings (created by freeproxy-up).
FP_HOST=127.0.0.1
FP_PORT=8080
FP_API_KEYS=
FP_ALLOW_ANONYMOUS=false
FP_ADMIN_API_KEY=
FP_LOCAL_UI=false
"""


class UpError(Exception):
    """A user-facing failure with an actionable hint."""

    def __init__(
        self,
        message: str,
        hint: str | None = None,
        *,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.code = code


@dataclass(frozen=True)
class EnvPlan:
    path: Path
    action: str
    values: dict[str, str]
    client_key: str


@dataclass(frozen=True)
class UpResult:
    origin: str
    log_path: Path | None
    provider_count: int | None
    opencode: str
    pid: int | None = None
    action: str = "started"
    ready: bool = False
    providers: list[str] | None = None


# ---------------------------------------------------------------------------
# Arguments


def _port_argument(value: str) -> int:
    try:
        port = int(value, 10)
    except ValueError:
        raise argparse.ArgumentTypeError("port must be an integer") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def _timeout_argument(value: str) -> float:
    try:
        timeout = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("timeout must be a number of seconds") from None
    if not math.isfinite(timeout):
        raise argparse.ArgumentTypeError("timeout must be a finite number")
    if timeout <= 0:
        raise argparse.ArgumentTypeError("timeout must be greater than zero")
    return timeout


def normalise_origin(value: str) -> str:
    """Validate a gateway origin (scheme://host[:port]) without credentials."""
    text = value.strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        raise ValueError("base URL is malformed") from None
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError("base URL must be an absolute http(s) URL")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("base URL must not contain credentials (user:pass@host)")
    if parts.query or parts.fragment:
        raise ValueError("base URL must not contain a query or fragment")
    if parts.path not in {"", "/"}:
        raise ValueError("base URL must contain only a host and optional port, no path")
    try:
        url_port = parts.port
    except ValueError:
        raise ValueError("base URL has an invalid port") from None
    if url_port is not None and not 1 <= url_port <= 65535:
        raise ValueError("base URL port must be between 1 and 65535")
    host = parts.hostname
    if not host or any(ch.isspace() for ch in host):
        raise ValueError("base URL must contain a valid host")
    return f"{parts.scheme}://{parts.netloc}"


def _origin_argument(value: str) -> str:
    try:
        return normalise_origin(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


# ---------------------------------------------------------------------------
# Environment file


def _read_dotenv(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        values = dotenv_values(path)
    except (OSError, UnicodeError):
        return {}
    return {str(key): str(value) for key, value in values.items() if value is not None}


def read_dotenv(cwd: Path) -> dict[str, str]:
    """Read ``cwd/.env`` without merging the process environment."""
    return _read_dotenv(cwd / ".env")


def merged_env(cwd: Path) -> dict[str, str]:
    """Read ``.env`` from *cwd*; process environment wins (pydantic-settings)."""
    values = _read_dotenv(cwd / ".env")
    values.update(os.environ)
    return values


def _repo_root(start: Path) -> Path | None:
    for candidate in (start, *start.parents):
        if (candidate / "pyproject.toml").is_file():
            return candidate
    return None


def repo_root(start: Path) -> Path | None:
    """Public wrapper: nearest parent directory with ``pyproject.toml``."""
    return _repo_root(start)


def _template_text(cwd: Path) -> str:
    # Never walk arbitrary parents: an unrelated /tmp/.env.example could
    # otherwise seed secrets into a new project .env.
    example = cwd / ".env.example"
    try:
        return example.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        pass

    root = _repo_root(cwd)
    if root is not None and root != cwd:
        example = root / ".env.example"
        try:
            return example.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            pass

    runtime_example = paths.runtime_asset(".env.example")
    if runtime_example is not None:
        try:
            return runtime_example.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            pass
    return FALLBACK_ENV


def _backup_path(target: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = f"{target.name}.bak-{stamp}"
    candidate = target.with_name(base)
    counter = 1
    # ``lexists`` counts a dangling ``.env.bak-*`` symlink as occupied so it is
    # never followed and the next free name is chosen instead.
    while os.path.lexists(candidate):
        candidate = target.with_name(f"{base}-{counter}")
        counter += 1
    return candidate


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o600)
        # ``os.replace`` swaps the directory entry itself, so a destination
        # symlink is replaced rather than followed.
        os.replace(temp_path, path)
    except BaseException:
        with suppress(OSError):
            temp_path.unlink()
        raise


def _tighten_env_permissions(path: Path) -> bool:
    """Restrict an existing regular ``.env``; never chmod through a symlink.

    ``lstat`` and an explicit symlink check keep a symlinked ``.env`` from
    chmod-ing (and therefore mutating) the link's target. Windows ACLs are
    configured by the portable launcher; POSIX mode bits do not apply there.
    """
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return False
    if os.name == "nt":
        return False
    mode = info.st_mode & 0o777
    if not mode & 0o077:
        return False
    try:
        os.chmod(path, 0o600)
    except OSError as exc:
        raise UpError(
            f"cannot restrict permissions on {path} ({exc.strerror or type(exc).__name__}).",
            "Run `chmod 600 .env`; the file contains API keys.",
            code="start_failed",
        ) from None
    return True


def _key_list(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _first_client_key(values: Mapping[str, str]) -> str:
    """First configured key that is not a public placeholder."""
    for key in _key_list(env_value(values, "FP_API_KEYS") or ""):
        if not is_placeholder_key(key):
            return key
    return ""


def _repair_env_keys(path: Path, values: dict[str, str], *, dry_run: bool) -> EnvPlan:
    """Replace a missing or public (placeholder) key in an existing ``.env``.

    A copied ``.env.example`` keeps a public placeholder that every reader of
    the repository knows. Treat it as absent: generate a fresh client key (and a
    fresh admin key when that one is a placeholder too), back up the file and
    write it atomically with mode 0600. Real keys are never touched. An existing
    explicit ``FP_ALLOW_ANONYMOUS=true`` with an empty key stays keyless.
    Names are matched case-insensitively, like ``Settings``; repaired lines keep
    the spelling already used by the file.
    """
    raw_keys = _key_list(env_value(values, "FP_API_KEYS") or "")
    usable = [key for key in raw_keys if not is_placeholder_key(key)]
    admin_key = (env_value(values, "FP_ADMIN_API_KEY") or "").strip()
    admin_is_placeholder = bool(admin_key) and is_placeholder_key(admin_key)
    anonymous = env_flag(values, "FP_ALLOW_ANONYMOUS")

    updates: dict[str, str] = {}
    if not usable:
        if anonymous and not raw_keys:
            # Explicit anonymous mode: keep it keyless instead of silently
            # turning an open loopback gateway into a key-protected one.
            client_key = ""
        else:
            client_key = secrets.token_urlsafe(32)
            updates["FP_API_KEYS"] = client_key
    else:
        client_key = usable[0]
        if usable != raw_keys:
            # Drop public placeholders from a mixed list; keep the real keys.
            updates["FP_API_KEYS"] = ",".join(usable)
    if admin_is_placeholder:
        updates["FP_ADMIN_API_KEY"] = secrets.token_urlsafe(32)

    if not updates:
        return EnvPlan(path=path, action="existing", values=values, client_key=client_key)

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise UpError(
            f"cannot read {path} ({type(exc).__name__}).",
            "Fix or restore .env, or re-run with `--force-env` to regenerate it.",
            code="start_failed",
        ) from None
    updated = text
    for key, value in updates.items():
        updated = _set_last_env_value(updated, key, value)
    values_after = _read_text_values(updated)
    if dry_run:
        return EnvPlan(
            path=path,
            action="would-repair",
            values=values_after,
            client_key=client_key,
        )
    backup = _backup_path(path)
    try:
        # The backup still contains keys: use the same 0600 atomic writer.
        _write_private(backup, text)
    except OSError as exc:
        raise UpError(
            f"cannot back up {path} to {backup} "
            f"({exc.strerror or type(exc).__name__}); refusing to modify it.",
            "Check the directory permissions and free space, then re-run.",
            code="start_failed",
        ) from None
    try:
        _write_private(path, updated)
    except OSError as exc:
        raise UpError(
            f"cannot write {path} ({exc.strerror or type(exc).__name__}).",
            "Check the directory permissions.",
            code="start_failed",
        ) from None
    print(f"Replaced a missing or public (placeholder) key in {path}; backup: {backup}.")
    return EnvPlan(path=path, action="repaired", values=values_after, client_key=client_key)


def _host_reason(host: str, *, source: str) -> str | None:
    """Why *host* is not a safe loopback bind address; names the source."""
    stripped = host.strip()
    if not stripped:
        return f"{source} is empty or whitespace, which uvicorn treats as all interfaces"
    if not is_loopback_host(stripped):
        return f"{source}={stripped} is not a loopback address"
    return None


def _loopback_ui_reasons(
    file_values: Mapping[str, str],
    process_env: Mapping[str, str],
    base_url: str | None,
) -> list[str]:
    """Reasons the loopback-only keyless UI is unsafe for this configuration."""
    reasons: list[str] = []
    if env_flag(file_values, "FP_TRUST_PROXY_HEADERS"):
        reasons.append("FP_TRUST_PROXY_HEADERS=true in .env")
    if env_flag(process_env, "FP_TRUST_PROXY_HEADERS"):
        reasons.append("FP_TRUST_PROXY_HEADERS=true in the process environment")

    file_host = env_value(file_values, "FP_HOST")
    if file_host is not None:
        reason = _host_reason(file_host, source="FP_HOST in .env")
        if reason:
            reasons.append(reason)
    process_host = env_value(process_env, "FP_HOST")
    if process_host is not None:
        reason = _host_reason(process_host, source="FP_HOST in the process environment")
        if reason:
            reasons.append(reason)
    if base_url:
        reason = _host_reason(urlsplit(base_url).hostname or "", source="--base-url host")
        if reason:
            reasons.append(reason)
    return reasons


def _local_ui_precheck(cwd: Path, *, force: bool, base_url: str | None = None) -> None:
    """Refuse to clear admin auth where it is still the network boundary.

    ``--keyless-ui`` is only safe when both the persisted ``.env`` host and the
    process-environment ``FP_HOST`` are loopback, every ``--base-url`` host is
    loopback and proxy headers are not trusted. The two host sources are checked
    independently because a blank process value overrides ``.env`` and pydantic
    would otherwise hide the persisted non-loopback value. A process-environment
    admin key also wins over ``.env``, so clearing the file would not remove the
    login prompt. The checks run before ``ensure_env`` writes anything, and a
    symlinked ``.env`` is never read: ``ensure_env`` refuses it or replaces the
    link.
    """
    process_env = dict(os.environ)
    process_admin = (env_value(process_env, "FP_ADMIN_API_KEY") or "").strip()
    if process_admin:
        raise UpError(
            "FP_ADMIN_API_KEY is set in the process environment; freeproxy-up only "
            "clears .env, so the gateway would still ask for the key.",
            "Unset FP_ADMIN_API_KEY in the shell (or set it to an empty value), "
            "then re-run. A non-empty process value overrides .env.",
            code="start_failed",
        )
    process_local_ui = env_value(process_env, "FP_LOCAL_UI")
    if process_local_ui is not None and not env_flag(process_env, "FP_LOCAL_UI"):
        raise UpError(
            f"FP_LOCAL_UI is set to {process_local_ui!r} in the process environment; "
            "freeproxy-up only writes .env, so the gateway would stay closed.",
            "Unset FP_LOCAL_UI in the shell (or set it to a truthy value), then "
            "re-run. A process value overrides .env.",
            code="start_failed",
        )

    path = cwd / ".env"
    file_values = {} if path.is_symlink() else _read_dotenv(path)
    reasons = _loopback_ui_reasons(file_values, process_env, base_url)
    _warn_or_raise_local_ui(reasons, force=force)


def _warn_or_raise_local_ui(reasons: list[str], *, force: bool) -> None:
    """Refuse (or warn under ``--force``) for unsafe loopback-UI values."""
    if not reasons:
        return
    reason = "; ".join(reasons)
    message = (
        "freeproxy-up would clear admin auth while the gateway can serve beyond "
        f"localhost ({reason})."
    )
    hint = (
        "A same-host reverse proxy is NOT detected and can rewrite Host to "
        "loopback, so /admin and /ui become available there without a key. "
        "Clearing the key affects every later `freeproxy` run that reads this "
        ".env. Keep FP_ADMIN_API_KEY on a proxied, shared or non-loopback host; "
        "re-run with `--force` only if you accept that risk."
    )
    if not force:
        raise UpError(message, hint, code="start_failed")
    print(f"WARNING: {message}")
    print(f"  {hint}")


def _planned_local_ui_reasons(values: Mapping[str, str]) -> list[str]:
    """Re-check the values ``ensure_env`` planned to write, before clearing."""
    return _loopback_ui_reasons(values, {}, None)


def _read_existing_admin_key(path: Path) -> str | None:
    """Return the stored admin key value without following a symlink."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        values = _read_dotenv(path)
    except OSError:
        return None
    return (env_value(values, "FP_ADMIN_API_KEY") or "").strip()


AdminUiMode = Literal[
    "clear",
    "preserve-existing",
    "rotate-existing",
    "preserve-process-admin",
    "preserve-process-local-ui",
    "preserve-unsafe",
]


def _clear_admin_key(
    path: Path, *, dry_run: bool, backup: bool = True
) -> Literal["cleared", "would-clear", "absent", "unchanged"]:
    """Clear ``FP_ADMIN_API_KEY`` and set ``FP_LOCAL_UI=1`` in ``.env``.

    Called automatically for fresh/empty-admin safe loopback installs and
    explicitly via ``--keyless-ui``. Everything else in the file is preserved.
    The symlink is re-checked here because ``ensure_env`` ran first and a link
    could have appeared since. Returns ``cleared``, ``would-clear``,
    ``absent`` (no file) or ``unchanged`` (already keyless and local).
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "absent"
    except OSError as exc:
        raise UpError(
            f"cannot read {path} ({type(exc).__name__}).",
            "Fix or restore .env, then re-run.",
            code="start_failed",
        ) from None
    if stat.S_ISLNK(info.st_mode):
        raise UpError(
            f"{path} is a symlink; refusing to read or modify its target.",
            "Remove the symlink, or re-run with `--force-env` to replace it with a regular .env.",
            code="start_failed",
        )

    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "absent"
    except (OSError, UnicodeError) as exc:
        raise UpError(
            f"cannot read {path} ({type(exc).__name__}).",
            "Fix or restore .env, then re-run.",
            code="start_failed",
        ) from None
    values = _read_dotenv(path)
    current = (env_value(values, "FP_ADMIN_API_KEY") or "").strip()
    if not current and env_flag(values, "FP_LOCAL_UI"):
        return "unchanged"

    updated = text
    if current:
        updated = _set_last_env_value(updated, "FP_ADMIN_API_KEY", "")
    updated = _set_last_env_value(updated, "FP_LOCAL_UI", "1")
    if dry_run:
        return "would-clear"
    backup_path: Path | None = None
    if backup:
        backup_path = _backup_path(path)
        try:
            # The backup may still contain the admin key: use the 0600 writer.
            _write_private(backup_path, text)
        except OSError as exc:
            raise UpError(
                f"cannot back up {path} to {backup_path} "
                f"({exc.strerror or type(exc).__name__}); refusing to modify it.",
                "Check the directory permissions and free space, then re-run.",
                code="start_failed",
            ) from None
    try:
        _write_private(path, updated)
    except OSError as exc:
        raise UpError(
            f"cannot write {path} ({exc.strerror or type(exc).__name__}).",
            "Check the directory permissions.",
            code="start_failed",
        ) from None
    if current:
        suffix = f"; backup: {backup_path}" if backup_path is not None else ""
        print(f"Cleared FP_ADMIN_API_KEY and set FP_LOCAL_UI=1 in {path}{suffix}.")
    else:
        print(f"Set FP_LOCAL_UI=1 in {path}.")
    return "cleared"


def clear_fresh_admin_key(path: Path) -> None:
    """Clear a just-generated admin key and enable keyless loopback UI.

    Only for a freshly created ``.env``: no backup is written and the file is
    rewritten atomically with mode 0600. Raises :class:`UpError` if the file is
    missing or cannot be updated.
    """
    result = _clear_admin_key(path, dry_run=False, backup=False)
    if result not in {"cleared", "unchanged"}:
        raise UpError(
            f"cannot enable keyless loopback UI in {path}.",
            "Re-run init or edit .env manually.",
            code="start_failed",
        )


def ensure_env(
    cwd: Path,
    *,
    port: int | None = None,
    force_env: bool = False,
    dry_run: bool = False,
) -> EnvPlan:
    """Create or keep ``cwd/.env``; never overwrite without ``force_env``.

    *port* is the effective port already resolved by the caller (``--port``,
    ``--base-url``, process environment or ``.env``). It is validated before
    any key generation, backup or write. When omitted, the port stored in the
    existing ``.env`` is validated instead.

    ``.env`` must be a regular file. A symlink (dangling or valid) is refused
    unless ``force_env`` is set; with ``force_env`` the link itself is backed up
    and replaced by a fresh regular file without reading or writing its target.
    """
    path = cwd / ".env"
    is_symlink = path.is_symlink()
    if is_symlink and not force_env:
        raise UpError(
            f"{path} is a symlink; refusing to read or modify its target.",
            "Remove the symlink, or re-run with `--force-env` to back up the link "
            "and write a new regular .env.",
            code="start_failed",
        )
    exists = path.is_file() and not is_symlink
    previous = _read_dotenv(path) if exists else {}
    try:
        # Validate before any key generation, backup or .env write. In
        # particular --force-env must not overwrite a file with a bad port.
        port_value = parse_port(str(port) if port is not None else env_value(previous, "FP_PORT"))
    except ValueError as exc:
        raise UpError(
            str(exc),
            "Set FP_PORT to an integer between 1 and 65535 in .env or the "
            "process environment, or pass `--port <port>`; the file was not "
            "modified.",
            code="start_failed",
        ) from None

    if exists and not force_env:
        values = previous
        if not dry_run and _tighten_env_permissions(path):
            print(f"Tightened permissions on {path} to 0600 (the file holds API keys).")
        return _repair_env_keys(path, values, dry_run=dry_run)

    if exists:
        try:
            base_text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise UpError(
                f"cannot read {path} ({type(exc).__name__}).",
                "Fix or restore .env, or re-run with `--force-env` to regenerate it.",
                code="start_failed",
            ) from None
        action = "overwrite"
    else:
        # A symlink only reaches this branch with ``force_env``: start from the
        # template/defaults instead of reading previous values from its target.
        base_text = _template_text(cwd)
        action = "overwrite" if is_symlink else "create"

    host = (env_value(previous, "FP_HOST") or "").strip() or DEFAULT_HOST
    client_key = secrets.token_urlsafe(32)
    admin_key = secrets.token_urlsafe(32)
    updates = {
        "FP_HOST": host,
        "FP_PORT": str(port_value),
        "FP_API_KEYS": client_key,
        "FP_ADMIN_API_KEY": admin_key,
        "FP_ALLOW_ANONYMOUS": "false",
    }
    text = base_text
    for key, value in updates.items():
        text = _set_last_env_value(text, key, value)
    values = _read_text_values(text)

    if dry_run:
        return EnvPlan(
            path=path,
            action=f"would-{action}",
            values=values,
            client_key=client_key,
        )
    if is_symlink:
        from .setup.backup import backup_file

        try:
            # Store the link itself (never its target contents) under a fresh,
            # non-followed ``.env.bak-*`` name.
            backup = backup_file(path)
        except OSError as exc:
            raise UpError(
                f"cannot back up {path} ({exc.strerror or type(exc).__name__}); "
                "refusing to overwrite it.",
                "Check the directory permissions and free space, then re-run.",
                code="start_failed",
            ) from None
        if backup is None:
            raise UpError(
                f"cannot back up {path}: it no longer exists.",
                "Re-run after checking the symlink.",
                code="start_failed",
            )
    elif exists:
        backup = _backup_path(path)
        try:
            # Same 0600 atomic writer as .env: the backup still contains keys.
            _write_private(backup, base_text)
        except OSError as exc:
            raise UpError(
                f"cannot back up {path} to {backup} "
                f"({exc.strerror or type(exc).__name__}); refusing to overwrite it.",
                "Check the directory permissions and free space, then re-run.",
                code="start_failed",
            ) from None
    try:
        _write_private(path, text)
    except OSError as exc:
        raise UpError(
            f"cannot write {path} ({exc.strerror or type(exc).__name__}).",
            "Check the directory permissions.",
            code="start_failed",
        ) from None
    return EnvPlan(path=path, action=action, values=values, client_key=client_key)


_ENV_ASSIGNMENT = re.compile(
    r"^(?P<prefix>\s*(?:export\s+)?)(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=",
    re.IGNORECASE,
)


def _read_text_values(text: str) -> dict[str, str]:
    """Parse rendered ``.env`` text with the same dotenv reader as the CLIs.

    The preview plan feeds these values into the key-safety origin check, so
    quotes (``FP_HOST='127.0.0.1'``), inline comments and ``export`` prefixes
    must be interpreted exactly like the runtime ``.env`` reader.
    """
    parsed = dotenv_values(stream=io.StringIO(text))
    return {str(key): str(value) for key, value in parsed.items() if value is not None}


def _format_env_value(key: str, value: str) -> str:
    """Render *value* so ``dotenv`` reads back exactly the same string.

    Unquoted dotenv values stop at an inline ``#`` and may interpolate ``$``;
    single-quoted values are literal. A value that cannot be represented
    unambiguously is rejected instead of writing a file every reader would
    interpret differently.
    """
    if any(unicodedata.category(char) == "Cc" for char in value):
        raise UpError(
            f"cannot write {key} to .env: the value contains a control character.",
            "Remove line breaks or other control characters from the value and re-run.",
            code="start_failed",
        )
    if "'" in value:
        raise UpError(
            f"cannot write {key} to .env: the value contains a single quote.",
            "Use a value without a single quote, or edit .env manually.",
            code="start_failed",
        )
    if value and (any(char.isspace() for char in value) or any(char in '#$"\\' for char in value)):
        return f"'{value}'"
    return value


def _set_last_env_value(text: str, key: str, value: str) -> str:
    """Update the last matching assignment (case-insensitive, optional export)."""
    rendered = _format_env_value(key, value)
    lines = text.splitlines()
    target: int | None = None
    for index, line in enumerate(lines):
        match = _ENV_ASSIGNMENT.match(line)
        if match is not None and match.group("key").upper() == key.upper():
            target = index
    if target is None:
        lines.append(f"{key}={rendered}")
    else:
        match = _ENV_ASSIGNMENT.match(lines[target])
        assert match is not None
        # Preserve the existing spelling and any ``export`` prefix.
        lines[target] = f"{match.group('prefix')}{match.group('key')}={rendered}"
    return "\n".join(lines).rstrip("\n") + "\n"


# ---------------------------------------------------------------------------
# Doctor / CA


def _plausible_api_key(value: str) -> bool:
    key = value.strip()
    return (
        bool(key)
        and "${" not in key
        and not any(char in key for char in "\r\n")
        and not is_placeholder_key(key)
    )


def _giga_credentials(raw: Mapping[str, str], env_file: Mapping[str, str] | None = None) -> bool:
    """True when GIGA_AUTH_KEY or a complete client pair is configured.

    Process environment wins over *env_file*, and inside each source the
    canonical ``GIGA_*`` name wins over ``FP_GIGA_*``. Placeholder and
    unexpanded values are rejected so a copied ``.env.example`` cannot make
    the provider look ready (or trigger the CA install) by accident.
    """
    auth_key = resolve_giga_env(raw, "GIGA_AUTH_KEY", env_file) or ""
    client_id = resolve_giga_env(raw, "GIGA_CLIENT_ID", env_file) or ""
    client_secret = resolve_giga_env(raw, "GIGA_CLIENT_SECRET", env_file) or ""
    return _plausible_api_key(auth_key) or (
        _plausible_api_key(client_id) and _plausible_api_key(client_secret)
    )


def _bundle_loads(path: Path) -> bool:
    """True when *path* is a file that ``ssl`` can load as a CA bundle."""
    if not path.is_file():
        return False
    try:
        ssl.create_default_context(cafile=str(path))
    except (OSError, ssl.SSLError, ValueError):
        return False
    return True


def _ca_bundle_ok(raw: Mapping[str, str], env_file: Mapping[str, str] | None = None) -> bool:
    value = resolve_giga_env(raw, "GIGA_CA_BUNDLE", env_file)
    return _bundle_loads(Path(value).expanduser()) if value else False


def _ca_bundle_state(raw: Mapping[str, str], env_file: Mapping[str, str] | None = None) -> str:
    """Describe the configured bundle without printing any secret."""
    value = resolve_giga_env(raw, "GIGA_CA_BUNDLE", env_file)
    if not value:
        return "GIGA_CA_BUNDLE is not set"
    path = Path(value).expanduser()
    if _bundle_loads(path):
        return f"GIGA_CA_BUNDLE points to a loadable bundle ({path})"
    if path.is_file():
        return f"GIGA_CA_BUNDLE points to a file that is not a loadable PEM bundle ({path})"
    return f"GIGA_CA_BUNDLE points to a missing file ({path})"


def ssl_verification_enabled(
    raw: Mapping[str, str], env_file: Mapping[str, str] | None = None
) -> bool:
    """GigaChat TLS verification is on unless GIGA_VERIFY_SSL is false-ish.

    ``FP_GIGA_VERIFY_SSL`` is accepted as an alias, like every other
    ``GIGA_*`` variable. Process environment values win over *env_file*.
    """
    value = resolve_giga_env(raw, "GIGA_VERIFY_SSL", env_file)
    return parse_env_bool(value, name="GIGA_VERIFY_SSL")


def ca_needed(raw: Mapping[str, str], env_file: Mapping[str, str] | None = None) -> bool:
    return (
        _giga_credentials(raw, env_file)
        and ssl_verification_enabled(raw, env_file)
        and not _ca_bundle_ok(raw, env_file)
    )


def _ca_bundle_env_key(values: Mapping[str, str]) -> str:
    """Env-file key to update: keep the spelling that supplies the value."""
    canonical = env_value(values, "GIGA_CA_BUNDLE")
    alias = env_value(values, "FP_GIGA_CA_BUNDLE")
    if canonical is not None and canonical.strip():
        return "GIGA_CA_BUNDLE"
    if alias is not None and alias.strip():
        return "FP_GIGA_CA_BUNDLE"
    if canonical is not None:
        return "GIGA_CA_BUNDLE"
    if alias is not None:
        return "FP_GIGA_CA_BUNDLE"
    return "GIGA_CA_BUNDLE"


def _persist_ca_bundle(path: Path, bundle: Path) -> str:
    """Record *bundle* as the configured GigaChat CA bundle in *path* (0600).

    Reads both ``GIGA_CA_BUNDLE`` and ``FP_GIGA_CA_BUNDLE`` with the same
    precedence as ``Settings``. Returns ``"preserved"`` when the existing
    value already points to a loadable bundle (the user chose it explicitly),
    otherwise ``"recorded"`` after replacing a missing or unloadable value.
    The existing spelling (canonical or alias) is updated in place; a new line
    uses the canonical ``GIGA_CA_BUNDLE`` name.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise UpError(
            f"cannot read {path} to record GIGA_CA_BUNDLE "
            f"({exc.strerror if isinstance(exc, OSError) else 'encoding error'}).",
            f"Add GIGA_CA_BUNDLE={bundle} to .env manually or fix its permissions.",
            code="start_failed",
        ) from None
    values = _read_dotenv(path)
    # ``values`` is a dotenv source: skip a blank canonical line and use the
    # populated FP_GIGA_CA_BUNDLE alias, matching Settings and the resolver.
    current = resolve_giga_env({}, "GIGA_CA_BUNDLE", values) or ""
    if current and _bundle_loads(Path(current).expanduser()):
        return "preserved"
    updated = _set_last_env_value(text, _ca_bundle_env_key(values), str(bundle))
    try:
        _write_private(path, updated)
    except OSError as exc:
        raise UpError(
            f"cannot record GIGA_CA_BUNDLE in {path} ({exc.strerror or type(exc).__name__}).",
            f"Add GIGA_CA_BUNDLE={bundle} to .env manually or fix its permissions.",
            code="start_failed",
        ) from None
    return "recorded"


def _is_ca_finding(finding: Finding) -> bool:
    return finding.check == "gigachat" and "GIGA_CA_BUNDLE" in finding.message


def _blank_ca_process_var(env: Mapping[str, str]) -> str | None:
    """Return a blank GigaChat CA variable present in the process environment.

    A present-but-blank process value is authoritative, so it would make the
    gateway ignore the path ``up`` is about to write into ``.env``.
    """
    for name in ("GIGA_CA_BUNDLE", "FP_GIGA_CA_BUNDLE"):
        value = env_value(env, name)
        if value is not None and not value.strip():
            return name
    return None


def _unloadable_ca_process_var(env: Mapping[str, str]) -> str | None:
    """Return a non-blank process CA variable that is not a loadable bundle.

    Process environment values win over ``.env`` in the gateway, so installing
    a bundle and recording it in ``.env`` cannot fix a bad process value: the
    effective setting would still point at a missing or unloadable file. The
    canonical ``GIGA_CA_BUNDLE`` wins over ``FP_GIGA_CA_BUNDLE``, matching
    :func:`resolve_giga_env`; a blank canonical value is left to
    :func:`_blank_ca_process_var`.
    """
    value = resolve_giga_env(env, "GIGA_CA_BUNDLE")
    if value is None or not value.strip():
        return None
    if _bundle_loads(Path(value).expanduser()):
        return None
    for name in ("GIGA_CA_BUNDLE", "FP_GIGA_CA_BUNDLE"):
        candidate = env_value(env, name)
        if candidate is not None and candidate.strip():
            return name
    return None


def blocking_errors(findings: Sequence[Finding], *, ca_pending: bool) -> list[Finding]:
    """ERROR findings that must stop the run.

    A broken/missing CA bundle is deferred to the CA step when we are about to
    install it; every other ERROR is blocking.
    """
    errors = [item for item in findings if item.level == ERROR]
    if ca_pending:
        errors = [item for item in errors if not _is_ca_finding(item)]
    return errors


def _is_interactive() -> bool:
    return bool(getattr(sys.stdin, "isatty", lambda: False)())


def _confirm_ca_install(target: Path) -> bool:
    if not _is_interactive():
        raise UpError(
            "the GigaChat CA bundle is missing or unloadable and stdin is not a terminal.",
            "Re-run with `--yes` to install it non-interactively, or install it with "
            "`uv run freeproxy-ca install`.",
            code="start_failed",
        )
    try:
        answer = input(f"Install the GigaChat CA bundle into {target}? [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in {"y", "yes"}


# ---------------------------------------------------------------------------
# Gateway


def _gateway_origin(host: str, port: int) -> str:
    host = (host or DEFAULT_HOST).strip()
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


def _health_ok(client: httpx.Client, origin: str) -> bool:
    try:
        response = client.get(f"{origin}/health")
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, UnicodeError):
        return False
    return 200 <= response.status_code < 300


def _wait_for_health(client: httpx.Client, origin: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if _health_ok(client, origin):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_INTERVAL_SECONDS)


def state_dir() -> Path:
    """State directory for the PID/log files (see :mod:`freeproxy.state`).

    Kept as a module-level wrapper so tests can redirect it without touching
    the real home directory; :func:`log_path` and :func:`pid_path` resolve the
    patched attribute.
    """
    return state.state_dir()


def log_path() -> Path:
    return state_dir() / state.LOG_FILENAME


def pid_path() -> Path:
    return state_dir() / state.PID_FILENAME


def _pid_alive(pid: int) -> bool:
    return state.pid_alive(pid)


def _foreign_gateway_pid(pid_file: Path) -> int | None:
    """Return a live PID recorded by another run, or None for a stale/absent file."""
    pid = state.read_pid(pid_file)
    return pid if pid is not None and _pid_alive(pid) else None


def _detached_popen_kwargs() -> dict[str, Any]:
    """Return platform flags that detach a child from the launcher.

    POSIX uses a new session.  Windows ignores ``start_new_session``, so the
    gateway would die with the launching console; ``DETACHED_PROCESS`` plus
    ``CREATE_NEW_PROCESS_GROUP`` gives it its own lifetime.
    """
    if os.name == "nt":
        flags = 0
        for name in ("CREATE_NEW_PROCESS_GROUP", "DETACHED_PROCESS", "CREATE_NO_WINDOW"):
            flags |= int(getattr(subprocess, name, 0))
        return {"creationflags": flags}
    return {"start_new_session": True}


def _interactive_popen_kwargs() -> dict[str, object]:
    """Keep an interactive child (OpenCode) attached to the terminal."""
    if os.name == "nt":
        return {}
    return {"start_new_session": True}


def _prepare_log_dir(directory: Path) -> None:
    """Create the state directory as 0700 or tighten an existing one.

    POSIX only: refuse symlinks and non-directories instead of following them,
    so a planted link cannot redirect the log directory or chmod its target.
    Windows uses ACLs, not mode bits, and keeps the previous mkdir behaviour.
    """
    if os.name == "nt":
        directory.mkdir(parents=True, exist_ok=True)
        return
    try:
        info = directory.lstat()
    except FileNotFoundError:
        try:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            info = directory.lstat()
        except OSError as exc:
            raise UpError(
                f"cannot create the state directory {directory} "
                f"({exc.strerror or type(exc).__name__}).",
                "Check that the parent directory is writable and not a symlink.",
                code="start_failed",
            ) from None
    except OSError as exc:
        raise UpError(
            f"cannot inspect the state directory {directory} "
            f"({exc.strerror or type(exc).__name__}).",
            "Check that the state path is accessible.",
            code="start_failed",
        ) from None
    if stat.S_ISLNK(info.st_mode):
        raise UpError(
            f"refusing to use the symlinked state directory {directory}.",
            f"Remove the symlink {directory} or choose another state directory.",
            code="start_failed",
        )
    if not stat.S_ISDIR(info.st_mode):
        raise UpError(
            f"the state directory {directory} is not a directory.",
            f"Remove or rename {directory}, then re-run.",
            code="start_failed",
        )
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(directory, flags)
    except OSError as exc:
        raise UpError(
            f"cannot open the state directory {directory} ({exc.strerror or type(exc).__name__}).",
            "Check that the state directory is accessible and not a symlink.",
            code="start_failed",
        ) from None
    try:
        mode = stat.S_IMODE(os.fstat(fd).st_mode)
        if mode & 0o077:
            os.fchmod(fd, 0o700)
    except OSError as exc:
        raise UpError(
            f"cannot restrict permissions on the state directory {directory} "
            f"({exc.strerror or type(exc).__name__}).",
            f"Run `chmod 700 {directory}`, then re-run.",
            code="start_failed",
        ) from None
    finally:
        os.close(fd)


def ensure_state_dir() -> Path:
    """Create or validate the shared state directory (0700 on POSIX)."""
    directory = state_dir()
    _prepare_log_dir(directory)
    return directory


def _open_gateway_log(log_file: Path) -> BinaryIO:
    """Open *log_file* for append as a private 0600 regular file.

    POSIX only: never follow a symlink (``lstat`` plus ``O_NOFOLLOW``), refuse
    non-regular files and tighten an existing file through its fd so the chmod
    cannot be redirected to a link target.
    """
    if os.name == "nt":
        return log_file.open("ab")
    try:
        info = log_file.lstat()
    except FileNotFoundError:
        info = None
    except OSError as exc:
        raise UpError(
            f"cannot inspect the gateway log {log_file} ({exc.strerror or type(exc).__name__}).",
            "Check that the state directory is accessible.",
            code="start_failed",
        ) from None
    if info is not None:
        if stat.S_ISLNK(info.st_mode):
            raise UpError(
                f"refusing to open the gateway log {log_file}: it is a symlink.",
                f"Remove {log_file} or choose another state directory, then re-run.",
                code="start_failed",
            )
        if not stat.S_ISREG(info.st_mode):
            raise UpError(
                f"refusing to open the gateway log {log_file}: it is not a regular file.",
                f"Remove {log_file} or choose another state directory, then re-run.",
                code="start_failed",
            )
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_APPEND
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(log_file, flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise UpError(
                f"refusing to open the gateway log {log_file}: it is a symlink.",
                f"Remove {log_file} or choose another state directory, then re-run.",
                code="start_failed",
            ) from None
        raise UpError(
            f"cannot open the gateway log {log_file} ({exc.strerror or type(exc).__name__}).",
            "Check that the state directory is writable.",
            code="start_failed",
        ) from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise UpError(
                f"refusing to open the gateway log {log_file}: it is not a regular file.",
                f"Remove {log_file} or choose another state directory, then re-run.",
                code="start_failed",
            )
        os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "ab")


def start_gateway(
    *,
    cwd: Path,
    env: Mapping[str, str],
    log_file: Path,
    pid_file: Path,
) -> subprocess.Popen[bytes]:
    """Start ``python -m freeproxy`` detached, logging to *log_file*."""
    existing = _foreign_gateway_pid(pid_file)
    if existing is not None:
        raise UpError(
            f"PID {existing} from {pid_file} is still running, but no gateway "
            "answered /health; refusing to overwrite its PID file.",
            f"If PID {existing} is a stale gateway, stop it; if the PID file is "
            f"wrong, remove {pid_file}. Then re-run.",
            code="start_conflict",
        )
    _prepare_log_dir(log_file.parent)
    try:
        with _open_gateway_log(log_file) as handle:
            process = subprocess.Popen(
                [sys.executable, "-m", "freeproxy"],
                cwd=str(cwd),
                env=dict(env),
                stdout=handle,
                stderr=handle,
                **_detached_popen_kwargs(),
            )
    except OSError as exc:
        raise UpError(
            f"cannot start the gateway ({exc.strerror or type(exc).__name__}).",
            "Check that the Python environment is intact and the log directory is writable.",
            code="start_failed",
        ) from None
    try:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(f"{process.pid}\n", encoding="utf-8")
    except OSError as exc:
        # Do not leak a process we could not track.
        _stop_spawned(process, pid_file=None)
        raise UpError(
            f"cannot record the gateway PID in {pid_file} ({exc.strerror or type(exc).__name__}).",
            "Check the state directory permissions.",
            code="start_failed",
        ) from None
    return process


def _stop_spawned(process: subprocess.Popen[bytes], pid_file: Path | None) -> None:
    """Stop only a gateway process that this run started (SIGTERM, then SIGKILL)."""
    pid = getattr(process, "pid", None)
    with suppress(OSError):
        process.terminate()
    try:
        process.wait(timeout=STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        with suppress(OSError):
            process.kill()
        with suppress(subprocess.TimeoutExpired, OSError):
            process.wait(timeout=STOP_TIMEOUT_SECONDS)
    except OSError:
        pass
    if pid_file is None:
        return
    recorded = state.read_pid(pid_file)
    if recorded is None or recorded == pid:
        with suppress(OSError):
            pid_file.unlink(missing_ok=True)


def _port_is_free(host: str, port: int) -> bool:
    """Return True when *host*:*port* can be bound locally."""
    return port_is_free(host, port)


def _check_port(host: str) -> bool:
    """Only local bind targets can be probed without DNS or a remote host."""
    return host.strip().strip("[]").lower() in _LOCAL_HOSTS


def _tail(path: Path, lines: int = LOG_TAIL_LINES) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return "\n".join(line.rstrip("\n") for line in deque(handle, maxlen=lines))
    except OSError:
        return ""


def _redact_secret_values(text: str, values: Mapping[str, str]) -> str:
    """Remove current env secret values from a pre-existing gateway log tail.

    Gateway logs should already be secret-free, but the file is opened in append
    mode and may contain lines from an older .env or an older config error.
    """
    secrets: set[str] = set()
    for name, value in values.items():
        upper = name.upper()
        if not any(marker in upper for marker in ("KEY", "TOKEN", "SECRET", "PASSWORD", "COOKIE")):
            continue
        for item in value.split(","):
            item = item.strip()
            if len(item) >= 8:
                secrets.add(item)
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "<redacted>")
    return text


def check_models(client: httpx.Client, origin: str, key: str) -> None:
    """Verify ``/v1/models`` with the configured client key (or anonymously)."""
    headers = {"Authorization": f"Bearer {key}"} if key else None
    try:
        response = client.get(f"{origin}/v1/models", headers=headers)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, UnicodeError):
        raise UpError(
            f"GET {origin}/v1/models failed.",
            "Check the gateway log.",
            code="start_failed",
        ) from None
    if response.status_code in {401, 403}:
        if not key:
            raise UpError(
                f"GET {origin}/v1/models -> {response.status_code}: the gateway "
                "rejected anonymous access.",
                "Set FP_ALLOW_ANONYMOUS=true on a loopback host, or configure a "
                "client key with FP_API_KEYS and restart freeproxy.",
                code="start_failed",
            )
        raise UpError(
            f"GET {origin}/v1/models -> {response.status_code}: the running gateway "
            "does not accept the key from .env.",
            "Make FP_API_KEYS match the key the client sends and restart freeproxy "
            "(a running gateway keeps its old key); freeproxy-up repairs only "
            "missing/placeholder keys and never rewrites a real .env. If the port "
            "is served by a stale gateway or a gateway from another checkout, stop "
            "it and start `uv run freeproxy` from this project root.",
            code="start_failed",
        )
    if not 200 <= response.status_code < 300:
        raise UpError(
            f"GET {origin}/v1/models -> {response.status_code}.",
            "Check the gateway log and `uv run freeproxy-status`.",
            code="start_failed",
        )


def _configured_provider_names(
    cwd: Path,
    raw: Mapping[str, str],
    *,
    process_env: Mapping[str, str] | None = None,
    env_file: Mapping[str, str] | None = None,
) -> list[str] | None:
    """Return enabled providers that have usable credentials (no secrets).

    DeepSeek/Qwen/Arena need a non-expired token/cookies in the auth store.
    GLM is never reported ready because native GLM fails closed without
    ``captcha_verify_param``. GigaChat needs ``GIGA_AUTH_KEY`` or a complete
    client pair *and* a usable TLS setup: either verification disabled or a
    loadable CA bundle. Yandex needs an API key + folder ID from env, config or
    the store. Generic HTTP providers follow ``auth_required``/``api_key``.
    Returns ``None`` when the providers registry cannot be read.
    """
    providers_file = Path((env_value(raw, "FP_PROVIDERS_FILE") or "config/providers.json").strip())
    if not providers_file.is_absolute():
        providers_file = cwd / providers_file
    # Match Settings / initializer.providers.store_path layer precedence:
    # process environment wins over .env, and a blank process value means the
    # default store instead of falling through to .env.
    if process_env is None and env_file is None:
        store_path = resolve_auth_store_path_layers(process_env=raw)
    else:
        process_layer = raw if process_env is None else process_env
        store_path = resolve_auth_store_path_layers(
            dotenv_values=env_file,
            process_env=process_layer,
        )
    if not store_path.is_absolute():
        store_path = cwd / store_path
    try:
        config = load_proxy_config(providers_file, env=raw, auth_store=store_path)
    except (ConfigurationError, OSError, UnicodeError):
        return None
    try:
        store_status = TokenStore(store_path).status()
    except (AuthStoreError, OSError, OverflowError, UnicodeError):
        store_status = {}
    if process_env is not None:
        giga_source = process_env
        giga_file = env_file
    else:
        giga_source = raw
        giga_file = None
    giga_ready = False
    if _giga_credentials(giga_source, giga_file):
        try:
            verification_enabled = ssl_verification_enabled(giga_source, giga_file)
        except ValueError:
            giga_ready = False
        else:
            giga_ready = not verification_enabled or _ca_bundle_ok(giga_source, giga_file)

    ready: list[str] = []
    for provider in config.providers:
        if not provider.enabled:
            continue
        native = provider.native
        if native in {"deepseek", "qwen", "glm", "arena"}:
            if native == "glm":
                # Native GLM cannot mint captcha_verify_param and is always
                # fail-closed, so a stored token does not make it ready.
                ok = False
            else:
                state_info = store_status.get(native)
                ok = (
                    isinstance(state_info, Mapping)
                    and bool(state_info.get("configured"))
                    and not bool(state_info.get("expired"))
                )
        elif native == "giga":
            ok = giga_ready
        elif native is None and provider.id == "yandex":
            state_info = store_status.get("yandex")
            store_ok = isinstance(state_info, Mapping) and bool(state_info.get("configured"))
            env_key = (env_value(raw, "YANDEX_API_KEY") or "").strip()
            env_folder = (env_value(raw, "YANDEX_FOLDER_ID") or "").strip()
            env_ok = _plausible_api_key(env_key) and bool(
                re.fullmatch(r"[A-Za-z0-9_-]{1,64}", env_folder)
            )
            config_key = provider.api_key.get_secret_value().strip()
            config_folder = provider.folder_id.strip()
            config_ok = _plausible_api_key(config_key) and bool(
                re.fullmatch(r"[A-Za-z0-9_-]{1,64}", config_folder)
            )
            ok = store_ok or env_ok or config_ok
        else:
            api_key = provider.api_key.get_secret_value().strip()
            ok = not provider.auth_required or _plausible_api_key(api_key)
        if ok:
            ready.append(provider.id)
    return ready


def _provider_count(
    cwd: Path,
    raw: Mapping[str, str],
    *,
    process_env: Mapping[str, str] | None = None,
    env_file: Mapping[str, str] | None = None,
) -> int | None:
    names = _configured_provider_names(cwd, raw, process_env=process_env, env_file=env_file)
    return None if names is None else len(names)


# ---------------------------------------------------------------------------
# OpenCode


def launch_opencode(
    *,
    origin: str,
    cwd: Path,
    allow_insecure_http: bool = False,
    already_warned: str | None = None,
) -> None:
    """Prepare and spawn OpenCode; the parent returns without waiting."""

    def emit_warning(message: str) -> None:
        if message != already_warned:
            print(message, file=sys.stderr)

    try:
        plan, notes = opencode.prepare(
            base_url=f"{origin}/v1",
            cwd=cwd,
            allow_insecure_http=allow_insecure_http,
            on_warning=emit_warning,
        )
    except opencode.OpenCodeError as exc:
        raise UpError(exc.message, exc.hint, code=exc.code or "start_failed") from None
    for note in notes:
        print(note)
    try:
        subprocess.Popen(
            plan.command,
            env=plan.env,
            cwd=str(cwd),
            **_interactive_popen_kwargs(),
        )
    except OSError as exc:
        raise UpError(
            f"cannot start {plan.command[0]} ({exc.strerror or type(exc).__name__}).",
            opencode.INSTALL_HINT,
            code="start_failed",
        ) from None


def _opencode_command() -> str:
    return "opencode --standalone"


def _can_launch_opencode() -> bool:
    """True only when both stdin and stdout are real terminals.

    Spawning the OpenCode TUI without a TTY floods captured output with ANSI
    and Unicode redraw spam, so fall back to a manual launch instead.
    """
    return can_launch_tui()


# ---------------------------------------------------------------------------
# Plan / run


def _origin_port(origin: str) -> int:
    """Port encoded in ``--base-url`` (scheme default when omitted)."""
    parts = urlsplit(origin)
    port = parts.port
    if port is None:
        return 443 if parts.scheme == "https" else 80
    return port


def _effective_port_override(
    args: argparse.Namespace, process_env: Mapping[str, str]
) -> int | None:
    """Port that overrides ``.env`` before any file write.

    ``None`` means there is no CLI/process override, so ``ensure_env`` must
    validate the port stored in ``.env``. The priority matches the runtime:
    ``--port``, then ``--base-url``, then a process-environment ``FP_PORT``
    (a blank process value means the default, as it does in pydantic-settings).
    """
    if args.port is not None:
        return args.port
    if args.base_url:
        return _origin_port(args.base_url)
    raw_port = env_value(process_env, "FP_PORT")
    if raw_port is None:
        return None
    return parse_port(raw_port)


def _effective_port(args: argparse.Namespace, raw: Mapping[str, str]) -> int:
    """Resolve the port used by the health probe and the spawned gateway."""
    if args.port is not None:
        return args.port
    if args.base_url:
        return _origin_port(args.base_url)
    return parse_port(env_value(raw, "FP_PORT"))


def _origin_with_port(origin: str, port: int) -> str:
    parts = urlsplit(origin)
    host = parts.hostname or DEFAULT_HOST
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{parts.scheme}://{host}:{port}"


def _resolve_target(
    args: argparse.Namespace, raw: Mapping[str, str], port: int
) -> tuple[str, str, int]:
    """Return (origin, host, port) after applying CLI overrides."""
    if args.base_url:
        parts = urlsplit(args.base_url)
        host = parts.hostname or DEFAULT_HOST
        url_port = parts.port
        if url_port is None:
            url_port = 443 if parts.scheme == "https" else 80
        if port == url_port:
            return args.base_url, host, port
        # ``--port`` wins over the port embedded in ``--base-url``; keep the
        # base URL's scheme/host so the probe and spawned gateway stay aligned.
        return _origin_with_port(args.base_url, port), host, port
    # The desktop child pins a numeric loopback bind. A differently-cased
    # .env key must not override that value in our merged probe configuration.
    host = (
        "127.0.0.1"
        if os.environ.get("FREEPROXY_DESKTOP") == "1"
        else (env_value(raw, "FP_HOST") or "").strip() or DEFAULT_HOST
    )
    return _gateway_origin(host, port), host, port


def _print_env(plan: EnvPlan) -> None:
    print(f"Environment: {plan.path} ({plan.action})")
    if plan.action in {"create", "overwrite", "would-create", "would-overwrite"}:
        print("  client key stored in .env (value not printed)")
    elif plan.action in {"repaired", "would-repair"}:
        print("  missing or public keys replaced in .env (values not printed)")


def _render_plan(
    *,
    env_plan: EnvPlan,
    origin: str,
    ca_pending: bool,
    args: argparse.Namespace,
    admin_ui_mode: AdminUiMode = "clear",
    admin_ui_reasons: Sequence[str] = (),
) -> str:
    lines = [
        "FreeProxyAPI up (dry run)",
        f"  environment  {env_plan.path} ({env_plan.action})",
        "  doctor       would run read-only checks and print findings",
    ]
    if args.force_env:
        lines.append("  auth         would regenerate keys and set FP_ALLOW_ANONYMOUS=false")
    if admin_ui_mode == "clear":
        lines.append(
            "  local UI     would clear FP_ADMIN_API_KEY and set FP_LOCAL_UI=1 "
            "(loopback only; a same-host reverse proxy is not detected)"
        )
    elif admin_ui_mode == "preserve-existing":
        lines.append(
            "  admin UI     would keep the existing FP_ADMIN_API_KEY (preserved); "
            "pass --keyless-ui to clear it with a backup and set FP_LOCAL_UI=1"
        )
    elif admin_ui_mode == "rotate-existing":
        lines.append(
            "  admin UI     would rotate FP_ADMIN_API_KEY (admin auth preserved); "
            "pass --keyless-ui to clear it with a backup and set FP_LOCAL_UI=1"
        )
    elif admin_ui_mode == "preserve-process-admin":
        lines.append(
            "  admin UI     would keep admin auth from FP_ADMIN_API_KEY in the "
            "process environment (unchanged)"
        )
    elif admin_ui_mode == "preserve-process-local-ui":
        lines.append(
            "  admin UI     would not enable keyless UI (FP_LOCAL_UI is set in the "
            "process environment); admin auth unchanged"
        )
    else:
        reason = "; ".join(admin_ui_reasons) or "unsafe host"
        lines.append(
            "  admin UI     would keep admin auth and not enable keyless UI while "
            f"unsafe ({reason}); pass --keyless-ui --force to override"
        )
    if ca_pending:
        lines.append("  CA           would install the GigaChat CA bundle")
    else:
        lines.append("  CA           not needed")
    if args.no_start:
        lines.append(f"  gateway      would require {origin} to be running (--no-start)")
    else:
        lines.append(
            f"  gateway      would reuse {origin} if healthy, otherwise start "
            f"`{sys.executable} -m freeproxy`"
        )
    if args.no_opencode:
        lines.append("  opencode     skipped (--no-opencode)")
    elif not args.opencode:
        lines.append("  opencode     skipped (default; use --opencode)")
    elif not _can_launch_opencode():
        lines.append("  opencode     skipped (non-interactive terminal)")
    else:
        lines.append(f"  opencode     would launch `{_opencode_command()}`")
    lines.append("No changes were made.")
    return "\n".join(lines)


def _open_ui(origin: str) -> None:
    """Open ``{origin}/ui`` in a browser; failures never abort freeproxy-up."""
    url = f"{origin}/ui"
    try:
        opened = webbrowser.open(url)
    except Exception:  # noqa: BLE001 - browser launch is best-effort
        opened = False
    if opened is False:
        print(f"Open UI manually: {url}")
    else:
        print(f"Opening UI in browser: {url}")


def _run(args: argparse.Namespace) -> UpResult:
    cwd = paths.working_dir()
    process_env = dict(os.environ)
    desktop = process_env.get("FREEPROXY_DESKTOP") == "1"
    no_open = bool(getattr(args, "no_open", False))
    non_interactive = bool(getattr(args, "non_interactive", False))
    try:
        # A CLI/base-URL/process-env port wins over .env in the child gateway.
        # Validate the effective override before ensure_env can repair,
        # overwrite or back up the file.
        port_override = _effective_port_override(args, process_env)
    except ValueError as exc:
        raise UpError(
            str(exc),
            "Unset or fix FP_PORT in the process environment, pass "
            "`--port <port>`, or check `--base-url`; .env was not modified.",
            code="start_failed",
        ) from None
    previous_admin = _read_existing_admin_key(cwd / ".env")
    if args.keyless_ui:
        _local_ui_precheck(cwd, force=args.force, base_url=args.base_url)

    # Preview the environment plan without writing anything so the key-safety
    # gate runs before ensure_env writes/backs up .env or --keyless-ui clears the
    # admin key. A blank process FP_API_KEYS overrides .env for pydantic but
    # check_models falls back to the .env key, so the safety check must use
    # the key that would actually be sent.
    preview_plan = ensure_env(
        cwd,
        port=port_override,
        force_env=args.force_env,
        dry_run=True,
    )
    preview_raw = {**preview_plan.values, **process_env}
    try:
        preview_port = _effective_port(args, preview_raw)
    except ValueError as exc:
        raise UpError(
            str(exc),
            "Set FP_PORT to an integer between 1 and 65535 in .env or the "
            "process environment, or pass `--port <port>`.",
            code="start_failed",
        ) from None
    preview_origin, _preview_host, _preview_port = _resolve_target(args, preview_raw, preview_port)
    preview_key = _first_client_key(preview_raw) or preview_plan.client_key
    # Gate the origin before any write, backup, HTTP probe, doctor run or
    # OpenCode launch: the client key must never leave over plaintext HTTP to
    # a non-loopback host without an explicit opt-in.
    warning: str | None = None
    try:
        warning = check_http_key_safety(
            preview_origin,
            has_secret=bool(preview_key),
            allow_insecure_http=args.allow_insecure_http,
        )
    except InsecureHTTPError as exc:
        raise UpError(
            str(exc),
            "Use an https:// gateway origin (for example --base-url https://...) or "
            "pass --allow-insecure-http to send the client key over plaintext HTTP.",
            code="insecure_http",
        ) from None
    if warning:
        print(warning, file=sys.stderr)

    env_plan = (
        preview_plan
        if args.dry_run
        else ensure_env(
            cwd,
            port=port_override,
            force_env=args.force_env,
            dry_run=False,
        )
    )
    _print_env(env_plan)
    admin_ui_mode: AdminUiMode = "clear"
    admin_ui_reasons: list[str] = []
    should_clear_admin = False
    if args.keyless_ui:
        # ``ensure_env`` may have read a different .env than the precheck (or
        # normalised FP_HOST). Re-check the values it is about to persist before
        # removing the admin key. Under ``--force`` the precheck already printed
        # the warning, so stay silent here to avoid printing it twice.
        recheck_reasons = _planned_local_ui_reasons(env_plan.values)
        if recheck_reasons and not args.force:
            _warn_or_raise_local_ui(recheck_reasons, force=False)
        admin_ui_mode = "clear"
        should_clear_admin = True
    else:
        process_admin = (env_value(process_env, "FP_ADMIN_API_KEY") or "").strip()
        process_local_ui = env_value(process_env, "FP_LOCAL_UI")
        real_existing_admin = bool(previous_admin) and not is_placeholder_key(previous_admin or "")
        if process_admin:
            admin_ui_mode = "preserve-process-admin"
            if not args.dry_run:
                print(
                    "Admin UI: FP_ADMIN_API_KEY is set in the process environment; "
                    "the gateway UI stays protected. Leaving .env admin settings unchanged."
                )
        elif process_local_ui is not None and not env_flag(process_env, "FP_LOCAL_UI"):
            admin_ui_mode = "preserve-process-local-ui"
            if not args.dry_run:
                print(
                    f"WARNING: Admin UI: FP_LOCAL_UI is set to {process_local_ui!r} in the "
                    "process environment; keyless UI is not enabled and admin auth is left "
                    "unchanged."
                )
        elif real_existing_admin:
            rotating = args.force_env or env_plan.action in {
                "overwrite",
                "would-overwrite",
            }
            admin_ui_mode = "rotate-existing" if rotating else "preserve-existing"
            if not args.dry_run:
                if rotating:
                    print(
                        f"Admin UI: --force-env rotated FP_ADMIN_API_KEY in {env_plan.path}; "
                        "the UI stays protected."
                    )
                else:
                    print(
                        f"Admin UI: existing FP_ADMIN_API_KEY in {env_plan.path} is "
                        "preserved; the UI stays protected."
                    )
                print(
                    "  Run `uv run freeproxy-up --keyless-ui` to clear it (with a backup) "
                    "and enable the keyless loopback UI."
                )
        else:
            admin_ui_reasons = _loopback_ui_reasons(env_plan.values, process_env, args.base_url)
            if admin_ui_reasons:
                admin_ui_mode = "preserve-unsafe"
                if not args.dry_run:
                    reason = "; ".join(admin_ui_reasons)
                    print(
                        "WARNING: Admin UI: keyless loopback UI not enabled while the gateway "
                        f"can serve beyond localhost ({reason}); admin auth/current UI "
                        "settings are preserved. Run `uv run freeproxy-up --keyless-ui "
                        "--force` only if you accept the reverse-proxy risk."
                    )
            else:
                admin_ui_mode = "clear"
                should_clear_admin = True
    if should_clear_admin:
        # A freshly created .env holds a just-generated admin key the user never
        # saw, so only an existing file needs a backup.
        local_ui_action = _clear_admin_key(
            env_plan.path,
            dry_run=args.dry_run,
            backup=env_plan.action != "create",
        )
        if local_ui_action == "unchanged":
            print(f"Local UI: already keyless in {env_plan.path} (FP_LOCAL_UI=1).")
        if local_ui_action == "would-clear":
            print(
                f"Local UI: would clear FP_ADMIN_API_KEY and set FP_LOCAL_UI=1 in {env_plan.path}."
            )
        if local_ui_action in {"cleared", "would-clear", "unchanged"}:
            print(
                "Local UI: loopback only; a same-host reverse proxy is NOT detected, "
                "and /admin/* stays key-protected whenever FP_ADMIN_API_KEY is set. "
                "Restart a running gateway to apply .env changes."
            )

    env_file = _read_dotenv(cwd / ".env")
    raw = {**env_file, **process_env}
    try:
        ca_pending = ca_needed(process_env, env_file)
    except ValueError as exc:
        raise UpError(
            str(exc),
            "Set GIGA_VERIFY_SSL to true/false (or yes/no, on/off, 1/0) in .env "
            "or the process environment.",
            code="start_failed",
        ) from None
    if ca_pending:
        # A non-blank process value overrides .env in the gateway, so installing
        # and recording a bundle would still leave the gateway pointing at the
        # missing/unloadable path. Refuse before prompting or writing anything.
        bad_process_ca = _unloadable_ca_process_var(process_env)
        if bad_process_ca is not None:
            bad_value = resolve_giga_env(process_env, "GIGA_CA_BUNDLE") or ""
            raise UpError(
                f"{bad_process_ca} is set in the process environment to "
                f"{Path(bad_value).expanduser()} but is not a loadable PEM bundle; "
                f"it would override .env in the gateway.",
                f"Unset {bad_process_ca} or point it to a loadable PEM bundle, then "
                "re-run. Installing the GigaChat CA bundle would not fix the "
                "gateway while this process value is set.",
                code="start_failed",
            )
    try:
        effective_port = _effective_port(args, raw)
    except ValueError as exc:
        raise UpError(
            str(exc),
            "Set FP_PORT to an integer between 1 and 65535 in .env or the "
            "process environment, or pass `--port <port>`.",
            code="start_failed",
        ) from None
    origin, host, port = _resolve_target(args, raw, effective_port)
    anonymous = env_flag(raw, "FP_ALLOW_ANONYMOUS")

    if args.dry_run:
        print()
        print(
            _render_plan(
                env_plan=env_plan,
                origin=origin,
                ca_pending=ca_pending,
                args=args,
                admin_ui_mode=admin_ui_mode,
                admin_ui_reasons=admin_ui_reasons,
            )
        )
        return UpResult(
            origin=origin,
            log_path=None,
            provider_count=None,
            opencode="skipped",
            action="dry-run",
        )

    # 1b. Effective key ----------------------------------------------------
    # The process environment wins over .env (pydantic-settings), so a stale
    # placeholder exported in the shell would otherwise reach the gateway even
    # after .env was repaired. Refuse to start with a public key. An explicitly
    # anonymous loopback gateway is the one supported keyless mode.
    effective_key = _first_client_key(raw)
    raw_keys = _key_list(env_value(raw, "FP_API_KEYS") or "")

    if not effective_key and raw_keys:
        raise UpError(
            "the effective client API key is a public placeholder.",
            "Remove FP_API_KEYS from the process environment or set it to a generated "
            "key, then re-run. .env itself was checked and repaired.",
            code="start_failed",
        )
    if not effective_key and not anonymous:
        raise UpError(
            "no client API key is configured in .env.",
            "Set FP_API_KEYS, or set FP_ALLOW_ANONYMOUS=true on a loopback host.",
            code="start_failed",
        )

    # 2. Doctor -------------------------------------------------------------
    print()
    findings = run_checks(
        include_network=not desktop,
        cwd=cwd,
        allow_insecure_http=args.allow_insecure_http,
    )
    print(render(findings))
    errors = blocking_errors(findings, ca_pending=ca_pending)
    if errors and not args.force:
        raise UpError(
            f"doctor found {len(errors)} blocking ERROR finding(s).",
            "Fix them and re-run, or pass `--force` to continue anyway.",
            code="start_blocked",
        )
    if errors:
        print("Continuing despite doctor ERROR findings because of --force.")

    # 3. CA bundle ----------------------------------------------------------
    if ca_pending:
        print()
        target = resolve_install_dir(env=process_env, env_file=env_file, cwd=cwd)
        if non_interactive and not args.yes:
            print("Skipping the GigaChat CA install (non-interactive).")
            print(f"CA bundle unchanged: {_ca_bundle_state(process_env, env_file)}.")
        elif not args.yes and not _confirm_ca_install(target):
            print("Skipping the GigaChat CA install (declined).")
            print(f"CA bundle unchanged: {_ca_bundle_state(process_env, env_file)}.")
        else:
            try:
                # `up` is repairing a missing/unloadable bundle, so replace any
                # leftover root/sub/bundle files instead of failing with a
                # "refusing to overwrite" dead end.
                result = install_ca(target, force=True)
            except CAError as exc:
                raise UpError(
                    f"cannot install the GigaChat CA bundle: {exc}",
                    "Run `uv run freeproxy-ca install --force` and check network "
                    "access to gu-st.ru.",
                    code="start_failed",
                ) from None
            except (OSError, UnicodeError) as exc:
                raise UpError(
                    f"cannot write the GigaChat CA bundle to {target} "
                    f"({exc.strerror if isinstance(exc, OSError) else 'encoding error'}).",
                    "Check the target directory permissions.",
                    code="start_failed",
                ) from None
            print(f"CA bundle: {result.bundle}")
            shadow = _blank_ca_process_var(process_env)
            if shadow is not None:
                raise UpError(
                    f"{shadow} is blank in the process environment, so the gateway "
                    f"would ignore the GIGA_CA_BUNDLE written to {env_plan.path}.",
                    f"Unset {shadow} or set it to the real bundle path, then re-run. "
                    "The CA path was not written to .env; a blank process value "
                    "wins over .env.",
                    code="start_failed",
                )
            action = _persist_ca_bundle(env_plan.path, result.bundle)
            if action == "preserved":
                print(
                    f"GIGA_CA_BUNDLE in {env_plan.path} already points to a "
                    "loadable bundle; preserved."
                )
            else:
                print(f"GIGA_CA_BUNDLE recorded in {env_plan.path}.")

    # 4. Gateway ------------------------------------------------------------
    print()
    env = os.environ.copy()
    if args.port is not None:
        env["FP_PORT"] = str(args.port)
    if args.base_url:
        env["FP_HOST"] = host
        env["FP_PORT"] = str(port)

    gateway_log: Path | None = None
    spawned: subprocess.Popen[bytes] | None = None
    gateway_pid: int | None = None
    gateway_action = "reused"
    client = _new_client()
    try:
        if _health_ok(client, origin):
            gateway_pid = _foreign_gateway_pid(pid_path())
            if desktop and (gateway_pid is None or not down._is_gateway_process(gateway_pid)):
                raise UpError(
                    "The listener is not the tracked desktop gateway.",
                    "Stop the other service or configure a free FP_PORT.",
                    code="port_in_use",
                )
            print(f"Gateway already running at {origin}.")
            gateway_action = "reused"
        else:
            if args.no_start:
                raise UpError(
                    f"the gateway is not reachable at {origin}.",
                    "Start it with `uv run freeproxy` from the project root that has "
                    ".env, or drop --no-start.",
                    code="start_failed",
                )
            if _check_port(host) and not _port_is_free(host, port):
                raise UpError(
                    f"port {port} on {host} is already in use, but nothing answered "
                    f"/health at {origin}.",
                    "Stop the process that holds the port, or choose a free port "
                    "with `--port <port>` (or FP_PORT).",
                    code="port_in_use",
                )
            gateway_log = log_path()
            print(f"Starting the gateway at {origin} (log: {gateway_log}) ...")
            spawned = start_gateway(
                cwd=cwd,
                env=env,
                log_file=gateway_log,
                pid_file=pid_path(),
            )
            gateway_pid = getattr(spawned, "pid", None)
            gateway_action = "started"
            if not _wait_for_health(client, origin, args.timeout):
                _stop_spawned(spawned, pid_path())
                spawned = None
                tail = _redact_secret_values(_tail(gateway_log), raw)
                print(f"--- {gateway_log} (last lines) ---", file=sys.stderr)
                if tail:
                    print(tail, file=sys.stderr)
                raise UpError(
                    f"the gateway did not become healthy at {origin} within {args.timeout:g}s.",
                    "Check the log, the port, and `.env` for invalid FP_* values.",
                    code="start_timeout",
                )
            print(f"Gateway is up at {origin}.")

        key = effective_key or env_plan.client_key
        anonymous_mode = not key and anonymous
        if desktop:
            # A loopback HTTP listener is not authenticated by its address.
            print("Desktop gateway health checked; client authentication not probed.")
        else:
            check_models(client, origin, key)
            if anonymous_mode:
                print("GET /v1/models -> 200 (anonymous access accepted).")
            else:
                print("GET /v1/models -> 200 (client key accepted).")
    except BaseException:
        # Never leave a gateway this run started behind when verification fails.
        if spawned is not None:
            _stop_spawned(spawned, pid_path())
        raise
    finally:
        client.close()

    # Re-read .env after the CA step: a successful `_persist_ca_bundle` writes
    # GIGA_CA_BUNDLE there, and the readiness gate must see the recorded path.
    env_file = _read_dotenv(cwd / ".env")
    raw = {**env_file, **process_env}
    ready_providers = _configured_provider_names(
        cwd, raw, process_env=process_env, env_file=env_file
    )
    provider_count = None if ready_providers is None else len(ready_providers)

    # 5. OpenCode decision --------------------------------------------------
    print()
    if args.no_opencode:
        opencode_state = "skipped"
        print("OpenCode: skipped (--no-opencode).")
    elif not args.opencode:
        opencode_state = "skipped"
        print("OpenCode: skipped (default; use --opencode to launch).")
    elif not key:
        opencode_state = "skipped"
        print(
            "OpenCode: skipped (anonymous gateway has no client key to pass; "
            "set FP_API_KEYS or launch OpenCode with its own base URL)."
        )
    elif not _can_launch_opencode():
        opencode_state = "skipped"
        print("OpenCode: skipped (non-interactive terminal); run `opencode` manually.")
    else:
        opencode_state = "launched"

    # 6. Summary (before any launch, so captured output stays readable) ------
    print()
    if ready_providers:
        print("FreeProxyAPI ready")
        print(f"  gateway   {origin}")
        print(f"  log       {gateway_log or 'not started by freeproxy-up'}")
        print(f"  ui        {origin}/ui")
        if not key:
            print("  auth      anonymous (FP_ALLOW_ANONYMOUS=true)")
        print(f"  providers {len(ready_providers)} configured: {', '.join(ready_providers)}")
        print(f"  opencode  {opencode_state}")
    else:
        if ready_providers is None:
            print("FreeProxyAPI started, but provider authorization could not be determined")
        else:
            print("FreeProxyAPI started, but no provider is authorized yet")
        print(f"  gateway   {origin}")
        print(f"  log       {gateway_log or 'not started by freeproxy-up'}")
        print(f"  ui        {origin}/ui")
        if not key:
            print("  auth      anonymous (FP_ALLOW_ANONYMOUS=true)")
        if ready_providers is None:
            print("  providers unknown")
        else:
            print("  providers 0 configured")
        print("  next: uv run freeproxy-auth login deepseek")
        print("        (or qwen / giga, then re-run `uv run freeproxy-up`)")
        if key:
            print("  client key: FP_API_KEYS in .env (value not printed)")
        print(f"  opencode  {opencode_state}")

    if not no_open:
        _open_ui(origin)

    # 7. OpenCode launch ----------------------------------------------------
    if opencode_state == "launched":
        print()
        print("Launching OpenCode ...")
        launch_opencode(
            origin=origin,
            cwd=cwd,
            allow_insecure_http=args.allow_insecure_http,
            already_warned=warning,
        )

    return UpResult(
        origin=origin,
        log_path=gateway_log,
        provider_count=provider_count,
        opencode=opencode_state,
        pid=gateway_pid,
        action=gateway_action,
        ready=True,
        providers=ready_providers,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="freeproxy-up",
        description=(
            "Prepare .env, diagnose and start the gateway; add --opencode to launch OpenCode."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the plan and change nothing",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="install the GigaChat CA bundle without prompting",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "continue past doctor ERROR findings; also allow --keyless-ui to clear "
            "admin auth on a non-loopback host or with FP_TRUST_PROXY_HEADERS=true "
            "(a process-environment FP_ADMIN_API_KEY is still refused)"
        ),
    )
    parser.add_argument(
        "--force-env",
        action="store_true",
        help="back up and regenerate an existing .env (new keys)",
    )
    parser.add_argument(
        "--keyless-ui",
        action="store_true",
        help=(
            "clear FP_ADMIN_API_KEY in .env (with a backup) and set FP_LOCAL_UI=1 "
            "so the loopback UI opens without a key; refuses a process-environment "
            "FP_ADMIN_API_KEY and, without --force, a non-loopback host or trusted "
            "proxy headers"
        ),
    )
    opencode_group = parser.add_mutually_exclusive_group()
    opencode_group.add_argument(
        "--opencode",
        action="store_true",
        help="launch OpenCode after the gateway is ready (needs a terminal)",
    )
    opencode_group.add_argument(
        "--no-opencode",
        action="store_true",
        help="start the gateway only; kept for compatibility (OpenCode is not launched by default)",
    )
    parser.add_argument(
        "--no-start",
        action="store_true",
        help="do not start the gateway; require it to be running already",
    )
    parser.add_argument(
        "--no-open",
        action="store_true",
        help="do not open the UI in a browser",
    )
    parser.add_argument(
        "--port",
        type=_port_argument,
        help=f"gateway port override (default: FP_PORT or {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--base-url",
        type=_origin_argument,
        help=(
            "gateway origin override, for example http://127.0.0.1:8080 "
            "(mutually exclusive with --port)"
        ),
    )
    parser.add_argument(
        "--timeout",
        type=_timeout_argument,
        default=DEFAULT_TIMEOUT,
        help=f"seconds to wait for /health after starting (default: {DEFAULT_TIMEOUT:g})",
    )
    parser.add_argument(
        "--allow-insecure-http",
        action="store_true",
        help="allow sending the client API key over plaintext HTTP to a non-loopback host",
    )
    return parser


def run_noninteractive(
    *,
    timeout: float = DEFAULT_TIMEOUT,
    allow_insecure_http: bool = False,
    force: bool = False,
    keyless_ui: bool = False,
) -> UpResult:
    """Run the ``freeproxy-up`` flow without prompts, browser or OpenCode launch.

    Used by the desktop machine contract. The default ``freeproxy-up``
    behaviour is unchanged.
    """
    argv = ["--no-open", "--no-opencode", "--timeout", f"{timeout:g}"]
    if allow_insecure_http:
        argv.append("--allow-insecure-http")
    if force:
        argv.append("--force")
    if keyless_ui:
        argv.append("--keyless-ui")
    args = build_parser().parse_args(argv)
    args.non_interactive = True
    return _run(args)


def main(argv: Sequence[str] | None = None) -> int:
    make_output_robust()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.port is not None and args.base_url is not None:
        parser.error("--port and --base-url are mutually exclusive")
    try:
        if args.dry_run:
            _run(args)
        else:
            lock_dir = pid_path().parent
            lock_timeout = max(state.DEFAULT_GATEWAY_LOCK_TIMEOUT, args.timeout + 30.0)
            with state.gateway_lock(timeout_seconds=lock_timeout, directory=lock_dir):
                _run(args)
    except state.GatewayLockTimeoutError as error:
        print(f"freeproxy-up: error: {error}", file=sys.stderr)
        print("  hint: another freeproxy-up/down is running; retry later.", file=sys.stderr)
        return 1
    except (state.GatewayLockError, OSError) as error:
        print(f"freeproxy-up: error: {error}", file=sys.stderr)
        return 1
    except UpError as error:
        print(f"freeproxy-up: error: {error.message}", file=sys.stderr)
        if error.hint:
            print(f"  hint: {error.hint}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("freeproxy-up: interrupted", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
