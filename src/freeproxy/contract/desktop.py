"""Non-secret desktop settings and wizard-state helpers for ``freeproxy-ctl``.

The settings file lives at ``<state_dir>/desktop.json`` (`FP_HOME/state` in a
portable install).  It stores only UI preferences: wizard progress, an optional
default provider id and an optional OpenCode path.  Never put keys, tokens or
cookies here.  Reads tolerate unknown keys; writes drop them and store only the
v1 schema.  Malformed JSON, unsafe link/junction paths and invalid values raise
:class:`SettingsError`, which the command layer maps to ``settings_error``.
"""

from __future__ import annotations

import errno
import json
import os
import re
import stat
import tempfile
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from .. import browser_install, doctor, opencode_install, paths, state, status
from ..fslinks import chmod_no_follow, fchmod_fd, is_link_like

SETTINGS_FILENAME = "desktop.json"
SETTINGS_LOCK_FILENAME = "desktop.lock"
SETTINGS_SCHEMA_VERSION = 1
MAX_SETTINGS_BYTES = 64 * 1024
MAX_SETTINGS_PATH_LENGTH = 4096
SETTINGS_LOCK_TIMEOUT_SECONDS = 30.0
SETTINGS_REPLACE_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.3, 0.5, 0.75)
SETTINGS_READ_RETRY_DELAYS = (0.02, 0.05, 0.1, 0.2)
SETTABLE_KEYS = ("wizard_completed", "wizard_step", "default_provider", "opencode_path")
_SAFE_PROVIDER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_WINDOWS_ABSOLUTE_RE = re.compile(r"^[A-Za-z]:[\\/]")


class SettingsError(RuntimeError):
    """A safe, typed desktop-settings failure (mapped to ``settings_error``)."""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


def default_settings() -> dict[str, Any]:
    return {
        "schema_version": SETTINGS_SCHEMA_VERSION,
        "wizard_completed": False,
        "wizard_step": 1,
        "default_provider": None,
        "opencode_path": None,
    }


def settings_path() -> Path:
    """Return the settings file path below the existing state directory."""
    return paths.state_dir() / SETTINGS_FILENAME


def _link_error() -> SettingsError:
    return SettingsError(
        "refusing to use the desktop settings path through a link or junction.",
        "Remove the link/junction from the state directory path and retry.",
    )


def _reject_links(path: Path) -> None:
    if state.first_link_like_ancestor(path, is_link_like) is not None:
        raise _link_error()


def _inspect_target(path: Path) -> os.stat_result | None:
    """Return the target stat when it is a regular file, else ``None``.

    Missing files return ``None``; links, junctions and non-regular files raise.
    """
    _reject_links(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SettingsError(
            f"cannot inspect the desktop settings file ({exc.strerror or type(exc).__name__}).",
            "Check the state directory permissions.",
        ) from None
    if is_link_like(path) or stat.S_ISLNK(info.st_mode):
        raise _link_error()
    if not stat.S_ISREG(info.st_mode):
        raise SettingsError(
            "the desktop settings path is not a regular file.",
            "Remove it and retry.",
        )
    return info


def _read_bytes(path: Path) -> bytes | None:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    descriptor = -1
    for attempt in range(len(SETTINGS_READ_RETRY_DELAYS) + 1):
        try:
            descriptor = os.open(path, flags)
            break
        except FileNotFoundError:
            return None
        except PermissionError as exc:
            if attempt >= len(SETTINGS_READ_RETRY_DELAYS):
                raise SettingsError(
                    "cannot read the desktop settings file "
                    f"({exc.strerror or type(exc).__name__}).",
                    "Check the state directory permissions.",
                ) from None
            time.sleep(SETTINGS_READ_RETRY_DELAYS[attempt])
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise _link_error() from None
            raise SettingsError(
                f"cannot read the desktop settings file ({exc.strerror or type(exc).__name__}).",
                "Check the state directory permissions.",
            ) from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise SettingsError(
                "the desktop settings path is not a regular file.",
                "Remove it and retry.",
            )
        if info.st_size > MAX_SETTINGS_BYTES:
            raise SettingsError(
                "the desktop settings file is too large.",
                "Remove or fix the desktop settings file and retry.",
            )
        handle = os.fdopen(descriptor, "rb")
        descriptor = -1
        with handle:
            raw = handle.read(MAX_SETTINGS_BYTES + 1)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(raw) > MAX_SETTINGS_BYTES:
        raise SettingsError(
            "the desktop settings file is too large.",
            "Remove or fix the desktop settings file and retry.",
        )
    return raw


def _is_absoluteish_path(value: str) -> bool:
    return (
        value.startswith("/") or value.startswith("\\\\") or bool(_WINDOWS_ABSOLUTE_RE.match(value))
    )


def _validate_value(key: str, value: Any) -> Any:
    if key == "wizard_completed":
        if not isinstance(value, bool):
            raise SettingsError("wizard_completed must be true or false.")
        return value
    if key == "wizard_step":
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 5:
            raise SettingsError("wizard_step must be an integer between 1 and 5.")
        return value
    if key == "default_provider":
        if value is None:
            return None
        if not isinstance(value, str) or not _SAFE_PROVIDER_RE.fullmatch(value):
            raise SettingsError(
                "default_provider must be a safe id ([A-Za-z0-9._-], 1-64 chars) or null."
            )
        return value
    if key == "opencode_path":
        if value is None:
            return None
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > MAX_SETTINGS_PATH_LENGTH
            or "\x00" in value
            or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)
        ):
            raise SettingsError(
                "opencode_path must be a non-empty absolute path string "
                f"of at most {MAX_SETTINGS_PATH_LENGTH} characters or null."
            )
        if not _is_absoluteish_path(value):
            raise SettingsError("opencode_path must be an absolute path.")
        return value
    raise SettingsError("unknown desktop setting key.")


def _normalise_loaded(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise SettingsError(
            "the desktop settings file must contain a JSON object.",
            "Fix or remove the desktop settings file and retry.",
        )
    version = data.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise SettingsError(
            "unsupported desktop settings schema_version.",
            "Expected schema_version 1; fix or remove the desktop settings file.",
        )
    result = default_settings()
    for key in SETTABLE_KEYS:
        if key in data:
            result[key] = _validate_value(key, data[key])
    return result


def _load_settings_record_unlocked() -> tuple[dict[str, Any], bool]:
    """Return ``(settings, wizard_step_present_in_file)`` without locking."""
    path = settings_path()
    if _inspect_target(path) is None:
        return default_settings(), False
    raw = _read_bytes(path)
    if raw is None:
        return default_settings(), False
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError:
        raise SettingsError(
            "the desktop settings file is not valid UTF-8.",
            "Fix or remove the desktop settings file and retry.",
        ) from None
    try:
        data = json.loads(text)
    except ValueError:
        raise SettingsError(
            "the desktop settings file is not valid JSON.",
            "Fix or remove the desktop settings file and retry.",
        ) from None
    present = isinstance(data, dict) and "wizard_step" in data
    return _normalise_loaded(data), present


def _load_settings_record() -> tuple[dict[str, Any], bool]:
    """Read the atomically replaced settings file without creating lock files."""
    return _load_settings_record_unlocked()


def load_settings() -> dict[str, Any]:
    """Read the settings file, returning defaults when it does not exist."""
    return _load_settings_record()[0]


def _ensure_state_directory(directory: Path) -> None:
    _reject_links(directory / SETTINGS_FILENAME)
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        raise SettingsError(
            f"cannot prepare the state directory ({exc.strerror or type(exc).__name__}).",
            "Check the state directory permissions.",
        ) from None
    _reject_links(directory / SETTINGS_FILENAME)
    try:
        info = directory.lstat()
    except OSError as exc:
        raise SettingsError(
            f"cannot inspect the state directory ({exc.strerror or type(exc).__name__}).",
            "Check the state directory permissions.",
        ) from None
    if is_link_like(directory) or stat.S_ISLNK(info.st_mode):
        raise _link_error()
    if not stat.S_ISDIR(info.st_mode):
        raise SettingsError(
            "the state directory path is not a directory.",
            "Remove the conflicting file and retry.",
        )
    if os.name != "nt":
        chmod_no_follow(directory, 0o700)


def _write_settings(path: Path, data: Mapping[str, Any]) -> None:
    directory = path.parent
    _ensure_state_directory(directory)
    _inspect_target(path)
    payload = (json.dumps(data, indent=2, ensure_ascii=True) + "\n").encode("utf-8")
    if len(payload) > MAX_SETTINGS_BYTES:
        raise SettingsError(
            "the desktop settings file would exceed the size limit.",
            "Shorten desktop settings values and retry.",
        )
    try:
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{SETTINGS_FILENAME}.",
            suffix=".tmp",
            dir=directory,
        )
    except OSError as exc:
        raise SettingsError(
            f"cannot create the desktop settings file ({exc.strerror or type(exc).__name__}).",
            "Check the state directory permissions.",
        ) from None
    temp_path = Path(temp_name)
    try:
        fchmod_fd(descriptor, 0o600)
        handle = os.fdopen(descriptor, "wb")
        descriptor = -1
        with handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        chmod_no_follow(temp_path, 0o600)
        _inspect_target(path)
        for attempt in range(len(SETTINGS_REPLACE_RETRY_DELAYS) + 1):
            try:
                os.replace(temp_path, path)
                break
            except PermissionError:
                if attempt >= len(SETTINGS_REPLACE_RETRY_DELAYS):
                    raise SettingsError(
                        "the desktop settings file is busy; try again.",
                        "Another process is using desktop.json; wait a moment and retry.",
                    ) from None
                time.sleep(SETTINGS_REPLACE_RETRY_DELAYS[attempt])
    except OSError as exc:
        if descriptor >= 0:
            with suppress(OSError):
                os.close(descriptor)
        with suppress(OSError):
            temp_path.unlink()
        raise SettingsError(
            f"cannot write the desktop settings file ({exc.strerror or type(exc).__name__}).",
            "Check the state directory permissions.",
        ) from None
    except BaseException:
        if descriptor >= 0:
            with suppress(OSError):
                os.close(descriptor)
        with suppress(OSError):
            temp_path.unlink()
        raise


def _acquire_settings_lock(path: Path) -> state.FileLock:
    try:
        return state.acquire_file_lock(
            path,
            timeout_seconds=SETTINGS_LOCK_TIMEOUT_SECONDS,
        )
    except state.FileLockBusy:
        raise SettingsError(
            "the desktop settings file is busy.",
            "Wait for the other settings update to finish and retry.",
        ) from None
    except state.FileLockError as exc:
        raise SettingsError(
            f"cannot lock the desktop settings file ({exc}).",
            "Check the state directory permissions and links.",
        ) from None


def update_settings(changes: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and atomically apply a partial settings update."""
    if not isinstance(changes, Mapping):
        raise SettingsError("the desktop settings update must be a mapping.")
    for key in changes:
        if key not in SETTABLE_KEYS:
            raise SettingsError("unknown desktop setting key.")
    validated = {key: _validate_value(key, value) for key, value in changes.items()}
    if not validated:
        return load_settings()
    directory = paths.state_dir()
    _ensure_state_directory(directory)
    lock_path = directory / SETTINGS_LOCK_FILENAME
    _reject_links(lock_path)
    with _acquire_settings_lock(lock_path):
        current, stored_step_present = _load_settings_record_unlocked()
        updated = {**current, **validated}
        to_write = dict(updated)
        if "wizard_step" not in validated and not stored_step_present:
            to_write.pop("wizard_step", None)
        _write_settings(settings_path(), to_write)
        return updated


def resolve_wizard_step(
    settings_data: Mapping[str, Any],
    *,
    env_exists: bool,
    client_key_configured: bool,
    auth_configured: list[str],
    browser_ready: bool,
    opencode_found: bool,
    stored_step_present: bool = True,
) -> int:
    """Return the wizard step: stored while incomplete, heuristic otherwise."""
    if settings_data.get("wizard_completed") is True:
        return 5
    stored = settings_data.get("wizard_step")
    if (
        stored_step_present
        and isinstance(stored, int)
        and not isinstance(stored, bool)
        and 1 <= stored <= 5
    ):
        return stored
    if not env_exists or not client_key_configured:
        return 1
    if not auth_configured:
        return 2
    if not browser_ready:
        return 3
    if not opencode_found:
        return 4
    return 5


def wizard_state(cwd: Path | None = None) -> dict[str, Any]:
    """Collect read-only first-run wizard state from local helpers."""
    root = (cwd if cwd is not None else paths.working_dir()).resolve()
    stored, stored_step_present = _load_settings_record()
    env_path = root / ".env"
    env_exists = env_path.is_file()
    raw, _env_error = status.read_env(root)
    settings_obj, _settings_error = status.load_settings(env_path if env_exists else None)
    client_key_configured = bool(status.client_key(settings_obj, raw).strip())

    auth_payload = status.collect(include_network=False, cwd=root)
    auth = auth_payload.get("auth")
    providers = auth.get("providers") if isinstance(auth, dict) else None
    auth_configured: list[str] = []
    if isinstance(providers, dict):
        for provider_id, info in providers.items():
            if (
                isinstance(info, dict)
                and info.get("configured") is True
                and info.get("expired") is not True
            ):
                auth_configured.append(str(provider_id))
    auth_configured.sort()

    browser = doctor.browser_readiness(env=browser_install.browser_env())
    browser_ready = bool(browser.get("available")) if isinstance(browser, dict) else False
    manual_path = stored.get("opencode_path")
    resolution = opencode_install.resolve_binary(
        manual_path=manual_path if isinstance(manual_path, str) else None
    )
    opencode_found = resolution.path is not None
    completed = stored["wizard_completed"]
    step = resolve_wizard_step(
        stored,
        env_exists=env_exists,
        client_key_configured=client_key_configured,
        auth_configured=auth_configured,
        browser_ready=browser_ready,
        opencode_found=opencode_found,
        stored_step_present=stored_step_present,
    )
    return {
        "completed": completed,
        "step": step,
        "provider": stored["default_provider"],
        "env_exists": env_exists,
        "client_key_configured": client_key_configured,
        "auth_configured": auth_configured,
        "browser_ready": browser_ready,
        "opencode_found": opencode_found,
    }
