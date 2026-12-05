"""Shared console output helpers for the command-line entry points.

Legacy Windows consoles and redirected streams may use a code page such as
cp1252 that cannot represent Cyrillic or other non-ASCII text. Writing such
text with ``print`` raises :class:`UnicodeEncodeError`, so CLI entry points
make their streams tolerant first and keep JSON output ASCII-only.

Only error handlers that can encode any character without raising are left
alone; every other handler, including ``surrogateescape``, gets the fallback.
"""

from __future__ import annotations

import codecs
import contextlib
import json
import sys
from typing import Any

_SAFE_ERROR_HANDLERS = frozenset(
    {"replace", "backslashreplace", "ignore", "xmlcharrefreplace", "namereplace"}
)


def _is_utf_encoding(encoding: str) -> bool:
    """True for any UTF codec, resolved to its canonical name."""

    try:
        name = codecs.lookup(encoding).name
    except LookupError:
        return False
    return name.startswith("utf-")


def _is_safe_error_handler(errors: object) -> bool:
    """True only for handlers that never raise on an unencodable character."""

    return isinstance(errors, str) and errors.lower() in _SAFE_ERROR_HANDLERS


def make_output_robust() -> None:
    """Make non-UTF streams tolerate characters their codec cannot encode.

    UTF streams are left completely untouched. For every other declared
    encoding, unrepresentable characters degrade instead of aborting the
    command: ``?`` on stdout (human-readable output) and a ``\\uXXXX`` escape on
    stderr (diagnostics keep the original code points). Only the known-safe
    handlers (``replace``, ``backslashreplace``, ``ignore``,
    ``xmlcharrefreplace`` and ``namereplace``, case-insensitive) are left alone;
    every other handler, including ``surrogateescape``, still raises on
    characters outside its repertoire and gets the fallback. Streams without an
    encoding or without a callable ``reconfigure`` are skipped.
    """

    for stream, fallback in ((sys.stdout, "replace"), (sys.stderr, "backslashreplace")):
        encoding = getattr(stream, "encoding", None)
        if not isinstance(encoding, str) or not encoding:
            continue
        if _is_utf_encoding(encoding):
            continue
        if _is_safe_error_handler(getattr(stream, "errors", None)):
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        with contextlib.suppress(OSError, ValueError, TypeError):
            reconfigure(errors=fallback)


def json_dumps(value: Any, /, **kwargs: Any) -> str:
    """Serialize ``value`` with ASCII-only output that every console can print.

    Callers keep their formatting options (``indent``, ``sort_keys``, ...);
    the resulting JSON structure is unchanged.
    """

    kwargs["ensure_ascii"] = True
    return json.dumps(value, **kwargs)
