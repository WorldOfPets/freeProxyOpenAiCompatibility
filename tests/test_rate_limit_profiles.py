from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from pydantic import ValidationError

from freeproxy.config import RateLimitProfile, Settings, load_proxy_config
from freeproxy.logging import JsonFormatter, TextFormatter
from freeproxy.metrics import Metrics
from freeproxy.profiles import (
    MAX_CLIENT_CONCURRENCY,
    MAX_GLOBAL_CONCURRENCY,
    MAX_PROVIDER_CONCURRENCY,
    SAFE_CLIENT_RPM,
    SAFE_GLOBAL_RPM,
    SAFE_PROVIDER_RPM,
    ProviderLimitPolicy,
    build_client_policy,
    build_provider_policy,
)
from freeproxy.providers.base import ProviderRuntime
from freeproxy.rate_limit import ClientLimiter, RequestPacer, SlidingWindowLimiter

from .conftest import completion, gateway, make_config, make_provider, make_settings


@dataclass
class FakeClock:
    now: float = 0.0

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.now += delay


def test_default_profile_is_balanced() -> None:
    settings = Settings(_env_file=None, api_keys="k" * 32)
    assert settings.rate_limit_profile is RateLimitProfile.BALANCED
    policy = build_client_policy(settings)
    assert policy.profile is RateLimitProfile.BALANCED
    assert policy.client_rpm == settings.client_rpm
    assert policy.max_concurrency == settings.client_max_concurrency


@pytest.mark.parametrize("value", ["safe", "balanced", "max"])
def test_profile_values_are_accepted(value: str) -> None:
    settings = Settings(_env_file=None, api_keys="k" * 32, rate_limit_profile=value)
    assert settings.rate_limit_profile.value == value


def test_invalid_profile_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, api_keys="k" * 32, rate_limit_profile="turbo")
    with pytest.raises(ValidationError):
        make_provider(
            "glm",
            base_url="http://glm.test/v1",
            prefix="glm",
            models=["glm-4.7"],
            default_model="glm-4.7",
            auth_mode="none",
            rate_limit_profile="turbo",
        )


def test_safe_client_policy_is_conservative() -> None:
    settings = make_settings(rate_limit_profile="safe")
    policy = build_client_policy(settings)
    assert policy.profile is RateLimitProfile.SAFE
    assert policy.client_rpm == min(settings.client_rpm, SAFE_CLIENT_RPM)
    assert policy.global_rpm == min(settings.global_rpm, SAFE_GLOBAL_RPM)
    assert policy.max_concurrency == 1
    assert policy.global_max_concurrency <= 2
    assert policy.warning


def test_max_client_policy_disables_gateway_limits() -> None:
    settings = make_settings(rate_limit_profile="max")
    policy = build_client_policy(settings)
    assert policy.client_rpm == 0
    assert policy.daily_requests == 0
    assert policy.global_rpm == 0
    assert policy.max_concurrency == MAX_CLIENT_CONCURRENCY
    assert policy.global_max_concurrency == MAX_GLOBAL_CONCURRENCY
    assert "upstream" in (policy.warning or "")


def test_safe_provider_policy_and_override() -> None:
    settings = make_settings(rate_limit_profile="balanced")
    provider = make_provider(
        "glm",
        base_url="http://glm.test/v1",
        prefix="glm",
        models=["glm-4.7"],
        default_model="glm-4.7",
        auth_mode="none",
        max_rpm=100,
        max_concurrency=8,
        rate_limit_profile="safe",
    )
    policy = build_provider_policy(settings, provider)
    assert policy.profile is RateLimitProfile.SAFE
    assert policy.source == "provider"
    assert policy.max_rpm == SAFE_PROVIDER_RPM
    assert policy.max_concurrency == 1
    assert policy.min_interval_seconds == (3.0, 8.0)
    assert policy.jitter_seconds == (0.5, 2.0)


def test_provider_override_from_json_is_loaded(tmp_path: Path) -> None:
    path = tmp_path / "providers.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "providers": [
                    {
                        "id": "glm",
                        "name": "GLM",
                        "base_url": "http://glm.test/v1",
                        "auth_mode": "none",
                        "auth_required": False,
                        "models": ["glm-4.7"],
                        "default_model": "glm-4.7",
                        "rate_limit_profile": "safe",
                    }
                ],
                "aliases": {"auto": ["glm/glm-4.7"]},
            }
        ),
        encoding="utf-8",
    )

    config = load_proxy_config(path, env={})

    assert config.provider_map["glm"].rate_limit_profile is RateLimitProfile.SAFE


def test_old_provider_config_without_profile_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "providers.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "providers": [
                    {
                        "id": "glm",
                        "name": "GLM",
                        "base_url": "http://glm.test/v1",
                        "auth_mode": "none",
                        "auth_required": False,
                        "models": ["glm-4.7"],
                        "default_model": "glm-4.7",
                    }
                ],
                "aliases": {"auto": ["glm/glm-4.7"]},
            }
        ),
        encoding="utf-8",
    )

    config = load_proxy_config(path, env={})
    provider = config.provider_map["glm"]
    assert provider.rate_limit_profile is None
    settings = make_settings()
    assert build_provider_policy(settings, provider).profile is RateLimitProfile.BALANCED


def test_max_provider_policy_keeps_upstream_429_semantics() -> None:
    settings = make_settings(rate_limit_profile="max")
    provider = make_provider(
        "glm",
        base_url="http://glm.test/v1",
        prefix="glm",
        models=["glm-4.7"],
        default_model="glm-4.7",
        auth_mode="none",
        max_rpm=3,
        max_requests_per_day=10,
        max_concurrency=1,
    )
    policy = build_provider_policy(settings, provider)
    assert policy.max_rpm == 0
    assert policy.max_requests_per_day == 0
    assert policy.max_concurrency == MAX_PROVIDER_CONCURRENCY
    assert "429" in (policy.warning or "")


def test_zero_sliding_window_is_unlimited() -> None:
    limiter = SlidingWindowLimiter(0)
    assert limiter.enabled is False
    assert limiter.consume("client").allowed
    assert limiter.preview("client").enabled is False
    assert limiter.snapshot() == []


def test_log_formatters_include_rate_limit_profile() -> None:
    record = logging.LogRecord(
        "freeproxy.request",
        logging.INFO,
        __file__,
        1,
        "request",
        (),
        None,
    )
    record.rate_limit_profile = "safe"
    record.provider_rate_limit_profile = "max"

    payload = json.loads(JsonFormatter().format(record))
    assert payload["rate_limit_profile"] == "safe"
    assert payload["provider_rate_limit_profile"] == "max"

    text = TextFormatter().format(record)
    assert "rate_limit_profile=safe" in text
    assert "provider_rate_limit_profile=max" in text


def test_client_limiter_max_headers_and_no_rejection() -> None:
    limiter = ClientLimiter(
        client_rpm=0,
        daily_requests=0,
        global_rpm=0,
        max_concurrency=64,
        profile="max",
    )
    for _ in range(100):
        result = limiter.check("client")
    headers = result.headers()
    assert headers["X-RateLimit-Profile"] == "max"
    assert "X-RateLimit-Limit" not in headers
    assert "X-RateLimit-Global-Limit" not in headers


@pytest.mark.asyncio
async def test_request_pacer_uses_fake_clock() -> None:
    clock = FakeClock()
    pacer = RequestPacer(
        (3.0, 8.0),
        (0.5, 2.0),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        uniform=lambda low, _high: low,
    )
    await pacer.wait()
    assert clock.now == 0.0
    await pacer.wait()
    assert clock.now == 3.5
    await pacer.wait()
    assert clock.now == 7.0


@pytest.mark.asyncio
async def test_balanced_pacer_never_sleeps() -> None:
    clock = FakeClock()

    async def fail_sleep(_delay: float) -> None:
        raise AssertionError("balanced profile must not sleep")

    pacer = RequestPacer(
        None,
        None,
        monotonic=clock.monotonic,
        sleep=fail_sleep,
    )
    await pacer.wait()
    await pacer.wait()
    assert clock.now == 0.0


@pytest.mark.asyncio
async def test_safe_provider_runtime_waits_between_acquires() -> None:
    clock = FakeClock()
    pacer = RequestPacer(
        (3.0, 8.0),
        (0.5, 2.0),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        uniform=lambda low, _high: low,
    )
    provider = make_provider(
        "glm",
        base_url="http://glm.test/v1",
        prefix="glm",
        models=["glm-4.7"],
        default_model="glm-4.7",
        auth_mode="none",
        max_rpm=100,
        max_concurrency=4,
    )
    policy = ProviderLimitPolicy(
        profile=RateLimitProfile.SAFE,
        source="global",
        max_rpm=6,
        max_requests_per_day=0,
        max_concurrency=1,
        min_interval_seconds=(3.0, 8.0),
        jitter_seconds=(0.5, 2.0),
    )
    runtime = ProviderRuntime(
        provider,
        cast(Any, object()),
        Metrics(started_at=0.0),
        limit_policy=policy,
        pacer=pacer,
    )

    first = await runtime.acquire()
    first.release()
    assert clock.now == 0.0

    second = await runtime.acquire()
    second.release()
    assert clock.now == 3.5
    status = runtime.status()
    assert status["rate_limit_profile"] == "safe"
    assert status["pacer"]["min_interval_seconds"] == (3.0, 8.0)


@pytest.mark.asyncio
async def test_admin_and_readyz_expose_profile(auth_headers) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True, "healthy": True})
        return completion()

    settings = make_settings(rate_limit_profile="safe")
    admin_headers = {"Authorization": "Bearer admin-key-0123456789abcdef"}
    async with gateway(settings, make_config(), handler) as (_app, client):
        status = await client.get("/admin/status", headers=admin_headers)
        assert status.status_code == 200
        body = status.json()
        assert body["rate_limit_profile"] == "safe"
        assert body["client_limits"]["rpm"] == min(settings.client_rpm, SAFE_CLIENT_RPM)
        assert body["providers"][0]["rate_limit_profile"] == "safe"

        ready = await client.get("/readyz")
        assert ready.status_code == 200
        assert ready.json()["rate_limit_profile"] == "safe"


@pytest.mark.asyncio
async def test_admin_max_profile_reports_disabled_limits(auth_headers) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return completion()

    settings = make_settings(rate_limit_profile="max")
    admin_headers = {"Authorization": "Bearer admin-key-0123456789abcdef"}
    async with gateway(settings, make_config(), handler) as (_app, client):
        response = await client.get("/admin/status", headers=admin_headers)

    assert response.status_code == 200
    body = response.json()
    assert body["rate_limit_profile"] == "max"
    assert body["client_limits"]["rpm"] == 0
    assert body["client_limits"]["global_rpm"] == 0
    assert "ban risk" in (body["rate_limit_warning"] or "")


@pytest.mark.asyncio
async def test_admin_can_switch_profile_at_runtime(auth_headers) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return completion()

    settings = make_settings(rate_limit_profile="balanced")
    admin_headers = {"Authorization": "Bearer admin-key-0123456789abcdef"}
    async with gateway(settings, make_config(), handler) as (_app, client):
        switched = await client.post(
            "/admin/rate-limit-profile",
            json={"profile": "max"},
            headers=admin_headers,
        )
        assert switched.status_code == 200
        body = switched.json()
        assert body["profile"] == "max"
        assert body["client_limits"]["rpm"] == 0
        assert body["restart_required"] == []

        status = await client.get("/admin/status", headers=admin_headers)
        assert status.json()["rate_limit_profile"] == "max"

        safe = await client.post(
            "/admin/rate-limit-profile",
            json={"profile": "safe"},
            headers=admin_headers,
        )
        assert safe.json()["profile"] == "safe"
        status = await client.get("/admin/status", headers=admin_headers)
        assert status.json()["providers"][0]["rate_limit_profile"] == "safe"

        invalid = await client.post(
            "/admin/rate-limit-profile",
            json={"profile": "turbo"},
            headers=admin_headers,
        )
        assert invalid.status_code == 422


@pytest.mark.asyncio
async def test_admin_switch_to_max_unblocks_client_limits(auth_headers) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return completion()

    settings = make_settings(rate_limit_profile="balanced", client_rpm=1)
    admin_headers = {"Authorization": "Bearer admin-key-0123456789abcdef"}
    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(settings, make_config(), handler) as (_app, client):
        first = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        second = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        assert first.status_code == 200
        assert second.status_code == 429

        switched = await client.post(
            "/admin/rate-limit-profile",
            json={"profile": "max"},
            headers=admin_headers,
        )
        assert switched.status_code == 200

        third = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        fourth = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert third.status_code == 200
    assert fourth.status_code == 200


@pytest.mark.asyncio
async def test_max_profile_allows_requests_above_configured_rpm(auth_headers) -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return completion()

    settings = make_settings(rate_limit_profile="max", client_rpm=1)
    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(settings, make_config(), handler) as (_app, client):
        first = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        second = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.headers["x-ratelimit-profile"] == "max"
    assert calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["safe", "max"])
async def test_upstream_429_retry_after_is_honoured_for_every_profile(
    auth_headers, profile: str
) -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "7"}, json={"error": "busy"})

    settings = make_settings(rate_limit_profile=profile)
    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(settings, make_config(), handler) as (_app, client):
        first = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        second = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert first.status_code == 429
    assert second.status_code == 429
    assert int(second.headers["retry-after"]) >= 7
    assert calls == 1
