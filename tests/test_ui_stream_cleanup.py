"""Cleanup regression for the UI playground test-chat stream.

The UI must keep reading the inner gateway response until EOF. Closing it as
soon as the upstream ``[DONE]`` frame arrives cancels the gateway's own cleanup
(``runtime.record_success``/metrics) and the native completion's ``aclose()``,
which deletes a stateless upstream chat.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from freeproxy.auth.store import TokenStore
from freeproxy.config import ProxyConfig
from freeproxy.native.pow import PowSolver
from freeproxy.ui.stream import UITestChatStream

from .conftest import gateway, make_provider, make_settings

CLIENT_KEY = "client-key-sentinel-000000000000"
CSRF_META = re.compile(r'name="csrf-token" content="([^"]+)"')
SYSTEM = {"role": "system", "content": "be brief"}

_AUTH_VALUES: dict[str, Any] = {
    "token": "deepseek-web-token",
    "cookie": "ds_session_id=abc",
    "hif_dliq": "dliq",
    "hif_leim": "leim",
    "wasm_url": "http://wasm.test/test.wasm",
}


@pytest.fixture(autouse=True)
def _fast_pow(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_solve(self: PowSolver, challenge: dict[str, Any]) -> int:
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)


def _store(tmp_path: Path) -> Path:
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("deepseek", _AUTH_VALUES)
    return store.path


def _answer(content: str) -> bytes:
    events = [
        {
            "v": {
                "response": {
                    "message_id": "m1",
                    "fragments": [{"type": "RESPONSE", "content": content}],
                    "finish_reason": "stop",
                }
            }
        }
    ]
    body = b"".join(
        b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\n\n" for event in events
    )
    return body + b"data: [DONE]\n\n"


def _error_answer() -> bytes:
    event = {"type": "error", "code": 50000, "content": "boom"}
    return b"data: " + json.dumps(event).encode() + b"\n\ndata: [DONE]\n\n"


def _native_upstream(
    answer: bytes,
    delete_started: asyncio.Event,
    delete_completed: asyncio.Event,
):
    async def upstream(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/chat_session/create"):
            return httpx.Response(
                200,
                json={"data": {"biz_data": {"chat_session": {"id": "session-1"}}}},
            )
        if path.endswith("/chat_session/delete"):
            delete_started.set()
            await asyncio.sleep(0.5)
            delete_completed.set()
            return httpx.Response(200, json={"code": 0})
        if path.endswith("/create_pow_challenge"):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "biz_data": {
                            "challenge": {
                                "algorithm": "sha3",
                                "challenge": "challenge",
                                "salt": "salt",
                                "expire_at": 2_000_000_000,
                                "difficulty": 100,
                                "signature": "sig",
                            }
                        }
                    }
                },
            )
        if path.endswith("/chat/completion"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=answer,
            )
        raise AssertionError(f"unexpected upstream path: {path}")

    return upstream


def _native_config() -> ProxyConfig:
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
    return ProxyConfig(
        providers=[provider],
        aliases={"auto": ["deepseek/deepseek-chat"]},
    )


def _parse_events(text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].lstrip())
        if not data_lines:
            continue
        events.append((name, json.loads("\n".join(data_lines))))
    return events


def _event_names(text: str) -> list[str]:
    return [name for name, _payload in _parse_events(text)]


@pytest.mark.asyncio
async def test_ui_stream_defers_in_stream_error_until_upstream_eof() -> None:
    release = asyncio.Event()
    upstream_eof = asyncio.Event()

    async def fake_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await receive()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n',
                "more_body": True,
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b'data: {"error":{"message":"boom","code":"stream_error"}}\n\n',
                "more_body": True,
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b"data: [DONE]\n\n",
                "more_body": True,
            }
        )
        # The inner gateway has not finished its failure cleanup yet.
        await release.wait()
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        upstream_eof.set()

    stream = UITestChatStream(
        fake_app,
        model="auto",
        max_tokens=1,
        api_key=None,
        prompt="hi",
    )
    events: list[bytes] = []

    async def consume() -> None:
        async for chunk in stream:
            events.append(chunk)

    task = asyncio.create_task(consume())
    try:
        for _ in range(50):
            await asyncio.sleep(0.01)
            if any(b"event: delta" in event for event in events):
                break
        assert any(b"event: delta" in event for event in events)
        # The error frame was consumed, but the UI must not report it nor close
        # the inner gateway before the upstream reaches EOF.
        assert not any(b"event: error" in event for event in events)
        assert not upstream_eof.is_set()
        assert stream.closed is False
    finally:
        release.set()
        await asyncio.wait_for(task, timeout=1)

    assert upstream_eof.is_set()
    assert stream.closed is True
    assert sum(b"event: error" in event for event in events) == 1
    assert b"event: done" not in b"".join(events)
    error_event = next(event for event in events if b"event: error" in event)
    assert b'"code":"stream_error"' in error_event


@pytest.mark.asyncio
async def test_ui_stream_reports_incomplete_without_terminal_frame() -> None:
    async def fake_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await receive()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n',
                "more_body": False,
            }
        )

    stream = UITestChatStream(
        fake_app,
        model="auto",
        max_tokens=1,
        api_key=None,
        prompt="hi",
    )
    body = b"".join([chunk async for chunk in stream]).decode()

    assert stream.closed is True
    assert _event_names(body) == ["meta", "delta", "error"]
    error = _parse_events(body)[-1][1]
    assert error["code"] == "upstream_stream_incomplete"


@pytest.mark.asyncio
async def test_ui_stream_waits_for_upstream_eof_after_done() -> None:
    release = asyncio.Event()
    upstream_eof = asyncio.Event()

    async def fake_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await receive()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n',
                "more_body": True,
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b"data: [DONE]\n\n",
                "more_body": True,
            }
        )
        # The inner gateway has not finished its response/cleanup yet.
        await release.wait()
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        upstream_eof.set()

    stream = UITestChatStream(
        fake_app,
        model="auto",
        max_tokens=1,
        api_key=None,
        prompt="hi",
    )
    events: list[bytes] = []

    async def consume() -> None:
        async for chunk in stream:
            events.append(chunk)

    task = asyncio.create_task(consume())
    try:
        for _ in range(50):
            await asyncio.sleep(0.01)
            if any(b"event: delta" in event for event in events):
                break
        assert any(b"event: delta" in event for event in events)
        # [DONE] was consumed, but the UI must not report completion nor close
        # the inner gateway before the upstream reaches EOF.
        assert not any(b"event: done" in event for event in events)
        assert not upstream_eof.is_set()
        assert stream.closed is False
    finally:
        release.set()
        await asyncio.wait_for(task, timeout=1)

    assert upstream_eof.is_set()
    assert stream.closed is True
    assert sum(b"event: done" in event for event in events) == 1
    assert b"event: error" not in b"".join(events)


@pytest.mark.asyncio
async def test_ui_test_chat_lets_gateway_and_native_finish_cleanup(tmp_path) -> None:
    store = _store(tmp_path)
    delete_started = asyncio.Event()
    delete_completed = asyncio.Event()

    upstream = _native_upstream(_answer("hello"), delete_started, delete_completed)

    async def unused(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("unexpected HTTP transport call")

    settings = make_settings(
        admin_api_key="",
        api_keys=CLIENT_KEY,
        auth_store_path=store,
    )

    async with gateway(
        settings,
        _native_config(),
        unused,
        native_http_transports={"deepseek": httpx.MockTransport(upstream)},
    ) as (app, client):
        page = await client.get("/ui")
        match = CSRF_META.search(page.text)
        assert match is not None
        response = await client.post(
            "/ui/api/test-chat",
            json={"model": "auto", "messages": [SYSTEM, {"role": "user", "content": "hi"}]},
            headers={"X-CSRF-Token": match.group(1)},
        )

        assert response.status_code == 200
        events = _parse_events(response.text)
        assert [name for name, _payload in events][-1] == "done"
        assert "error" not in [name for name, _payload in events]
        # A stateless native turn deletes its upstream chat in aclose(); the UI
        # must let that cleanup finish instead of cancelling the gateway.
        assert delete_started.is_set()
        assert delete_completed.is_set()
        assert app.state.metrics.for_provider("deepseek").successes == 1


@pytest.mark.asyncio
async def test_ui_test_chat_lets_native_finish_failure_cleanup(tmp_path) -> None:
    store = _store(tmp_path)
    delete_started = asyncio.Event()
    delete_completed = asyncio.Event()
    upstream = _native_upstream(_error_answer(), delete_started, delete_completed)

    async def unused(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("unexpected HTTP transport call")

    settings = make_settings(
        admin_api_key="",
        api_keys=CLIENT_KEY,
        auth_store_path=store,
    )

    async with gateway(
        settings,
        _native_config(),
        unused,
        native_http_transports={"deepseek": httpx.MockTransport(upstream)},
    ) as (app, client):
        page = await client.get("/ui")
        match = CSRF_META.search(page.text)
        assert match is not None
        response = await client.post(
            "/ui/api/test-chat",
            json={"model": "auto", "prompt": "hi"},
            headers={"X-CSRF-Token": match.group(1)},
        )

        assert response.status_code == 200
        events = _parse_events(response.text)
        names = [name for name, _payload in events]
        # An in-stream error is reported once, and only after the inner gateway
        # has drained the native failure and finished its cleanup.
        assert names[-1] == "error"
        assert "done" not in names
        assert delete_started.is_set()
        assert delete_completed.is_set()
        provider_metrics = app.state.metrics.for_provider("deepseek")
        assert provider_metrics.successes == 0
        assert provider_metrics.errors >= 1


@pytest.mark.asyncio
async def test_ui_stream_reports_done_when_cleanup_fails_after_done() -> None:
    async def fake_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await receive()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n',
                "more_body": True,
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b"data: [DONE]\n\n",
                "more_body": True,
            }
        )
        # The ASGI transport surfaces this as httpx.ReadError while the UI is
        # draining after [DONE]; the client already has a complete answer.
        raise RuntimeError("simulated cleanup failure")

    stream = UITestChatStream(
        fake_app,
        model="auto",
        max_tokens=1,
        api_key=None,
        prompt="hi",
    )
    body = b"".join([chunk async for chunk in stream]).decode()

    assert stream.closed is True
    assert _event_names(body) == ["meta", "delta", "done"]
    assert _parse_events(body)[-1][1] == {"finish_reason": "stop"}


@pytest.mark.asyncio
async def test_ui_stream_reports_done_when_finish_reason_survives_cleanup_failure() -> None:
    async def fake_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await receive()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": (
                    b'data: {"choices":[{"delta":{"content":"Hel"},"finish_reason":"stop"}]}\n\n'
                ),
                "more_body": True,
            }
        )
        # No [DONE]: the transport surfaces httpx.ReadError during cleanup.
        raise RuntimeError("simulated cleanup failure")

    stream = UITestChatStream(
        fake_app,
        model="auto",
        max_tokens=1,
        api_key=None,
        prompt="hi",
    )
    body = b"".join([chunk async for chunk in stream]).decode()

    assert stream.closed is True
    assert _event_names(body) == ["meta", "delta", "done"]
    assert _parse_events(body)[-1][1] == {"finish_reason": "stop"}


@pytest.mark.asyncio
async def test_ui_stream_reports_empty_when_done_has_no_payload_then_fails() -> None:
    async def fake_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await receive()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b"data: [DONE]\n\n",
                "more_body": True,
            }
        )
        raise RuntimeError("simulated cleanup failure")

    stream = UITestChatStream(
        fake_app,
        model="auto",
        max_tokens=1,
        api_key=None,
        prompt="hi",
    )
    body = b"".join([chunk async for chunk in stream]).decode()

    assert stream.closed is True
    assert _event_names(body) == ["meta", "error"]
    assert _parse_events(body)[-1][1]["code"] == "upstream_stream_empty"
