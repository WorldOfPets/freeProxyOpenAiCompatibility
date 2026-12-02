"""Terminal capability checks shared by the launchers."""

from __future__ import annotations

import sys


def _is_tty(stream: object) -> bool:
    """Return True when *stream* reports itself as a terminal."""
    try:
        isatty = getattr(stream, "isatty", None)
        if not callable(isatty):
            return False
        return bool(isatty())
    except Exception:
        # A capability probe must never crash the launcher: closed files,
        # broken descriptors and property getters all mean "not a terminal".
        return False


def can_launch_tui() -> bool:
    """Return True only when both stdin and stdout are real terminals."""
    return _is_tty(sys.stdin) and _is_tty(sys.stdout)
