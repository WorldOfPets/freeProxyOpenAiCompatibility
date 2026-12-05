from __future__ import annotations

import asyncio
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
    SAFE_ANONYMOUS_DAILY,
    SAFE_CLIENT_DAILY,
    SAFE_CLIENT_RPM,
    SAFE_GLOBAL_RPM,
    SAFE_PROVIDER_RPM,
    ProviderLimitPolicy,
    build_client_policy,
    build_provider_policy,
)
from freeproxy.providers.base import ProviderRuntime
from freeproxy.rate_limit import ClientLimiter, RequestPacer, SlidingWindowLimiter
from freeproxy.services.proxy import ProxyService

from .conftest import completion, gateway, make_config, make_provider, make_settings


@dataclass
class FakeClock:
    now: float = 0.0

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.now += delay


def test_default_profile_is_balanced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FP_RATE_LIMIT_PROFILE", raising=False)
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
    assert policy.daily_requests == min(settings.client_daily_requests, SAFE_CLIENT_DAILY)
    assert policy.anonymous_daily_requests == min(
        settings.anonymous_daily_requests, SAFE_ANONYMOUS_DAILY
    )
    assert policy.global_rpm == min(settings.global_rpm, SAFE_GLOBAL_RPM)
    assert policy.max_concurrency == 1
    assert policy.global_max_concurrency == 1
    assert policy.warning


def test_max_client_policy_disables_gateway_limits() -> None:
    settings = make_settings(rate_limit_profile="max")
    policy = build_client_policy(settings)
    assert policy.client_rpm == 0
    assert policy.daily_requests == 0
    assert policy.global_rpm == 0
    assert policy.max_concurrency == MAX_CLIENT_CONCURRENCY
    assert policy.global_max_concurrency == min(
        MAX_GLOBAL_CONCURRENCY, settings.server_limit_concurrency
    )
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
    assert policy.queue_timeout_seconds >= 12.0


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
    assert policy.max_concurrency == provider.max_concurrency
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
async def test_provider_apply_policy_pending_concurrency_applies_after_drain() -> None:
    provider = make_provider(
        "glm",
        base_url="http://glm.test/v1",
        prefix="glm",
        models=["glm-4.7"],
        default_model="glm-4.7",
        auth_mode="none",
        max_rpm=100,
        max_concurrency=2,
    )
    runtime = ProviderRuntime(
        provider,
        cast(Any, object()),
        Metrics(started_at=0.0),
    )
    slot = await runtime.acquire()

    safe_policy = ProviderLimitPolicy(
        profile=RateLimitProfile.SAFE,
        source="global",
        max_rpm=6,
        max_requests_per_day=200,
        max_concurrency=1,
        queue_timeout_seconds=12.0,
        min_interval_seconds=(3.0, 8.0),
        jitter_seconds=(0.5, 2.0),
    )
    assert runtime.apply_policy(safe_policy) is False
    assert runtime.limit_policy.max_concurrency == 2
    assert runtime.rate_limit_pending is True

    slot.release()
    assert runtime.limit_policy.max_concurrency == 1
    assert runtime.rate_limit_pending is False
    assert runtime._semaphore._value == 1  # noqa: SLF001 - capacity assertion

    assert runtime.apply_policy(safe_policy) is True


@pytest.mark.asyncio
async def test_provider_pacer_held_permit_blocks_resize_and_releases_old_semaphore() -> None:
    class BlockingPacer:
        min_interval_seconds = (3.0, 8.0)
        jitter_seconds = (0.5, 2.0)

        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.resume = asyncio.Event()

        async def wait(self) -> None:
            self.started.set()
            await self.resume.wait()

    pacer = BlockingPacer()
    provider = make_provider(
        "glm",
        base_url="http://glm.test/v1",
        prefix="glm",
        models=["glm-4.7"],
        default_model="glm-4.7",
        auth_mode="none",
        max_rpm=100,
        max_concurrency=2,
    )
    runtime = ProviderRuntime(
        provider,
        cast(Any, object()),
        Metrics(started_at=0.0),
        pacer=cast(Any, pacer),
    )
    task = asyncio.create_task(runtime.acquire())
    await asyncio.wait_for(pacer.started.wait(), timeout=1)
    assert runtime.status()["concurrency"]["active"] == 1

    max_policy = ProviderLimitPolicy(
        profile=RateLimitProfile.MAX,
        source="global",
        max_rpm=0,
        max_requests_per_day=0,
        max_concurrency=4,
    )
    assert runtime.apply_policy(max_policy) is False
    assert runtime._semaphore._value == 1  # noqa: SLF001 - permit still held

    pacer.resume.set()
    slot = await asyncio.wait_for(task, timeout=1)
    slot.release()
    assert runtime._semaphore._value == 4  # noqa: SLF001 - new semaphore is full


@pytest.mark.asyncio
async def test_proxy_global_concurrency_is_pending_while_active() -> None:
    service = ProxyService(
        make_settings(),
        cast(Any, object()),
        {},
        Metrics(started_at=0.0),
        global_max_concurrency=2,
    )
    await service._global_semaphore.acquire()  # noqa: SLF001 - simulate in-flight
    service._global_active = 1  # noqa: SLF001

    assert service.apply_global_max_concurrency(4) is False
    assert service.global_max_concurrency == 2
    assert service.pending_global_concurrency is True

    service._release_global()  # noqa: SLF001
    assert service.global_max_concurrency == 4
    assert service.pending_global_concurrency is False
    assert service._global_semaphore._value == 4  # noqa: SLF001


@pytest.mark.asyncio
async def test_repeated_safe_apply_keeps_pacer_state() -> None:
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
        max_concurrency=1,
    )
    policy = ProviderLimitPolicy(
        profile=RateLimitProfile.SAFE,
        source="global",
        max_rpm=6,
        max_requests_per_day=200,
        max_concurrency=1,
        queue_timeout_seconds=12.0,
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

    assert runtime.apply_policy(policy) is True
    assert runtime.pacer is pacer

    second = await runtime.acquire()
    second.release()
    assert clock.now == 3.5


@pytest.mark.asyncio
async def test_safe_provider_concurrency_is_one() -> None:
    provider = make_provider(
        "glm",
        base_url="http://glm.test/v1",
        prefix="glm",
        models=["glm-4.7"],
        default_model="glm-4.7",
        auth_mode="none",
        max_rpm=100,
        max_concurrency=1,
    )
    policy = ProviderLimitPolicy(
        profile=RateLimitProfile.SAFE,
        source="global",
        max_rpm=6,
        max_requests_per_day=200,
        max_concurrency=1,
    )
    runtime = ProviderRuntime(
        provider,
        cast(Any, object()),
        Metrics(started_at=0.0),
        limit_policy=policy,
        pacer=RequestPacer(None, None),
    )
    first = await runtime.acquire()
    second_task = asyncio.create_task(runtime.acquire())
    await asyncio.sleep(0)
    assert not second_task.done()
    first.release()
    second = await asyncio.wait_for(second_task, timeout=1)
    second.release()


@pytest.mark.asyncio
async def test_provider_acquire_cancellation_releases_permit() -> None:
    class BlockingPacer:
        min_interval_seconds = (3.0, 8.0)
        jitter_seconds = (0.5, 2.0)

        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def wait(self) -> None:
            self.started.set()
            await asyncio.Event().wait()

    pacer = BlockingPacer()
    provider = make_provider(
        "glm",
        base_url="http://glm.test/v1",
        prefix="glm",
        models=["glm-4.7"],
        default_model="glm-4.7",
        auth_mode="none",
        max_rpm=100,
        max_concurrency=2,
    )
    runtime = ProviderRuntime(
        provider,
        cast(Any, object()),
        Metrics(started_at=0.0),
        pacer=cast(Any, pacer),
    )
    task = asyncio.create_task(runtime.acquire())
    await asyncio.wait_for(pacer.started.wait(), timeout=1)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert runtime.active_requests == 0
    assert runtime._semaphore._value == 2  # noqa: SLF001 - permit released


def test_client_limiter_concurrency_is_pending_while_active() -> None:
    limiter = ClientLimiter(
        client_rpm=10,
        daily_requests=10,
        global_rpm=10,
        max_concurrency=2,
        profile="balanced",
    )
    limiter.acquire_concurrency("client")

    assert (
        limiter.apply_policy(
            profile="safe",
            client_rpm=10,
            daily_requests=10,
            anonymous_daily_requests=10,
            global_rpm=10,
            max_concurrency=1,
        )
        is False
    )
    assert limiter.max_concurrency == 2
    assert limiter.pending_concurrency is True

    limiter.release_concurrency("client")
    assert limiter.max_concurrency == 1
    assert limiter.pending_concurrency is False


def test_access_log_reads_profile_dynamically(monkeypatch: pytest.MonkeyPatch) -> None:
    from freeproxy import middleware as middleware_module

    captured: list[dict[str, Any]] = []

    def fake_log(_level: int, _message: str, *, extra: dict[str, Any]) -> None:
        captured.append(extra)

    monkeypatch.setattr(middleware_module.logger, "log", fake_log)
    profile = {"value": "balanced"}

    class App:
        async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": []})

    async def send(_message: Any) -> None:
        return None

    scope = {
        "type": "http",
        "path": "/health",
        "method": "GET",
        "headers": [],
        "state": {},
        "client": ("127.0.0.1", 1),
    }
    mw = middleware_module.RequestContextMiddleware(App(), profile_ref=lambda: profile["value"])
    asyncio.run(mw(scope, lambda: None, send))
    profile["value"] = "max"
    asyncio.run(mw(scope, lambda: None, send))

    assert captured[0]["rate_limit_profile"] == "balanced"
    assert captured[1]["rate_limit_profile"] == "max"


@pytest.mark.asyncio
async def test_admin_switch_returns_partial_status_when_concurrency_pending(
    auth_headers, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return completion()

    settings = make_settings(rate_limit_profile="balanced")
    admin_headers = {"Authorization": "Bearer admin-key-0123456789abcdef"}
    async with gateway(settings, make_config(), handler) as (app, client):
        monkeypatch.setattr(
            app.state.proxy,
            "apply_global_max_concurrency",
            lambda value: False,
        )
        response = await client.post(
            "/admin/rate-limit-profile",
            json={"profile": "max"},
            headers=admin_headers,
        )

    assert response.status_code == 202
    body = response.json()
    assert body["ok"] is False
    assert body["status"] == "partial"
    assert "global_concurrency" in body["restart_required"]
    assert (
        body["client_limits_desired"]["global_max_concurrency"]
        != body["client_limits"]["global_max_concurrency"]
    )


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
    assert second.headers["x-ratelimit-profile"] == profile
    assert int(second.headers["retry-after"]) >= 7
    assert calls == 1
