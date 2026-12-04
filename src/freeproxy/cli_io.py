"""Shared console output helpers for the command-line entry points.

Legacy Windows consoles and redirected streams may use a code page such as
cp1252 that cannot represent Cyrillic or other non-ASCII text. Writing such
text with ``print`` raises :class:`UnicodeEncodeError`, so CLI entry points
make their streams tolerant first and keep JSON output ASCII-only.
"""

from __future__ import annotations

import codecs
import contextlib
import json
import sys
from typing import Any


def _is_utf_encoding(encoding: str) -> bool:
    """True for any UTF codec, resolved to its canonical name."""

    try:
        name = codecs.lookup(encoding).name
    except LookupError:
        return False
    return name.startswith("utf-")


def make_output_robust() -> None:
    """Make non-UTF streams tolerate characters their codec cannot encode.

    UTF streams are left completely untouched. For every other declared
    encoding, unrepresentable characters degrade to ``?`` instead of aborting
    the command. Streams without an encoding or without ``reconfigure`` are
    skipped.
    """

    for stream in (sys.stdout, sys.stderr):
        encoding = getattr(stream, "encoding", None)
        if not isinstance(encoding, str) or not encoding:
            continue
        if _is_utf_encoding(encoding):
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        with contextlib.suppress(OSError, ValueError):
            reconfigure(errors="replace")


def json_dumps(value: Any, /, **kwargs: Any) -> str:
    """Serialize ``value`` with ASCII-only output that every console can print.

    Callers keep their formatting options (``indent``, ``sort_keys``, ...);
    the resulting JSON structure is unchanged.
    """

    kwargs["ensure_ascii"] = True
    return json.dumps(value, **kwargs)
