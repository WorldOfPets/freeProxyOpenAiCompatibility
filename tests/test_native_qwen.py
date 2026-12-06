from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import Any

import httpx
import pytest

from freeproxy.auth.store import TokenStore
from freeproxy.config import ProxyConfig
from freeproxy.native.qwen import (
    MAX_SSE_LINE_CHARS,
    MODEL_ALIASES,
    MODELS,
    QwenBrowserTransport,
    QwenStreamParser,
    build_chat_payload,
    build_create_chat_payload,
    create_qwen_app,
    normalize_model,
)

from .conftest import gateway, make_provider, make_settings


def _store(tmp_path: Path) -> Path:
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("qwen", {"token": "qwen-token", "cookies": []})
    return store.path


class FakeQwenCompletion:
    def __init__(self, payloads: list[dict[str, Any]]) -> None:
        self.payloads = payloads
        self.parser = QwenStreamParser()
        self.closed = False

    async def deltas(self):
        for payload in self.payloads:
            content, reasoning = self.parser.handle_payload(payload)
            if content or reasoning:
                yield content, reasoning

    async def aclose(self) -> None:
        self.closed = True


class FakeQwenTransport:
    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.models: list[str] = []
        self.closed = False

    async def open_completion(self, prompt, model, tools):
        self.prompts.append(prompt)
        self.models.append(model)
        return FakeQwenCompletion(
            [
                {
                    "response.created": {"response_id": "resp-1"},
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": "hello ", "reasoning_content": "why"},
                        }
                    ],
                },
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": "world", "status": "finished"},
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 3,
                        "completion_tokens": 2,
                        "total_tokens": 5,
                    },
                },
            ]
        )

    async def aclose(self) -> None:
        self.closed = True


def test_qwen_payload_builders():
    create = build_create_chat_payload("qwen3.7-max")
    assert create["models"] == ["qwen3.7-max"]
    assert create["chat_type"] == "t2t"
    payload = build_chat_payload("hi", "qwen3.7-max", "chat-1")
    assert payload["chat_id"] == "chat-1"
    assert payload["messages"][0]["content"] == "hi"
    assert payload["messages"][0]["models"] == ["qwen3.7-max"]
    assert payload["stream"] is True


def test_qwen_parser_reasoning_and_finish():
    parser = QwenStreamParser()
    content, reasoning = parser.handle_payload(
        {
            "response.created": {"response_id": "r1"},
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "content": "answer",
                        "reasoning_content": "think",
                    },
                }
            ],
        }
    )
    assert content == "answer"
    assert reasoning == "think"
    assert parser.response_id == "r1"
    parser.handle_payload({"choices": [{"index": 0, "delta": {"status": "finished"}}]})
    assert parser.finished


def test_qwen_parser_error_chunk():
    parser = QwenStreamParser()
    parser.handle_payload({"code": "RateLimited", "detail": "slow down"})
    assert parser.error is not None
    assert parser.error.status_code == 429


def test_qwen_parser_thinking_summary_finish_keeps_completion_open():
    parser = QwenStreamParser()
    content, reasoning = parser.handle_payload(
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "reasoning_content": "why",
                        "phase": "thinking_summary",
                        "status": "finished",
                    },
                }
            ]
        }
    )
    assert (content, reasoning) == ("", "why")
    assert parser.finished is False
    assert parser.saw_finish is False

    content, _ = parser.handle_payload(
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": "answer", "phase": "answer", "status": "finished"},
                }
            ]
        }
    )
    assert content == "answer"
    assert parser.finished is True
    assert parser.saw_finish is True
    assert parser.content == "answer"


@pytest.mark.parametrize(
    ("payload", "status", "code"),
    [
        (
            {"data": {"code": "Unauthorized", "details": "Token has expired"}},
            401,
            "upstream_auth_error",
        ),
        (
            {"success": False, "data": {"code": "Not_Found", "details": "Model not found"}},
            404,
            "model_not_found",
        ),
        ({"code": "RateLimited", "detail": "slow down"}, 429, "upstream_rate_limited"),
        ({"code": "Internal_Error", "detail": "boom"}, 502, "upstream_error"),
    ],
)
def test_qwen_parser_maps_inline_error_envelopes(payload, status, code):
    parser = QwenStreamParser()
    assert parser.handle_payload(payload) == ("", "")
    assert parser.error is not None
    assert (parser.error.status_code, parser.error.code) == (status, code)
    assert parser.finished is True


def test_qwen_parser_maps_inline_waf_with_verification_fields():
    parser = QwenStreamParser()
    parser.handle_payload({"data": {"details": "_____tmd_____/punish"}})

    assert parser.error is not None
    assert parser.error.status_code == 503
    assert parser.error.code == "upstream_waf_blocked"
    assert parser.error.verification_reason == "waf"
    assert parser.error.verification_action == "browser_captcha"
    assert parser.finished is True


def test_qwen_parser_does_not_flag_answer_frames_as_errors():
    parser = QwenStreamParser()
    content, _ = parser.handle_payload(
        {
            "choices": [{"index": 0, "delta": {"content": "hi"}}],
            "code": "text",
            "detail": "x",
        }
    )
    assert content == "hi"
    assert parser.error is None
    assert parser.finished is False


def test_qwen_parser_maps_nested_data_error():
    parser = QwenStreamParser()
    parser.handle_payload(
        {"data": {"error": {"code": "Unauthorized", "details": "Token has expired"}}}
    )
    assert parser.error is not None
    assert (parser.error.status_code, parser.error.code) == (401, "upstream_auth_error")


def test_qwen_parser_ignores_finish_reason_only_on_summary_phase():
    parser = QwenStreamParser()
    parser.handle_payload(
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {"phase": "thinking_summary"},
                    "finish_reason": "stop",
                }
            ]
        }
    )
    assert parser.finished is False
    assert parser.saw_finish is False

    content, _ = parser.handle_payload(
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": "answer", "phase": "answer"},
                    "finish_reason": "stop",
                }
            ]
        }
    )
    assert content == "answer"
    assert parser.finished is True
    assert parser.saw_finish is True


def test_qwen_model_aliases():
    assert normalize_model("qwen3-coder") == "qwen3.7-plus"
    assert normalize_model("QWEN3.7-PLUS") == "qwen3.7-plus"
    assert normalize_model("unknown") == "qwen3.7-max"
    assert "qwen3.7-max" in MODELS
    assert all(target in MODELS for target in MODEL_ALIASES.values())


@pytest.mark.asyncio
async def test_qwen_native_app_nonstream_and_tools(tmp_path):
    transport = FakeQwenTransport()
    app = create_qwen_app(_store(tmp_path), transport=transport)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "qwen3.7-max",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code == 200
    payload = response.json()
    assert payload["choices"][0]["message"]["content"] == "hello world"
    assert payload["choices"][0]["message"]["reasoning_content"] == "why"
    assert payload["usage"]["total_tokens"] == 5
    assert transport.prompts and "User: hi" in transport.prompts[0]


@pytest.mark.asyncio
async def test_qwen_native_tool_call_stream(tmp_path):
    class ToolTransport(FakeQwenTransport):
        async def open_completion(self, prompt, model, tools):
            return FakeQwenCompletion(
                [
                    {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "content": '{"tool_call":{"name":"read_file","arguments":{"path":"a.txt"}}}',
                                    "status": "finished",
                                },
                            }
                        ]
                    }
                ]
            )

    app = create_qwen_app(_store(tmp_path), transport=ToolTransport())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "qwen3.7-max",
                "stream": True,
                "messages": [{"role": "user", "content": "read a.txt"}],
                "tools": [{"type": "function", "function": {"name": "read_file"}}],
            },
        )
        body = b"".join([chunk async for chunk in response.aiter_bytes()])
    assert response.status_code == 200
    assert b'"tool_calls"' in body
    assert b'"read_file"' in body
    assert b"[DONE]" in body


@pytest.mark.asyncio
async def test_qwen_native_requires_auth(tmp_path):
    app = create_qwen_app(tmp_path / "missing.json", transport=FakeQwenTransport())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        health = await client.get("/health")
        assert health.status_code == 503
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "qwen3.7-max",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code in {401, 503}


@pytest.mark.asyncio
async def test_gateway_streams_qwen_native_in_process(tmp_path):
    transport = FakeQwenTransport()
    provider = make_provider(
        "qwen",
        base_url="http://qwen.native",
        prefix="qwen",
        models=["qwen3.7-max"],
        default_model="qwen3.7-max",
        auth_mode="none",
        health_url="http://qwen.native/health",
    ).model_copy(
        update={
            "native": "qwen",
            "auth_required": False,
            "models_path": "/v1/models",
            "chat_path": "/v1/chat/completions",
        }
    )
    config = ProxyConfig(
        providers=[provider],
        aliases={"auto": ["qwen/qwen3.7-max"]},
    )

    async def unused_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"outer transport must not be used: {request.url}")

    settings = make_settings(auth_store_path=_store(tmp_path))
    async with gateway(
        settings,
        config,
        unused_handler,
        native_transports={"qwen": transport},
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers={"Authorization": "Bearer test-key-0123456789abcdef"},
        )
        body = b"".join([chunk async for chunk in response.aiter_bytes()])
    assert response.status_code == 200
    assert b"hello " in body
    assert b"world" in body
    assert b"[DONE]" in body


@pytest.mark.asyncio
async def test_gateway_routes_qwen_native_in_process(tmp_path):
    transport = FakeQwenTransport()
    provider = make_provider(
        "qwen",
        base_url="http://qwen.native",
        prefix="qwen",
        models=["qwen3.7-max"],
        default_model="qwen3.7-max",
        auth_mode="none",
        health_url="http://qwen.native/health",
    ).model_copy(
        update={
            "native": "qwen",
            "auth_required": False,
            "models_path": "/v1/models",
            "chat_path": "/v1/chat/completions",
        }
    )
    config = ProxyConfig(
        providers=[provider],
        aliases={"auto": ["qwen/qwen3.7-max"]},
    )
    settings = make_settings(auth_store_path=_store(tmp_path))

    async def unused_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"outer transport must not be used: {request.url}")

    async with gateway(
        settings,
        config,
        unused_handler,
        native_transports={"qwen": transport},
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": "Bearer test-key-0123456789abcdef"},
        )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "hello world"
    assert response.headers["x-freeproxy-provider"] == "qwen"


def test_create_qwen_app_forwards_proxy_callbacks(tmp_path):
    def provider() -> tuple[int, dict[str, str]]:
        return 1, {"server": "http://proxy.example:8080"}

    def failure(index: int, reason: str) -> None:
        return None

    app = create_qwen_app(
        tmp_path / "tokens.json",
        proxy_provider=provider,
        proxy_failure=failure,
    )
    transport = app.state.profile_controller
    assert isinstance(transport, QwenBrowserTransport)
    assert transport._proxy_provider is provider
    assert transport._proxy_failure is failure


def test_create_qwen_app_ignores_proxy_callbacks_with_injected_transport(tmp_path):
    def provider() -> tuple[int, dict[str, str]] | None:
        return 0, {"server": "http://proxy.example:8080"}

    injected = FakeQwenTransport()
    app = create_qwen_app(
        tmp_path / "tokens.json",
        transport=injected,
        proxy_provider=provider,
        proxy_failure=lambda index, reason: None,
    )
    assert app.state.profile_controller is injected


@pytest.mark.asyncio
async def test_qwen_emit_bounds_full_queue():
    transport = object.__new__(QwenBrowserTransport)
    transport._queue = asyncio.Queue(maxsize=1)
    transport._active_id = "req"
    queue = transport._queue

    await transport._emit({"id": "req", "line": "one"})
    await transport._emit({"id": "req", "line": "two"})

    assert transport._queue is None
    overflow = queue.get_nowait()
    assert overflow["done"] is True
    assert "overflow" in overflow["error"]
    with pytest.raises(asyncio.QueueEmpty):
        queue.get_nowait()


def test_qwen_js_rejects_oversized_line_before_emit():
    source = inspect.getsource(QwenBrowserTransport._read_stream)
    guard = source.index("if (index > 1000000)")
    emit = source.index("emit({line: line.slice(5)")
    assert guard < emit


@pytest.mark.asyncio
async def test_qwen_emit_rejects_oversized_line():
    transport = object.__new__(QwenBrowserTransport)
    transport._queue = asyncio.Queue(maxsize=2)
    transport._active_id = "req"
    queue = transport._queue

    await transport._emit({"id": "req", "line": "x" * (MAX_SSE_LINE_CHARS + 1)})

    assert transport._queue is None
    overflow = queue.get_nowait()
    assert overflow["done"] is True
    assert "too large" in overflow["error"]
