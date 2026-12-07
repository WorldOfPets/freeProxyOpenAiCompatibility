"""Show the gateway log written by ``freeproxy-up``.

The default file is ``gateway.log`` in the shared state directory
(``$XDG_STATE_HOME/freeproxy`` on Linux, ``%LOCALAPPDATA%\\FreeProxyAPI\\state``
on Windows, ``$FP_HOME/state`` in a portable install).  ``--path`` overrides
it; ``--follow`` behaves like ``tail -f`` until Ctrl+C.

The log is operational output (startup banners, request IDs, tracebacks); the
gateway does not log API keys, so the lines are printed unchanged.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from . import state
from .cli_io import make_output_robust

DEFAULT_LINES = 100
FOLLOW_INTERVAL_SECONDS = 0.2


class LogsError(Exception):
    """A user-facing failure with an actionable hint."""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


def log_path() -> Path:
    """Default gateway log; kept as a wrapper so tests can redirect it."""
    return state.log_path()


def _positive_int(value: str) -> int:
    try:
        lines = int(value, 10)
    except ValueError:
        raise argparse.ArgumentTypeError("lines must be an integer") from None
    if lines < 1:
        raise argparse.ArgumentTypeError("lines must be greater than zero")
    return lines


def _tail(path: Path, lines: int) -> list[str]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return list(deque(handle, maxlen=lines))
    except OSError as exc:
        raise LogsError(
            f"cannot read {path} ({exc.strerror or type(exc).__name__}).",
            "Check the file permissions, or pass `--path <file>`.",
        ) from None


def _rotated(path: Path, handle: TextIO) -> bool:
    """True when *path* now names a different file than *handle* (rename)."""
    try:
        current = os.fstat(handle.fileno())
        latest = os.stat(path)
    except OSError:
        return False
    return current.st_ino != latest.st_ino


def _truncated(path: Path, handle: TextIO) -> bool:
    """True when *path* shrank under *handle* (``copytruncate`` or ``> log``).

    The inode is unchanged for in-place truncation, so the read position — not
    the handle's ``st_size`` at open time — is what the current size is compared
    against.
    """
    try:
        return os.stat(path).st_size < handle.tell()
    except OSError:
        return False


def _open_follow(path: Path) -> TextIO:
    while True:
        try:
            return path.open("r", encoding="utf-8", errors="replace")
        except FileNotFoundError:
            # `tail -f` keeps waiting for a log that is rotated away.
            time.sleep(FOLLOW_INTERVAL_SECONDS)


def _follow(path: Path) -> None:
    """Print appended lines like ``tail -f`` until interrupted.

    A trailing line without a newline is held back until the rest of it
    arrives, so a slow writer never emits split lines. In-place truncation
    rewinds the handle to offset 0 and drops that partial line; a rename (new
    inode) reopens the replacement file from its first byte.
    """
    handle = _open_follow(path)
    pending = ""
    try:
        handle.seek(0, os.SEEK_END)
        while True:
            chunk = handle.readline()
            if chunk:
                pending += chunk
                if pending.endswith("\n"):
                    sys.stdout.write(pending)
                    sys.stdout.flush()
                    pending = ""
                continue
            time.sleep(FOLLOW_INTERVAL_SECONDS)
            if _rotated(path, handle):
                if pending:
                    sys.stdout.write(pending)
                    sys.stdout.flush()
                    pending = ""
                handle.close()
                handle = _open_follow(path)
            elif _truncated(path, handle):
                pending = ""
                handle.seek(0)
    finally:
        handle.close()


def _run(args: argparse.Namespace) -> int:
    path = Path(args.path).expanduser() if args.path else log_path()
    if not path.is_file():
        raise LogsError(
            f"log file does not exist: {path}",
            "`freeproxy-up` writes this file when it starts the gateway; run "
            "`uv run freeproxy-up`, or pass `--path <file>` for another log.",
        )
    for line in _tail(path, args.lines):
        sys.stdout.write(line)
    sys.stdout.flush()
    if args.follow:
        _follow(path)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="freeproxy-logs",
        description="Show the gateway log written by freeproxy-up.",
    )
    parser.add_argument(
        "-n",
        "--lines",
        type=_positive_int,
        default=DEFAULT_LINES,
        help=f"number of trailing lines to show (default: {DEFAULT_LINES})",
    )
    parser.add_argument(
        "--path",
        help="log file to read (default: the freeproxy state directory log)",
    )
    parser.add_argument(
        "-f",
        "--follow",
        action="store_true",
        help="keep printing new lines until Ctrl+C",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    make_output_robust()
    args = build_parser().parse_args(argv)
    try:
        return _run(args)
    except LogsError as error:
        print(f"freeproxy-logs: error: {error.message}", file=sys.stderr)
        if error.hint:
            print(f"  hint: {error.hint}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
