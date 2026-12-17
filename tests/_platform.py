"""Small platform helpers shared by the test suite.

POSIX file modes, ``/proc``, symlinks without developer mode and the ability to
rename or delete an open file are not available on Windows.  Tests that depend
on those behaviours are marked with :data:`requires_posix` instead of asserting
UNIX-only results, so the same suite can run on the Windows CI runner.
"""

from __future__ import annotations

import ntpath
import os
import stat
import subprocess
from pathlib import Path

import pytest

WINDOWS = os.name == "nt"
POSIX = not WINDOWS

requires_posix = pytest.mark.skipif(WINDOWS, reason="POSIX-only behaviour")


def make_dir_link_or_skip(link: Path, target: Path, kind: str) -> None:
    """Create a directory symlink or a Windows junction, skipping if unsupported.

    ``mklink /J`` does not require developer mode or elevation, so the junction
    branch is the one that actually exercises ``Path.is_junction()`` on Windows
    CI. Symlinks may still need developer mode there and are allowed to skip.
    """
    if kind == "junction":
        if not WINDOWS:
            pytest.skip("directory junctions are Windows-only")
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            pytest.skip(f"cannot create a directory junction here: {detail}")
        return
    if kind != "symlink":
        raise ValueError(f"unknown link kind: {kind}")
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create a directory symlink here: {exc}")


def symlink_or_skip(
    target: str | os.PathLike[str],
    link: str | os.PathLike[str],
    *,
    target_is_directory: bool = False,
) -> None:
    """Create a symlink or skip when the host refuses it (Windows dev mode)."""
    try:
        os.symlink(target, link, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create a symlink in this environment: {exc}")


def _link_target_key(target: str, *, windows: bool) -> str:
    """Compare link targets lexically, accounting for Windows path prefixes."""
    if not windows:
        return target

    if target.lower().startswith("\\\\?\\unc\\"):
        target = "\\\\" + target[8:]
    elif target.startswith("\\\\?\\"):
        target = target[4:]
    return ntpath.normcase(target)


def assert_symlink_target(link: Path, expected: Path) -> None:
    """Assert a link's stored target without following or resolving it."""
    actual_target = os.readlink(link)
    expected_target = os.fspath(expected)
    assert _link_target_key(actual_target, windows=WINDOWS) == _link_target_key(
        expected_target, windows=WINDOWS
    )


def assert_private_mode(path: Path) -> None:
    """Assert ``0600`` on POSIX; Windows uses ACLs instead of mode bits."""
    if POSIX:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def assert_mode(path: Path, expected: int) -> None:
    """Assert a POSIX file mode; mode bits are meaningless on Windows."""
    if POSIX:
        assert stat.S_IMODE(path.stat().st_mode) == expected
