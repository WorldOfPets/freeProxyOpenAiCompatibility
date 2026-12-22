"""Small output-capture helpers for the machine contract."""

from __future__ import annotations

import io
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout

from .envelope import redact_message, replace_secrets


@contextmanager
def capture_streams() -> Iterator[tuple[io.StringIO, io.StringIO]]:
    """Capture stdout/stderr of reused human CLI functions."""
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        yield stdout, stderr


def _warning_line(line: str) -> bool:
    lower = line.lower()
    return "warning" in lower or "skipping the gigachat ca install" in lower


def warning_lines(
    *streams: io.StringIO,
    secrets: Sequence[str],
    limit: int = 1000,
) -> list[str]:
    """Return unique, redacted warning-ish lines from captured streams."""
    found: list[str] = []
    for stream in streams:
        for line in stream.getvalue().splitlines():
            text = line.strip()
            if not text or not _warning_line(text):
                continue
            redacted = redact_message(text, secrets, limit=limit)
            if redacted not in found:
                found.append(redacted)
    return found


def captured_warnings(
    stream: io.StringIO,
    *,
    secrets: Sequence[str],
    limit: int = 1000,
) -> list[str]:
    """Return every non-empty captured stderr line, redacted and deduplicated."""
    found: list[str] = []
    for line in stream.getvalue().splitlines():
        text = line.strip()
        if not text:
            continue
        redacted = redact_message(text, secrets, limit=limit)
        if redacted not in found:
            found.append(redacted)
    return found


def plain_lines(stream: io.StringIO, *, secrets: Sequence[str]) -> list[str]:
    """Return unique lines with seeded secrets removed (for safe notes)."""
    found: list[str] = []
    for line in stream.getvalue().splitlines():
        text = replace_secrets(line.strip(), secrets)
        if text and text not in found:
            found.append(text)
    return found
