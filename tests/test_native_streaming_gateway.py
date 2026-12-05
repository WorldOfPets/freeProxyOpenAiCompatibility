"""Gateway-level integration tests for the native streaming ASGI transport."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from asgi_lifespan import LifespanManager

import freeproxy.main as gateway_main
from freeproxy.config import ProxyConfig, Settings
from freeproxy.main import create_app
from freeproxy.native.transport import StreamingASGITransport

from .conftest import gateway, make_provider, make_settings

SSE_HEADERS = [(b"content-type", b"text/event-stream; charset=utf-8")]
JSON_HEADERS = [(b"content-type", b"application/json")]


def _native_config(*, timeout_seconds: float = 30.0) -> ProxyConfig:
    provider = make_provider(
        "deepseek",
        base_url="http://deepseek.test/v1",
        prefix="deepseek",
        models=["deepseek-chat"],
        default_model="deepseek-chat",
        api_key="deepseek-upstream-key",
        session_header=True,
        timeout_seconds=timeout_seconds,
    ).model_copy(update={"native": "deepseek"})
    return ProxyConfig(
        providers=[provider],
        aliases={"auto": ["deepseek/deepseek-chat"]},
    )


class _FakeNativeApp:
    """Minimal ASGI app standing in for a native provider app."""

    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.state = SimpleNamespace()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await self._handler(scope, receive, send)


def _install_native_app(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    native_app = _FakeNativeApp(handler)

    def fake_create_deepseek_app(*args: Any, **kwargs: Any) -> _FakeNativeApp:
        return native_app

    monkeypatch.setattr(gateway_main, "create_deepseek_app", fake_create_deepseek_app)


async def _unused_upstream(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected direct upstream call: {request.url}")


@asynccontextmanager
async def _streaming_gateway(
    settings: Settings, config: ProxyConfig
) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    """Gateway client that can observe the response before the app finishes."""
    app = create_app(
        settings,
        config,
        http_transport=httpx.MockTransport(_unused_upstream),
        start_discovery=False,
    )
    async with (
        LifespanManager(app),
        httpx.AsyncClient(
            transport=StreamingASGITransport(app=app),
            base_url="http://127.0.0.1",
            timeout=5.0,
        ) as client,
    ):
        yield app, client


def _chat_payload(*, stream: bool) -> dict[str, Any]:
    return {
        "model": "deepseek/deepseek-chat",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": stream,
    }


@pytest.mark.asyncio
async def test_gateway_streams_first_byte_before_native_app_finishes(
    monkeypatch: pytest.MonkeyPatch, auth_headers: dict[str, str]
) -> None:
    async def handler(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": SSE_HEADERS})
        await send(
            {
                "type": "http.response.body",
                "body": b'data: {"choices":[{"index":0,"delta":{"content":"first"}}]}\n\n',
                "more_body": True,
            }
        )
        await asyncio.sleep(0.4)
        await send(
            {
                "type": "http.response.body",
                "body": b"data: [DONE]\n\n",
                "more_body": False,
            }
        )

    _install_native_app(monkeypatch, handler)
    async with (
        _streaming_gateway(make_settings(), _native_config()) as (app, client),
        client.stream(
            "POST",
            "/v1/chat/completions",
            json=_chat_payload(stream=True),
            headers=auth_headers,
        ) as response,
    ):
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        started = time.perf_counter()
        first_elapsed: float | None = None
        chunks: list[bytes] = []
        async for chunk in response.aiter_bytes():
            if first_elapsed is None:
                first_elapsed = time.perf_counter() - started
            chunks.append(chunk)
        elapsed = time.perf_counter() - started

    assert first_elapsed is not None
    assert first_elapsed < 0.3
    assert elapsed >= 0.35
    body = b"".join(chunks)
    assert b"first" in body
    assert b"[DONE]" in body
    assert app.state.runtimes["deepseek"].active_requests == 0


@pytest.mark.asyncio
async def test_provider_timeout_returns_503_and_cancels_native_app(
    monkeypatch: pytest.MonkeyPatch, auth_headers: dict[str, str]
) -> None:
    cancelled = asyncio.Event()

    async def handler(scope: Any, receive: Any, send: Any) -> None:
        try:
            await asyncio.sleep(0.4)
        finally:
            cancelled.set()
        await send({"type": "http.response.start", "status": 200, "headers": SSE_HEADERS})
        await send({"type": "http.response.body", "body": b"data: [DONE]\n\n", "more_body": False})

    _install_native_app(monkeypatch, handler)
    config = _native_config(timeout_seconds=0.05)
    async with gateway(make_settings(), config, _unused_upstream) as (_app, client):
        started = time.perf_counter()
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(stream=False),
            headers=auth_headers,
        )
        elapsed = time.perf_counter() - started

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "provider_unavailable"
    assert elapsed < 0.35
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_gateway_emits_stream_too_large_error(
    monkeypatch: pytest.MonkeyPatch, auth_headers: dict[str, str]
) -> None:
    async def handler(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": SSE_HEADERS})
        await send({"type": "http.response.body", "body": b"x" * 700, "more_body": True})
        await send({"type": "http.response.body", "body": b"y" * 700, "more_body": True})
        await send({"type": "http.response.body", "body": b"data: [DONE]\n\n", "more_body": False})

    _install_native_app(monkeypatch, handler)
    settings = make_settings(max_upstream_bytes=1024)
    async with (
        gateway(settings, _native_config(), _unused_upstream) as (_app, client),
        client.stream(
            "POST",
            "/v1/chat/completions",
            json=_chat_payload(stream=True),
            headers=auth_headers,
        ) as response,
    ):
        assert response.status_code == 200
        body = b"".join([chunk async for chunk in response.aiter_bytes()])

    assert b"stream_too_large" in body


@pytest.mark.asyncio
async def test_non_streaming_native_response_through_gateway(
    monkeypatch: pytest.MonkeyPatch, auth_headers: dict[str, str]
) -> None:
    completion_payload = {
        "id": "chatcmpl-native",
        "object": "chat.completion",
        "created": 0,
        "model": "deepseek-chat",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "native hello"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    }

    async def handler(scope: Any, receive: Any, send: Any) -> None:
        body = json.dumps(completion_payload).encode()
        await send({"type": "http.response.start", "status": 200, "headers": JSON_HEADERS})
        await send({"type": "http.response.body", "body": body, "more_body": False})

    _install_native_app(monkeypatch, handler)
    async with gateway(make_settings(), _native_config(), _unused_upstream) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=_chat_payload(stream=False),
            headers=auth_headers,
        )

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "native hello"
