from __future__ import annotations

import os
import shutil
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


def _atomic_replace(path: Path, payload: bytes, *, mode: int | None = None) -> None:
    """Write bytes via a same-directory temp file and ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        mode = (path.stat().st_mode & 0o777) if path.exists() else 0o644
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise


def atomic_write(path: Path, content: str) -> None:
    """Write ``content`` via a same-directory temp file and ``os.replace``."""
    _atomic_replace(path, content.encode("utf-8"))


def atomic_write_bytes(path: Path, content: bytes) -> None:
    """Write ``content`` bytes via a same-directory temp file and ``os.replace``."""
    _atomic_replace(path, content)
