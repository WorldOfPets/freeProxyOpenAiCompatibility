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

import errno
import os
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from . import paths
from .auth.fslinks import chmod_no_follow, is_link_like

STATE_DIR_NAME = paths.POSIX_APP_NAME
PID_FILENAME = "gateway.pid"
LOG_FILENAME = "gateway.log"
DEFAULT_GATEWAY_LOCK_TIMEOUT = 120.0
GATEWAY_LOCK_POLL_SECONDS = 0.05


class GatewayLockError(RuntimeError):
    """The shared gateway lifecycle lock could not be used."""


class GatewayLockTimeoutError(GatewayLockError):
    """Another process held the gateway lifecycle lock past the deadline."""

    def __init__(self, path: Path, timeout_seconds: float) -> None:
        super().__init__(
            f"timed out after {timeout_seconds:g}s waiting for the gateway lock {path}"
        )
        self.path = path
        self.timeout_seconds = timeout_seconds


def first_link_like_ancestor(
    path: Path,
    predicate: Callable[[Path], bool] | None = None,
) -> Path | None:
    """Return a link-like component from *path* down from its trusted root.

    Components at or above the workspace, app home, user home or temp root are
    trusted boundary locations (for example macOS ``/tmp`` or ``/var``) and
    are not rejected. Everything strictly below them is checked.
    """
    check = is_link_like if predicate is None else predicate
    target = Path(os.path.abspath(path))
    candidates: list[Path] = []
    for getter in (Path.cwd, paths.working_dir, paths.app_home, Path.home, tempfile.gettempdir):
        with suppress(OSError, RuntimeError, TypeError, ValueError):
            candidates.append(Path(getter()))
    stop: Path | None = None
    for candidate in candidates:
        try:
            root = Path(os.path.abspath(candidate))
        except (OSError, TypeError, ValueError):
            continue
        if (target == root or root in target.parents) and (
            stop is None or len(root.parts) > len(stop.parts)
        ):
            stop = root
    current = target
    while True:
        if stop is not None and current == stop:
            break
        if check(current):
            return current
        parent = current.parent
        if parent == current:
            break
        current = parent
    return None


class FileLockError(RuntimeError):
    """An OS advisory lock file could not be opened or used."""


class FileLockBusy(FileLockError):
    """Another holder owns the OS advisory lock."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"lock is busy: {path}")
        self.path = path


class FileLock:
    """An acquired cross-platform OS advisory lock held on an open handle."""

    def __init__(self, path: Path, handle: Any) -> None:
        self.path = path
        self._handle = handle

    def release(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        with suppress(OSError):
            if os.name == "posix":
                import fcntl

                flock = getattr(fcntl, "flock")  # noqa: B009
                lock_un = getattr(fcntl, "LOCK_UN")  # noqa: B009
                flock(handle.fileno(), lock_un)
            else:  # pragma: no cover - exercised on Windows
                import msvcrt

                locking = getattr(msvcrt, "locking")  # noqa: B009
                unlock = getattr(msvcrt, "LK_UNLCK")  # noqa: B009
                handle.seek(0)
                locking(handle.fileno(), unlock, 1)
        with suppress(OSError):
            handle.close()

    def __enter__(self) -> FileLock:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def acquire_file_lock(
    path: Path,
    *,
    timeout_seconds: float = 0.0,
    poll_seconds: float = GATEWAY_LOCK_POLL_SECONDS,
) -> FileLock:
    """Acquire an OS advisory lock on *path* without unlinking the lock file.

    The lock is tied to an open file handle, so a concurrent process observes
    ``FileLockBusy`` instead of stealing an empty or stale lock file. Link-like
    paths and non-regular files are rejected.
    """
    linked = first_link_like_ancestor(path, is_link_like)
    if linked is not None:
        raise FileLockError(f"refusing to lock {path}: link or junction at {linked}")
    if is_link_like(path):
        raise FileLockError(f"refusing to lock {path}: link or junction")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        raise FileLockError(
            f"cannot open lock file {path} ({exc.strerror or type(exc).__name__})"
        ) from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise FileLockError(f"lock path is not a regular file: {path}")
        if os.name == "posix" and info.st_nlink != 1:
            raise FileLockError(f"lock file has multiple links: {path}")
        handle = os.fdopen(descriptor, "a+b")
    except BaseException:
        with suppress(OSError):
            os.close(descriptor)
        raise
    with suppress(OSError):
        chmod_no_follow(path, 0o600)
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    acquired = False
    try:
        if os.name == "posix":
            import fcntl

            flock = getattr(fcntl, "flock")  # noqa: B009
            lock_ex = getattr(fcntl, "LOCK_EX")  # noqa: B009
            lock_nb = getattr(fcntl, "LOCK_NB")  # noqa: B009
            while True:
                try:
                    flock(handle.fileno(), lock_ex | lock_nb)
                    acquired = True
                    break
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                        raise FileLockError(
                            f"cannot lock {path} ({exc.strerror or type(exc).__name__})"
                        ) from None
                    if time.monotonic() >= deadline:
                        raise FileLockBusy(path) from None
                    time.sleep(poll_seconds)
        else:  # pragma: no cover - exercised on Windows
            import msvcrt

            locking = getattr(msvcrt, "locking")  # noqa: B009
            non_blocking = getattr(msvcrt, "LK_NBLCK")  # noqa: B009
            while True:
                try:
                    handle.seek(0)
                    locking(handle.fileno(), non_blocking, 1)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise FileLockBusy(path) from None
                    time.sleep(poll_seconds)
    except BaseException:
        with suppress(OSError):
            handle.close()
        raise
    if not acquired:
        with suppress(OSError):
            handle.close()
        raise FileLockBusy(path)
    return FileLock(path, handle)


@contextmanager
def gateway_lock(
    *,
    timeout_seconds: float = DEFAULT_GATEWAY_LOCK_TIMEOUT,
    poll_seconds: float = GATEWAY_LOCK_POLL_SECONDS,
    directory: Path | None = None,
    create_directory: bool = True,
) -> Iterator[None]:
    """Cross-process ``gateway.lock`` with a bounded wait.

    POSIX uses non-blocking ``flock`` retries, Windows uses ``LK_NBLCK``
    retries, so a busy lock waits until *timeout_seconds* instead of hitting
    ``LK_LOCK``'s fixed ~9 s failure. ``create_directory=False`` skips the lock
    when the state directory does not exist yet.
    """
    base = directory if directory is not None else state_dir()
    linked = first_link_like_ancestor(base, is_link_like)
    if linked is not None:
        raise GatewayLockError(
            f"refusing to lock the state directory {base}: link or junction at {linked}"
        )
    created = False
    if not base.exists():
        if not create_directory:
            yield
            return
        created = True
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
    if is_link_like(base):
        raise GatewayLockError(f"refusing to lock the state directory {base}: link or junction")
    if created and os.name != "nt":
        chmod_no_follow(base, 0o700)
    lock_path = base / "gateway.lock"
    if is_link_like(lock_path):
        raise GatewayLockError(f"refusing to lock {lock_path}: link or junction")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(lock_path, flags, 0o600)
    try:
        handle = os.fdopen(descriptor, "a+b")
    except BaseException:
        os.close(descriptor)
        raise
    chmod_no_follow(lock_path, 0o600)
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    acquired = False
    try:
        if os.name == "posix":
            import fcntl

            flock = getattr(fcntl, "flock")  # noqa: B009
            lock_ex = getattr(fcntl, "LOCK_EX")  # noqa: B009
            lock_nb = getattr(fcntl, "LOCK_NB")  # noqa: B009
            while True:
                try:
                    flock(handle.fileno(), lock_ex | lock_nb)
                    acquired = True
                    break
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                        raise
                    if time.monotonic() >= deadline:
                        raise GatewayLockTimeoutError(lock_path, timeout_seconds) from None
                    time.sleep(poll_seconds)
        else:  # pragma: no cover - exercised on Windows
            import msvcrt

            locking = getattr(msvcrt, "locking")  # noqa: B009
            non_blocking = getattr(msvcrt, "LK_NBLCK")  # noqa: B009
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            while True:
                try:
                    handle.seek(0)
                    locking(handle.fileno(), non_blocking, 1)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise GatewayLockTimeoutError(lock_path, timeout_seconds) from None
                    time.sleep(poll_seconds)
        yield
    finally:
        with suppress(OSError):
            if acquired:
                if os.name == "posix":
                    import fcntl

                    flock = getattr(fcntl, "flock")  # noqa: B009
                    lock_un = getattr(fcntl, "LOCK_UN")  # noqa: B009
                    flock(handle.fileno(), lock_un)
                else:  # pragma: no cover - exercised on Windows
                    import msvcrt

                    locking = getattr(msvcrt, "locking")  # noqa: B009
                    unlock = getattr(msvcrt, "LK_UNLCK")  # noqa: B009
                    handle.seek(0)
                    locking(handle.fileno(), unlock, 1)
        with suppress(OSError):
            handle.close()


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
