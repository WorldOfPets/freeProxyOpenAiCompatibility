"""Filesystem link detection and no-follow permission helpers.

Cloud-sync placeholders on Windows (OneDrive Files On-Demand) are reparse
points, but they are not links: they must be read normally instead of being
skipped from an archive or refusing an ordinary path.
"""

from __future__ import annotations

import os
import stat
from contextlib import suppress
from pathlib import Path

_JUNCTION_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
_SYMLINK_TAG = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)
_REPARSE_POINT_ATTRIBUTE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)


def is_link_like(path: Path) -> bool:
    """Return True only for symlinks and mount-point junctions.

    Other reparse points, such as OneDrive cloud placeholders, are not links.
    Treating them as links would drop real profile files from an archive or
    make an ordinary path fail with a misleading message. An ``OSError`` during
    inspection is not proof of a link either; callers should let the real
    operation report its own error.
    """
    try:
        if path.is_symlink() or path.is_junction():
            return True
    except OSError:
        return False
    try:
        metadata = os.lstat(path)
    except OSError:
        return False
    attributes = getattr(metadata, "st_file_attributes", 0)
    if not (_REPARSE_POINT_ATTRIBUTE and attributes & _REPARSE_POINT_ATTRIBUTE):
        return False
    tag = getattr(metadata, "st_reparse_tag", 0)
    return tag in (_JUNCTION_TAG, _SYMLINK_TAG)


def fchmod_fd(descriptor: int, mode: int) -> None:
    """Set POSIX mode bits on an open descriptor when the host supports it."""
    fchmod = getattr(os, "fchmod", None)
    if fchmod is None:
        return
    with suppress(AttributeError, OSError, NotImplementedError):
        fchmod(descriptor, mode)


def chmod_no_follow(path: Path, mode: int) -> None:
    """Tighten permissions on *path* without following or acting on a link."""
    if is_link_like(path):
        return
    try:
        os.chmod(path, mode, follow_symlinks=False)
        return
    except NotImplementedError:
        pass
    except OSError:
        return
    with suppress(OSError):
        os.chmod(path, mode)


def ensure_private_dir(path: Path) -> Path:
    """Create *path* (and parents) owner-only, failing closed on POSIX.

    ``mkdir(mode=0o700)`` applies the mode as the directory is created, so
    there is no window where a browser profile exists with wider permissions.
    On POSIX the resulting mode is read back after ``chmod_no_follow``; a
    mismatch raises ``PermissionError`` instead of being ignored, because this
    directory holds cookies and session tokens.

    Windows does not enforce POSIX mode bits: the mode is only a hint there
    and access is governed by the inherited ACL. Existing directories are
    handled the same way, so a pre-existing profile is tightened too.
    """
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if is_link_like(path):
        return path
    chmod_no_follow(path, 0o700)
    if os.name == "nt":
        return path
    mode = stat.S_IMODE(os.stat(path).st_mode)
    if mode != 0o700:
        raise PermissionError(f"profile directory {path} has mode {mode:o}, expected 700")
    return path


__all__ = [
    "chmod_no_follow",
    "ensure_private_dir",
    "fchmod_fd",
    "is_link_like",
]
