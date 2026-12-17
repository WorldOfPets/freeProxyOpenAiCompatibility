from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import suppress
from typing import Any

import httpx
import pytest

from freeproxy.auth.store import TokenStore
from freeproxy.config import ProviderConfig, ProxyConfig
from freeproxy.errors import ProviderBusy, ProviderUnavailable, RateLimitExceeded
from freeproxy.native.arena import ArenaBrowserTransport
from freeproxy.native.common import NativeError
from freeproxy.native.glm import GlmService
from freeproxy.native.qwen import BROWSER_UNAVAILABLE_MESSAGE, QwenBrowserTransport

from .conftest import completion, gateway, make_provider, make_settings, sse_response

ADMIN_HEADERS = {"X-Admin-Key": "admin-key-0123456789abcdef"}


def _config(
    *,
    glm_verification: bool = True,
    qwen_verification: bool = False,
    alias: list[str] | None = None,
) -> ProxyConfig:
    return ProxyConfig(
        providers=[
            make_provider(
                "glm",
                base_url="http://glm.test/v1",
                prefix="glm",
                models=["glm-4.7"],
                default_model="glm-4.7",
                api_key="glm-upstream-key",
                verification=glm_verification,
            ),
            make_provider(
                "qwen",
                base_url="http://qwen.test/api",
                prefix="qwen",
                models=["qwen3.7-max"],
                default_model="qwen3.7-max",
                auth_mode="none",
                verification=qwen_verification,
            ),
        ],
        aliases={"auto": alias or ["glm/glm-4.7", "qwen/qwen3.7-max"]},
    )


def _verification_error(
    *,
    status: int = 503,
    code: str = "captcha_failed",
    reason: str = "captcha",
    action: str = "browser_captcha",
    message: str = "captcha required",
) -> httpx.Response:
    return httpx.Response(
        status,
        json={
            "error": {
                "message": message,
                "type": "upstream_error",
                "code": code,
                "param": None,
                "verification_reason": reason,
                "verification_action": action,
            }
        },
    )


def _raw_glm_waf_error() -> httpx.Response:
    """A GLM WAF error without structured verification fields."""
    return httpx.Response(
        503,
        json={
            "error": {
                "message": "Just a moment",
                "type": "upstream_error",
                "code": "upstream_waf_blocked",
                "param": None,
            }
        },
    )


PAYLOAD = {
    "model": "auto",
    "messages": [{"role": "user", "content": "hello"}],
}


async def _wait_for_session(app: Any, *, provider: str = "glm", wait_seconds: float = 3.0):
    deadline = asyncio.get_running_loop().time() + wait_seconds
    while asyncio.get_running_loop().time() < deadline:
        sessions = await app.state.verification_broker.list_sessions(provider=provider)
        if sessions:
            return sessions[0]
        await asyncio.sleep(0.01)
    raise AssertionError("verification session was not created")


async def _admin_post(client: httpx.AsyncClient, path: str) -> httpx.Response:
    return await client.post(path, headers=ADMIN_HEADERS)


@pytest.mark.asyncio
async def test_hybrid_holds_and_resumes_after_manual_completion(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "glm.test":
            calls.append("glm")
            if calls.count("glm") == 1:
                return _verification_error()
            return completion(model="glm-4.7", content="after verification")
        calls.append("qwen")
        return completion(model="qwen3.7-max")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=2,
        verification_ttl_seconds=30,
    )
    async with gateway(settings, _config(), handler) as (app, client):
        pending = asyncio.create_task(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        )
        session = await _wait_for_session(app)
        assert session.status.value == "pending"
        assert app.state.runtimes["glm"].active_requests == 0

        prepared = await _admin_post(client, f"/admin/verifications/{session.id}/prepare")
        assert prepared.status_code == 200
        assert prepared.json()["provider"] == "glm"
        assert prepared.json()["action"] == "browser_captcha"
        completed = await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        assert completed.status_code == 200
        assert completed.json()["session"]["status"] == "completed"

        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "after verification"
        assert response.headers["x-freeproxy-provider"] == "glm"
        assert calls == ["glm", "glm"]
        assert app.state.runtimes["glm"].active_requests == 0
        assert app.state.runtimes["glm"].breaker.status()["open"] is False
        assert app.state.runtimes["glm"].breaker.status()["consecutive_failures"] == 0
        stats = app.state.metrics.snapshot()
        assert stats["verification_requests"] == 1
        assert stats["verification_sessions"] == 1
        assert stats["verification_completed"] == 1
        assert stats["verification_by_reason"] == {"captcha": 1}


@pytest.mark.asyncio
async def test_hold_timeout_returns_verification_required_and_keeps_session(auth_headers):
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _verification_error()

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=0.05,
        verification_ttl_seconds=30,
        verification_retry_after_seconds=7,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 503
        assert response.headers["retry-after"] == "7"
        assert response.headers["x-freeproxy-verification-reason"] == "captcha"
        assert response.headers["x-freeproxy-verification"].startswith("ver_")
        body = response.json()["error"]
        assert body["type"] == "verification_required"
        assert body["code"] == "captcha_required"
        assert body["provider"] == "glm"
        assert body["verification"]["id"].startswith("ver_")
        assert body["verification"]["status"] == "pending"
        assert body["verification"]["command"].startswith("uv run freeproxy-verify --session ")
        assert body["verification"]["instruction"]
        assert "/secrets/" not in response.text
        assert calls == 1
        assert app.state.runtimes["glm"].active_requests == 0
        assert app.state.runtimes["glm"].breaker.status()["consecutive_failures"] == 0
        sessions = await app.state.verification_broker.list_sessions()
        assert len(sessions) == 1 and sessions[0].status.value == "pending"
        assert app.state.metrics.snapshot()["verification_hold_timeouts"] == 1


@pytest.mark.asyncio
async def test_async_mode_returns_immediately_and_keeps_session(auth_headers):
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _verification_error(code="upstream_waf_blocked", reason="waf")

    settings = make_settings(
        verification_mode="async",
        verification_hold_seconds=60,
        verification_ttl_seconds=120,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "waf_challenge"
        assert calls == 1
        sessions = await app.state.verification_broker.list_sessions()
        assert len(sessions) == 1
        assert sessions[0].status.value == "pending"


@pytest.mark.asyncio
async def test_off_mode_preserves_legacy_alias_fallback(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "glm.test":
            return _verification_error()
        return completion(model="qwen3.7-max")

    settings = make_settings(verification_mode="off")
    async with gateway(settings, _config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 200
        assert response.headers["x-freeproxy-provider"] == "qwen"
        assert calls == ["glm.test", "qwen.test"]
        assert await app.state.verification_broker.list_sessions() == []
        assert app.state.metrics.snapshot()["verification_requests"] == 0


@pytest.mark.asyncio
async def test_non_parkable_signal_falls_back_to_next_alias_target(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "glm.test":
            return _verification_error(
                code="captcha_failed",
                reason="captcha",
                action="env_config",
            )
        return completion(model="qwen3.7-max")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=60,
        verification_ttl_seconds=120,
    )
    async with gateway(settings, _config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 200
        assert response.headers["x-freeproxy-provider"] == "qwen"
        assert calls == ["glm.test", "qwen.test"]
        assert app.state.runtimes["glm"].breaker.status()["consecutive_failures"] == 1
        assert app.state.metrics.providers["glm"].errors == 1
        assert await app.state.verification_broker.list_sessions() == []


@pytest.mark.asyncio
async def test_non_parkable_signal_without_next_target_raises(auth_headers):
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _verification_error(
            code="captcha_failed",
            reason="captcha",
            action="env_config",
        )

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=60,
        verification_ttl_seconds=120,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 503
        body = response.json()["error"]
        assert body["code"] == "captcha_required"
        assert body["verification"]["action"] == "env_config"
        assert body["verification"]["id"] is None
        assert (
            "автоматическое решение captcha не поддерживается"
            in body["verification"]["instruction"]
        )
        assert "captcha_verify_param" in body["verification"]["instruction"]
        assert "DeepSeek" in body["verification"]["instruction"]
        assert "automatic captcha solving is not supported" in body["hint"]
        assert "captcha_verify_param" in body["hint"]
        assert calls == 1
        assert await app.state.verification_broker.list_sessions() == []


@pytest.mark.asyncio
async def test_explicit_browser_login_still_creates_hitl_session(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return _verification_error(
            status=401,
            code="upstream_auth_error",
            reason="auth",
            action="browser_login",
            message="login required",
        )

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=0.05,
        verification_ttl_seconds=30,
    )
    async with gateway(
        settings,
        _config(qwen_verification=True, alias=["qwen/qwen3.7-max"]),
        handler,
    ) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 503
        body = response.json()["error"]
        assert body["code"] == "auth_required"
        assert body["verification"]["action"] == "browser_login"
        assert body["verification"]["id"].startswith("ver_")
        sessions = await app.state.verification_broker.list_sessions()
        assert len(sessions) == 1
        assert sessions[0].provider == "qwen"
        assert sessions[0].action.value == "browser_login"


@pytest.mark.asyncio
async def test_glm_waf_is_non_parkable_and_falls_back(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "glm.test":
            return _raw_glm_waf_error()
        return completion(model="qwen3.7-max", content="qwen answer")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
    )
    async with gateway(settings, _config(), handler) as (app, client):
        response = await asyncio.wait_for(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers),
            timeout=5,
        )
        assert response.status_code == 200
        assert response.headers["x-freeproxy-provider"] == "qwen"
        assert calls == ["glm.test", "qwen.test"]
        assert await app.state.verification_broker.list_sessions() == []
        assert app.state.runtimes["glm"].breaker.status()["last_status"] == 503


@pytest.mark.asyncio
async def test_glm_waf_without_next_target_returns_none(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return _raw_glm_waf_error()

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        response = await asyncio.wait_for(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers),
            timeout=5,
        )
        assert response.status_code == 503
        body = response.json()["error"]
        assert body["code"] == "waf_challenge"
        assert body["verification"]["action"] == "none"
        assert body["verification"]["id"] is None
        assert body["verification"]["command"] is None
        assert "WAF" in body["hint"]
        assert await app.state.verification_broker.list_sessions() == []


@pytest.mark.asyncio
async def test_fallback_on_timeout_continues_alias_and_keeps_session(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "glm.test":
            return _verification_error()
        return completion(model="qwen3.7-max")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=0.05,
        verification_ttl_seconds=30,
        verification_fallback_on_timeout=True,
    )
    async with gateway(settings, _config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 200
        assert response.headers["x-freeproxy-provider"] == "qwen"
        assert calls == ["glm.test", "qwen.test"]
        sessions = await app.state.verification_broker.list_sessions()
        assert len(sessions) == 1
        assert sessions[0].status.value == "pending"


@pytest.mark.asyncio
async def test_fallback_timeout_on_last_target_keeps_verification_id(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return _verification_error()

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=0.05,
        verification_ttl_seconds=30,
        verification_fallback_on_timeout=True,
        global_max_concurrency=1,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 503
        error = response.json()["error"]
        assert error["type"] == "verification_required"
        assert error["verification"]["id"].startswith("ver_")
        assert error["verification"]["status"] == "pending"
        assert "no attempts" not in error["message"]
        sessions = await app.state.verification_broker.list_sessions()
        assert len(sessions) == 1
        assert sessions[0].status.value == "pending"
        assert app.state.proxy._global_semaphore._value == 1
        assert app.state.proxy._parked_by_client == {}
        assert app.state.client_limiter._active == {}


@pytest.mark.asyncio
async def test_max_attempts_returns_failed_session(auth_headers):
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _verification_error()

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=2,
        verification_ttl_seconds=30,
        verification_max_attempts=1,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending = asyncio.create_task(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        )
        session = await _wait_for_session(app)
        await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 503
        assert response.json()["error"]["verification"]["status"] == "failed"
        assert calls == 2
        assert app.state.metrics.snapshot()["verification_failed"] == 1


@pytest.mark.asyncio
async def test_global_slot_is_released_while_waiting(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "glm.test":
            if calls.count("glm.test") == 1:
                return _verification_error()
            return completion(model="glm-4.7")
        return completion(model="qwen3.7-max")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=2,
        verification_ttl_seconds=30,
        global_max_concurrency=1,
    )
    async with gateway(settings, _config(), handler) as (app, client):
        pending = asyncio.create_task(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        )
        session = await _wait_for_session(app)
        assert app.state.runtimes["glm"].active_requests == 0

        # The held request must not keep the only global concurrency slot.
        other = await asyncio.wait_for(
            client.post(
                "/v1/chat/completions",
                json={**PAYLOAD, "model": "qwen/qwen3.7-max"},
                headers=auth_headers,
            ),
            timeout=3,
        )
        assert other.status_code == 200
        assert other.headers["x-freeproxy-provider"] == "qwen"

        await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 200
        assert calls.count("glm.test") == 2


@pytest.mark.asyncio
async def test_client_cancel_releases_slots_and_keeps_session_pending(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return _verification_error()

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=5,
        verification_ttl_seconds=30,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending = asyncio.create_task(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        )
        session = await _wait_for_session(app)
        pending.cancel()
        with suppress(asyncio.CancelledError):
            await pending
        await asyncio.sleep(0.05)
        assert app.state.runtimes["glm"].active_requests == 0
        live = await app.state.verification_broker.get(session.id)
        assert live.waiters == 0
        assert live.status.value == "pending"


@pytest.mark.asyncio
async def test_streaming_retry_after_verification(auth_headers):
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _verification_error()
        return sse_response()

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=2,
        verification_ttl_seconds=30,
    )
    payload = {**PAYLOAD, "stream": True}
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        request = client.build_request(
            "POST", "/v1/chat/completions", json=payload, headers=auth_headers
        )
        send_task = asyncio.create_task(client.send(request, stream=True))
        session = await _wait_for_session(app)
        assert app.state.runtimes["glm"].active_requests == 0
        await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        response = await asyncio.wait_for(send_task, timeout=5)
        try:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            body = b"".join([chunk async for chunk in response.aiter_bytes()])
            assert b"[DONE]" in body
        finally:
            await response.aclose()
        assert calls == 2
        assert app.state.runtimes["glm"].active_requests == 0


@pytest.mark.asyncio
async def test_api_key_is_not_forwarded_to_native_upstream(auth_headers):
    seen_headers: list[dict[str, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        return completion(model="glm-4.7")

    async with gateway(make_settings(), _config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 200
        assert seen_headers
        lowered = {key.lower() for key in seen_headers[0]}
        assert "x-api-key" not in lowered
        assert seen_headers[0].get("authorization") == "Bearer glm-upstream-key"
        assert "test-key-0123456789abcdef" not in json.dumps(seen_headers[0])


@pytest.mark.asyncio
async def test_giga_auth_error_has_no_hitl_session(auth_headers):
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _verification_error(
            status=401,
            code="upstream_auth_error",
            reason="auth",
            action="env_config",
            message="GigaChat OAuth failed",
        )

    config = ProxyConfig(
        providers=[
            make_provider(
                "giga",
                base_url="http://giga.test/v1",
                prefix="giga",
                models=["GigaChat-3-Ultra"],
                default_model="GigaChat-3-Ultra",
                api_key="giga-upstream-key",
                verification=False,
            )
        ],
        aliases={"auto": ["giga/GigaChat-3-Ultra"]},
    )
    async with gateway(make_settings(), config, handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 503
        body = response.json()["error"]
        assert body["code"] == "auth_required"
        assert body["verification"]["action"] == "env_config"
        assert body["verification"]["id"] is None
        assert body["verification"]["command"] is None
        assert "GIGA_AUTH_KEY" in body["hint"]
        assert calls == 1
        assert await app.state.verification_broker.list_sessions() == []


async def _wait_for_status(
    app: Any,
    session_id: str,
    status: str,
    *,
    attempts: int | None = None,
    wait_seconds: float = 3.0,
):
    deadline = asyncio.get_running_loop().time() + wait_seconds
    while asyncio.get_running_loop().time() < deadline:
        session = await app.state.verification_broker.get(session_id)
        if session.status.value == status and (attempts is None or session.attempts == attempts):
            return session
        await asyncio.sleep(0.01)
    current = await app.state.verification_broker.get(session_id)
    raise AssertionError(
        f"session {session_id} stayed {current.status.value}#{current.attempts}, "
        f"expected {status}#{attempts}"
    )


class BlockingErrorStream(httpx.AsyncByteStream):
    def __init__(self, started: asyncio.Event, gate: asyncio.Event) -> None:
        self.started = started
        self.gate = gate

    async def __aiter__(self):
        self.started.set()
        await self.gate.wait()
        yield b""


@pytest.mark.asyncio
async def test_max_attempts_returns_slots_and_allows_next_request(auth_headers):
    requests = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        if requests <= 4:
            return _verification_error()
        return completion(model="glm-4.7", content="recovered")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=2,
        verification_ttl_seconds=30,
        verification_max_attempts=3,
        global_max_concurrency=1,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending = asyncio.create_task(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        )
        session = await _wait_for_session(app)
        for attempt in (2, 3):
            completed = await _admin_post(client, f"/admin/verifications/{session.id}/complete")
            assert completed.status_code == 200
            await _wait_for_status(app, session.id, "pending", attempts=attempt)

        completed = await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        assert completed.status_code == 200
        failed = await _wait_for_status(app, session.id, "failed", attempts=3)
        assert failed.last_error == "max_attempts_exceeded"

        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 503
        assert response.json()["error"]["verification"]["status"] == "failed"
        assert app.state.runtimes["glm"].active_requests == 0
        assert app.state.proxy._global_semaphore._value == 1

        recovered = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert recovered.status_code == 200
        assert recovered.json()["choices"][0]["message"]["content"] == "recovered"
        assert app.state.runtimes["glm"].active_requests == 0
        assert app.state.proxy._global_semaphore._value == 1


@pytest.mark.asyncio
async def test_cancel_during_retry_send_releases_slots(auth_headers):
    retry_started = asyncio.Event()
    release_handler = asyncio.Event()
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _verification_error()
        retry_started.set()
        await release_handler.wait()
        return completion(model="glm-4.7")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=2,
        verification_ttl_seconds=30,
        global_max_concurrency=1,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending = asyncio.create_task(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        )
        session = await _wait_for_session(app)
        await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        await asyncio.wait_for(retry_started.wait(), timeout=3)
        pending.cancel()
        with suppress(asyncio.CancelledError):
            await pending
        release_handler.set()
        await asyncio.sleep(0.05)
        assert app.state.runtimes["glm"].active_requests == 0
        assert app.state.proxy._global_semaphore._value == 1


@pytest.mark.asyncio
async def test_cancel_during_retry_error_read_releases_slots(auth_headers):
    read_started = asyncio.Event()
    release_reader = asyncio.Event()
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _verification_error()
        return httpx.Response(
            503,
            stream=BlockingErrorStream(read_started, release_reader),
        )

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=2,
        verification_ttl_seconds=30,
        global_max_concurrency=1,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending = asyncio.create_task(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        )
        session = await _wait_for_session(app)
        await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        await asyncio.wait_for(read_started.wait(), timeout=3)
        pending.cancel()
        with suppress(asyncio.CancelledError):
            await pending
        release_reader.set()
        await asyncio.sleep(0.05)
        assert app.state.runtimes["glm"].active_requests == 0
        assert app.state.proxy._global_semaphore._value == 1


@pytest.mark.asyncio
async def test_fallback_timeout_reacquires_global_slot_for_json(auth_headers):
    observed: list[int] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "glm.test":
            return _verification_error()
        observed.append(app.state.proxy._global_semaphore._value)
        return completion(model="qwen3.7-max", content="qwen answer")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=0.05,
        verification_ttl_seconds=30,
        verification_fallback_on_timeout=True,
        global_max_concurrency=1,
    )
    async with gateway(settings, _config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 200
        assert response.headers["x-freeproxy-provider"] == "qwen"
        assert observed == [0]
        assert app.state.proxy._global_semaphore._value == 1


@pytest.mark.asyncio
async def test_fallback_timeout_streaming_releases_global_once(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "glm.test":
            return _verification_error()
        return sse_response()

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=0.05,
        verification_ttl_seconds=30,
        verification_fallback_on_timeout=True,
        global_max_concurrency=1,
    )
    payload = {**PAYLOAD, "stream": True}
    async with gateway(settings, _config(), handler) as (app, client):
        async with client.stream(
            "POST", "/v1/chat/completions", json=payload, headers=auth_headers
        ) as response:
            assert response.status_code == 200
            assert response.headers["x-freeproxy-provider"] == "qwen"
            body = b"".join([chunk async for chunk in response.aiter_bytes()])
        assert b"[DONE]" in body
        assert app.state.proxy._global_semaphore._value == 1


@pytest.mark.asyncio
async def test_no_fallback_timeout_restores_global_slot(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return _verification_error()

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=0.05,
        verification_ttl_seconds=30,
        verification_fallback_on_timeout=False,
        global_max_concurrency=1,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 503
        assert app.state.proxy._global_semaphore._value == 1
        assert app.state.runtimes["glm"].active_requests == 0


async def _wait_for_waiters(app: Any, session_id: str, count: int, wait_seconds: float = 3.0):
    deadline = asyncio.get_running_loop().time() + wait_seconds
    while asyncio.get_running_loop().time() < deadline:
        session = await app.state.verification_broker.get(session_id)
        if session.waiters >= count:
            return session
        await asyncio.sleep(0.01)
    raise AssertionError(f"session {session_id} did not reach {count} waiters")


def _client_id_for_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _client_id_for_test_key() -> str:
    return _client_id_for_token("test-key-0123456789abcdef")


@pytest.mark.asyncio
async def test_client_concurrency_is_released_during_hold(auth_headers):
    active_seen: list[int] = []
    calls = 0
    recovered = False

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        active_seen.append(sum(app.state.client_limiter._active.values()))
        if not recovered:
            return _verification_error()
        return completion(model="glm-4.7", content="ok")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=5,
        verification_ttl_seconds=30,
        client_max_concurrency=1,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        first = asyncio.create_task(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        )
        session = await _wait_for_session(app)
        await _wait_for_waiters(app, session.id, 1)

        second = asyncio.create_task(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        )
        await _wait_for_waiters(app, session.id, 2)
        assert app.state.client_limiter._active == {}

        recovered = True
        await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        responses = await asyncio.wait_for(asyncio.gather(first, second), timeout=5)
        assert {response.status_code for response in responses} <= {200, 429}
        assert any(response.status_code == 200 for response in responses)
        assert max(active_seen) <= 1
        assert app.state.client_limiter._active == {}

        third = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert third.status_code == 200
        assert app.state.client_limiter._active == {}


@pytest.mark.asyncio
async def test_client_concurrency_reacquire_failure_returns_429(auth_headers):
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _verification_error()
        return completion(model="glm-4.7", content="after release")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=5,
        verification_ttl_seconds=30,
        client_max_concurrency=1,
        global_max_concurrency=1,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending = asyncio.create_task(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        )
        session = await _wait_for_session(app)
        await _wait_for_waiters(app, session.id, 1)

        client_id = _client_id_for_test_key()
        app.state.client_limiter.acquire_concurrency(client_id)
        try:
            await _admin_post(client, f"/admin/verifications/{session.id}/complete")
            response = await asyncio.wait_for(pending, timeout=5)
            assert response.status_code == 429
            assert response.headers["x-ratelimit-scope"] == "client_concurrency"
            assert app.state.metrics.client_rate_limited == 1
        finally:
            app.state.client_limiter.release_concurrency(client_id)

        assert app.state.client_limiter._active == {}
        retry = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert retry.status_code == 200
        assert app.state.client_limiter._active == {}


@pytest.mark.asyncio
async def test_client_cancel_during_hold_leaves_no_client_slot(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return _verification_error()

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=5,
        verification_ttl_seconds=30,
        client_max_concurrency=1,
        global_max_concurrency=1,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending = asyncio.create_task(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        )
        session = await _wait_for_session(app)
        await _wait_for_waiters(app, session.id, 1)
        pending.cancel()
        with suppress(asyncio.CancelledError):
            await pending
        await asyncio.sleep(0.05)
        assert app.state.client_limiter._active == {}
        assert app.state.proxy._global_semaphore._value == 1
        await app.state.verification_broker.cancel(session.id)


@pytest.mark.asyncio
async def test_parked_verification_cap_rejects_with_provider_busy(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return _verification_error()

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=10,
        verification_ttl_seconds=60,
        verification_max_parked_per_client=1,
        verification_retry_after_seconds=7,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending = asyncio.create_task(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        )
        session = await _wait_for_session(app)
        await _wait_for_waiters(app, session.id, 1)

        proxy = app.state.proxy
        client_id = _client_id_for_test_key()
        assert proxy._parked_by_client == {client_id: 1}

        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 503
        assert response.headers["retry-after"] == "7"
        assert response.json()["error"]["code"] == "provider_busy"
        sessions = await app.state.verification_broker.list_sessions()
        assert len(sessions) == 1
        assert proxy._parked_by_client == {client_id: 1}

        pending.cancel()
        with suppress(asyncio.CancelledError):
            await pending
        await asyncio.sleep(0.05)
        assert proxy._parked_by_client == {}


@pytest.mark.asyncio
async def test_parked_counter_clears_after_completed_hold(auth_headers):
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _verification_error()
        return completion(model="glm-4.7", content="after verification")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=2,
        verification_ttl_seconds=30,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending, session = await _start_verification_request(app, client, auth_headers)
        proxy = app.state.proxy
        assert proxy._parked_by_client == {_client_id_for_test_key(): 1}

        await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 200
        assert proxy._parked_by_client == {}


@pytest.mark.asyncio
async def test_parked_counter_clears_after_hold_timeout(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return _verification_error()

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=0.05,
        verification_ttl_seconds=30,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 503
        assert response.json()["error"]["type"] == "verification_required"
        assert app.state.proxy._parked_by_client == {}


@pytest.mark.asyncio
async def test_parked_counter_clears_after_client_cancel(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return _verification_error()

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=5,
        verification_ttl_seconds=30,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending, session = await _start_verification_request(app, client, auth_headers)
        await _wait_for_waiters(app, session.id, 1)
        proxy = app.state.proxy
        assert proxy._parked_by_client == {_client_id_for_test_key(): 1}

        pending.cancel()
        with suppress(asyncio.CancelledError):
            await pending
        await asyncio.sleep(0.05)
        assert proxy._parked_by_client == {}
        await app.state.verification_broker.cancel(session.id)


@pytest.mark.asyncio
async def test_parked_counter_clears_on_timeout_fallback(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "glm.test":
            return _verification_error()
        return completion(model="qwen3.7-max", content="qwen answer")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=0.05,
        verification_ttl_seconds=30,
        verification_fallback_on_timeout=True,
    )
    async with gateway(settings, _config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 200
        assert response.headers["x-freeproxy-provider"] == "qwen"
        assert app.state.proxy._parked_by_client == {}


@pytest.mark.asyncio
async def test_async_verification_mode_does_not_count_parked(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return _verification_error()

    settings = make_settings(
        verification_mode="async",
        verification_hold_seconds=60,
        verification_ttl_seconds=120,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 503
        assert app.state.proxy._parked_by_client == {}
        sessions = await app.state.verification_broker.list_sessions()
        assert len(sessions) == 1


@pytest.mark.asyncio
async def test_parked_cap_two_admits_two_and_rejects_third(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return _verification_error()

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=10,
        verification_ttl_seconds=60,
        verification_max_parked_per_client=2,
        verification_retry_after_seconds=7,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        first = asyncio.create_task(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        )
        session = await _wait_for_session(app)
        await _wait_for_waiters(app, session.id, 1)

        second = asyncio.create_task(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        )
        await _wait_for_waiters(app, session.id, 2)

        proxy = app.state.proxy
        client_id = _client_id_for_test_key()
        assert proxy._parked_by_client == {client_id: 2}

        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 503
        assert response.headers["retry-after"] == "7"
        body = response.json()["error"]
        assert body["code"] == "provider_busy"
        assert "parked verification requests" in body["message"]
        assert "FP_VERIFICATION_MAX_PARKED_PER_CLIENT" in body["message"]
        assert proxy._parked_by_client == {client_id: 2}
        assert app.state.metrics.snapshot()["verification_requests"] == 2

        for pending in (first, second):
            pending.cancel()
            with suppress(asyncio.CancelledError):
                await pending
        await asyncio.sleep(0.05)
        assert proxy._parked_by_client == {}


@pytest.mark.asyncio
async def test_parked_cap_is_per_client_api_key():
    first_headers = {"Authorization": "Bearer test-key-0123456789abcdef"}
    second_token = "second-key-0123456789abcdef"
    second_headers = {"Authorization": f"Bearer {second_token}"}

    async def handler(request: httpx.Request) -> httpx.Response:
        return _verification_error()

    settings = make_settings(
        api_keys=f"test-key-0123456789abcdef,{second_token}",
        verification_mode="hybrid",
        verification_hold_seconds=10,
        verification_ttl_seconds=60,
        verification_max_parked_per_client=1,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        first = asyncio.create_task(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=first_headers)
        )
        session = await _wait_for_session(app)
        await _wait_for_waiters(app, session.id, 1)

        second = asyncio.create_task(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=second_headers)
        )
        await _wait_for_waiters(app, session.id, 2)

        proxy = app.state.proxy
        first_id = _client_id_for_token("test-key-0123456789abcdef")
        second_id = _client_id_for_token(second_token)
        assert proxy._parked_by_client == {first_id: 1, second_id: 1}

        first_response = await client.post(
            "/v1/chat/completions", json=PAYLOAD, headers=first_headers
        )
        second_response = await client.post(
            "/v1/chat/completions", json=PAYLOAD, headers=second_headers
        )
        assert first_response.status_code == 503
        assert second_response.status_code == 503
        assert proxy._parked_by_client == {first_id: 1, second_id: 1}
        assert app.state.metrics.snapshot()["verification_requests"] == 2

        for pending in (first, second):
            pending.cancel()
            with suppress(asyncio.CancelledError):
                await pending
        await asyncio.sleep(0.05)
        assert proxy._parked_by_client == {}


@pytest.mark.asyncio
async def test_parked_counter_clears_when_broker_request_raises(auth_headers, monkeypatch):
    async def handler(request: httpx.Request) -> httpx.Response:
        return _verification_error()

    async def boom(**kwargs: Any) -> Any:
        raise RuntimeError("broker exploded")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=10,
        verification_ttl_seconds=60,
        verification_max_parked_per_client=2,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        monkeypatch.setattr(app.state.verification_broker, "request", boom)
        with pytest.raises(RuntimeError, match="broker exploded"):
            await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert app.state.proxy._parked_by_client == {}


@pytest.mark.asyncio
async def test_repeated_verification_signal_keeps_one_parked_slot(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return _verification_error()

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=10,
        verification_ttl_seconds=60,
        verification_max_attempts=3,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending, session = await _start_verification_request(app, client, auth_headers)
        proxy = app.state.proxy
        client_id = _client_id_for_test_key()
        assert proxy._parked_by_client == {client_id: 1}

        for attempt in (2, 3):
            completed = await _admin_post(client, f"/admin/verifications/{session.id}/complete")
            assert completed.status_code == 200
            session = await _wait_for_status(app, session.id, "pending", attempts=attempt)
            assert proxy._parked_by_client == {client_id: 1}

        completed = await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        assert completed.status_code == 200
        await _wait_for_status(app, session.id, "failed", attempts=3)
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 503
        assert proxy._parked_by_client == {}


@pytest.mark.asyncio
async def test_retry_non_parkable_signal_does_not_open_second_session(auth_headers):
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _verification_error()
        return _verification_error(
            status=403,
            code="upstream_waf_blocked",
            reason="waf_ip",
            action="wait",
            message="IP blocked",
        )

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=10,
        verification_ttl_seconds=60,
        verification_max_attempts=3,
        global_max_concurrency=1,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending, session = await _start_verification_request(app, client, auth_headers)
        proxy = app.state.proxy
        client_id = _client_id_for_test_key()
        assert proxy._parked_by_client == {client_id: 1}
        stats = app.state.metrics.snapshot()
        assert stats["verification_requests"] == 1
        assert stats["verification_sessions"] == 1

        completed = await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        assert completed.status_code == 200

        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 503
        error = response.json()["error"]
        assert error["type"] == "verification_required"
        assert error["verification"]["id"] is None
        assert error["verification"]["reason"] == "waf_ip"
        assert error["verification"]["status"] == "failed"

        # The retried non-parkable signal must not create a session or bump the
        # attempt counter of the completed one.
        sessions = await app.state.verification_broker.list_sessions()
        assert [item.id for item in sessions] == [session.id]
        assert sessions[0].attempts == 1
        stats = app.state.metrics.snapshot()
        assert stats["verification_requests"] == 1
        assert stats["verification_sessions"] == 1

        assert calls == 2
        assert app.state.runtimes["glm"].active_requests == 0
        assert proxy._global_semaphore._value == 1
        assert proxy._parked_by_client == {}


def _native_qwen_config() -> ProxyConfig:
    return ProxyConfig(
        providers=[
            ProviderConfig(
                id="qwen",
                name="Qwen",
                base_url="http://qwen.native",
                auth_mode="none",
                auth_required=False,
                native="qwen",
                prefix="qwen",
                models=["qwen3.7-max"],
                default_model="qwen3.7-max",
                models_path="/v1/models",
                chat_path="/v1/chat/completions",
                max_rpm=100,
                max_concurrency=1,
                timeout_seconds=30,
                verification=True,
            )
        ],
        aliases={"auto": ["qwen/qwen3.7-max"]},
    )


def _native_arena_config(model: str) -> ProxyConfig:
    return ProxyConfig(
        providers=[
            ProviderConfig(
                id="arena",
                name="Arena",
                base_url="http://arena.native",
                auth_mode="none",
                auth_required=False,
                native="arena",
                prefix="arena",
                models=[model],
                default_model=model,
                models_path="/v1/models",
                chat_path="/v1/chat/completions",
                max_rpm=100,
                max_concurrency=1,
                timeout_seconds=30,
                verification=True,
            )
        ],
        aliases={"auto": [f"arena/{model}"]},
    )


@pytest.mark.asyncio
async def test_paused_qwen_attaches_without_opening_breaker(tmp_path, auth_headers):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("qwen", {"token": "qwen-token"})
    transport = QwenBrowserTransport(store.path)
    transport._verification_paused = True

    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("non-native transport must not be called")

    settings = make_settings(
        auth_store_path=store.path,
        verification_mode="async",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
        global_max_concurrency=1,
    )
    async with gateway(
        settings,
        _native_qwen_config(),
        handler,
        native_transports={"qwen": transport},
    ) as (app, client):
        sessions = []
        for _ in range(3):
            response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
            assert response.status_code == 503
            body = response.json()["error"]
            assert body["type"] == "verification_required"
            assert body["verification"]["action"] == "browser_captcha"
            sessions.append(body["verification"]["id"])

        assert len(set(sessions)) == 1
        session = await app.state.verification_broker.get(sessions[0])
        assert session.reason.value == "waf"
        assert session.attempts == 1
        runtime = app.state.runtimes["qwen"]
        assert runtime.active_requests == 0
        assert runtime.breaker.status()["consecutive_failures"] == 0
        assert runtime.breaker.status()["open"] is False
        assert app.state.metrics.providers["qwen"].errors == 0
        assert app.state.metrics.snapshot()["verification_requests"] == 3
        assert app.state.metrics.snapshot()["verification_sessions"] == 1
        assert app.state.proxy._global_semaphore._value == 1


@pytest.mark.asyncio
async def test_paused_arena_attaches_without_opening_breaker(tmp_path, auth_headers):
    model = "00000000-0000-7000-8000-000000000000"
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert(
        "arena",
        {
            "token": "",
            "cookies": [
                {"name": "arena-auth-prod-v1.0", "value": "a", "domain": ".arena.ai", "path": "/"},
                {"name": "arena-auth-prod-v1.1", "value": "b", "domain": ".arena.ai", "path": "/"},
            ],
        },
    )
    transport = ArenaBrowserTransport(store.path)
    transport._verification_paused = True

    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("non-native transport must not be called")

    settings = make_settings(
        auth_store_path=store.path,
        verification_mode="async",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
        global_max_concurrency=1,
    )
    payload = {"model": "auto", "messages": [{"role": "user", "content": "hello"}]}
    async with gateway(
        settings,
        _native_arena_config(model),
        handler,
        native_transports={"arena": transport},
    ) as (app, client):
        sessions = []
        for _ in range(3):
            response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
            assert response.status_code == 503
            sessions.append(response.json()["error"]["verification"]["id"])

        assert len(set(sessions)) == 1
        runtime = app.state.runtimes["arena"]
        assert runtime.active_requests == 0
        assert runtime.breaker.status()["consecutive_failures"] == 0
        assert app.state.metrics.providers["arena"].errors == 0
        assert app.state.proxy._global_semaphore._value == 1


async def _start_verification_request(app, client, auth_headers, provider="glm"):
    pending = asyncio.create_task(
        client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
    )
    session = await _wait_for_session(app, provider=provider)
    return pending, session


@pytest.mark.asyncio
async def test_retry_provider_rate_limit_restores_slots(auth_headers, monkeypatch):
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _verification_error()
        return completion(model="glm-4.7")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=2,
        verification_ttl_seconds=30,
        global_max_concurrency=1,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending, session = await _start_verification_request(app, client, auth_headers)

        async def fail_acquire():
            raise RateLimitExceeded(
                "provider rpm exhausted",
                retry_after=9,
                scope="provider:glm",
                provider="glm",
            )

        monkeypatch.setattr(app.state.runtimes["glm"], "acquire", fail_acquire)
        await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 429
        assert response.headers["retry-after"] == "9"
        assert response.json()["error"]["code"] == "rate_limit_exceeded"
        assert app.state.runtimes["glm"].active_requests == 0
        assert app.state.proxy._global_semaphore._value == 1
        assert app.state.client_limiter._active == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("factory", "code"),
    [
        (lambda: ProviderBusy("glm", retry_after=3), "provider_busy"),
        (
            lambda: ProviderUnavailable("provider down", provider="glm", retry_after=4),
            "provider_unavailable",
        ),
    ],
)
async def test_retry_provider_unavailable_restores_global_slot(
    auth_headers, monkeypatch, factory, code
):
    seen = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen
        seen += 1
        if seen == 1:
            return _verification_error()
        return completion(model="glm-4.7")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=2,
        verification_ttl_seconds=30,
        global_max_concurrency=1,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending, session = await _start_verification_request(app, client, auth_headers)

        async def fail_acquire():
            raise factory()

        monkeypatch.setattr(app.state.runtimes["glm"], "acquire", fail_acquire)
        await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == code
        assert app.state.runtimes["glm"].active_requests == 0
        assert app.state.proxy._global_semaphore._value == 1
        assert app.state.client_limiter._active == {}


@pytest.mark.asyncio
async def test_retry_gateway_busy_restores_global_slot(auth_headers):
    seen = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen
        seen += 1
        if seen == 1:
            return _verification_error()
        return completion(model="glm-4.7")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=2,
        verification_ttl_seconds=30,
        global_max_concurrency=1,
        global_queue_timeout_seconds=0.05,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending, session = await _start_verification_request(app, client, auth_headers)
        semaphore = app.state.proxy._global_semaphore
        await semaphore.acquire()  # occupy the only global slot
        try:
            await _admin_post(client, f"/admin/verifications/{session.id}/complete")
            response = await asyncio.wait_for(pending, timeout=5)
        finally:
            semaphore.release()
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "gateway_busy"
        assert app.state.runtimes["glm"].active_requests == 0
        assert semaphore._value == 1
        assert app.state.client_limiter._active == {}


@pytest.mark.asyncio
async def test_retry_success_response_exception_cleans_slots(auth_headers, monkeypatch):
    seen = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen
        seen += 1
        if seen == 1:
            return _verification_error()
        return completion(model="glm-4.7")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=2,
        verification_ttl_seconds=30,
        global_max_concurrency=1,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending, session = await _start_verification_request(app, client, auth_headers)

        async def boom(*args, **kwargs):
            raise RuntimeError("boom in success response")

        monkeypatch.setattr(app.state.proxy, "_success_response", boom)
        await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        with pytest.raises(RuntimeError, match="boom in success response"):
            await asyncio.wait_for(pending, timeout=5)
        assert app.state.runtimes["glm"].active_requests == 0
        assert app.state.proxy._global_semaphore._value == 1
        assert app.state.client_limiter._active == {}


@pytest.mark.asyncio
async def test_paused_hybrid_cancel_and_expire(tmp_path, auth_headers):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("qwen", {"token": "qwen-token"})
    transport = QwenBrowserTransport(store.path)
    transport._verification_paused = True

    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("non-native transport must not be called")

    settings = make_settings(
        auth_store_path=store.path,
        verification_mode="hybrid",
        verification_hold_seconds=5,
        verification_ttl_seconds=60,
        global_max_concurrency=1,
    )
    async with gateway(
        settings,
        _native_qwen_config(),
        handler,
        native_transports={"qwen": transport},
    ) as (app, client):
        pending, session = await _start_verification_request(
            app, client, auth_headers, provider="qwen"
        )
        await _admin_post(client, f"/admin/verifications/{session.id}/cancel")
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 503
        assert response.json()["error"]["verification"]["status"] == "cancelled"
        assert app.state.runtimes["qwen"].active_requests == 0
        assert app.state.proxy._global_semaphore._value == 1
        assert app.state.client_limiter._active == {}


@pytest.mark.asyncio
async def test_paused_hybrid_expire_wakes_waiter(tmp_path, auth_headers):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("qwen", {"token": "qwen-token"})
    transport = QwenBrowserTransport(store.path)
    transport._verification_paused = True

    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("non-native transport must not be called")

    settings = make_settings(
        auth_store_path=store.path,
        verification_mode="hybrid",
        verification_hold_seconds=5,
        verification_ttl_seconds=60,
        global_max_concurrency=1,
    )
    async with gateway(
        settings,
        _native_qwen_config(),
        handler,
        native_transports={"qwen": transport},
    ) as (app, client):
        pending, session = await _start_verification_request(
            app, client, auth_headers, provider="qwen"
        )
        await app.state.verification_broker.expire(session.id)
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 503
        assert response.json()["error"]["verification"]["status"] == "expired"
        assert app.state.runtimes["qwen"].active_requests == 0
        assert app.state.proxy._global_semaphore._value == 1
        assert app.state.client_limiter._active == {}


class DisconnectSSE(httpx.AsyncByteStream):
    def __init__(self, started: asyncio.Event, gate: asyncio.Event) -> None:
        self.started = started
        self.gate = gate

    async def __aiter__(self):
        self.started.set()
        yield b'data: {"choices":[{"index":0,"delta":{"content":"first"}}]}\n\n'
        await self.gate.wait()
        yield b"data: [DONE]\n\n"


@pytest.mark.asyncio
async def test_fallback_sse_client_disconnect_releases_slots(auth_headers):
    started = asyncio.Event()
    gate = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "glm.test":
            return _verification_error()
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=DisconnectSSE(started, gate),
        )

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=0.05,
        verification_ttl_seconds=30,
        verification_fallback_on_timeout=True,
        global_max_concurrency=1,
    )
    payload = {**PAYLOAD, "stream": True}
    async with gateway(settings, _config(), handler) as (app, client):
        request = client.build_request(
            "POST", "/v1/chat/completions", json=payload, headers=auth_headers
        )
        send_task = asyncio.create_task(client.send(request, stream=True))
        await asyncio.wait_for(started.wait(), timeout=3)
        send_task.cancel()
        with suppress(asyncio.CancelledError):
            await send_task
        gate.set()
        await asyncio.sleep(0.05)
        assert app.state.runtimes["qwen"].active_requests == 0
        assert app.state.proxy._global_semaphore._value == 1
        assert app.state.client_limiter._active == {}


@pytest.mark.asyncio
async def test_paused_after_complete_does_not_restart_round(tmp_path, auth_headers, monkeypatch):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("qwen", {"token": "qwen-token"})
    transport = QwenBrowserTransport(store.path)
    transport._verification_paused = True

    async def keep_paused() -> None:
        transport._verification_paused = True

    monkeypatch.setattr(transport, "resume_profile", keep_paused)

    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("non-native transport must not be called")

    settings = make_settings(
        auth_store_path=store.path,
        verification_mode="hybrid",
        verification_hold_seconds=5,
        verification_ttl_seconds=60,
        global_max_concurrency=1,
    )
    async with gateway(
        settings,
        _native_qwen_config(),
        handler,
        native_transports={"qwen": transport},
    ) as (app, client):
        pending, session = await _start_verification_request(
            app, client, auth_headers, provider="qwen"
        )
        await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 503

        # complete() resumes the profile; simulate a late request that still
        # observes the paused flag before the next real request.
        transport._verification_paused = True
        late = await asyncio.wait_for(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers),
            timeout=5,
        )
        assert late.status_code == 503
        assert late.json()["error"]["verification"]["status"] == "completed"
        current = await app.state.verification_broker.get(session.id)
        assert current.status.value == "completed"
        assert current.attempts == 1
        assert app.state.runtimes["qwen"].active_requests == 0
        assert app.state.proxy._global_semaphore._value == 1
        assert app.state.runtimes["qwen"].status()["verification"]["pending"] is False


@pytest.mark.asyncio
async def test_verify_retry_429_returns_rate_limit_not_503(auth_headers):
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _verification_error()
        return httpx.Response(
            429,
            json={"error": {"message": "slow down", "code": "rate_limited"}},
            headers={"Retry-After": "7"},
        )

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=2,
        verification_ttl_seconds=30,
        global_max_concurrency=1,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending, session = await _start_verification_request(app, client, auth_headers)
        await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 429
        assert response.headers["retry-after"] == "7"
        assert response.json()["error"]["code"] == "rate_limit_exceeded"
        assert app.state.runtimes["glm"].active_requests == 0
        assert app.state.proxy._global_semaphore._value == 1
        assert app.state.client_limiter._active == {}


@pytest.mark.asyncio
async def test_verification_retry_restores_global_bookkeeping(auth_headers):
    retry_started = asyncio.Event()
    release_retry = asyncio.Event()
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _verification_error()
        retry_started.set()
        await release_retry.wait()
        return completion(model="glm-4.7", content="after verification")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=2,
        verification_ttl_seconds=30,
        global_max_concurrency=2,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending, session = await _start_verification_request(app, client, auth_headers)
        await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        await asyncio.wait_for(retry_started.wait(), timeout=3)

        # The retry holds one of the two global permits and must say so.
        proxy = app.state.proxy
        assert proxy._global_active == 1
        assert proxy._global_queued == 0
        assert proxy._global_semaphore._value == 1

        release_retry.set()
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "after verification"
        assert proxy._global_active == 0
        assert proxy._global_queued == 0
        assert proxy.global_max_concurrency == 2
        assert proxy._global_semaphore._value == 2


@pytest.mark.asyncio
async def test_global_concurrency_change_is_pending_during_verification_retry(auth_headers):
    retry_started = asyncio.Event()
    release_retry = asyncio.Event()
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _verification_error()
        retry_started.set()
        await release_retry.wait()
        return completion(model="glm-4.7", content="after verification")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=2,
        verification_ttl_seconds=30,
        global_max_concurrency=1,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        pending, session = await _start_verification_request(app, client, auth_headers)
        proxy = app.state.proxy
        semaphore = proxy._global_semaphore
        await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        await asyncio.wait_for(retry_started.wait(), timeout=3)

        # The retry owns the only permit, so the resize must stay pending and
        # must not replace the semaphore that still holds it.
        assert proxy._global_active == 1
        assert proxy.apply_global_max_concurrency(3) is False
        assert proxy.pending_global_concurrency is True
        assert proxy.global_max_concurrency == 1
        assert proxy._global_semaphore is semaphore
        assert semaphore._value == 0

        status = await client.get("/admin/status", headers=ADMIN_HEADERS)
        assert status.status_code == 200
        assert status.json()["rate_limit_pending"] is True

        release_retry.set()
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "after verification"
        assert proxy._global_active == 0
        assert proxy._global_queued == 0
        assert proxy.pending_global_concurrency is False
        assert proxy.global_max_concurrency == 3
        assert proxy._global_semaphore._value == 3


@pytest.mark.asyncio
async def test_fallback_timeout_next_alias_keeps_global_bookkeeping(auth_headers):
    observed: list[tuple[int, int]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "glm.test":
            return _verification_error()
        proxy = app.state.proxy
        observed.append((proxy._global_active, proxy._global_semaphore._value))
        return completion(model="qwen3.7-max", content="qwen answer")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=0.05,
        verification_ttl_seconds=30,
        verification_fallback_on_timeout=True,
        global_max_concurrency=1,
    )
    async with gateway(settings, _config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 200
        assert response.headers["x-freeproxy-provider"] == "qwen"
        assert observed == [(1, 0)]

        proxy = app.state.proxy
        assert proxy._global_active == 0
        assert proxy._global_queued == 0
        assert proxy._global_semaphore._value == 1


@pytest.mark.asyncio
async def test_verify_retry_state_is_per_target(auth_headers):
    counts: dict[str, int] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        counts[host] = counts.get(host, 0) + 1
        if host == "glm.test":
            if counts[host] == 1:
                return _verification_error()
            return httpx.Response(
                429,
                json={"error": {"message": "slow down", "code": "rate_limited"}},
                headers={"Retry-After": "7"},
            )
        if counts[host] == 1:
            return _verification_error()
        return httpx.Response(500, json={"error": {"message": "boom"}})

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=2,
        verification_ttl_seconds=30,
        global_max_concurrency=1,
    )
    async with gateway(settings, _config(qwen_verification=True), handler) as (app, client):
        pending = asyncio.create_task(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        )
        glm_session = await _wait_for_session(app, provider="glm")
        await _admin_post(client, f"/admin/verifications/{glm_session.id}/complete")
        qwen_session = await _wait_for_session(app, provider="qwen")
        await _admin_post(client, f"/admin/verifications/{qwen_session.id}/complete")

        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "provider_unavailable"
        assert app.state.runtimes["glm"].active_requests == 0
        assert app.state.runtimes["qwen"].active_requests == 0
        assert app.state.proxy._global_semaphore._value == 1
        assert app.state.client_limiter._active == {}


def _native_glm_config(*, with_qwen: bool = False) -> ProxyConfig:
    providers: list[ProviderConfig] = [
        ProviderConfig(
            id="glm",
            name="GLM",
            base_url="http://glm.native",
            auth_mode="none",
            auth_required=False,
            native="glm",
            prefix="glm",
            models=["glm-4.7"],
            default_model="glm-4.7",
            models_path="/v1/models",
            chat_path="/v1/chat/completions",
            max_rpm=100,
            max_concurrency=1,
            timeout_seconds=30,
            verification=True,
        )
    ]
    alias = ["glm/glm-4.7"]
    if with_qwen:
        providers.append(
            make_provider(
                "qwen",
                base_url="http://qwen.test/api",
                prefix="qwen",
                models=["qwen3.7-max"],
                default_model="qwen3.7-max",
                auth_mode="none",
            )
        )
        alias.append("qwen/qwen3.7-max")
    return ProxyConfig(providers=providers, aliases={"auto": alias})


@pytest.mark.asyncio
async def test_real_glm_native_captcha_is_fail_closed(tmp_path, auth_headers):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("glm", {"token": "glm-token", "user_id": "user-1"})

    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("native GLM must not use the outer transport")

    settings = make_settings(
        auth_store_path=store.path,
        verification_mode="hybrid",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
    )
    async with gateway(settings, _native_glm_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 503
        body = response.json()["error"]
        assert body["code"] == "captcha_required"
        assert body["verification"]["action"] == "none"
        assert body["verification"]["id"] is None
        assert "automatic captcha solving is not supported" in body["hint"]
        assert "captcha_verify_param" in body["hint"]
        assert await app.state.verification_broker.list_sessions() == []


@pytest.mark.asyncio
async def test_real_glm_native_captcha_falls_back_to_next_alias(tmp_path, auth_headers):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("glm", {"token": "glm-token", "user_id": "user-1"})
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "glm.native":
            raise AssertionError("native GLM must not use the outer transport")
        return completion(model="qwen3.7-max", content="qwen answer")

    settings = make_settings(
        auth_store_path=store.path,
        verification_mode="hybrid",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
    )
    async with gateway(settings, _native_glm_config(with_qwen=True), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 200
        assert response.headers["x-freeproxy-provider"] == "qwen"
        assert calls == ["qwen.test"]
        assert app.state.metrics.providers["glm"].errors == 1
        assert await app.state.verification_broker.list_sessions() == []


@pytest.mark.asyncio
async def test_real_glm_native_auth_is_non_parkable_and_falls_back(tmp_path, auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "glm.native":
            raise AssertionError("native GLM must not use the outer transport")
        return completion(model="qwen3.7-max", content="qwen answer")

    settings = make_settings(
        auth_store_path=tmp_path / "missing-tokens.json",
        verification_mode="hybrid",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
    )
    async with gateway(settings, _native_glm_config(with_qwen=True), handler) as (app, client):
        response = await asyncio.wait_for(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers),
            timeout=5,
        )
        assert response.status_code == 200
        assert response.headers["x-freeproxy-provider"] == "qwen"
        assert calls == ["qwen.test"]
        assert app.state.metrics.providers["glm"].errors == 1
        assert await app.state.verification_broker.list_sessions() == []


@pytest.mark.asyncio
async def test_real_glm_native_auth_without_next_target_returns_none(tmp_path, auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("native GLM must not use the outer transport")

    settings = make_settings(
        auth_store_path=tmp_path / "missing-tokens.json",
        verification_mode="hybrid",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
    )
    async with gateway(settings, _native_glm_config(), handler) as (app, client):
        response = await asyncio.wait_for(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers),
            timeout=5,
        )
        assert response.status_code == 503
        body = response.json()["error"]
        assert body["code"] == "auth_required"
        assert body["verification"]["action"] == "none"
        assert body["verification"]["id"] is None
        assert body["verification"]["command"] is None
        assert "not chat-capable" in body["hint"]
        assert await app.state.verification_broker.list_sessions() == []


@pytest.mark.asyncio
async def test_readyz_marks_glm_native_not_ready(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("glm", {"token": "glm-token", "user_id": "user-1"})

    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("native GLM must not use the outer transport")

    async with gateway(
        make_settings(auth_store_path=store.path), _native_glm_config(), handler
    ) as (
        _app,
        client,
    ):
        response = await client.get("/readyz")
        assert response.status_code == 503
        assert response.json()["providers"]["glm"]["ok"] is False


@pytest.mark.asyncio
async def test_readyz_stays_ready_when_another_provider_is_healthy(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("glm", {"token": "glm-token", "user_id": "user-1"})

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "glm.native":
            raise AssertionError("native GLM must not use the outer transport")
        if request.url.path.endswith("/health"):
            return httpx.Response(200, json={"status": "ok"})
        raise AssertionError(f"unexpected request: {request.url}")

    settings = make_settings(auth_store_path=store.path)
    async with gateway(settings, _native_glm_config(with_qwen=True), handler) as (app, client):
        response = await client.get("/readyz")
        assert response.status_code == 200
        providers = response.json()["providers"]
        assert providers["glm"]["ok"] is False
        assert providers["qwen"]["ok"] is True
        assert app.state.runtimes["glm"].status()["health"]["ok"] is False


@pytest.mark.asyncio
async def test_retry_non_parkable_signal_falls_back_to_next_alias(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        calls.append(host)
        if host == "glm.test":
            if calls.count("glm.test") == 1:
                return _verification_error()
            return _verification_error(
                status=405,
                code="upstream_waf_blocked",
                reason="waf_ip",
                action="wait",
                message="IP blocked",
            )
        return completion(model="qwen3.7-max", content="qwen answer")

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=5,
        verification_ttl_seconds=30,
    )
    async with gateway(settings, _config(), handler) as (app, client):
        pending, session = await _start_verification_request(app, client, auth_headers)
        completed = await _admin_post(client, f"/admin/verifications/{session.id}/complete")
        assert completed.status_code == 200

        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 200
        assert response.headers["x-freeproxy-provider"] == "qwen"
        assert calls == ["glm.test", "glm.test", "qwen.test"]

        sessions = await app.state.verification_broker.list_sessions()
        assert [item.id for item in sessions] == [session.id]
        assert sessions[0].status.value == "completed"


@pytest.mark.asyncio
async def test_non_parkable_rate_limit_records_status_and_retry_after(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "glm.test":
            return httpx.Response(
                429,
                json={
                    "error": {
                        "message": "IP blocked",
                        "type": "upstream_error",
                        "code": "upstream_waf_blocked",
                        "param": None,
                        "verification_reason": "waf_ip",
                        "verification_action": "wait",
                    }
                },
                headers={"Retry-After": "7"},
            )
        return httpx.Response(429, json={"error": {"message": "slow down", "code": "rate_limited"}})

    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
    )
    async with gateway(settings, _config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 429
        assert response.headers["retry-after"] == "7"
        assert response.json()["error"]["code"] == "rate_limit_exceeded"

        glm = app.state.runtimes["glm"]
        assert glm.breaker.status()["last_status"] == 429
        assert glm.breaker.status()["open"] is True
        assert app.state.metrics.providers["glm"].errors == 1
        assert app.state.metrics.providers["glm"].provider_rate_limited == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider_id", "model", "body_factory", "last_status"),
    [
        (
            "giga",
            "GigaChat-3-Ultra",
            lambda: _verification_error(
                status=401,
                code="upstream_auth_error",
                reason="auth",
                action="env_config",
                message="GigaChat OAuth failed",
            ),
            401,
        ),
        (
            "glm",
            "glm-4.7",
            lambda: _verification_error(
                status=405,
                code="upstream_waf_blocked",
                reason="waf_ip",
                action="wait",
                message="IP blocked",
            ),
            405,
        ),
    ],
)
async def test_non_parkable_fallback_for_giga_env_config_and_waf_ip(
    auth_headers, provider_id, model, body_factory, last_status
):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        calls.append(host)
        if host == f"{provider_id}.test":
            return body_factory()
        return completion(model="qwen3.7-max", content="fallback")

    primary = make_provider(
        provider_id,
        base_url=f"http://{provider_id}.test/v1",
        prefix=provider_id,
        models=[model],
        default_model=model,
        auth_mode="none",
        verification=True,
    )
    backup = make_provider(
        "qwen",
        base_url="http://qwen.test/api",
        prefix="qwen",
        models=["qwen3.7-max"],
        default_model="qwen3.7-max",
        auth_mode="none",
    )
    config = ProxyConfig(
        providers=[primary, backup],
        aliases={"auto": [f"{provider_id}/{model}", "qwen/qwen3.7-max"]},
    )
    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
    )
    async with gateway(settings, config, handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)
        assert response.status_code == 200
        assert response.headers["x-freeproxy-provider"] == "qwen"
        assert calls == [f"{provider_id}.test", "qwen.test"]
        assert app.state.metrics.providers[provider_id].errors == 1
        assert app.state.runtimes[provider_id].breaker.status()["last_status"] == last_status


def _native_qwen_native_config(*, with_fallback: bool = True) -> ProxyConfig:
    providers = [
        ProviderConfig(
            id="qwen",
            name="Qwen",
            base_url="http://qwen.native",
            auth_mode="none",
            auth_required=False,
            native="qwen",
            prefix="qwen",
            models=["qwen3.7-max"],
            default_model="qwen3.7-max",
            models_path="/v1/models",
            chat_path="/v1/chat/completions",
            max_rpm=100,
            max_concurrency=1,
            timeout_seconds=30,
            verification=True,
        )
    ]
    alias = ["qwen/qwen3.7-max"]
    if with_fallback:
        providers.append(
            make_provider(
                "deepseek",
                base_url="http://deepseek.test/v1",
                prefix="deepseek",
                models=["deepseek-chat"],
                default_model="deepseek-chat",
                api_key="deepseek-upstream-key",
                session_header=True,
            )
        )
        alias.append("deepseek/deepseek-chat")
    return ProxyConfig(providers=providers, aliases={"auto": alias})


class _BrowserUnavailableQwenTransport:
    def __init__(self) -> None:
        self.calls = 0
        self.closed = False

    async def open_completion(self, prompt: str, model: str, tools: list[dict[str, Any]]) -> Any:
        self.calls += 1
        raise NativeError(503, BROWSER_UNAVAILABLE_MESSAGE, "browser_unavailable")

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_native_provider_not_configured_falls_back_without_parking(
    tmp_path, auth_headers, monkeypatch
):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return completion(model="deepseek-chat", content="deepseek answer")

    settings = make_settings(
        auth_store_path=tmp_path / "missing-tokens.json",
        verification_mode="hybrid",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
    )
    async with gateway(settings, _native_qwen_native_config(), handler) as (
        app,
        client,
    ):

        async def fail_verification(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError(
                "provider_not_configured must not create/park a verification session"
            )

        monkeypatch.setattr(app.state.verification_broker, "request", fail_verification)
        monkeypatch.setattr(app.state.verification_broker, "wait", fail_verification)
        response = await asyncio.wait_for(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers),
            timeout=2,
        )

    assert response.status_code == 200
    assert response.headers["x-freeproxy-provider"] == "deepseek"
    assert response.json()["choices"][0]["message"]["content"] == "deepseek answer"
    assert calls == ["deepseek.test"]
    assert await app.state.verification_broker.list_sessions() == []
    assert app.state.metrics.snapshot()["verification_requests"] == 0
    assert app.state.metrics.snapshot()["verification_sessions"] == 0
    assert app.state.runtimes["qwen"].breaker.status()["last_status"] == 503
    assert app.state.runtimes["qwen"].breaker.status()["consecutive_failures"] == 1
    assert app.state.metrics.providers["qwen"].errors == 1
    assert app.state.proxy._parked_by_client == {}
    assert app.state.proxy._global_semaphore._value == 10


@pytest.mark.asyncio
async def test_native_provider_not_configured_last_target_returns_failed_without_session(
    tmp_path, auth_headers, monkeypatch
):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("native Qwen must not use the outer transport")

    settings = make_settings(
        auth_store_path=tmp_path / "missing-tokens.json",
        verification_mode="hybrid",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
        global_max_concurrency=1,
    )
    async with gateway(
        settings,
        _native_qwen_native_config(with_fallback=False),
        handler,
    ) as (app, client):

        async def fail_verification(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError(
                "provider_not_configured must not create/park a verification session"
            )

        monkeypatch.setattr(app.state.verification_broker, "request", fail_verification)
        monkeypatch.setattr(app.state.verification_broker, "wait", fail_verification)
        response = await asyncio.wait_for(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers),
            timeout=2,
        )

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["type"] == "verification_required"
    assert error["code"] == "auth_required"
    assert error["message"] == "Provider 'qwen' is not configured: no usable credentials"
    assert "manual verification" not in error["message"].lower()
    assert "expired authorization" not in error["message"].lower()
    assert error["verification"]["id"] is None
    assert error["verification"]["status"] == "failed"
    assert error["verification"]["reason"] == "auth"
    assert error["verification"]["action"] == "browser_login"
    assert "uv run freeproxy-auth login qwen" in error["hint"]
    assert "uv run freeproxy-auth status" in error["hint"]
    assert "freeproxy-verify" not in error["hint"]
    instruction = error["verification"]["instruction"]
    assert "uv run freeproxy-auth login qwen" in instruction
    assert "uv run freeproxy-auth status" in instruction
    assert "freeproxy-verify" not in instruction
    assert "Chrome" not in instruction
    assert "терминал" not in instruction.lower()
    assert "x-freeproxy-verification" not in response.headers
    assert await app.state.verification_broker.list_sessions() == []
    assert app.state.metrics.snapshot()["verification_requests"] == 0
    assert app.state.metrics.snapshot()["verification_sessions"] == 0
    assert app.state.proxy._parked_by_client == {}
    assert app.state.runtimes["qwen"].active_requests == 0
    assert app.state.proxy._global_semaphore._value == 1


@pytest.mark.asyncio
async def test_native_deepseek_not_configured_last_target_hints_auth_login(
    tmp_path, auth_headers, monkeypatch
):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("native DeepSeek must not use the outer transport")

    provider = ProviderConfig(
        id="deepseek",
        name="DeepSeek",
        base_url="http://deepseek.native",
        auth_mode="none",
        auth_required=False,
        native="deepseek",
        prefix="deepseek",
        models=["deepseek-chat"],
        default_model="deepseek-chat",
        models_path="/v1/models",
        chat_path="/v1/chat/completions",
        max_rpm=100,
        max_concurrency=1,
        timeout_seconds=30,
        verification=True,
    )
    config = ProxyConfig(
        providers=[provider],
        aliases={"auto": ["deepseek/deepseek-chat"]},
    )
    settings = make_settings(
        auth_store_path=tmp_path / "missing-tokens.json",
        verification_mode="hybrid",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
        global_max_concurrency=1,
    )
    async with gateway(settings, config, handler) as (app, client):

        async def fail_verification(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError(
                "provider_not_configured must not create/park a verification session"
            )

        monkeypatch.setattr(app.state.verification_broker, "request", fail_verification)
        monkeypatch.setattr(app.state.verification_broker, "wait", fail_verification)
        response = await asyncio.wait_for(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers),
            timeout=2,
        )

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["type"] == "verification_required"
    assert error["code"] == "auth_required"
    assert error["message"] == "Provider 'deepseek' is not configured: no usable credentials"
    assert "manual verification" not in error["message"].lower()
    assert "expired authorization" not in error["message"].lower()
    assert error["verification"]["id"] is None
    assert error["verification"]["status"] == "failed"
    assert error["verification"]["reason"] == "auth"
    assert error["verification"]["action"] == "browser_login"
    assert "uv run freeproxy-auth login deepseek" in error["hint"]
    assert "uv run freeproxy-auth status" in error["hint"]
    assert "freeproxy-verify" not in error["hint"]
    instruction = error["verification"]["instruction"]
    assert "uv run freeproxy-auth login deepseek" in instruction
    assert "uv run freeproxy-auth status" in instruction
    assert "freeproxy-verify" not in instruction
    assert "Chrome" not in instruction
    assert "терминал" not in instruction.lower()
    assert "x-freeproxy-verification" not in response.headers
    assert await app.state.verification_broker.list_sessions() == []
    assert app.state.metrics.snapshot()["verification_requests"] == 0
    assert app.state.proxy._parked_by_client == {}
    assert app.state.runtimes["deepseek"].active_requests == 0
    assert app.state.proxy._global_semaphore._value == 1


def test_glm_service_unreadable_auth_store_is_non_parkable(tmp_path):
    store = tmp_path / "tokens.json"
    store.write_text("{not json", encoding="utf-8")
    service = GlmService(store, object())  # type: ignore[arg-type]

    with pytest.raises(NativeError) as info:
        service._auth()

    assert (info.value.status_code, info.value.code) == (503, "provider_not_configured")
    assert info.value.verification_reason == "auth"
    assert info.value.verification_action == "none"


@pytest.mark.asyncio
async def test_gateway_preserves_browser_unavailable_on_last_target(
    tmp_path, auth_headers, monkeypatch
):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("qwen", {"token": "qwen-token"})
    transport = _BrowserUnavailableQwenTransport()

    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("native Qwen must not use the outer transport")

    settings = make_settings(
        auth_store_path=store.path,
        verification_mode="hybrid",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
        global_max_concurrency=1,
    )
    async with gateway(
        settings,
        _native_qwen_native_config(with_fallback=False),
        handler,
        native_transports={"qwen": transport},
    ) as (app, client):

        async def fail_verification(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("browser_unavailable must not create/park a verification session")

        monkeypatch.setattr(app.state.verification_broker, "request", fail_verification)
        monkeypatch.setattr(app.state.verification_broker, "wait", fail_verification)
        response = await asyncio.wait_for(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers),
            timeout=2,
        )

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "browser_unavailable"
    assert error["type"] == "upstream_error"
    assert error["provider"] == "qwen"
    assert error["message"] == BROWSER_UNAVAILABLE_MESSAGE
    assert "uv run playwright install chromium" in error["message"]
    assert error["param"] is None
    assert transport.calls == 1
    assert await app.state.verification_broker.list_sessions() == []
    assert app.state.metrics.snapshot()["verification_requests"] == 0
    assert app.state.metrics.snapshot()["verification_sessions"] == 0
    assert app.state.runtimes["qwen"].breaker.status()["last_status"] == 503
    assert app.state.metrics.providers["qwen"].errors == 1
    assert app.state.proxy._parked_by_client == {}
    assert app.state.runtimes["qwen"].active_requests == 0
    assert app.state.proxy._global_semaphore._value == 1


@pytest.mark.asyncio
async def test_gateway_browser_unavailable_falls_back_to_next_target(
    tmp_path, auth_headers, monkeypatch
):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("qwen", {"token": "qwen-token"})
    transport = _BrowserUnavailableQwenTransport()
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return completion(model="deepseek-chat", content="deepseek answer")

    settings = make_settings(
        auth_store_path=store.path,
        verification_mode="hybrid",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
        global_max_concurrency=1,
    )
    async with gateway(
        settings,
        _native_qwen_native_config(),
        handler,
        native_transports={"qwen": transport},
    ) as (app, client):

        async def fail_verification(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("browser_unavailable must not create/park a verification session")

        monkeypatch.setattr(app.state.verification_broker, "request", fail_verification)
        monkeypatch.setattr(app.state.verification_broker, "wait", fail_verification)
        response = await asyncio.wait_for(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers),
            timeout=2,
        )

    assert response.status_code == 200
    assert response.headers["x-freeproxy-provider"] == "deepseek"
    assert response.json()["choices"][0]["message"]["content"] == "deepseek answer"
    assert calls == ["deepseek.test"]
    assert transport.calls == 1
    assert await app.state.verification_broker.list_sessions() == []
    assert app.state.metrics.snapshot()["verification_requests"] == 0
    assert app.state.runtimes["qwen"].breaker.status()["last_status"] == 503
    assert app.state.runtimes["qwen"].breaker.status()["consecutive_failures"] == 1
    assert app.state.metrics.providers["qwen"].errors == 1
    assert app.state.proxy._parked_by_client == {}
    assert app.state.proxy._global_semaphore._value == 1


@pytest.mark.asyncio
async def test_gateway_browser_unavailable_uses_safe_message_without_body_message(
    auth_headers,
):
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            503,
            json={
                "error": {
                    "message": "sk-secret-should-not-leak folder_id=folder-123",
                    "type": "upstream_error",
                    "code": "browser_unavailable",
                    "param": None,
                    "raw": "secret /private/path",
                }
            },
        )

    provider = make_provider(
        "qwen",
        base_url="http://qwen.test/api",
        prefix="qwen",
        models=["qwen3.7-max"],
        default_model="qwen3.7-max",
        auth_mode="none",
        verification=True,
    )
    config = ProxyConfig(providers=[provider], aliases={"auto": ["qwen/qwen3.7-max"]})
    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
    )
    async with gateway(settings, config, handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "browser_unavailable"
    assert error["type"] == "upstream_error"
    assert error["provider"] == "qwen"
    assert error["message"] == BROWSER_UNAVAILABLE_MESSAGE
    assert "uv run playwright install chromium" in error["message"]
    assert "sk-secret-should-not-leak" not in response.text
    assert "folder-123" not in response.text
    assert "secret /private/path" not in response.text
    assert calls == 1
    assert await app.state.verification_broker.list_sessions() == []
    assert app.state.metrics.snapshot()["verification_requests"] == 0


@pytest.mark.asyncio
async def test_gateway_browser_unavailable_is_not_retried_before_fallback(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        calls.append(host)
        if host == "qwen.test":
            return httpx.Response(
                503,
                json={
                    "error": {
                        "message": "browser failed",
                        "type": "upstream_error",
                        "code": "browser_unavailable",
                        "param": None,
                    }
                },
            )
        return completion(model="deepseek-chat", content="fallback")

    qwen = make_provider(
        "qwen",
        base_url="http://qwen.test/api",
        prefix="qwen",
        models=["qwen3.7-max"],
        default_model="qwen3.7-max",
        auth_mode="none",
        verification=True,
        max_retries=2,
    )
    deepseek = make_provider(
        "deepseek",
        base_url="http://deepseek.test/v1",
        prefix="deepseek",
        models=["deepseek-chat"],
        default_model="deepseek-chat",
        api_key="deepseek-upstream-key",
        session_header=True,
    )
    config = ProxyConfig(
        providers=[qwen, deepseek],
        aliases={"auto": ["qwen/qwen3.7-max", "deepseek/deepseek-chat"]},
    )
    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
    )
    async with gateway(settings, config, handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers)

    assert response.status_code == 200
    assert response.headers["x-freeproxy-provider"] == "deepseek"
    assert calls == ["qwen.test", "deepseek.test"]
    assert app.state.metrics.providers["qwen"].errors == 1
    assert app.state.runtimes["qwen"].breaker.status()["last_status"] == 503
    assert app.state.runtimes["qwen"].breaker.status()["consecutive_failures"] == 1
    assert await app.state.verification_broker.list_sessions() == []
    assert app.state.metrics.snapshot()["verification_requests"] == 0


@pytest.mark.asyncio
async def test_gateway_browser_unavailable_is_not_retried_on_last_target(auth_headers, monkeypatch):
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            503,
            json={
                "error": {
                    "message": "browser failed",
                    "type": "upstream_error",
                    "code": "browser_unavailable",
                    "param": None,
                }
            },
        )

    qwen = make_provider(
        "qwen",
        base_url="http://qwen.test/api",
        prefix="qwen",
        models=["qwen3.7-max"],
        default_model="qwen3.7-max",
        auth_mode="none",
        verification=True,
        max_retries=2,
    )
    config = ProxyConfig(providers=[qwen], aliases={"auto": ["qwen/qwen3.7-max"]})
    settings = make_settings(
        verification_mode="hybrid",
        verification_hold_seconds=30,
        verification_ttl_seconds=60,
        global_max_concurrency=1,
    )
    async with gateway(settings, config, handler) as (app, client):

        async def fail_verification(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("browser_unavailable must not create/park a verification session")

        monkeypatch.setattr(app.state.verification_broker, "request", fail_verification)
        monkeypatch.setattr(app.state.verification_broker, "wait", fail_verification)
        response = await asyncio.wait_for(
            client.post("/v1/chat/completions", json=PAYLOAD, headers=auth_headers),
            timeout=2,
        )

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "browser_unavailable"
    assert error["type"] == "upstream_error"
    assert error["provider"] == "qwen"
    assert error["message"] == BROWSER_UNAVAILABLE_MESSAGE
    assert "uv run playwright install chromium" in error["message"]
    assert calls == 1
    assert app.state.metrics.providers["qwen"].errors == 1
    assert app.state.runtimes["qwen"].breaker.status()["last_status"] == 503
    assert await app.state.verification_broker.list_sessions() == []
    assert app.state.metrics.snapshot()["verification_requests"] == 0
    assert app.state.proxy._parked_by_client == {}
    assert app.state.runtimes["qwen"].active_requests == 0
    assert app.state.proxy._global_semaphore._value == 1
