from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from email.utils import format_datetime

import pytest

from freeproxy.errors import RateLimitExceeded
from freeproxy.providers.base import MAX_RETRY_AFTER_SECONDS, _CircuitBreaker
from freeproxy.retry import parse_retry_after

FIXED_NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
HUGE_HTTP_DATE = "Wed, 21 Oct 999999999999999999 07:28:00 GMT"
FAR_FUTURE_HTTP_DATE = "Wed, 21 Oct 9999 07:28:00 GMT"


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_parse_retry_after_empty_values(raw: str | None):
    assert parse_retry_after(raw, now=FIXED_NOW) is None


@pytest.mark.parametrize(("raw", "expected"), [("7", 7), (" 12 ", 12), ("0", 1), ("-5", 1)])
def test_parse_retry_after_delta_seconds(raw: str, expected: int):
    assert parse_retry_after(raw, now=FIXED_NOW) == expected


def test_parse_retry_after_future_http_date():
    retry_at = FIXED_NOW + timedelta(seconds=30)
    raw = format_datetime(retry_at, usegmt=True)
    assert parse_retry_after(raw, now=FIXED_NOW) == 30


def test_parse_retry_after_past_http_date_clamps_to_one():
    retry_at = FIXED_NOW - timedelta(seconds=30)
    raw = format_datetime(retry_at, usegmt=True)
    assert parse_retry_after(raw, now=FIXED_NOW) == 1


def test_parse_retry_after_naive_http_date_is_treated_as_utc():
    # HTTP-dates without a zone parse to a naive datetime.
    raw = "Fri, 27 Nov 2026 12:00:30"
    assert parse_retry_after(raw, now=FIXED_NOW) == 30


def test_parse_retry_after_invalid_http_date():
    assert parse_retry_after("Wed, 99 Zzz 2099 99:99:99 GMT", now=FIXED_NOW) is None
    assert parse_retry_after("soon", now=FIXED_NOW) is None


def test_parse_retry_after_non_utc_aware_http_date():
    retry_at = datetime(2026, 11, 27, 15, 0, 30, tzinfo=timezone(timedelta(hours=3)))
    raw = format_datetime(retry_at, usegmt=False)
    assert parse_retry_after(raw, now=FIXED_NOW) == 30


def test_parse_retry_after_accepts_aware_now_with_offset():
    shifted_now = datetime(2026, 11, 27, 15, 0, tzinfo=timezone(timedelta(hours=3)))
    retry_at = FIXED_NOW + timedelta(seconds=30)
    raw = format_datetime(retry_at, usegmt=True)
    assert parse_retry_after(raw, now=shifted_now) == 30


def test_parse_retry_after_huge_http_date_returns_none():
    # parsedate_to_datetime raises OverflowError for this year on CPython.
    assert parse_retry_after(HUGE_HTTP_DATE, now=FIXED_NOW) is None


@pytest.mark.parametrize("raw", ["1e400", "nan", "inf", "-inf", "Infinity"])
def test_parse_retry_after_non_finite_numbers_return_none(raw: str):
    assert parse_retry_after(raw, now=FIXED_NOW) is None


def test_parse_retry_after_non_positive_uses_documented_one_second_floor():
    # Documented choice: zero and negative values are not invalid, they keep
    # the historical one-second floor.
    assert parse_retry_after("0", now=FIXED_NOW) == 1
    assert parse_retry_after("-5", now=FIXED_NOW) == 1


def test_parse_retry_after_year_9999_stays_uncapped():
    # Parsing must not cap: the same value is valid for client-facing headers.
    seconds = parse_retry_after(FAR_FUTURE_HTTP_DATE, now=FIXED_NOW)
    assert seconds is not None
    assert seconds > MAX_RETRY_AFTER_SECONDS


def test_breaker_clamps_year_9999_retry_after(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("freeproxy.providers.base.time.monotonic", lambda: clock[0])
    breaker = _CircuitBreaker()
    seconds = parse_retry_after(FAR_FUTURE_HTTP_DATE, now=FIXED_NOW)
    assert seconds is not None

    breaker.record_failure("glm", status_code=429, retry_after=seconds)

    assert breaker.open_until - clock[0] == MAX_RETRY_AFTER_SECONDS
    with pytest.raises(RateLimitExceeded) as excinfo:
        breaker.ensure_closed("glm")
    assert excinfo.value.retry_after == MAX_RETRY_AFTER_SECONDS


def test_breaker_clamps_absurd_delta_seconds(monkeypatch):
    clock = [2000.0]
    monkeypatch.setattr("freeproxy.providers.base.time.monotonic", lambda: clock[0])
    breaker = _CircuitBreaker()

    breaker.record_failure("glm", status_code=429, retry_after=10**12)

    assert breaker.open_until - clock[0] == MAX_RETRY_AFTER_SECONDS


def test_breaker_keeps_normal_retry_after(monkeypatch):
    clock = [3000.0]
    monkeypatch.setattr("freeproxy.providers.base.time.monotonic", lambda: clock[0])
    breaker = _CircuitBreaker()

    breaker.record_failure("glm", status_code=429, retry_after=30)

    assert breaker.open_until - clock[0] == 30
