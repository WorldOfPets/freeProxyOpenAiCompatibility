from __future__ import annotations

import errno
import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import suppress
from datetime import datetime
from pathlib import Path

_TEMP_ATTEMPTS = 100
_TEMP_FLAGS = (
    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
)


def timestamp(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y%m%d-%H%M%S")


def _backup_name_candidates(path: Path) -> Iterator[Path]:
    """Yield ``<name>.bak-YYYYmmdd-HHMMSS[-N]`` names in order.

    ``lexists`` is used by the caller so a dangling ``.bak-*`` symlink counts as
    occupied and the next free name is chosen instead of following it.
    """
    base = f"{path.name}.bak-{timestamp()}"
    counter = 0
    while True:
        yield path.with_name(base if counter == 0 else f"{base}-{counter}")
        counter += 1


def _free_backup_candidates(path: Path) -> Iterator[Path]:
    for candidate in _backup_name_candidates(path):
        if not os.path.lexists(candidate):
            yield candidate


def _copy_regular_file(source: Path, backup: Path) -> None:
    """Copy a regular file into a fresh, non-symlink ``backup`` path."""
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | no_follow
    fd = os.open(backup, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            src_fd = os.open(source, os.O_RDONLY | no_follow)
            with os.fdopen(src_fd, "rb") as src:
                # Read the mode through the open fd and apply it to the open
                # destination fd: a path-based chmod/copystat could follow a
                # symlink swapped in after the exclusive create.
                mode = stat.S_IMODE(os.fstat(src.fileno()).st_mode)
                shutil.copyfileobj(src, out)
            out.flush()
            os.fsync(out.fileno())
            fchmod = getattr(os, "fchmod", None)
            if fchmod is not None:
                fchmod(out.fileno(), mode)
    except BaseException:
        with suppress(OSError):
            os.unlink(backup)
        raise


def backup_file(path: Path) -> Path | None:
    """Back up ``path`` to ``<name>.bak-YYYYmmdd-HHMMSS`` and return the copy.

    A symlink (including a dangling one) is backed up as a link preserving
    ``os.readlink``; its target is never read, copied or written. Backups are
    created exclusively and never follow an existing ``.bak-*`` symlink.
    """
    if not os.path.lexists(path):
        return None
    link_target = os.readlink(path) if path.is_symlink() else None
    for backup in _free_backup_candidates(path):
        try:
            if link_target is not None:
                os.symlink(link_target, backup)
            else:
                _copy_regular_file(path, backup)
        except FileExistsError:
            # Raced with another writer; try the next free name.
            continue
        return backup
    raise AssertionError("unreachable: infinite backup-name candidates")


def _replace_file(source: Path, destination: Path, previous_mode: int | None) -> None:
    """Move ``source`` onto ``destination`` even when the latter is read-only.

    Windows refuses ``os.replace`` over a read-only file, so the destination is
    made writable for the swap and its previous mode is restored on failure.
    POSIX does not need this: the replacement inherits the temp file's mode.
    """
    if os.name != "nt" or previous_mode is None or previous_mode & stat.S_IWRITE:
        os.replace(source, destination)
        return
    os.chmod(destination, previous_mode | stat.S_IWRITE)
    try:
        os.replace(source, destination)
    except BaseException:
        with suppress(OSError):
            os.chmod(destination, previous_mode)
        raise


def _remove_quietly(path: Path) -> None:
    """Best-effort unlink that clears a read-only bit first (Windows)."""
    with suppress(OSError, NotImplementedError):
        path.chmod(0o600)
    with suppress(OSError):
        path.unlink()


def _create_temp_file(directory: Path, name: str) -> tuple[int, Path]:
    """Create a fresh same-directory temp file with a bounded random search."""
    for _ in range(_TEMP_ATTEMPTS):
        tmp_path = directory / f".{name}.{os.urandom(8).hex()}.tmp"
        try:
            descriptor = os.open(tmp_path, _TEMP_FLAGS, 0o600)
        except FileExistsError:
            continue
        except OSError as exc:
            if exc.errno in {errno.EEXIST, errno.ELOOP}:
                continue
            # PermissionError and other real failures fail immediately.
            raise
        return descriptor, tmp_path
    raise OSError(errno.EEXIST, "no free temporary file name", str(directory))


def _atomic_replace(path: Path, payload: bytes, *, mode: int | None = None) -> None:
    """Write bytes via a same-directory temp file and ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # ``lstat`` the destination before the swap: ``mode`` may be inherited from
    # a regular file, and Windows needs the old bits to restore them if the
    # replace fails. A symlink (even dangling) is never followed here, so its
    # target's mode is not inherited; ``os.replace`` swaps the link itself.
    previous_mode: int | None = None
    if os.path.lexists(path):
        try:
            destination_stat = os.lstat(path)
        except OSError:
            destination_stat = None
        if destination_stat is not None and stat.S_ISREG(destination_stat.st_mode):
            previous_mode = destination_stat.st_mode & 0o777
    if mode is None:
        mode = previous_mode if previous_mode is not None else 0o644
    descriptor, tmp_path = _create_temp_file(path.parent, path.name)
    replaced = False
    try:
        try:
            handle = os.fdopen(descriptor, "wb")
        except BaseException:
            with suppress(OSError):
                os.close(descriptor)
            descriptor = -1
            raise
        descriptor = -1
        with handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        _replace_file(tmp_path, path, previous_mode)
        replaced = True
    finally:
        if descriptor >= 0:
            with suppress(OSError):
                os.close(descriptor)
        if not replaced:
            # The temp may already carry a read-only mode; clear it so the
            # unlink also works on Windows.
            _remove_quietly(tmp_path)


def atomic_write(path: Path, content: str) -> None:
    """Write ``content`` via a same-directory temp file and ``os.replace``."""
    _atomic_replace(path, content.encode("utf-8"))


def atomic_write_bytes(path: Path, content: bytes) -> None:
    """Write ``content`` bytes via a same-directory temp file and ``os.replace``."""
    _atomic_replace(path, content)
