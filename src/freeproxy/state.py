"""Shared on-disk state for the background gateway lifecycle.

``freeproxy-up`` starts the gateway detached and records it under
``$XDG_STATE_HOME/freeproxy`` (``~/.local/state/freeproxy`` by default) on
Linux, ``%LOCALAPPDATA%\\FreeProxyAPI\\state`` on Windows, or
``$FP_HOME/state`` for a portable install:

- ``gateway.pid`` — PID of the detached gateway;
- ``gateway.log`` — stdout/stderr of that gateway.

``freeproxy-down`` and ``freeproxy-logs`` read the same location so the three
commands stay in sync. All helpers are side-effect free except
:func:`remove_pid_file`, which refuses to delete a PID file that no longer
records the expected PID.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path

from . import paths

STATE_DIR_NAME = paths.POSIX_APP_NAME
PID_FILENAME = "gateway.pid"
LOG_FILENAME = "gateway.log"

_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5


def state_dir(env: Mapping[str, str] | None = None) -> Path:
    """Return the state directory for the active platform or portable home."""
    return paths.state_dir(env)


def log_path(base: Path | None = None) -> Path:
    return (base if base is not None else state_dir()) / LOG_FILENAME


def pid_path(base: Path | None = None) -> Path:
    return (base if base is not None else state_dir()) / PID_FILENAME


# Largest PID accepted from untrusted PID files: 2**31-1 fits POSIX pid_t and
# Windows DWORD callers without overflowing os.kill or wrapping OpenProcess.
MAX_PID = 2**31 - 1


def read_pid(path: Path) -> int | None:
    """Read a positive PID no greater than ``MAX_PID``; ``None`` when missing or invalid."""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    try:
        pid = int(text)
    except ValueError:
        return None
    return pid if 0 < pid <= MAX_PID else None


def _pid_alive_windows(pid: int) -> bool:
    """Return True while *pid* is running, without ever signalling it.

    ``os.kill(pid, 0)`` is unsafe on Windows: CPython maps every signal other
    than the console events to ``TerminateProcess``.  Querying the exit code
    through ``OpenProcess`` is the non-destructive equivalent of ``kill -0``.
    """
    import ctypes
    from ctypes import wintypes

    # Linux typeshed stubs omit Windows-only ctypes attributes; look them up dynamically.
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_last_error = ctypes.get_last_error
    else:
        kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)  # noqa: B009
        get_last_error = getattr(ctypes, "get_last_error")  # noqa: B009
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        # Access denied means the process exists but belongs to another user.
        return get_last_error() == _ERROR_ACCESS_DENIED
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def pid_alive(pid: int) -> bool:
    """Best-effort liveness probe that never signals the process."""
    if pid <= 0 or pid > MAX_PID:
        return False
    if sys.platform == "win32":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    return True


def remove_pid_file(path: Path, pid: int) -> bool:
    """Delete *path* only when it still records *pid*.

    Returns ``True`` when this call removed the file, or when it vanished
    between the read and the unlink. A missing file, a file recording a
    different PID, or an unlink failure returns ``False``; in the last two
    cases the file is left in place.
    """
    if read_pid(path) != pid:
        return False
    try:
        path.unlink()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True
