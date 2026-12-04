from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class ProviderMetrics:
    attempts: int = 0
    successes: int = 0
    errors: int = 0
    client_rate_limited: int = 0
    provider_rate_limited: int = 0
    stream_requests: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_latency_ms: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        attempts = data["attempts"]
        data["average_latency_ms"] = (
            round(data["total_latency_ms"] / attempts, 2) if attempts else 0.0
        )
        return data


@dataclass
class Metrics:
    started_at: float
    providers: dict[str, ProviderMetrics] = field(default_factory=dict)
    gateway_requests: int = 0
    gateway_errors: int = 0
    client_rate_limited: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    verification_requests: int = 0
    verification_sessions: int = 0
    verification_completed: int = 0
    verification_failed: int = 0
    verification_expired: int = 0
    verification_hold_timeouts: int = 0
    verification_wait_ms_total: float = 0.0
    verification_required_errors: int = 0
    verification_by_reason: dict[str, int] = field(default_factory=dict)

    def for_provider(self, provider_id: str) -> ProviderMetrics:
        return self.providers.setdefault(provider_id, ProviderMetrics())

    def record_attempt(self, provider_id: str, *, stream: bool) -> None:
        metrics = self.for_provider(provider_id)
        metrics.attempts += 1
        if stream:
            metrics.stream_requests += 1

    def record_success(self, provider_id: str, latency_ms: float) -> None:
        metrics = self.for_provider(provider_id)
        metrics.successes += 1
        metrics.total_latency_ms += max(0.0, latency_ms)

    def record_error(self, provider_id: str, *, rate_limited: bool = False) -> None:
        metrics = self.for_provider(provider_id)
        metrics.errors += 1
        if rate_limited:
            metrics.provider_rate_limited += 1

    def record_usage(
        self,
        provider_id: str,
        *,
        prompt_tokens: int | None,
        completion_tokens: int | None,
    ) -> None:
        metrics = self.for_provider(provider_id)
        if prompt_tokens:
            metrics.prompt_tokens += prompt_tokens
            self.prompt_tokens += prompt_tokens
        if completion_tokens:
            metrics.completion_tokens += completion_tokens
            self.completion_tokens += completion_tokens

    def record_client_rate_limit(self) -> None:
        self.client_rate_limited += 1

    def record_provider_rate_limit(self, provider_id: str) -> None:
        self.for_provider(provider_id).provider_rate_limited += 1

    def record_verification_request(self, provider_id: str, reason: str) -> None:
        self.verification_requests += 1
        self.verification_by_reason[reason] = self.verification_by_reason.get(reason, 0) + 1
        self.for_provider(provider_id)

    def record_verification_session(self) -> None:
        self.verification_sessions += 1

    def record_verification_completed(self) -> None:
        self.verification_completed += 1

    def record_verification_failed(self) -> None:
        self.verification_failed += 1

    def record_verification_expired(self) -> None:
        self.verification_expired += 1

    def record_verification_hold_timeout(self) -> None:
        self.verification_hold_timeouts += 1

    def record_verification_wait(self, wait_ms: float) -> None:
        self.verification_wait_ms_total += max(0.0, wait_ms)

    def snapshot(self) -> dict[str, Any]:
        return {
            "gateway_requests": self.gateway_requests,
            "gateway_errors": self.gateway_errors,
            "client_rate_limited": self.client_rate_limited,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "verification_requests": self.verification_requests,
            "verification_sessions": self.verification_sessions,
            "verification_completed": self.verification_completed,
            "verification_failed": self.verification_failed,
            "verification_expired": self.verification_expired,
            "verification_hold_timeouts": self.verification_hold_timeouts,
            "verification_wait_ms_total": round(self.verification_wait_ms_total, 2),
            "verification_required_errors": self.verification_required_errors,
            "verification_by_reason": dict(sorted(self.verification_by_reason.items())),
            "providers": {
                provider_id: metrics.as_dict()
                for provider_id, metrics in sorted(self.providers.items())
            },
        }
