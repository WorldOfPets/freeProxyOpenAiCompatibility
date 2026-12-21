from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import ValidationError

import freeproxy.main as main_module
from freeproxy.chat_sessions import ChatSessionRegistry, derive_conversation_key
from freeproxy.config import ProviderConfig, ProxyConfig
from freeproxy.services.proxy import (
    ProxyService,
    ProxyStreamingResponse,
    _is_stateless_request,
)

from .conftest import gateway, make_config, make_provider, make_settings

CLIENT_KEY = "test-key-0123456789abcdef"
CLIENT_ID = hashlib.sha256(CLIENT_KEY.encode("utf-8")).hexdigest()[:16]
ANONYMOUS_ID = hashlib.sha256(b"anonymous:127.0.0.1").hexdigest()[:16]

SSE_BODY = (
    b'data: {"choices":[{"index":0,"delta":{"role":"assistant","content":"Hel"}}]}\n\n'
    b'data: {"choices":[{"index":0,"delta":{"content":"lo"},"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\n\n"
)


async def _unused_handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
    raise AssertionError("unexpected HTTP transport call")


def _completion_body(content: str) -> dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": "deepseek-chat",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def _native_provider(
    provider_id: str,
    model: str,
    *,
    native: str | None = None,
    max_retries: int = 0,
) -> ProviderConfig:
    return make_provider(
        provider_id,
        base_url=f"http://{provider_id}.native",
        prefix=provider_id,
        models=[model],
        default_model=model,
        api_key="",
        health_url=f"http://{provider_id}.native/health",
        auth_mode="none",
        auth_required=False,
        native=native or provider_id,
        chat_path="/v1/chat/completions",
        models_path="/v1/models",
        chat_reuse=True,
        max_retries=max_retries,
    )


def _deepseek() -> ProviderConfig:
    return _native_provider("deepseek", "deepseek-chat")


def _glm() -> ProviderConfig:
    return _native_provider("glm", "glm-4.7")


def _config(*providers: ProviderConfig) -> ProxyConfig:
    return ProxyConfig(
        providers=list(providers),
        aliases={"auto": [f"{provider.id}/{provider.default_model}" for provider in providers]},
    )


# The core only derives a conversation key when the first user message meets
# its minimum anchor length; keep the default long enough to stay sticky.
def _chat_payload(stream: bool = False, text: str = "hello sticky chat") -> dict[str, Any]:
    return {
        "model": "auto",
        "stream": stream,
        "messages": [{"role": "user", "content": text}],
    }


def _conversation_key(payload: dict[str, Any], headers: dict[str, str] | None = None) -> str:
    return derive_conversation_key(CLIENT_ID, payload, headers or {})


def _fake_native_app(
    seen: list[dict[str, str]],
    *,
    sse: bytes | None = None,
    status_code: int = 200,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> FastAPI:
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> Response:
        seen.append(dict(request.headers))
        if sse is not None:
            return Response(
                content=sse,
                media_type="text/event-stream",
                headers=headers,
            )
        return JSONResponse(status_code=status_code, content=body or {}, headers=headers)

    return app


def _install_native(monkeypatch: pytest.MonkeyPatch, provider_id: str, app: FastAPI) -> None:
    monkeypatch.setattr(
        main_module,
        f"create_{provider_id}_app",
        lambda *args, **kwargs: app,
    )


@pytest.mark.asyncio
async def test_streaming_response_releases_chat_lease(tmp_path, monkeypatch, auth_headers):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    seen: list[dict[str, str]] = []
    _install_native(monkeypatch, "deepseek", _fake_native_app(seen, sse=SSE_BODY))

    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")
    async with (
        gateway(
            settings,
            _config(_deepseek()),
            _unused_handler,
            chat_sessions=registry,
        ) as (_app, client),
        client.stream(
            "POST",
            "/v1/chat/completions",
            json=_chat_payload(stream=True),
            headers=auth_headers,
        ) as response,
    ):
        assert response.status_code == 200
        body = "".join([chunk async for chunk in response.aiter_text()])

    assert "Hel" in body and "lo" in body
    assert (await registry.stats())["active_leases"] == 0
    assert seen


@pytest.mark.asyncio
async def test_json_response_releases_chat_lease(tmp_path, monkeypatch, auth_headers):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    seen: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(seen, body=_completion_body("hello json")),
    )

    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")
    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
        chat_sessions=registry,
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(),
            headers=auth_headers,
        )

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "hello json"
    assert (await registry.stats())["active_leases"] == 0


@pytest.mark.asyncio
async def test_fallback_between_sticky_targets_releases_first_lease(
    tmp_path, monkeypatch, auth_headers
):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    seen_glm: list[dict[str, str]] = []
    seen_deepseek: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "glm",
        _fake_native_app(
            seen_glm,
            status_code=500,
            body={"error": {"message": "boom", "type": "upstream_error"}},
        ),
    )
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(seen_deepseek, body=_completion_body("from deepseek")),
    )

    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")
    async with gateway(
        settings,
        _config(_glm(), _deepseek()),
        _unused_handler,
        chat_sessions=registry,
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(),
            headers=auth_headers,
        )

    assert response.status_code == 200
    assert response.headers["X-FreeProxy-Fallback"] == "true"
    assert seen_glm and seen_deepseek
    assert (await registry.stats())["active_leases"] == 0


@pytest.mark.asyncio
async def test_busy_conversation_returns_chat_busy(tmp_path, monkeypatch, auth_headers):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    payload = _chat_payload()
    lease = await registry.acquire("deepseek", _conversation_key(payload))
    seen: list[dict[str, str]] = []
    _install_native(monkeypatch, "deepseek", _fake_native_app(seen, sse=SSE_BODY))

    settings = make_settings(
        chat_sessions_file=tmp_path / "chat_sessions.json",
        chat_lock_timeout_seconds=0.05,
    )
    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
        chat_sessions=registry,
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=payload,
            headers=auth_headers,
        )

    lease.release()
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "chat_busy"
    # Only the remaining wait is advertised: with a 0.05 s lock timeout the
    # request has already exhausted it, so Retry-After is the 1 s floor rather
    # than the full timeout rounded down.
    retry_after = int(response.headers["Retry-After"])
    assert retry_after == 1
    assert seen == []
    assert (await registry.stats())["active_leases"] == 0


@pytest.mark.asyncio
async def test_chat_busy_is_not_recorded_as_provider_failure(tmp_path, monkeypatch, auth_headers):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    payload = _chat_payload()
    lease = await registry.acquire("deepseek", _conversation_key(payload))
    seen: list[dict[str, str]] = []
    _install_native(monkeypatch, "deepseek", _fake_native_app(seen, sse=SSE_BODY))

    settings = make_settings(
        chat_sessions_file=tmp_path / "chat_sessions.json",
        chat_lock_timeout_seconds=0.05,
    )
    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
        chat_sessions=registry,
    ) as (app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=payload,
            headers=auth_headers,
        )
        breaker = app.state.runtimes["deepseek"].breaker.status()

    lease.release()
    assert response.status_code == 429
    assert breaker["consecutive_failures"] == 0
    assert breaker["open"] is False
    assert app.state.runtimes["deepseek"].active_requests == 0
    assert seen == []


@pytest.mark.asyncio
async def test_busy_conversation_falls_back_to_next_target(tmp_path, monkeypatch, auth_headers):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    payload = _chat_payload()
    lease = await registry.acquire("glm", _conversation_key(payload))
    seen_glm: list[dict[str, str]] = []
    seen_deepseek: list[dict[str, str]] = []
    _install_native(monkeypatch, "glm", _fake_native_app(seen_glm, sse=SSE_BODY))
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(seen_deepseek, body=_completion_body("from deepseek")),
    )

    settings = make_settings(
        chat_sessions_file=tmp_path / "chat_sessions.json",
        chat_lock_timeout_seconds=0.05,
    )
    try:
        async with gateway(
            settings,
            _config(_glm(), _deepseek()),
            _unused_handler,
            chat_sessions=registry,
        ) as (app, client):
            response = await client.post(
                "/v1/chat/completions",
                json=payload,
                headers=auth_headers,
            )
            glm_breaker = app.state.runtimes["glm"].breaker.status()
    finally:
        lease.release()

    assert response.status_code == 200
    assert response.headers["X-FreeProxy-Provider"] == "deepseek"
    assert response.headers["X-FreeProxy-Fallback"] == "true"
    assert seen_glm == []
    assert seen_deepseek
    # A busy conversation is not a provider health signal.
    assert glm_breaker["consecutive_failures"] == 0
    assert glm_breaker["open"] is False
    assert (await registry.stats())["active_leases"] == 0


@pytest.mark.asyncio
async def test_retry_attempts_keep_chat_lease_held(tmp_path, monkeypatch, auth_headers):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    payload = _chat_payload()
    first_seen = asyncio.Event()
    seen: list[dict[str, str]] = []
    calls = 0
    native_app = FastAPI()

    @native_app.post("/v1/chat/completions")
    async def chat(request: Request) -> Response:
        nonlocal calls
        seen.append(dict(request.headers))
        calls += 1
        if calls == 1:
            first_seen.set()
            return JSONResponse(
                status_code=500,
                content={"error": {"message": "boom", "type": "upstream_error"}},
            )
        return JSONResponse(content=_completion_body("after retry"))

    _install_native(monkeypatch, "deepseek", native_app)
    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")
    async with gateway(
        settings,
        _config(_native_provider("deepseek", "deepseek-chat", max_retries=1)),
        _unused_handler,
        chat_sessions=registry,
    ) as (_app, client):
        request_task = asyncio.create_task(
            client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        )
        await asyncio.wait_for(first_seen.wait(), timeout=2)
        # The retry sleep must not release the lease: a second request for the
        # same conversation cannot acquire it while the first is retrying.
        with pytest.raises(TimeoutError):
            await registry.acquire(
                "deepseek",
                _conversation_key(payload),
                timeout=0.1,
            )
        response = await asyncio.wait_for(request_task, timeout=5)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "after retry"
    assert len(seen) == 2
    assert (await registry.stats())["active_leases"] == 0


@pytest.mark.asyncio
async def test_global_permit_not_held_while_waiting_for_chat_lease(
    tmp_path, monkeypatch, auth_headers
):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    started = asyncio.Event()
    gate = asyncio.Event()
    calls = 0
    native_app = FastAPI()

    @native_app.post("/v1/chat/completions")
    async def chat(request: Request) -> Response:
        nonlocal calls
        calls += 1
        if calls == 1:

            async def chunks():
                started.set()
                yield b'data: {"choices":[{"index":0,"delta":{"content":"first"}}]}\n\n'
                await gate.wait()
                yield b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
                yield b"data: [DONE]\n\n"

            return StreamingResponse(chunks(), media_type="text/event-stream")
        return JSONResponse(content=_completion_body(f"call-{calls}"))

    _install_native(monkeypatch, "deepseek", native_app)
    settings = make_settings(
        chat_sessions_file=tmp_path / "chat_sessions.json",
        chat_lock_timeout_seconds=5,
        client_max_concurrency=4,
        global_max_concurrency=2,
        global_queue_timeout_seconds=0.2,
    )
    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
        chat_sessions=registry,
    ) as (app, client):
        first = asyncio.create_task(
            client.post(
                "/v1/chat/completions",
                json=_chat_payload(stream=True),
                headers=auth_headers,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2)
        proxy = app.state.proxy
        assert proxy._global_active == 1

        # The same conversation: this duplicate must wait for the lease without
        # occupying the second global permit.
        second = asyncio.create_task(
            client.post(
                "/v1/chat/completions",
                json=_chat_payload(),
                headers=auth_headers,
            )
        )
        lock_key = ("deepseek", _conversation_key(_chat_payload()))
        for _ in range(200):
            entry = registry._locks.get(lock_key)  # noqa: SLF001 - waiting state
            if entry is not None and entry.users >= 2:
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("the duplicate request never reached the conversation lease")
        assert second.done() is False
        assert proxy._global_active == 1

        # A different conversation still has a global permit available.
        third = await asyncio.wait_for(
            client.post(
                "/v1/chat/completions",
                json=_chat_payload(text="a different conversation entirely"),
                headers=auth_headers,
            ),
            timeout=3,
        )
        assert third.status_code == 200

        gate.set()
        first_response = await asyncio.wait_for(first, timeout=5)
        second_response = await asyncio.wait_for(second, timeout=5)

    assert first_response.status_code == 200
    assert second_response.status_code == 200
    assert (await registry.stats())["active_leases"] == 0


@pytest.mark.asyncio
async def test_chat_busy_is_not_counted_in_attempts_header(tmp_path, monkeypatch, auth_headers):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    payload = _chat_payload()
    lease = await registry.acquire("glm", _conversation_key(payload))
    seen_deepseek: list[dict[str, str]] = []
    _install_native(monkeypatch, "glm", _fake_native_app([], sse=SSE_BODY))
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(
            seen_deepseek,
            status_code=429,
            body={
                "error": {
                    "message": "too many requests",
                    "type": "rate_limit_error",
                    "code": "rate_limit_error",
                }
            },
        ),
    )

    settings = make_settings(
        chat_sessions_file=tmp_path / "chat_sessions.json",
        chat_lock_timeout_seconds=0.05,
    )
    try:
        async with gateway(
            settings,
            _config(_glm(), _deepseek()),
            _unused_handler,
            chat_sessions=registry,
        ) as (_app, client):
            response = await client.post(
                "/v1/chat/completions",
                json=payload,
                headers=auth_headers,
            )
    finally:
        lease.release()

    assert response.status_code == 429
    assert response.json()["error"]["code"] == "rate_limit_exceeded"
    # glm was skipped as chat_busy and never contacted: only the real deepseek
    # attempt is counted.
    assert seen_deepseek
    assert response.headers["X-FreeProxy-Attempts"] == "1"


@pytest.mark.asyncio
async def test_admin_provider_reset_drops_only_that_provider_chat_sessions(tmp_path):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    payload = _chat_payload()
    await registry.commit(
        provider_id="glm",
        conversation_key="fp-glm",
        payload=payload,
        model="glm-4.7",
        auth_epoch="epoch-1",
        chat_id="chat-glm",
        parent_message_id="msg-glm",
        reply_message={"role": "assistant", "content": "glm answer"},
    )
    await registry.commit(
        provider_id="deepseek",
        conversation_key="fp-deepseek",
        payload=payload,
        model="deepseek-chat",
        auth_epoch="epoch-1",
        chat_id="chat-deepseek",
        parent_message_id="msg-deepseek",
        reply_message={"role": "assistant", "content": "deepseek answer"},
    )
    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")

    async with gateway(
        settings,
        make_config(),
        _unused_handler,
        chat_sessions=registry,
    ) as (_app, client):
        response = await client.post(
            "/admin/providers/glm/reset",
            headers={"X-Admin-Key": "admin-key-0123456789abcdef"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["reset"] == ["breaker", "rpm", "daily", "chat_sessions"]
    assert body["chat_sessions_removed"] == 1
    snapshot = await registry.snapshot()
    assert {entry["provider_id"] for entry in snapshot["entries_detail"]} == {"deepseek"}


@pytest.mark.asyncio
async def test_stream_disconnect_releases_chat_lease(tmp_path, monkeypatch, auth_headers):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    started = asyncio.Event()
    gate = asyncio.Event()

    async def chunks():
        started.set()
        yield b'data: {"choices":[{"index":0,"delta":{"content":"first"}}]}\n\n'
        await gate.wait()
        yield b"data: [DONE]\n\n"

    native_app = FastAPI()

    @native_app.post("/v1/chat/completions")
    async def chat(request: Request) -> Response:
        return StreamingResponse(chunks(), media_type="text/event-stream")

    _install_native(monkeypatch, "deepseek", native_app)
    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")
    body = json.dumps(_chat_payload(stream=True)).encode()
    disconnect = asyncio.Event()
    request_delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal request_delivered
        if not request_delivered:
            request_delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body" and b"first" in message.get("body", b""):
            disconnect.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"127.0.0.1"),
            (b"authorization", auth_headers["Authorization"].encode()),
            (b"content-type", b"application/json"),
        ],
        "server": ("127.0.0.1", 80),
        "client": ("127.0.0.1", 12345),
    }

    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
        chat_sessions=registry,
    ) as (app, _client):
        await asyncio.wait_for(app(scope, receive, send), timeout=5)
    gate.set()
    await asyncio.sleep(0)

    assert started.is_set()
    assert (await registry.stats())["active_leases"] == 0


class _FakeSlot:
    def __init__(self) -> None:
        self.released = False

    def release(self) -> None:
        self.released = True


class _CancellingUpstream:
    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True
        raise asyncio.CancelledError


@pytest.mark.asyncio
async def test_streaming_cleanup_releases_chat_lease_after_cancelled_close():
    slot = _FakeSlot()
    upstream = _CancellingUpstream()
    released_global = False
    released_chat = False

    def release_global() -> None:
        nonlocal released_global
        released_global = True

    def release_chat() -> None:
        nonlocal released_chat
        released_chat = True

    async def content():
        if False:  # pragma: no cover - the body is intentionally empty
            yield b""

    response = ProxyStreamingResponse(
        content(),
        upstream=upstream,
        slot=slot,
        release_global=release_global,
        release_chat=release_chat,
        status_code=200,
    )
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "root_path": "",
        "headers": [],
        "server": ("127.0.0.1", 80),
        "client": ("127.0.0.1", 12345),
    }

    async def receive() -> dict[str, Any]:
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}  # pragma: no cover - never reached

    async def send(message: dict[str, Any]) -> None:
        return None

    await asyncio.wait_for(response(scope, receive, send), timeout=2)

    assert upstream.closed is True
    assert slot.released is True
    assert released_global is True
    assert released_chat is True


@pytest.mark.asyncio
async def test_short_conversation_anchor_skips_lease_and_header(
    tmp_path, monkeypatch, auth_headers
):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    seen: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(seen, body=_completion_body("stateless")),
    )

    # "hi" is shorter than the core's minimum conversation anchor, so the
    # gateway must treat the request as stateless: no lease, no chat header.
    payload = _chat_payload(text="hi")
    assert _conversation_key(payload) == ""

    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")
    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
        chat_sessions=registry,
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=payload,
            headers=auth_headers,
        )

    assert response.status_code == 200
    assert seen
    assert "x-freeproxy-chat-key" not in seen[0]
    assert (await registry.stats())["active_leases"] == 0


@pytest.mark.asyncio
async def test_native_chat_key_header_present_only_with_chat_reuse(
    tmp_path, monkeypatch, auth_headers
):
    seen: list[dict[str, str]] = []
    factory_calls: list[dict[str, Any]] = []

    def fake_factory(*args: Any, **kwargs: Any) -> FastAPI:
        factory_calls.append(kwargs)
        return _fake_native_app(seen, sse=SSE_BODY)

    monkeypatch.setattr(main_module, "create_deepseek_app", fake_factory)
    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")

    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
        chat_sessions=registry,
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(stream=True),
            headers=auth_headers,
        )

    assert response.status_code == 200
    assert seen[0]["x-freeproxy-chat-key"] == _conversation_key(_chat_payload())
    # The internal key never leaks to the client.
    assert "x-freeproxy-chat-key" not in {key.lower() for key in response.headers}
    assert factory_calls and factory_calls[0]["chat_sessions"] is registry


@pytest.mark.parametrize(
    ("native", "provider_id", "model"),
    [
        ("deepseek", "ds2", "deepseek-chat"),
        ("qwen", "qw2", "qwen3.7-max"),
        ("glm", "glm2", "glm-4.7"),
    ],
)
@pytest.mark.asyncio
async def test_native_factory_receives_configured_provider_id(
    tmp_path,
    monkeypatch,
    auth_headers,
    native,
    provider_id,
    model,
):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    factory_calls: list[dict[str, Any]] = []
    seen: list[dict[str, str]] = []

    def fake_factory(*args: Any, **kwargs: Any) -> FastAPI:
        factory_calls.append(kwargs)
        return _fake_native_app(seen, body=_completion_body("ok"))

    monkeypatch.setattr(main_module, f"create_{native}_app", fake_factory)
    provider = _native_provider(provider_id, model, native=native)
    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")

    async with gateway(
        settings,
        _config(provider),
        _unused_handler,
        chat_sessions=registry,
    ) as (app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(),
            headers=auth_headers,
        )
        assert app.state.chat_sessions is registry

    assert response.status_code == 200
    assert response.headers["X-FreeProxy-Provider"] == provider_id
    assert seen
    assert factory_calls and factory_calls[0]["provider_id"] == provider_id
    assert factory_calls[0]["chat_sessions"] is registry
    assert (await registry.stats())["active_leases"] == 0


@pytest.mark.asyncio
async def test_native_without_chat_reuse_has_no_chat_key(tmp_path, monkeypatch, auth_headers):
    seen: list[dict[str, str]] = []
    monkeypatch.setattr(
        main_module,
        "create_deepseek_app",
        lambda *args, **kwargs: _fake_native_app(seen, sse=SSE_BODY),
    )
    provider = make_provider(
        "deepseek",
        base_url="http://deepseek.native",
        prefix="deepseek",
        models=["deepseek-chat"],
        default_model="deepseek-chat",
        health_url="http://deepseek.native/health",
        auth_mode="none",
        auth_required=False,
        native="deepseek",
        chat_path="/v1/chat/completions",
        models_path="/v1/models",
    )
    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")

    async with gateway(settings, _config(provider), _unused_handler) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(stream=True),
            headers=auth_headers,
        )

    assert response.status_code == 200
    assert "x-freeproxy-chat-key" not in seen[0]


@pytest.mark.asyncio
async def test_chat_reuse_disabled_does_not_touch_leases(tmp_path, monkeypatch, auth_headers):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    seen: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(seen, body=_completion_body("stateless")),
    )
    provider = make_provider(
        "deepseek",
        base_url="http://deepseek.native",
        prefix="deepseek",
        models=["deepseek-chat"],
        default_model="deepseek-chat",
        health_url="http://deepseek.native/health",
        auth_mode="none",
        auth_required=False,
        native="deepseek",
        chat_path="/v1/chat/completions",
        models_path="/v1/models",
    )
    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")

    async with gateway(
        settings,
        _config(provider),
        _unused_handler,
        chat_sessions=registry,
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(),
            headers=auth_headers,
        )

    assert response.status_code == 200
    assert (await registry.stats())["active_leases"] == 0


@pytest.mark.asyncio
async def test_gateway_does_not_create_store_without_commit(tmp_path, monkeypatch, auth_headers):
    path = tmp_path / "chat_sessions.json"
    seen: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(seen, body=_completion_body("hi")),
    )
    settings = make_settings(chat_sessions_file=path)

    async with gateway(settings, _config(_deepseek()), _unused_handler) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(),
            headers=auth_headers,
        )

    assert response.status_code == 200
    assert seen
    assert not path.exists()


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/v1/chat/completions", _chat_payload()),
        ("/v1/responses", {"model": "auto", "input": "hello sticky chat"}),
    ],
)
@pytest.mark.asyncio
async def test_anonymous_requests_are_not_sticky(
    tmp_path, monkeypatch, path: str, payload: dict[str, Any]
):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    seen: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(seen, body=_completion_body("anonymous")),
    )
    acquire_calls: list[tuple[str, str]] = []
    original_acquire = registry.acquire

    async def counting_acquire(provider_id: str, conversation_key: str, **kwargs: Any):
        acquire_calls.append((provider_id, conversation_key))
        return await original_acquire(provider_id, conversation_key, **kwargs)

    monkeypatch.setattr(registry, "acquire", counting_acquire)
    settings = make_settings(
        api_keys="",
        allow_anonymous=True,
        chat_sessions_file=tmp_path / "chat_sessions.json",
    )

    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
        chat_sessions=registry,
    ) as (_app, client):
        response = await client.post(path, json=payload)

    assert response.status_code == 200
    assert seen
    # The upstream gets a plain request: no sticky header, no conversation lease.
    assert "x-freeproxy-chat-key" not in seen[0]
    assert acquire_calls == []
    assert (await registry.stats())["active_leases"] == 0


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/v1/chat/completions", _chat_payload(text="hi")),
        ("/v1/responses", {"model": "auto", "input": "hi"}),
    ],
)
@pytest.mark.asyncio
async def test_anonymous_explicit_session_header_is_sticky(
    tmp_path, monkeypatch, path: str, payload: dict[str, Any]
):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    seen: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(seen, body=_completion_body("anonymous")),
    )
    acquire_calls: list[tuple[str, str]] = []
    original_acquire = registry.acquire

    async def counting_acquire(provider_id: str, conversation_key: str, **kwargs: Any):
        acquire_calls.append((provider_id, conversation_key))
        return await original_acquire(provider_id, conversation_key, **kwargs)

    monkeypatch.setattr(registry, "acquire", counting_acquire)
    settings = make_settings(
        api_keys="",
        allow_anonymous=True,
        chat_sessions_file=tmp_path / "chat_sessions.json",
    )
    headers = {"X-Agent-Session": "anonymous-agent-session"}
    expected = derive_conversation_key(ANONYMOUS_ID, payload, headers)
    fallback = derive_conversation_key(ANONYMOUS_ID, payload, {})

    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
        chat_sessions=registry,
    ) as (_app, client):
        response = await client.post(path, json=payload, headers=headers)

    assert response.status_code == 200
    assert seen
    key = seen[0]["x-freeproxy-chat-key"]
    assert key == expected
    assert fallback == ""
    assert key != fallback
    assert acquire_calls == [("deepseek", expected)]
    assert (await registry.stats())["active_leases"] == 0


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/v1/chat/completions", _chat_payload()),
        ("/v1/responses", {"model": "auto", "input": "hello sticky chat"}),
    ],
)
@pytest.mark.parametrize("header_value", [b"///", b"\xe9\xe9"], ids=["slashes", "non-ascii"])
@pytest.mark.asyncio
async def test_anonymous_invalid_session_header_stays_stateless(
    tmp_path, monkeypatch, path: str, payload: dict[str, Any], header_value: bytes
):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    seen: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(seen, body=_completion_body("anonymous")),
    )
    settings = make_settings(
        api_keys="",
        allow_anonymous=True,
        chat_sessions_file=tmp_path / "chat_sessions.json",
    )
    headers = httpx.Headers([(b"X-Agent-Session", header_value)])

    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
        chat_sessions=registry,
    ) as (_app, client):
        response = await client.post(path, json=payload, headers=headers)

    assert response.status_code == 200
    assert seen
    assert "x-freeproxy-chat-key" not in seen[0]
    assert (await registry.stats())["active_leases"] == 0


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/v1/chat/completions", _chat_payload(text="hi")),
        ("/v1/responses", {"model": "auto", "input": "hi"}),
    ],
)
@pytest.mark.asyncio
async def test_anonymous_explicit_session_with_stateless_header_is_not_sticky(
    tmp_path, monkeypatch, path: str, payload: dict[str, Any]
):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    seen: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(seen, body=_completion_body("anonymous")),
    )
    settings = make_settings(
        api_keys="",
        allow_anonymous=True,
        chat_sessions_file=tmp_path / "chat_sessions.json",
    )

    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
        chat_sessions=registry,
    ) as (_app, client):
        response = await client.post(
            path,
            json=payload,
            headers={
                "X-Agent-Session": "anonymous-agent-session",
                "X-FreeProxy-Stateless": "1",
            },
        )

    assert response.status_code == 200
    assert seen
    assert "x-freeproxy-chat-key" not in seen[0]
    assert (await registry.stats())["active_leases"] == 0


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"X-FreeProxy-Stateless": "1"}, True),
        ({"X-FreeProxy-Stateless": " TRUE "}, True),
        ({"x-freeproxy-stateless": "true"}, True),
        ({"x-freeproxy-stateless": "0"}, False),
        ({"x-freeproxy-stateless": "false"}, False),
        ({"X-FreeProxy-Stateless": None}, False),
        ({}, False),
        (httpx.Headers({"X-FreeProxy-Stateless": "1"}), True),
    ],
)
def test_is_stateless_request_accepts_plain_mappings(headers: Any, expected: bool):
    assert _is_stateless_request(headers) is expected


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/v1/chat/completions", _chat_payload()),
        ("/v1/responses", {"model": "auto", "input": "hello sticky chat"}),
    ],
)
@pytest.mark.parametrize("stateless_value", ["1", "true", "TRUE"])
@pytest.mark.asyncio
async def test_stateless_header_disables_sticky_and_is_not_forwarded(
    tmp_path, monkeypatch, auth_headers, path: str, payload: dict[str, Any], stateless_value: str
):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    seen: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(seen, body=_completion_body("stateless")),
    )
    acquire_calls: list[tuple[str, str]] = []
    original_acquire = registry.acquire

    async def counting_acquire(provider_id: str, conversation_key: str, **kwargs: Any):
        acquire_calls.append((provider_id, conversation_key))
        return await original_acquire(provider_id, conversation_key, **kwargs)

    monkeypatch.setattr(registry, "acquire", counting_acquire)
    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")

    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
        chat_sessions=registry,
    ) as (_app, client):
        response = await client.post(
            path,
            json=payload,
            headers={**auth_headers, "X-FreeProxy-Stateless": stateless_value},
        )

    assert response.status_code == 200
    assert seen
    assert "x-freeproxy-chat-key" not in seen[0]
    assert "x-freeproxy-stateless" not in seen[0]
    assert acquire_calls == []
    assert (await registry.stats())["active_leases"] == 0


@pytest.mark.parametrize("stateless_value", ["0", "false", ""])
@pytest.mark.asyncio
async def test_non_true_stateless_header_keeps_sticky(
    tmp_path, monkeypatch, auth_headers, stateless_value: str
):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    seen: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(seen, body=_completion_body("sticky")),
    )
    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")

    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
        chat_sessions=registry,
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(),
            headers={**auth_headers, "X-FreeProxy-Stateless": stateless_value},
        )

    assert response.status_code == 200
    assert seen
    assert seen[0]["x-freeproxy-chat-key"] == _conversation_key(_chat_payload())
    assert (await registry.stats())["active_leases"] == 0


@pytest.mark.asyncio
async def test_plain_upstream_never_receives_stateless_header(auth_headers):
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, json=_completion_body("ok"))

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(),
            headers={**auth_headers, "X-FreeProxy-Stateless": "1"},
        )

    assert response.status_code == 200
    assert seen
    assert "x-freeproxy-stateless" not in seen[0].headers


@pytest.mark.parametrize("name", ["providers.json", "providers.docker.json"])
def test_shipped_registry_enables_deepseek_chat_reuse_only(name: str):
    path = Path(__file__).resolve().parents[1] / "config" / name
    config = json.loads(path.read_text(encoding="utf-8"))
    providers = {provider["id"]: provider for provider in config["providers"]}
    assert providers["deepseek"].get("chat_reuse") is True
    for provider_id in ("qwen", "glm"):
        assert providers[provider_id].get("chat_reuse", False) is False


@pytest.mark.asyncio
async def test_authenticated_responses_requests_stay_sticky(tmp_path, monkeypatch, auth_headers):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    seen: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(seen, body=_completion_body("sticky")),
    )
    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")

    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
        chat_sessions=registry,
    ) as (_app, client):
        response = await client.post(
            "/v1/responses",
            json={"model": "auto", "input": "hello sticky chat"},
            headers=auth_headers,
        )

    assert response.status_code == 200
    assert seen
    assert seen[0]["x-freeproxy-chat-key"] == _conversation_key(_chat_payload())
    assert (await registry.stats())["active_leases"] == 0


def test_chat_service_defaults_to_no_sticky_reuse():
    # Defence in depth: omitting the opt-in flag must never enable sticky chat,
    # even when the provider and registry both support it.
    for method_name in ("chat", "forward_translated", "_forward"):
        parameter = inspect.signature(getattr(ProxyService, method_name)).parameters[
            "allow_chat_reuse"
        ]
        assert parameter.default is False


@pytest.mark.asyncio
async def test_direct_chat_call_without_flag_is_not_sticky(tmp_path, monkeypatch, auth_headers):
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    seen: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(seen, body=_completion_body("plain")),
    )
    acquire_calls: list[tuple[str, str]] = []
    original_acquire = registry.acquire

    async def counting_acquire(provider_id: str, conversation_key: str, **kwargs: Any):
        acquire_calls.append((provider_id, conversation_key))
        return await original_acquire(provider_id, conversation_key, **kwargs)

    monkeypatch.setattr(registry, "acquire", counting_acquire)

    original_chat = ProxyService.chat

    async def chat_without_flag(
        self: ProxyService,
        request: Request,
        payload: dict[str, Any],
        *,
        identity_id: str,
        limits: Any,
        request_id: str,
        allow_chat_reuse: bool = True,
    ) -> Response:
        # Mirrors a direct service caller that does not pass the opt-in flag;
        # the authenticated route itself passes ``allow_chat_reuse=True``.
        return await original_chat(
            self,
            request,
            payload,
            identity_id=identity_id,
            limits=limits,
            request_id=request_id,
        )

    monkeypatch.setattr(ProxyService, "chat", chat_without_flag)
    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")

    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
        chat_sessions=registry,
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(),
            headers=auth_headers,
        )

    assert response.status_code == 200
    assert seen
    assert "x-freeproxy-chat-key" not in seen[0]
    assert acquire_calls == []
    assert (await registry.stats())["active_leases"] == 0


def test_chat_session_settings_default_and_env(tmp_path, monkeypatch):
    default = make_settings(auth_store_path=tmp_path / "auth" / "tokens.json")
    assert default.chat_sessions_path == tmp_path / "auth" / "chat_sessions.json"
    assert default.chat_lock_timeout_seconds == 60.0
    assert default.chat_session_max_entries == 256

    monkeypatch.setenv("FP_CHAT_SESSIONS_FILE", str(tmp_path / "custom.json"))
    monkeypatch.setenv("FP_CHAT_LOCK_TIMEOUT_SECONDS", "5")
    monkeypatch.setenv("FP_CHAT_SESSION_MAX_ENTRIES", "7")
    configured = make_settings()
    assert configured.chat_sessions_path == tmp_path / "custom.json"
    assert configured.chat_lock_timeout_seconds == 5.0
    assert configured.chat_session_max_entries == 7


def test_chat_sessions_file_must_not_collide_with_private_files(tmp_path):
    # The registry rewrites its store; a collision with credentials, the
    # environment file or the provider registry would corrupt them, so the
    # effective path is rejected without echoing it.
    collisions = [
        {
            "chat_sessions_file": tmp_path / "tokens.json",
            "auth_store_path": tmp_path / "tokens.json",
        },
        {
            "chat_sessions_file": tmp_path / "providers.json",
            "providers_file": tmp_path / "providers.json",
        },
        {
            "chat_sessions_file": tmp_path / "nested" / ".." / "tokens.json",
            "auth_store_path": tmp_path / "tokens.json",
        },
        {"chat_sessions_file": Path(".env")},
        {"chat_sessions_file": Path("config/providers.json")},
        {"chat_sessions_file": Path("config/providers.local.json")},
    ]
    for overrides in collisions:
        with pytest.raises(ValidationError, match="FP_CHAT_SESSIONS_FILE") as info:
            make_settings(**overrides)
        message = str(info.value)
        assert "must not point at" in message
        assert str(tmp_path) not in message


@pytest.mark.parametrize("name", ["chat_sessions.json", "CHAT_SESSIONS.JSON"])
def test_derived_chat_sessions_path_must_not_collide_with_token_store(tmp_path, name):
    # The default derives ``auth_store_path.parent / "chat_sessions.json"``, so
    # a token store with that name (any case) would be overwritten on commit.
    with pytest.raises(ValidationError, match="chat_sessions_path") as info:
        make_settings(auth_store_path=tmp_path / name)

    message = str(info.value)
    assert "must not point at" in message
    assert str(tmp_path) not in message


@pytest.mark.parametrize("existing", [False, True])
def test_chat_sessions_path_case_only_collision_is_rejected(tmp_path, existing):
    auth_store = tmp_path / "tokens.json"
    if existing:
        auth_store.write_text("{}", encoding="utf-8")

    with pytest.raises(ValidationError, match="FP_CHAT_SESSIONS_FILE"):
        make_settings(
            auth_store_path=auth_store,
            chat_sessions_file=tmp_path / "TOKENS.JSON",
        )


def test_chat_sessions_file_distinct_path_and_default_are_accepted(tmp_path):
    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")
    assert settings.chat_sessions_path == tmp_path / "chat_sessions.json"

    # The default (None) derives the path from the token store and is unchanged.
    default = make_settings(auth_store_path=tmp_path / "auth" / "tokens.json")
    assert default.chat_sessions_file is None
    assert default.chat_sessions_path == tmp_path / "auth" / "chat_sessions.json"


def test_chat_reuse_requires_native_provider():
    with pytest.raises(ValidationError, match="chat_reuse is only supported"):
        make_provider(
            "glm",
            base_url="http://glm.test/v1",
            prefix="glm",
            models=["glm-4.7"],
            default_model="glm-4.7",
            api_key="glm-upstream-key",
            chat_reuse=True,
        )
    for native in ("arena", "giga"):
        with pytest.raises(ValidationError, match="chat_reuse is only supported"):
            ProviderConfig(
                id=native,
                name=native.title(),
                base_url=f"http://{native}.native",
                auth_mode="none",
                auth_required=False,
                native=native,
                models=["m"],
                default_model="m",
                chat_reuse=True,
            )


@pytest.mark.parametrize("reused", ["true", "false"])
@pytest.mark.parametrize("stream", [True, False], ids=["stream", "json"])
@pytest.mark.asyncio
async def test_gateway_forwards_native_chat_reused_header(
    tmp_path, monkeypatch, auth_headers, reused: str, stream: bool
):
    seen: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(
            seen,
            sse=SSE_BODY if stream else None,
            body=None if stream else _completion_body("ok"),
            headers={
                "X-FreeProxy-Chat-Reused": reused,
                # Arbitrary internal/upstream headers must never leak.
                "X-FreeProxy-Chat-Key": "should-not-leak",
                "X-Native-Internal": "should-not-leak",
            },
        ),
    )
    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")

    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(stream=stream),
            headers=auth_headers,
        )

    assert response.status_code == 200
    if stream:
        assert response.headers["X-FreeProxy-Chat-Reused"] == reused
    else:
        # Documented contract: the reuse flag is streaming-only.
        assert "x-freeproxy-chat-reused" not in {key.lower() for key in response.headers}
    assert "x-freeproxy-chat-key" not in {key.lower() for key in response.headers}
    assert "x-native-internal" not in {key.lower() for key in response.headers}


@pytest.mark.parametrize("value", ["yes", "TRUE", "1", ""])
@pytest.mark.asyncio
async def test_gateway_drops_unknown_native_chat_reused_value(
    tmp_path, monkeypatch, auth_headers, value: str
):
    seen: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(
            seen,
            sse=SSE_BODY,
            headers={"X-FreeProxy-Chat-Reused": value},
        ),
    )
    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")

    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(stream=True),
            headers=auth_headers,
        )

    assert response.status_code == 200
    assert "x-freeproxy-chat-reused" not in {key.lower() for key in response.headers}


@pytest.mark.asyncio
async def test_gateway_ignores_chat_reused_from_plain_upstream(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(
            200,
            content=SSE_BODY,
            headers={
                "content-type": "text/event-stream",
                "X-FreeProxy-Chat-Reused": "true",
                "X-Upstream-Internal": "should-not-leak",
            },
        )

    # A plain HTTP provider is not a native app: the reuse flag is meaningful
    # only for native sticky chat and must not be forwarded from anywhere else.
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(stream=True),
            headers=auth_headers,
        )

    assert response.status_code == 200
    assert "x-freeproxy-chat-reused" not in {key.lower() for key in response.headers}
    assert "x-upstream-internal" not in {key.lower() for key in response.headers}


@pytest.mark.asyncio
async def test_gateway_ignores_chat_reused_when_sticky_is_disabled(
    tmp_path, monkeypatch, auth_headers
):
    seen: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(
            seen,
            sse=SSE_BODY,
            headers={"X-FreeProxy-Chat-Reused": "true"},
        ),
    )
    provider = make_provider(
        "deepseek",
        base_url="http://deepseek.native",
        prefix="deepseek",
        models=["deepseek-chat"],
        default_model="deepseek-chat",
        health_url="http://deepseek.native/health",
        auth_mode="none",
        auth_required=False,
        native="deepseek",
        chat_path="/v1/chat/completions",
        models_path="/v1/models",
        chat_reuse=False,
    )
    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")

    async with gateway(
        settings,
        _config(provider),
        _unused_handler,
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(stream=True),
            headers=auth_headers,
        )

    assert response.status_code == 200
    assert seen
    # Sticky chat was never requested, so a native reuse header is meaningless.
    assert "x-freeproxy-chat-key" not in seen[0]
    assert "x-freeproxy-chat-reused" not in {key.lower() for key in response.headers}


@pytest.mark.asyncio
async def test_gateway_ignores_chat_reused_for_stateless_request(
    tmp_path, monkeypatch, auth_headers
):
    seen: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(
            seen,
            sse=SSE_BODY,
            headers={"X-FreeProxy-Chat-Reused": "true"},
        ),
    )
    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")

    async with gateway(
        settings,
        _config(_deepseek()),
        _unused_handler,
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(stream=True),
            headers={**auth_headers, "X-FreeProxy-Stateless": "1"},
        )

    assert response.status_code == 200
    assert seen
    assert "x-freeproxy-chat-key" not in seen[0]
    assert "x-freeproxy-chat-reused" not in {key.lower() for key in response.headers}


@pytest.mark.asyncio
async def test_gateway_ignores_chat_reused_on_non_reuse_target_in_mixed_alias(
    tmp_path, monkeypatch, auth_headers
):
    deepseek_seen: list[dict[str, str]] = []
    glm_seen: list[dict[str, str]] = []
    _install_native(
        monkeypatch,
        "deepseek",
        _fake_native_app(
            deepseek_seen,
            status_code=503,
            body={
                "error": {
                    "message": "busy",
                    "type": "upstream_error",
                    "code": "upstream_error",
                }
            },
        ),
    )
    _install_native(
        monkeypatch,
        "glm",
        _fake_native_app(
            glm_seen,
            sse=SSE_BODY,
            headers={"X-FreeProxy-Chat-Reused": "true"},
        ),
    )
    glm_provider = make_provider(
        "glm",
        base_url="http://glm.native",
        prefix="glm",
        models=["glm-4.7"],
        default_model="glm-4.7",
        api_key="",
        health_url="http://glm.native/health",
        auth_mode="none",
        auth_required=False,
        native="glm",
        chat_path="/v1/chat/completions",
        models_path="/v1/models",
        chat_reuse=False,
    )
    config = ProxyConfig(
        providers=[_deepseek(), glm_provider],
        aliases={"auto": ["deepseek/deepseek-chat", "glm/glm-4.7"]},
    )
    settings = make_settings(chat_sessions_file=tmp_path / "chat_sessions.json")

    async with gateway(settings, config, _unused_handler) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(stream=True),
            headers=auth_headers,
        )

    assert response.status_code == 200
    assert deepseek_seen and glm_seen
    # Sticky was requested for the alias, but GLM itself has chat_reuse off.
    assert "x-freeproxy-chat-key" in deepseek_seen[0]
    assert "x-freeproxy-chat-key" not in glm_seen[0]
    assert "x-freeproxy-chat-reused" not in {key.lower() for key in response.headers}


@pytest.mark.parametrize("sticky", [True, False], ids=["sticky", "stateless"])
@pytest.mark.asyncio
async def test_verification_retry_forwards_chat_reused_only_for_sticky_stream(
    tmp_path, monkeypatch, auth_headers, sticky: bool
):
    seen: list[dict[str, str]] = []
    attempts = 0
    native = FastAPI()

    @native.post("/v1/chat/completions")
    async def chat(request: Request) -> Response:
        nonlocal attempts
        seen.append(dict(request.headers))
        attempts += 1
        if attempts == 1:
            return JSONResponse(
                status_code=503,
                content={
                    "error": {
                        "message": "captcha required",
                        "type": "upstream_error",
                        "code": "captcha_failed",
                        "param": None,
                        "verification_reason": "captcha",
                        "verification_action": "browser_captcha",
                    }
                },
            )
        return Response(
            content=SSE_BODY,
            media_type="text/event-stream",
            headers={"X-FreeProxy-Chat-Reused": "true"},
        )

    _install_native(monkeypatch, "deepseek", native)
    provider = make_provider(
        "deepseek",
        base_url="http://deepseek.native",
        prefix="deepseek",
        models=["deepseek-chat"],
        default_model="deepseek-chat",
        api_key="",
        health_url="http://deepseek.native/health",
        auth_mode="none",
        auth_required=False,
        native="deepseek",
        chat_path="/v1/chat/completions",
        models_path="/v1/models",
        chat_reuse=True,
        verification=True,
    )
    settings = make_settings(
        chat_sessions_file=tmp_path / "chat_sessions.json",
        verification_mode="hybrid",
        verification_hold_seconds=2,
        verification_ttl_seconds=30,
    )
    headers = dict(auth_headers)
    if not sticky:
        headers["X-FreeProxy-Stateless"] = "1"

    async with gateway(settings, _config(provider), _unused_handler) as (app, client):
        pending = asyncio.create_task(
            client.post(
                "/v1/chat/completions",
                json=_chat_payload(stream=True),
                headers=headers,
            )
        )
        sessions = []
        deadline = asyncio.get_running_loop().time() + 3
        while asyncio.get_running_loop().time() < deadline and not sessions:
            sessions = await app.state.verification_broker.list_sessions(provider="deepseek")
            if not sessions:
                await asyncio.sleep(0.01)
        assert sessions
        completed = await client.post(
            f"/admin/verifications/{sessions[0].id}/complete",
            headers={"X-Admin-Key": "admin-key-0123456789abcdef"},
        )
        assert completed.status_code == 200
        response = await asyncio.wait_for(pending, timeout=5)

    assert response.status_code == 200
    assert attempts == 2
    if sticky:
        assert "x-freeproxy-chat-key" in seen[0]
        assert response.headers["X-FreeProxy-Chat-Reused"] == "true"
    else:
        assert "x-freeproxy-chat-key" not in seen[0]
        assert "x-freeproxy-chat-reused" not in {key.lower() for key in response.headers}
