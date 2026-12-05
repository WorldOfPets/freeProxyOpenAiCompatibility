"""Rate-limit profile policies.

The gateway has one global profile (``FP_RATE_LIMIT_PROFILE``) and an optional
per-provider override (``rate_limit_profile`` in ``providers.json``).  This
module turns the raw configuration into concrete limiter values so the runtime
objects never need to know which preset is active.

``balanced`` is the historical behaviour: every configured value is used as-is.
``safe`` caps limits, forces concurrency to one and paces upstream requests with
a random minimum interval plus jitter.  ``max`` disables gateway-side limits and
uses the hard concurrency ceilings, but it deliberately does not touch upstream
429 handling: provider quotas and ``Retry-After`` are still real.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import ProviderConfig, RateLimitProfile, Settings

SAFE_CLIENT_RPM = 6
SAFE_CLIENT_DAILY = 200
SAFE_ANONYMOUS_DAILY = 50
SAFE_GLOBAL_RPM = 12
SAFE_CLIENT_CONCURRENCY = 1
SAFE_GLOBAL_CONCURRENCY = 1
SAFE_PROVIDER_RPM = 6
SAFE_PROVIDER_DAILY = 200
SAFE_PROVIDER_CONCURRENCY = 1
SAFE_QUEUE_TIMEOUT_SECONDS = 12.0
SAFE_MIN_INTERVAL_SECONDS = (3.0, 8.0)
SAFE_JITTER_SECONDS = (0.5, 2.0)

MAX_CLIENT_CONCURRENCY = 64
MAX_GLOBAL_CONCURRENCY = 256

SAFE_WARNING = (
    "safe profile: gateway requests are capped and paced to reduce ban risk; "
    "responses may be noticeably slower"
)
MAX_WARNING = (
    "max profile disables gateway RPM/daily caps; provider concurrency stays at "
    "its configured ceiling and hard client/global ceilings remain; upstream "
    "quotas and 429/Retry-After still apply, and account ban risk is real"
)


@dataclass(frozen=True)
class ClientLimitPolicy:
    """Effective gateway/client limits for one settings object."""

    profile: RateLimitProfile
    source: str
    client_rpm: int
    daily_requests: int
    anonymous_daily_requests: int
    global_rpm: int
    max_concurrency: int
    global_max_concurrency: int
    warning: str | None = None


@dataclass(frozen=True)
class ProviderLimitPolicy:
    """Effective per-provider limits and upstream pacing."""

    profile: RateLimitProfile
    source: str
    max_rpm: int
    max_requests_per_day: int
    max_concurrency: int
    queue_timeout_seconds: float = 8.0
    min_interval_seconds: tuple[float, float] | None = None
    jitter_seconds: tuple[float, float] | None = None
    warning: str | None = None


def _cap(value: int, cap: int) -> int:
    """Cap a limit; zero means "unlimited" in the source configuration."""
    return cap if value == 0 else min(value, cap)


def build_client_policy(settings: Settings) -> ClientLimitPolicy:
    profile = settings.rate_limit_profile
    if profile is RateLimitProfile.BALANCED:
        return ClientLimitPolicy(
            profile=profile,
            source="global",
            client_rpm=settings.client_rpm,
            daily_requests=settings.client_daily_requests,
            anonymous_daily_requests=settings.anonymous_daily_requests,
            global_rpm=settings.global_rpm,
            max_concurrency=settings.client_max_concurrency,
            global_max_concurrency=settings.global_max_concurrency,
        )
    if profile is RateLimitProfile.SAFE:
        return ClientLimitPolicy(
            profile=profile,
            source="global",
            client_rpm=min(settings.client_rpm, SAFE_CLIENT_RPM),
            daily_requests=_cap(settings.client_daily_requests, SAFE_CLIENT_DAILY),
            anonymous_daily_requests=_cap(settings.anonymous_daily_requests, SAFE_ANONYMOUS_DAILY),
            global_rpm=min(settings.global_rpm, SAFE_GLOBAL_RPM),
            max_concurrency=SAFE_CLIENT_CONCURRENCY,
            global_max_concurrency=min(settings.global_max_concurrency, SAFE_GLOBAL_CONCURRENCY),
            warning=SAFE_WARNING,
        )
    return ClientLimitPolicy(
        profile=profile,
        source="global",
        client_rpm=0,
        daily_requests=0,
        anonymous_daily_requests=0,
        global_rpm=0,
        max_concurrency=MAX_CLIENT_CONCURRENCY,
        global_max_concurrency=min(MAX_GLOBAL_CONCURRENCY, settings.server_limit_concurrency),
        warning=MAX_WARNING,
    )


def build_provider_policy(
    settings: Settings,
    provider: ProviderConfig,
) -> ProviderLimitPolicy:
    profile = provider.rate_limit_profile or settings.rate_limit_profile
    source = "provider" if provider.rate_limit_profile is not None else "global"
    if profile is RateLimitProfile.BALANCED:
        return ProviderLimitPolicy(
            profile=profile,
            source=source,
            max_rpm=provider.max_rpm,
            max_requests_per_day=provider.max_requests_per_day,
            max_concurrency=provider.max_concurrency,
            queue_timeout_seconds=provider.queue_timeout_seconds,
        )
    if profile is RateLimitProfile.SAFE:
        return ProviderLimitPolicy(
            profile=profile,
            source=source,
            max_rpm=min(provider.max_rpm, SAFE_PROVIDER_RPM),
            max_requests_per_day=_cap(provider.max_requests_per_day, SAFE_PROVIDER_DAILY),
            max_concurrency=SAFE_PROVIDER_CONCURRENCY,
            queue_timeout_seconds=max(provider.queue_timeout_seconds, SAFE_QUEUE_TIMEOUT_SECONDS),
            min_interval_seconds=SAFE_MIN_INTERVAL_SECONDS,
            jitter_seconds=SAFE_JITTER_SECONDS,
            warning=SAFE_WARNING,
        )
    return ProviderLimitPolicy(
        profile=profile,
        source=source,
        max_rpm=0,
        max_requests_per_day=0,
        max_concurrency=provider.max_concurrency,
        queue_timeout_seconds=provider.queue_timeout_seconds,
        warning=MAX_WARNING,
    )
