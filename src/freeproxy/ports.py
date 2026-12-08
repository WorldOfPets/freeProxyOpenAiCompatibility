from __future__ import annotations

DEFAULT_PORT = 8080


def parse_port(value: str | None, *, default: int = DEFAULT_PORT) -> int:
    """Parse an environment port, rejecting 0/out-of-range values.

    A blank value means the default; an explicit invalid value must never
    silently fall back, otherwise the launcher and health probe disagree.
    """
    text = "" if value is None else str(value).strip()
    if not text:
        return default
    try:
        port = int(text, 10)
    except ValueError:
        raise ValueError("FP_PORT must be an integer between 1 and 65535") from None
    if not 1 <= port <= 65535:
        raise ValueError("FP_PORT must be an integer between 1 and 65535")
    return port
