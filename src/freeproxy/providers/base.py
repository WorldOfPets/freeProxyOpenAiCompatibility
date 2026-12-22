from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass, replace
from typing import Any

from ..config import ProviderConfig, RateLimitProfile
from ..errors import ProviderBusy, ProviderUnavailable, RateLimitExceeded
from ..metrics import Metrics
from ..profiles import ProviderLimitPolicy
from ..rate_limit import DailyQuota, RequestPacer, SlidingWindowLimiter
from .http import HealthResult, ProviderHTTP

logger = logging.getLogger("freeproxy.provider")

# /readyz is unauthenticated and each provider health probe may call upstream
# metadata. A 30 s cache bounds that traffic without hiding a real outage for
# long; force=True is still available for explicit checks.
_HEALTH_CACHE_SECONDS = 30.0

# An upstream 429 must never disable a provider for longer than an hour. A huge
# delta-seconds value or a far-future HTTP-date is a broken header, not a real
# cooldown instruction. The clamp lives here, where the breaker cooldown is
# computed, so client-facing Retry-After headers keep the parsed upstream value.
MAX_RETRY_AFTER_SECONDS = 3600


class _CircuitBreaker:
    def __init__(self) -> None:
        self.failures = 0
        self.open_until = 0.0
        self.last_status: int | None = None
        self.last_error = ""

    def ensure_closed(self, provider: str) -> None:
        remaining = self.open_until - time.monotonic()
        if remaining > 0:
            retry_after = max(1, math.ceil(remaining))
            if self.last_status == 429:
                raise RateLimitExceeded(
                    f"Provider '{provider}' is cooling down after an upstream rate limit",
                    retry_after=retry_after,
                    scope=f"provider:{provider}",
                    headers={"X-Provider": provider},
                    provider=provider,
                )
            raise ProviderUnavailable(
                f"Provider '{provider}' is cooling down after an upstream failure",
                provider=provider,
                retry_after=retry_after,
            )

    def record_success(self) -> None:
        self.failures = 0
        self.open_until = 0.0
        self.last_status = 200
        self.last_error = ""

    def record_failure(
        self,
        provider: str,
        *,
        status_code: int | None,
        retry_after: int | None = None,
        detail: str = "",
    ) -> None:
        self.last_status = status_code
        self.last_error = detail or (f"HTTP {status_code}" if status_code else "network error")
        now = time.monotonic()

        if status_code in {401, 403}:
            self.open_until = max(self.open_until, now + 60)
            return
        if status_code == 429:
            cooldown = min(max(retry_after or 30, 1), MAX_RETRY_AFTER_SECONDS)
            self.open_until = max(self.open_until, now + cooldown)
            return
        if status_code is None or (status_code is not None and status_code >= 500):
            self.failures += 1
            if self.failures >= 3:
                cooldown = min(15 * (2 ** (self.failures - 3)), 300)
                self.open_until = max(self.open_until, now + cooldown)

    def status(self) -> dict[str, Any]:
        remaining = max(0, math.ceil(self.open_until - time.monotonic()))
        return {
            "open": remaining > 0,
            "open_for_seconds": remaining,
            "consecutive_failures": self.failures,
            "last_status": self.last_status,
            "last_error": self.last_error,
        }

    def reset(self) -> None:
        self.failures = 0
        self.open_until = 0.0
        self.last_status = None
        self.last_error = ""


@dataclass
class ProviderSlot:
    runtime: ProviderRuntime
    semaphore: asyncio.Semaphore
    released: bool = False

    def release(self) -> None:
        if self.released:
            return
        self.released = True
        self.runtime._release_slot(self.semaphore)


class ProviderRuntime:
    """Live state for one configured upstream."""

    def __init__(
        self,
        config: ProviderConfig,
        http: ProviderHTTP,
        metrics: Metrics,
        *,
        health_timeout_seconds: float = 5.0,
        limit_policy: ProviderLimitPolicy | None = None,
        pacer: RequestPacer | None = None,
        profile_controller: Any | None = None,
    ) -> None:
        self.config = config
        self.http = http
        self.metrics = metrics
        self.profile_controller = profile_controller
        self.limit_policy = limit_policy or ProviderLimitPolicy(
            profile=RateLimitProfile.BALANCED,
            source="config",
            max_rpm=config.max_rpm,
            max_requests_per_day=config.max_requests_per_day,
            max_concurrency=config.max_concurrency,
            queue_timeout_seconds=config.queue_timeout_seconds,
        )
        self._desired_policy = self.limit_policy
        self.rpm = SlidingWindowLimiter(self.limit_policy.max_rpm)
        self.daily = DailyQuota(self.limit_policy.max_requests_per_day)
        self.pacer = pacer or RequestPacer(
            self.limit_policy.min_interval_seconds,
            self.limit_policy.jitter_seconds,
        )
        self.breaker = _CircuitBreaker()
        self._semaphore = asyncio.Semaphore(self.limit_policy.max_concurrency)
        self._semaphore_limit = self.limit_policy.max_concurrency
        self._active_requests = 0
        self._slots_held = 0
        self._queued_requests = 0
        self._discovered_models: set[str] = set()
        self._models_discovered = False
        self._health_checked_at = 0.0
        self._health = HealthResult(ok=False, status_code=None, latency_ms=0, detail="not checked")
        self._health_lock = asyncio.Lock()
        self._health_timeout = health_timeout_seconds
        self._last_discovery_error = ""
        self._verification_pending = False
        self._last_verification_reason: str | None = None

    @property
    def id(self) -> str:
        return self.config.id

    @property
    def known_models(self) -> list[str]:
        """Models accepted for routing and alias validation (config union discovery)."""
        return sorted(set(self.config.models) | self._discovered_models)

    @property
    def advertised_models(self) -> list[str]:
        """Models shown by ``/v1/models``.

        A successful discovery is authoritative; the configured list is only a
        fallback while discovery has never produced a result.
        """
        if self._models_discovered:
            return sorted(self._discovered_models)
        return sorted(set(self.config.models))

    @property
    def active_requests(self) -> int:
        return self._active_requests

    @property
    def rate_limit_pending(self) -> bool:
        return self._desired_policy.max_concurrency != self._semaphore_limit

    def _rate_limit_error(self) -> RateLimitExceeded:
        rpm_preview = self.rpm.preview(self.id)
        daily_preview = self.daily.preview(self.id)
        self.metrics.record_provider_rate_limit(self.id)
        if not rpm_preview.allowed:
            return RateLimitExceeded(
                f"Provider '{self.id}' rate limit exceeded "
                f"({self.limit_policy.max_rpm} requests/minute)",
                retry_after=rpm_preview.retry_after,
                scope=f"provider:{self.id}",
                headers={
                    "X-RateLimit-Provider-Limit": str(self.limit_policy.max_rpm),
                    "X-RateLimit-Provider-Remaining": "0",
                    "X-RateLimit-Provider-Reset": str(rpm_preview.reset_at),
                    "X-Provider": self.id,
                },
                provider=self.id,
            )
        return RateLimitExceeded(
            f"Provider '{self.id}' daily quota exceeded "
            f"({self.limit_policy.max_requests_per_day} requests/day)",
            retry_after=daily_preview.retry_after,
            scope=f"provider:{self.id}:daily",
            headers={"X-Provider": self.id},
            provider=self.id,
        )

    async def acquire(self) -> ProviderSlot:
        self.breaker.ensure_closed(self.id)

        # Fast-fail before waiting for a concurrency slot. The counters are
        # consumed only after the slot is acquired, so a queue timeout does not
        # burn an upstream request.
        rpm_preview = self.rpm.preview(self.id)
        daily_preview = self.daily.preview(self.id)
        if not rpm_preview.allowed or not daily_preview.allowed:
            raise self._rate_limit_error()

        semaphore = self._semaphore
        try:
            self._queued_requests += 1
            try:
                await asyncio.wait_for(
                    semaphore.acquire(),
                    timeout=self.limit_policy.queue_timeout_seconds,
                )
            finally:
                self._queued_requests = max(0, self._queued_requests - 1)
        except TimeoutError:
            self._apply_pending_concurrency()
            raise ProviderBusy(self.id, retry_after=2) from None

        # The permit is held from this point, including the pacer wait below.
        # apply_policy must not replace the semaphore while it is held.
        self._slots_held += 1
        self._active_requests += 1
        try:
            # Safe profile spaces upstream calls; it holds the provider slot so
            # concurrent requests cannot bunch up after a single wait.
            await self.pacer.wait()
            # The breaker or limits may have changed while queued/paced. Preview
            # and consume both limits without an await in between.
            self.breaker.ensure_closed(self.id)
            rpm_preview = self.rpm.preview(self.id)
            daily_preview = self.daily.preview(self.id)
            if not rpm_preview.allowed or not daily_preview.allowed:
                raise self._rate_limit_error()
            rpm = self.rpm.consume(self.id)
            daily = self.daily.consume(self.id)
            if not (rpm.allowed and daily.allowed):
                raise self._rate_limit_error()
        except BaseException:
            self._slots_held = max(0, self._slots_held - 1)
            self._active_requests = max(0, self._active_requests - 1)
            semaphore.release()
            self._apply_pending_concurrency()
            raise

        return ProviderSlot(self, semaphore)

    def _release_slot(self, semaphore: asyncio.Semaphore) -> None:
        self._slots_held = max(0, self._slots_held - 1)
        self._active_requests = max(0, self._active_requests - 1)
        semaphore.release()
        self._apply_pending_concurrency()

    def _apply_pending_concurrency(self) -> None:
        desired = self._desired_policy
        if desired.max_concurrency == self._semaphore_limit:
            self.limit_policy = desired
            return
        if self._slots_held or self._queued_requests:
            return
        self._semaphore = asyncio.Semaphore(desired.max_concurrency)
        self._semaphore_limit = desired.max_concurrency
        self.limit_policy = desired

    def apply_policy(self, policy: ProviderLimitPolicy) -> bool:
        """Apply a new profile live; return False while concurrency is pending.

        Non-concurrency fields (RPM, daily, pacer) apply immediately.  A new
        concurrency value is published only when the semaphore can actually be
        replaced; until then the effective policy keeps the old limit and the
        desired value is applied from the last release.
        """
        self._desired_policy = policy
        self.rpm.limit = policy.max_rpm
        self.daily.limit = max(0, policy.max_requests_per_day)
        if (
            policy.min_interval_seconds,
            policy.jitter_seconds,
        ) != (
            self.pacer.min_interval_seconds,
            self.pacer.jitter_seconds,
        ):
            self.pacer = RequestPacer(policy.min_interval_seconds, policy.jitter_seconds)

        if policy.max_concurrency == self._semaphore_limit:
            self.limit_policy = policy
            return True

        self.limit_policy = replace(policy, max_concurrency=self._semaphore_limit)
        if self._slots_held or self._queued_requests:
            return False
        self._semaphore = asyncio.Semaphore(policy.max_concurrency)
        self._semaphore_limit = policy.max_concurrency
        self.limit_policy = policy
        return True

    def record_success(self) -> None:
        self.breaker.record_success()

    def record_failure(
        self,
        *,
        status_code: int | None,
        retry_after: int | None = None,
        detail: str = "",
    ) -> None:
        self.breaker.record_failure(
            self.id,
            status_code=status_code,
            retry_after=retry_after,
            detail=detail,
        )

    def record_verification(self, reason: str) -> None:
        """Track an active HITL session without touching the breaker."""
        self._verification_pending = True
        self._last_verification_reason = reason

    def clear_verification(self) -> None:
        self._verification_pending = False
        self._last_verification_reason = None

    async def release_profile(self) -> None:
        controller = self.profile_controller
        release = getattr(controller, "release_profile", None)
        if callable(release):
            await release()

    async def resume_profile(self) -> None:
        controller = self.profile_controller
        resume = getattr(controller, "resume_profile", None)
        if callable(resume):
            await resume()

    async def refresh_models(self, timeout_seconds: float) -> list[str]:
        if not self.config.discover_models:
            # Static registries (e.g. Yandex AI Studio returns gpt:// URIs plus
            # a folder ID) must never be queried for discovery.
            return []
        try:
            models = await self.http.list_models(timeout_seconds)
        except Exception as exc:  # noqa: BLE001 - discovery must never break serving
            self._last_discovery_error = type(exc).__name__
            logger.warning(
                "model discovery failed",
                extra={"provider": self.id, "route": type(exc).__name__},
            )
            return []
        # A successful empty result is authoritative: publish no advertised
        # models instead of silently falling back to stale config entries.
        self._models_discovered = True
        self._discovered_models = set(models)
        self._last_discovery_error = ""
        return models

    async def check_health(self, *, force: bool = False) -> HealthResult:
        async with self._health_lock:
            now = time.monotonic()
            if not force and now - self._health_checked_at < _HEALTH_CACHE_SECONDS:
                return self._health
            self._health = await self.http.health(self._health_timeout)
            self._health_checked_at = time.monotonic()
            return self._health

    def used_rpm(self) -> int:
        return self.rpm.used(self.id)

    def used_daily(self) -> int:
        today = self.daily._today()  # noqa: SLF001 - same-package introspection for status
        entry_date, count = self.daily._entries.get(self.id, (today, 0))  # noqa: SLF001
        return count if entry_date == today else 0

    def status(self) -> dict[str, Any]:
        rpm_used = self.used_rpm()
        daily_used = self.used_daily()
        return {
            "id": self.config.id,
            "name": self.config.name,
            "enabled": self.config.enabled,
            "base_url": self.config.base_url,
            "prefix": self.config.route_prefix,
            "auth_mode": self.config.auth_mode,
            "models": self.known_models,
            "default_model": self.config.default_model,
            "supports_tools": self.config.supports_tools,
            "supports_vision": self.config.supports_vision,
            "max_tokens_field": self.config.max_tokens_field,
            "discover_models": self.config.discover_models,
            "rewrite_response_model": self.config.rewrite_response_model,
            "demo": self.config.demo,
            "egress_proxy": self.config.egress_proxy,
            "egress_browser": self.config.egress_browser,
            "egress_allow_hosts": (
                list(self.config.egress_allow_hosts)
                if self.config.egress_allow_hosts is not None
                else None
            ),
            "egress_region": self.config.egress_region,
            "rate_limit_profile": self.limit_policy.profile.value,
            "rate_limit_profile_desired": self._desired_policy.profile.value,
            "rate_limit_source": self.limit_policy.source,
            "rate_limit_warning": self.limit_policy.warning,
            "rate_limit_pending": self._desired_policy.max_concurrency != self._semaphore_limit,
            "queue_timeout_seconds": self.limit_policy.queue_timeout_seconds,
            "pacer": {
                "min_interval_seconds": self.pacer.min_interval_seconds,
                "jitter_seconds": self.pacer.jitter_seconds,
            },
            "health": {
                "ok": self._health.ok,
                "status_code": self._health.status_code,
                "latency_ms": self._health.latency_ms,
                "detail": self._health.detail,
                "checked": self._health_checked_at > 0,
            },
            "breaker": self.breaker.status(),
            "rpm": {
                "limit": self.limit_policy.max_rpm,
                "used": rpm_used,
                "remaining": (
                    max(0, self.limit_policy.max_rpm - rpm_used)
                    if self.limit_policy.max_rpm
                    else None
                ),
            },
            "daily": {
                "limit": self.limit_policy.max_requests_per_day,
                "used": daily_used,
                "remaining": (
                    max(0, self.limit_policy.max_requests_per_day - daily_used)
                    if self.limit_policy.max_requests_per_day
                    else None
                ),
            },
            "concurrency": {
                "limit": self._semaphore_limit,
                "active": self._active_requests,
                "desired_limit": self._desired_policy.max_concurrency,
                "pending": self._desired_policy.max_concurrency != self._semaphore_limit,
            },
            "verification": {
                "enabled": self.config.verification,
                "pending": self._verification_pending,
                "last_reason": self._last_verification_reason,
            },
            "last_discovery_error": self._last_discovery_error,
        }

    def reset(self) -> None:
        self.breaker.reset()
        self.rpm.reset()
        self.daily.reset()
