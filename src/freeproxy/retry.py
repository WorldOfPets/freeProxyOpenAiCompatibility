"""Shared Retry-After parsing for upstream responses."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

# Documented choice: non-positive delta-seconds and dates in the past are not
# rejected; they clamp to the historical one-second floor so every caller still
# gets a usable delay. The result is never capped here: bounding the circuit
# breaker cooldown is provider policy (``MAX_RETRY_AFTER_SECONDS`` in
# ``providers.base``) and must not rewrite client-facing headers.
_RETRY_AFTER_FLOOR_SECONDS = 1


def parse_retry_after(raw: str | None, *, now: datetime | None = None) -> int | None:
    """Parse Retry-After delta-seconds or HTTP-date; clamp to >= 1.

    Never raises for any header value: text that cannot be represented as a
    positive interval (garbage, a date the ``email``/``datetime`` stack cannot
    convert, or a non-finite interval) returns ``None``. Zero, negative and
    past values clamp to ``_RETRY_AFTER_FLOOR_SECONDS``.

    ``now`` is only meant for deterministic tests; when supplied it must be
    timezone-aware.
    """
    text = str(raw).strip() if raw is not None else ""
    if not text:
        return None
    try:
        seconds = int(text)
    except (TypeError, ValueError):
        pass
    else:
        # int() only accepts integral text, so the result is always finite.
        return seconds if seconds > 0 else _RETRY_AFTER_FLOOR_SECONDS
    try:
        retry_at = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=UTC)
    current = now or datetime.now(UTC)
    delta = (retry_at - current).total_seconds()
    if not math.isfinite(delta):
        return None
    return max(_RETRY_AFTER_FLOOR_SECONDS, math.ceil(delta))
