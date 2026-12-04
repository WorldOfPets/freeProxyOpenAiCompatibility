from __future__ import annotations

import os
import shutil
import stat
import tempfile
from contextlib import suppress
from datetime import datetime
from pathlib import Path


def timestamp(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y%m%d-%H%M%S")


def backup_file(path: Path) -> Path | None:
    """Copy ``path`` to ``<name>.bak-YYYYmmdd-HHMMSS`` and return the copy."""
    if not path.exists():
        return None
    base = f"{path.name}.bak-{timestamp()}"
    backup = path.with_name(base)
    counter = 1
    while backup.exists():
        backup = path.with_name(f"{base}-{counter}")
        counter += 1
    shutil.copy2(path, backup)
    return backup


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


def _atomic_replace(path: Path, payload: bytes, *, mode: int | None = None) -> None:
    """Write bytes via a same-directory temp file and ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # ``stat`` the destination before the swap: ``mode`` may be inherited from
    # it, and Windows needs the old bits to restore them if the replace fails.
    previous_mode = (path.stat().st_mode & 0o777) if path.exists() else None
    if mode is None:
        mode = previous_mode if previous_mode is not None else 0o644
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    replaced = False
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        _replace_file(tmp_path, path, previous_mode)
        replaced = True
    finally:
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
