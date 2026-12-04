from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from typing import Any

import httpx
import pytest

from freeproxy.config import ProxyConfig

from .conftest import completion, gateway, make_provider, make_settings, sse_response

ADMIN_HEADERS = {"X-Admin-Key": "admin-key-0123456789abcdef"}


def _config(*, glm_verification: bool = True, alias: list[str] | None = None) -> ProxyConfig:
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
