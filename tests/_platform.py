"""Small platform helpers shared by the test suite.

POSIX file modes, ``/proc``, symlinks without developer mode and the ability to
rename or delete an open file are not available on Windows.  Tests that depend
on those behaviours are marked with :data:`requires_posix` instead of asserting
UNIX-only results, so the same suite can run on the Windows CI runner.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

WINDOWS = os.name == "nt"
POSIX = not WINDOWS

requires_posix = pytest.mark.skipif(WINDOWS, reason="POSIX-only behaviour")


def assert_private_mode(path: Path) -> None:
    """Assert ``0600`` on POSIX; Windows uses ACLs instead of mode bits."""
    if POSIX:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def assert_mode(path: Path, expected: int) -> None:
    """Assert a POSIX file mode; mode bits are meaningless on Windows."""
    if POSIX:
        assert stat.S_IMODE(path.stat().st_mode) == expected
