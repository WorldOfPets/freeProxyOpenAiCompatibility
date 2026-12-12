from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from freeproxy.auth.store import TokenStore
from freeproxy.config import ProxyConfig
from freeproxy.errors import EgressDestinationDenied
from freeproxy.native.common import NativeError
from freeproxy.native.deepseek import (
    DeepSeekService,
    DeepSeekStreamParser,
    create_deepseek_app,
)
from freeproxy.native.pow import PowSolver

from .conftest import gateway, make_provider, make_settings


def _store(tmp_path: Path, *, wasm_url: str = "http://wasm.test/test.wasm") -> Path:
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert(
        "deepseek",
        {
            "token": "deepseek-web-token",
            "cookie": "ds_session_id=abc",
            "hif_dliq": "dliq",
            "hif_leim": "leim",
            "wasm_url": wasm_url,
        },
    )
    return store.path


def _sse(events: list[dict]) -> bytes:
    body = b"".join(
        b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\n\n" for event in events
    )
    return body + b"data: [DONE]\n\n"


def _upstream_handler(
    events: list[dict],
    seen: list[httpx.Request],
    *,
    delete_status: int = 200,
):
    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path.endswith("/chat_session/create"):
            return httpx.Response(
                200,
                json={"data": {"biz_data": {"chat_session": {"id": "session-1"}}}},
            )
        if path.endswith("/chat_session/delete"):
            return httpx.Response(delete_status, json={"code": 0})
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
                content=_sse(events),
            )
        raise AssertionError(f"unexpected upstream path: {path}")

    return handler


def _non_sse_handler(
    body: bytes,
    content_type: str,
    seen: list[httpx.Request] | None = None,
):
    async def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        path = request.url.path
        if path.endswith("/chat_session/create"):
            return httpx.Response(
                200,
                json={"data": {"biz_data": {"chat_session": {"id": "session-1"}}}},
            )
        if path.endswith("/chat_session/delete"):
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
                headers={"content-type": content_type},
                content=body,
            )
        raise AssertionError(f"unexpected upstream path: {path}")

    return handler


@pytest.mark.asyncio
async def test_native_deepseek_non_sse_json_is_mapped(tmp_path, monkeypatch):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    app = create_deepseek_app(
        _store(tmp_path),
        transport=httpx.MockTransport(
            _non_sse_handler(b'{"code":40003,"msg":"session expired"}', "application/json")
        ),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "deepseek-chat",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code == 401
    error = response.json()["error"]
    assert error["code"] == "upstream_auth_error"
    assert "session expired" in error["message"]


@pytest.mark.asyncio
async def test_native_deepseek_egress_denial_is_a_policy_403(tmp_path):
    async def denying(request: httpx.Request) -> httpx.Response:
        raise EgressDestinationDenied(
            "Egress destination 'chat.deepseek.com' is not allowed",
            host="chat.deepseek.com",
        )

    app = create_deepseek_app(_store(tmp_path), transport=httpx.MockTransport(denying))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "egress_destination_denied"


@pytest.mark.asyncio
async def test_gateway_deepseek_pow_wasm_denial_is_policy_403(tmp_path):
    store_path = _store(
        tmp_path,
        wasm_url="https://fe-static.deepseek.com/audit-pow-test.wasm",
    )

    async def native_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "fe-static.deepseek.com":
            raise EgressDestinationDenied(
                "Egress destination 'fe-static.deepseek.com' is not allowed",
                host="fe-static.deepseek.com",
            )
        path = request.url.path
        if path.endswith("/chat_session/create"):
            return httpx.Response(
                200,
                json={"data": {"biz_data": {"chat_session": {"id": "session-1"}}}},
            )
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
        if path.endswith("/chat_session/delete"):
            return httpx.Response(200, json={"code": 0})
        raise AssertionError(f"unexpected native request: {path}")

    provider = make_provider(
        "deepseek",
        base_url="http://deepseek.native",
        prefix="deepseek",
        models=["deepseek-chat"],
        default_model="deepseek-chat",
        auth_mode="none",
        health_url="http://deepseek.native/health",
    ).model_copy(
        update={
            "native": "deepseek",
            "auth_required": False,
            "models_path": "/v1/models",
            "chat_path": "/v1/chat/completions",
        }
    )
    config = ProxyConfig(
        providers=[provider],
        aliases={"auto": ["deepseek/deepseek-chat"]},
    )
    async with gateway(
        make_settings(auth_store_path=store_path),
        config,
        native_handler,
        native_http_transports={"deepseek": httpx.MockTransport(native_handler)},
    ) as (app, client):
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers={"Authorization": "Bearer test-key-0123456789abcdef"},
        )
        provider_metrics = app.state.metrics.for_provider("deepseek")
        breaker = app.state.runtimes["deepseek"].breaker.status()
        verification = app.state.runtimes["deepseek"].status()["verification"]

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "egress_destination_denied"
    assert provider_metrics.errors == 0
    assert breaker["consecutive_failures"] == 0
    assert breaker["open"] is False
    assert verification["pending"] is False


@pytest.mark.asyncio
async def test_native_deepseek_html_200_is_mapped(tmp_path, monkeypatch):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    app = create_deepseek_app(
        _store(tmp_path),
        transport=httpx.MockTransport(
            _non_sse_handler(b"<html><body>Access denied</body></html>", "text/html")
        ),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "deepseek-chat",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code == 502
    error = response.json()["error"]
    assert error["code"] == "upstream_error"
    assert "Access denied" in error["message"]


@pytest.mark.asyncio
async def test_native_deepseek_empty_sse_200_is_502(tmp_path, monkeypatch):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    app = create_deepseek_app(
        _store(tmp_path),
        transport=httpx.MockTransport(
            _non_sse_handler(b"<html><body>no sse frames</body></html>\n", "text/event-stream")
        ),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code == 502
    error = response.json()["error"]
    assert error["code"] == "upstream_error"
    assert "empty upstream response" in error["message"]


@pytest.mark.asyncio
async def test_native_deepseek_nonstream(tmp_path, monkeypatch):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    seen: list[httpx.Request] = []
    events = [
        {
            "v": {
                "response": {
                    "message_id": "m1",
                    "fragments": [
                        {"type": "THINK", "content": "thinking..."},
                        {"type": "RESPONSE", "content": "hello from native"},
                    ],
                    "finish_reason": "stop",
                }
            }
        }
    ]
    app = create_deepseek_app(
        _store(tmp_path),
        transport=httpx.MockTransport(_upstream_handler(events, seen)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code == 200
    payload = response.json()
    assert payload["choices"][0]["message"]["content"] == "hello from native"
    assert payload["choices"][0]["message"]["reasoning_content"] == "thinking..."
    assert payload["choices"][0]["finish_reason"] == "stop"
    assert len(seen) == 4
    assert seen[-1].url.path == "/api/v0/chat_session/delete"
    assert seen[0].headers["authorization"] == "Bearer deepseek-web-token"


@pytest.mark.parametrize(
    ("status", "finish_reason"),
    [
        ("FINISHED", "stop"),
        ("finished", "stop"),
        ("COMPLETE", "stop"),
        ("COMPLETED", "stop"),
        ("INCOMPLETE", "length"),
    ],
)
def test_deepseek_terminal_status_finishes(status, finish_reason):
    parser = DeepSeekStreamParser()
    parser.handle_line("data: " + json.dumps({"p": "response/status", "v": status}))
    assert parser.saw_finish is True
    assert parser.finalize() == finish_reason


@pytest.mark.parametrize("status", ["GENERATING", "RUNNING", "THINKING", ""])
def test_deepseek_nonterminal_status_is_not_a_finish(status):
    parser = DeepSeekStreamParser()
    parser.handle_line("data: " + json.dumps({"p": "response/status", "v": status}))
    assert parser.saw_finish is False


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.asyncio
async def test_native_deepseek_deletes_chat_session_once(tmp_path, monkeypatch, stream):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    seen: list[httpx.Request] = []
    events = [
        {
            "v": {
                "response": {
                    "message_id": "m1",
                    "fragments": [{"type": "RESPONSE", "content": "hello from native"}],
                    "finish_reason": "stop",
                }
            }
        }
    ]
    app = create_deepseek_app(
        _store(tmp_path),
        transport=httpx.MockTransport(_upstream_handler(events, seen)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "deepseek-chat",
                "stream": stream,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code == 200
    assert "hello from native" in response.text
    deletes = [request for request in seen if request.url.path.endswith("/chat_session/delete")]
    assert len(deletes) == 1
    assert deletes[0].method == "POST"
    assert deletes[0].url.path == "/api/v0/chat_session/delete"
    assert json.loads(deletes[0].content) == {"chat_session_id": "session-1"}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.asyncio
async def test_native_deepseek_delete_failure_keeps_completion(tmp_path, monkeypatch, stream):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    seen: list[httpx.Request] = []
    events = [
        {
            "v": {
                "response": {
                    "message_id": "m1",
                    "fragments": [{"type": "RESPONSE", "content": "hello from native"}],
                    "finish_reason": "stop",
                }
            }
        }
    ]
    app = create_deepseek_app(
        _store(tmp_path),
        transport=httpx.MockTransport(_upstream_handler(events, seen, delete_status=500)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "deepseek-chat",
                "stream": stream,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code == 200
    assert "hello from native" in response.text
    deletes = [request for request in seen if request.url.path.endswith("/chat_session/delete")]
    assert len(deletes) == 1


@pytest.mark.asyncio
async def test_native_deepseek_aclose_deletes_chat_session_once(tmp_path, monkeypatch):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    seen: list[httpx.Request] = []
    events = [
        {
            "v": {
                "response": {
                    "message_id": "m1",
                    "fragments": [{"type": "RESPONSE", "content": "hello from native"}],
                    "finish_reason": "stop",
                }
            }
        }
    ]
    service = DeepSeekService(
        _store(tmp_path),
        transport=httpx.MockTransport(_upstream_handler(events, seen)),
    )
    completion = await service.open_completion("hi", "deepseek-chat")
    assert not [r for r in seen if r.url.path.endswith("/chat_session/delete")]
    await completion.aclose()
    await completion.aclose()
    deletes = [request for request in seen if request.url.path.endswith("/chat_session/delete")]
    assert len(deletes) == 1
    assert json.loads(deletes[0].content) == {"chat_session_id": "session-1"}


class _OrderedCompletion:
    """Completion double that records when cleanup happens relative to DONE."""

    def __init__(self, lines: list[str]) -> None:
        self.parser = DeepSeekStreamParser()
        self.lines = lines
        self.response_closed = False
        self.closed = False
        self.done_seen = False

    async def deltas(self):
        for line in self.lines:
            self.parser.handle_line(line)
            delta = self.parser.delta()
            if delta != ("", ""):
                yield delta

    async def close_response(self) -> None:
        self.response_closed = True

    async def aclose(self) -> None:
        assert self.done_seen
        self.closed = True


@pytest.mark.asyncio
async def test_native_deepseek_deletes_after_final_chunks(tmp_path):
    events = [
        {
            "v": {
                "response": {
                    "message_id": "m1",
                    "fragments": [{"type": "RESPONSE", "content": "hello"}],
                    "finish_reason": "stop",
                }
            }
        }
    ]
    lines = [line for line in _sse(events).decode("utf-8").splitlines() if line.startswith("data:")]
    completion = _OrderedCompletion(lines)
    service = DeepSeekService(_store(tmp_path))

    chunks = []
    async for chunk in service.stream_chat(
        {"model": "deepseek-chat", "messages": [{"role": "user", "content": "hi"}]},
        completion,  # type: ignore[arg-type]
    ):
        chunks.append(chunk)
        if b"data: [DONE]" in chunk:
            completion.done_seen = True

    assert completion.response_closed is True
    assert completion.closed is True
    assert chunks[-1] == b"data: [DONE]\n\n"


@pytest.mark.asyncio
async def test_native_deepseek_open_failure_deletes_chat_session(tmp_path, monkeypatch):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    seen: list[httpx.Request] = []
    service = DeepSeekService(
        _store(tmp_path),
        transport=httpx.MockTransport(
            _non_sse_handler(b"<html><body>denied</body></html>", "text/html", seen)
        ),
    )
    with pytest.raises(NativeError):
        await service.open_completion("hi", "deepseek-chat")
    deletes = [request for request in seen if request.url.path.endswith("/chat_session/delete")]
    assert len(deletes) == 1
    assert json.loads(deletes[0].content) == {"chat_session_id": "session-1"}


@pytest.mark.asyncio
async def test_native_deepseek_stream_and_tool_call(tmp_path, monkeypatch):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    seen: list[httpx.Request] = []
    tool_content = '{"tool_call":{"name":"read_file","arguments":{"path":"a.txt"}}}'
    events = [
        {
            "v": {
                "response": {
                    "message_id": "m1",
                    "fragments": [{"type": "RESPONSE", "content": tool_content}],
                    "finish_reason": "stop",
                }
            }
        }
    ]
    app = create_deepseek_app(
        _store(tmp_path),
        transport=httpx.MockTransport(_upstream_handler(events, seen)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": "read a.txt"}],
                "tools": [{"type": "function", "function": {"name": "read_file"}}],
                "stream": True,
            },
        )
        body = b"".join([chunk async for chunk in response.aiter_bytes()])
    assert response.status_code == 200
    assert b'"tool_calls"' in body
    assert b'"read_file"' in body
    assert b"[DONE]" in body


def _dsml_tool_content(bars: str = "\uff5c\uff5c") -> str:
    return (
        f"<{bars}DSML{bars} calls>\n"
        f'<{bars}DSML{bars} invoke name="Read">\n'
        f'<{bars}DSML{bars} parameter name="file_path">/tmp/x'
        f"</{bars}DSML{bars} parameter>\n"
        f"</{bars}DSML{bars} invoke>\n"
        f'<{bars}DSML{bars} invoke name="Bash">\n'
        f'<{bars}DSML{bars} parameter name="cmd">ls -la'
        f"</{bars}DSML{bars} parameter>\n"
        f"</{bars}DSML{bars} invoke>\n"
        f"</{bars}DSML{bars} calls>"
    )


def _dsml_unnamed_invoke_content(bars: str = "\uff5c\uff5c") -> str:
    return (
        f"<{bars}DSML{bars} calls>\n"
        f'<{bars}DSML{bars} invoke name="Read">\n'
        f'<{bars}DSML{bars} parameter name="file_path">/tmp/x'
        f"</{bars}DSML{bars} parameter>\n"
        f"</{bars}DSML{bars} invoke>\n"
        f'<{bars}DSML{bars} invoke name="">\n'
        f'<{bars}DSML{bars} parameter name="cmd">ls -la'
        f"</{bars}DSML{bars} parameter>\n"
        f"</{bars}DSML{bars} invoke>\n"
        f"</{bars}DSML{bars} calls>"
    )


@pytest.mark.parametrize("bars", ["\uff5c\uff5c", "||"])
@pytest.mark.asyncio
async def test_native_deepseek_stream_parses_dsml_tool_calls(tmp_path, monkeypatch, bars):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    seen: list[httpx.Request] = []
    events = [
        {
            "v": {
                "response": {
                    "message_id": "m1",
                    "fragments": [{"type": "RESPONSE", "content": _dsml_tool_content(bars)}],
                    "finish_reason": "stop",
                }
            }
        }
    ]
    app = create_deepseek_app(
        _store(tmp_path),
        transport=httpx.MockTransport(_upstream_handler(events, seen)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": "read a.txt"}],
                "tools": [{"type": "function", "function": {"name": "Read"}}],
                "stream": True,
            },
        )
        body = b"".join([chunk async for chunk in response.aiter_bytes()])
    assert response.status_code == 200
    assert b'"tool_calls"' in body
    assert b'"Read"' in body
    assert b'"Bash"' in body
    chunks = [
        json.loads(line[len(b"data: ") :])
        for line in body.splitlines()
        if line.startswith(b"data: ") and b"[DONE]" not in line
    ]
    emitted = [
        call for chunk in chunks for call in chunk["choices"][0]["delta"].get("tool_calls", [])
    ]
    assert [call["index"] for call in emitted] == [0, 1]
    assert [call["function"]["name"] for call in emitted] == ["Read", "Bash"]
    assert b"malformed_tool_call" not in body
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"
    assert b"[DONE]" in body


@pytest.mark.asyncio
async def test_native_deepseek_chat_parses_fullwidth_dsml_tool_calls(tmp_path, monkeypatch):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    seen: list[httpx.Request] = []
    events = [
        {
            "v": {
                "response": {
                    "message_id": "m1",
                    "fragments": [{"type": "RESPONSE", "content": _dsml_tool_content()}],
                    "finish_reason": "stop",
                }
            }
        }
    ]
    app = create_deepseek_app(
        _store(tmp_path),
        transport=httpx.MockTransport(_upstream_handler(events, seen)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": "read a.txt"}],
                "tools": [{"type": "function", "function": {"name": "Read"}}],
            },
        )
    assert response.status_code == 200
    payload = response.json()
    choice = payload["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert not choice["message"]["content"]
    calls = choice["message"]["tool_calls"]
    assert [call["function"]["name"] for call in calls] == ["Read", "Bash"]
    assert calls[0]["function"]["arguments"] == '{"file_path":"/tmp/x"}'


@pytest.mark.asyncio
async def test_native_deepseek_stream_reports_malformed_dsml_after_prose(tmp_path, monkeypatch):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    seen: list[httpx.Request] = []
    bars = "\uff5c\uff5c"
    content = f'Sure.\n<{bars}DSML{bars} invoke name="Read">'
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
    app = create_deepseek_app(
        _store(tmp_path),
        transport=httpx.MockTransport(_upstream_handler(events, seen)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": "read a.txt"}],
                "tools": [{"type": "function", "function": {"name": "Read"}}],
                "stream": True,
            },
        )
        body = b"".join([chunk async for chunk in response.aiter_bytes()])
    assert response.status_code == 200
    assert b"malformed_tool_call" in body
    text = body.decode()
    assert "DSML" not in text
    assert bars not in text
    assert "Sure." not in text


@pytest.mark.asyncio
async def test_native_deepseek_stream_rejects_dsml_invoke_without_name(tmp_path, monkeypatch):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    seen: list[httpx.Request] = []
    events = [
        {
            "v": {
                "response": {
                    "message_id": "m1",
                    "fragments": [{"type": "RESPONSE", "content": _dsml_unnamed_invoke_content()}],
                    "finish_reason": "stop",
                }
            }
        }
    ]
    app = create_deepseek_app(
        _store(tmp_path),
        transport=httpx.MockTransport(_upstream_handler(events, seen)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": "read a.txt"}],
                "tools": [{"type": "function", "function": {"name": "Read"}}],
                "stream": True,
            },
        )
        body = b"".join([chunk async for chunk in response.aiter_bytes()])
    assert response.status_code == 200
    assert b'"tool_calls"' not in body
    assert b"malformed_tool_call" in body
    assert "DSML" not in body.decode()


@pytest.mark.asyncio
async def test_native_deepseek_chat_rejects_dsml_invoke_without_name(tmp_path, monkeypatch):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    seen: list[httpx.Request] = []
    events = [
        {
            "v": {
                "response": {
                    "message_id": "m1",
                    "fragments": [{"type": "RESPONSE", "content": _dsml_unnamed_invoke_content()}],
                    "finish_reason": "stop",
                }
            }
        }
    ]
    app = create_deepseek_app(
        _store(tmp_path),
        transport=httpx.MockTransport(_upstream_handler(events, seen)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": "read a.txt"}],
                "tools": [{"type": "function", "function": {"name": "Read"}}],
            },
        )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "malformed_tool_call"


class _EarlyCloseCompletion:
    def __init__(self) -> None:
        self.parser = DeepSeekStreamParser()
        self.closed = False

    async def deltas(self):
        yield "content", ""

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_deepseek_stream_chat_closes_completion_on_early_close(tmp_path):
    completion = _EarlyCloseCompletion()
    service = DeepSeekService(tmp_path / "tokens.json")

    stream = service.stream_chat(
        {"model": "deepseek-chat", "messages": [{"role": "user", "content": "hi"}]},
        completion,  # type: ignore[arg-type]
    )
    first = await anext(stream)
    await stream.aclose()

    assert first.startswith(b"data: ")
    assert completion.closed is True


@pytest.mark.asyncio
async def test_native_deepseek_requires_auth(tmp_path):
    app = create_deepseek_app(tmp_path / "missing.json")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        health = await client.get("/health")
        assert health.status_code == 503
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "provider_not_configured"


@pytest.mark.asyncio
async def test_gateway_falls_back_when_native_deepseek_auth_expired(tmp_path, monkeypatch):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    store_path = _store(tmp_path)

    async def native_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 40003, "data": {"biz_data": None}})

    async def backup_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "id": "backup-1",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "backup-model",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "from backup"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 1,
                        "completion_tokens": 1,
                        "total_tokens": 2,
                    },
                },
            )
        raise AssertionError(request.url.path)

    deepseek = make_provider(
        "deepseek",
        base_url="http://deepseek.native",
        prefix="deepseek",
        models=["deepseek-chat"],
        default_model="deepseek-chat",
        auth_mode="none",
        health_url="http://deepseek.native/health",
    ).model_copy(
        update={
            "native": "deepseek",
            "auth_required": False,
            "models_path": "/v1/models",
            "chat_path": "/v1/chat/completions",
            "max_retries": 0,
        }
    )
    backup = make_provider(
        "backup",
        base_url="http://backup.test",
        prefix="backup",
        models=["backup-model"],
        default_model="backup-model",
        auth_mode="none",
        health_url="http://backup.test/health",
    )
    config = ProxyConfig(
        providers=[deepseek, backup],
        aliases={
            "auto": ["deepseek/deepseek-chat", "backup/backup-model"],
        },
    )
    settings = make_settings(auth_store_path=store_path)
    async with gateway(
        settings,
        config,
        backup_handler,
        native_http_transports={
            "deepseek": httpx.MockTransport(native_handler),
        },
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers={"Authorization": "Bearer test-key-0123456789abcdef"},
        )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "from backup"
    assert response.headers["x-freeproxy-provider"] == "backup"
    assert response.headers["x-freeproxy-fallback"] == "true"


@pytest.mark.asyncio
async def test_gateway_routes_deepseek_native_in_process(tmp_path, monkeypatch):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    store_path = _store(tmp_path)
    seen: list[httpx.Request] = []
    events = [
        {
            "v": {
                "response": {
                    "fragments": [{"type": "RESPONSE", "content": "native gateway"}],
                    "finish_reason": "stop",
                }
            }
        }
    ]
    provider = make_provider(
        "deepseek",
        base_url="http://deepseek.native",
        prefix="deepseek",
        models=["deepseek-chat"],
        default_model="deepseek-chat",
        auth_mode="none",
        health_url="http://deepseek.native/health",
    ).model_copy(
        update={
            "native": "deepseek",
            "auth_required": False,
            "models_path": "/v1/models",
            "chat_path": "/v1/chat/completions",
        }
    )
    config = ProxyConfig(
        providers=[provider],
        aliases={"auto": ["deepseek/deepseek-chat"]},
    )
    settings = make_settings(auth_store_path=store_path)
    async with gateway(
        settings,
        config,
        _upstream_handler(events, seen),
        native_http_transports={"deepseek": httpx.MockTransport(_upstream_handler(events, seen))},
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers={"Authorization": "Bearer test-key-0123456789abcdef"},
        )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "native gateway"
    assert response.headers["x-freeproxy-provider"] == "deepseek"
    assert len(seen) == 4
    assert seen[-1].url.path == "/api/v0/chat_session/delete"
