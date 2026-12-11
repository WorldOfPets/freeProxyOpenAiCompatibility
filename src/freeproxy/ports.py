from __future__ import annotations

import re

DEFAULT_PORT = 8080
_DIGITS = re.compile(r"[0-9]+")


def parse_port(value: str | None, *, default: int = DEFAULT_PORT) -> int:
    """Parse an environment port, rejecting 0/out-of-range values.

    A blank value means the default; an explicit invalid value must never
    silently fall back, otherwise the launcher and health probe disagree.
    Only canonical decimal digits are accepted: ``int()`` would otherwise
    allow signs and underscores (``+1``, ``1_000``).
    """
    text = "" if value is None else str(value).strip()
    if not text:
        return default
    if not _DIGITS.fullmatch(text):
        raise ValueError("FP_PORT must be an integer between 1 and 65535")
    digits = text.lstrip("0")
    # Avoid int()'s digit-limit error on absurdly long (but digit-only) input.
    if not digits:
        port = 0
    elif len(digits) > 5:
        raise ValueError("FP_PORT must be an integer between 1 and 65535")
    else:
        port = int(digits, 10)
    if not 1 <= port <= 65535:
        raise ValueError("FP_PORT must be an integer between 1 and 65535")
    return port
