from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from freeproxy.auth.store import TokenStore
from freeproxy.chat_sessions import ChatPlan, ChatSessionRegistry
from freeproxy.config import ProxyConfig
from freeproxy.native.common import NativeError
from freeproxy.native.deepseek import DeepSeekService, create_deepseek_app
from freeproxy.native.pow import PowSolver

from .conftest import gateway, make_provider, make_settings

CLIENT_KEY = "test-key-0123456789abcdef"
CHAT_KEY = "fp-conversation-1"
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


def _epoch(path: Path) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    return str(data["providers"]["deepseek"]["auth_epoch"])


def _user(text: str) -> dict[str, str]:
    return {"role": "user", "content": text}


def _assistant(text: str) -> dict[str, str]:
    return {"role": "assistant", "content": text}


def _payload(*messages: dict[str, str], model: str = "deepseek-chat") -> dict[str, Any]:
    return {"model": model, "messages": list(messages)}


def _answer(message_id: str, content: str, finish: str = "stop") -> list[dict[str, Any]]:
    return [
        {
            "v": {
                "response": {
                    "message_id": message_id,
                    "fragments": [{"type": "RESPONSE", "content": content}],
                    "finish_reason": finish,
                }
            }
        }
    ]


def _error_answer() -> list[dict[str, Any]]:
    return [{"type": "error", "code": 50000, "content": "boom"}]


def _sse(events: list[dict[str, Any]]) -> bytes:
    body = b"".join(
        b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\n\n" for event in events
    )
    return body + b"data: [DONE]\n\n"


def _raw_stream(*events: dict[str, Any]) -> bytes:
    """SSE without an implicit [DONE]; the web client may end on a status."""
    return b"".join(
        b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\n\n" for event in events
    )


def _reply_stream(
    message_id: str | None,
    content: str,
    terminal_event: dict[str, Any] | None = None,
) -> bytes:
    response: dict[str, Any] = {
        "fragments": [{"type": "RESPONSE", "content": content}],
    }
    if message_id is not None:
        response["message_id"] = message_id
    events: list[dict[str, Any]] = [{"v": {"response": response}}]
    if terminal_event is not None:
        events.append(terminal_event)
    return _raw_stream(*events)


def _handler(
    seen: list[httpx.Request],
    *,
    answers: list[
        list[dict[str, Any]] | httpx.AsyncByteStream | bytes | Callable[[], httpx.Response]
    ],
    session_ids: list[str] | None = None,
):
    """Mock DeepSeek upstream; one answer per completion call."""
    created = 0
    completed = 0
    ids = session_ids or [f"session-{index + 1}" for index in range(len(answers))]

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal created, completed
        seen.append(request)
        path = request.url.path
        if path.endswith("/chat_session/create"):
            session_id = ids[min(created, len(ids) - 1)]
            created += 1
            return httpx.Response(
                200,
                json={"data": {"biz_data": {"chat_session": {"id": session_id}}}},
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
            answer = answers[min(completed, len(answers) - 1)]
            completed += 1
            if callable(answer):
                return answer()
            if isinstance(answer, httpx.AsyncByteStream):
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=answer,
                )
            if isinstance(answer, bytes):
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=answer,
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sse(answer),
            )
        raise AssertionError(f"unexpected upstream path: {path}")

    return handler


def _completion_bodies(seen: list[httpx.Request]) -> list[dict[str, Any]]:
    return [
        json.loads(request.content)
        for request in seen
        if request.url.path.endswith("/chat/completion")
    ]


def _creates(seen: list[httpx.Request]) -> list[httpx.Request]:
    return [request for request in seen if request.url.path.endswith("/chat_session/create")]


def _deletes(seen: list[httpx.Request]) -> list[httpx.Request]:
    return [request for request in seen if request.url.path.endswith("/chat_session/delete")]


async def _plan(
    registry: ChatSessionRegistry,
    payload: dict[str, Any],
    auth_epoch: str,
    *,
    conversation_key: str = CHAT_KEY,
    provider_id: str = "deepseek",
) -> ChatPlan:
    return await registry.plan(
        provider_id=provider_id,
        conversation_key=conversation_key,
        payload=payload,
        model="deepseek-chat",
        auth_epoch=auth_epoch,
    )


@pytest.mark.asyncio
async def test_chat_creates_then_reuses_session(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(
            _handler(seen, answers=[_answer("m1", "hello"), _answer("m2", "again")])
        ),
        chat_sessions=registry,
    )

    first_payload = _payload(SYSTEM, _user("hi"))
    first = await service.chat(first_payload, chat_key=CHAT_KEY)
    second_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    second = await service.chat(second_payload, chat_key=CHAT_KEY)

    assert first["choices"][0]["message"]["content"] == "hello"
    assert second["choices"][0]["message"]["content"] == "again"
    assert len(_creates(seen)) == 1
    assert _deletes(seen) == []

    bodies = _completion_bodies(seen)
    assert bodies[0]["chat_session_id"] == "session-1"
    assert bodies[0]["parent_message_id"] is None
    assert bodies[0]["prompt"] == "be brief\n\nUser: hi"
    assert bodies[1]["chat_session_id"] == "session-1"
    assert bodies[1]["parent_message_id"] == "m1"
    assert bodies[1]["prompt"] == "User: next"

    next_payload = _payload(
        SYSTEM,
        _user("hi"),
        _assistant("hello"),
        _user("next"),
        _assistant("again"),
        _user("third"),
    )
    plan = await _plan(registry, next_payload, _epoch(store))
    assert plan.reuse is True
    assert plan.chat_id == "session-1"
    assert plan.parent_message_id == "m2"
    assert plan.delta_start == 5

    # The committed reply hash must reject a different assistant echo.
    wrong_echo = _payload(SYSTEM, _user("hi"), _assistant("not the answer"), _user("third"))
    assert (await _plan(registry, wrong_echo, _epoch(store))).reuse is False


@pytest.mark.parametrize(
    "echo",
    [
        pytest.param(None, id="no-echo"),
        pytest.param(_assistant("wrong answer"), id="mismatch"),
    ],
)
@pytest.mark.asyncio
async def test_missing_or_mismatched_echo_uses_full_prompt(tmp_path, echo):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(
            _handler(seen, answers=[_answer("m1", "hello"), _answer("m2", "fresh")])
        ),
        chat_sessions=registry,
    )

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    messages = [SYSTEM, _user("hi")]
    if echo is not None:
        messages.append(echo)
    messages.append(_user("next"))
    payload = _payload(*messages)
    assert (await _plan(registry, payload, _epoch(store))).reuse is False

    await service.chat(payload, chat_key=CHAT_KEY)
    assert len(_creates(seen)) == 2
    bodies = _completion_bodies(seen)
    assert bodies[1]["chat_session_id"] == "session-2"
    assert bodies[1]["parent_message_id"] is None
    assert bodies[1]["prompt"].startswith("be brief")


@pytest.mark.asyncio
async def test_committed_reply_hash_covers_tool_calls(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    tool_content = '{"tool_call":{"name":"read_file","arguments":{"path":"a.txt"}}}'
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(_handler(seen, answers=[_answer("m1", tool_content)])),
        chat_sessions=registry,
    )
    tools = [
        {
            "type": "function",
            "function": {"name": "read_file", "parameters": {"type": "object"}},
        }
    ]

    first_payload = {**_payload(SYSTEM, _user("read a.txt")), "tools": tools}
    response = await service.chat(first_payload, chat_key=CHAT_KEY)
    tool_calls = response["choices"][0]["message"]["tool_calls"]
    assert tool_calls

    echo = {"role": "assistant", "content": None, "tool_calls": tool_calls}
    tool_result = {
        "role": "tool",
        "content": "file body",
        "tool_call_id": tool_calls[0]["id"],
        "name": "read_file",
    }
    next_payload = {
        **_payload(SYSTEM, _user("read a.txt"), echo, tool_result, _user("next")),
        "tools": tools,
    }
    plan = await _plan(registry, next_payload, _epoch(store))
    assert plan.reuse is True
    assert plan.delta_start == 3

    wrong_echo = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": tool_calls[0]["id"],
                "type": "function",
                "function": {"name": "read_file", "arguments": '{"path":"b.txt"}'},
            }
        ],
    }
    wrong_payload = {
        **_payload(SYSTEM, _user("read a.txt"), wrong_echo, tool_result, _user("next")),
        "tools": tools,
    }
    assert (await _plan(registry, wrong_payload, _epoch(store))).reuse is False


@pytest.mark.asyncio
async def test_history_divergence_starts_a_new_session(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(
            _handler(seen, answers=[_answer("m1", "hello"), _answer("m2", "fresh")])
        ),
        chat_sessions=registry,
    )

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    diverged = _payload(SYSTEM, _user("different"), _assistant("old"), _user("next"))
    await service.chat(diverged, chat_key=CHAT_KEY)

    assert len(_creates(seen)) == 2
    bodies = _completion_bodies(seen)
    assert bodies[1]["chat_session_id"] == "session-2"
    assert bodies[1]["parent_message_id"] is None
    assert bodies[1]["prompt"].startswith("be brief")
    assert "User: different" in bodies[1]["prompt"]


@pytest.mark.asyncio
async def test_auth_epoch_change_starts_a_new_session(tmp_path):
    store = _store(tmp_path)
    first_epoch = _epoch(store)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(
            _handler(seen, answers=[_answer("m1", "hello"), _answer("m2", "fresh")])
        ),
        chat_sessions=registry,
    )

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    TokenStore(store).upsert("deepseek", _AUTH_VALUES)
    assert _epoch(store) != first_epoch

    extended = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    await service.chat(extended, chat_key=CHAT_KEY)

    assert len(_creates(seen)) == 2
    bodies = _completion_bodies(seen)
    assert bodies[1]["chat_session_id"] == "session-2"
    assert bodies[1]["parent_message_id"] is None
    assert bodies[1]["prompt"].startswith("be brief")


@pytest.mark.asyncio
async def test_legacy_store_without_auth_epoch_commits(tmp_path):
    store = _store(tmp_path)
    data = json.loads(store.read_text(encoding="utf-8"))
    data["providers"]["deepseek"].pop("auth_epoch", None)
    store.write_text(json.dumps(data), encoding="utf-8")

    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(_handler(seen, answers=[_answer("m1", "hello")])),
        chat_sessions=registry,
    )

    response = await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    assert response["choices"][0]["message"]["content"] == "hello"
    # A missing epoch must not crash commit and must stay reusable under the
    # legacy epoch until the next login rotates it.
    next_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    assert (await _plan(registry, next_payload, "legacy")).reuse is True
    assert (await _plan(registry, next_payload, "new-epoch")).reuse is False


@pytest.mark.asyncio
async def test_stream_failure_marks_dirty_and_next_turn_uses_full_prompt(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(
            _handler(
                seen,
                answers=[
                    _answer("m1", "hello"),
                    _error_answer(),
                    _answer("m3", "recovered"),
                ],
            )
        ),
        chat_sessions=registry,
    )

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    second_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    completion = await service.open_stream(second_payload, chat_key=CHAT_KEY)
    chunks = [chunk async for chunk in service.stream_chat(second_payload, completion)]

    assert b'"error"' in b"".join(chunks)
    assert len(_creates(seen)) == 1  # the failed turn reused the existing chat
    assert _deletes(seen) == []
    snapshot = await registry.snapshot()
    assert snapshot["entries_detail"][0]["dirty"] is True

    third_payload = _payload(
        SYSTEM,
        _user("hi"),
        _assistant("hello"),
        _user("next"),
        _assistant("failed"),
        _user("again"),
    )
    third = await service.chat(third_payload, chat_key=CHAT_KEY)

    assert third["choices"][0]["message"]["content"] == "recovered"
    assert len(_creates(seen)) == 2
    bodies = _completion_bodies(seen)
    assert bodies[2]["chat_session_id"] == "session-2"
    assert bodies[2]["parent_message_id"] is None
    assert bodies[2]["prompt"].startswith("be brief")


def _http_failure(status_code: int, body: dict[str, Any]) -> Callable[[], httpx.Response]:
    def response() -> httpx.Response:
        return httpx.Response(status_code, json=body)

    return response


def _network_failure() -> httpx.Response:
    raise httpx.ConnectError("simulated network failure")


@pytest.mark.asyncio
async def test_truncated_stream_reports_incomplete_and_skips_commit(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    truncated = (
        b'data: {"v":{"response":{"message_id":"m2","fragments":'
        b'[{"type":"RESPONSE","content":"partial"}],"finish_reason":null}}}\n\n'
    )
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(_handler(seen, answers=[_answer("m1", "hello"), truncated])),
        chat_sessions=registry,
    )

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    second_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    completion = await service.open_stream(second_payload, chat_key=CHAT_KEY)
    chunks = [chunk async for chunk in service.stream_chat(second_payload, completion)]
    body = b"".join(chunks)

    assert b'"stream_incomplete"' in body
    assert body.endswith(b"data: [DONE]\n\n")
    assert b'"finish_reason": "stop"' not in body
    assert completion.turn_committed is False
    assert completion.turn_dirty is True

    snapshot = await registry.snapshot()
    assert snapshot["entries_detail"][0]["dirty"] is True
    assert snapshot["entries_detail"][0]["covered_count"] == 2  # partial turn not committed
    assert len(_creates(seen)) == 1
    assert _deletes(seen) == []

    next_payload = _payload(
        SYSTEM,
        _user("hi"),
        _assistant("hello"),
        _user("next"),
        _assistant("partial"),
        _user("again"),
    )
    assert (await _plan(registry, next_payload, _epoch(store))).reuse is False


@pytest.mark.asyncio
async def test_truncated_nonstream_raises_incomplete_and_skips_commit(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    truncated = (
        b'data: {"v":{"response":{"message_id":"m2","fragments":'
        b'[{"type":"RESPONSE","content":"partial"}],"finish_reason":null}}}\n\n'
    )
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(
            _handler(
                seen,
                answers=[_answer("m1", "hello"), truncated, _answer("m3", "recovered")],
            )
        ),
        chat_sessions=registry,
    )

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    second_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    with pytest.raises(NativeError) as info:
        await service.chat(second_payload, chat_key=CHAT_KEY)

    # A clean EOF without a terminal frame is never returned as a successful
    # OpenAI completion; the sticky turn stays reusable only after a retry.
    assert (info.value.status_code, info.value.code) == (502, "stream_incomplete")
    snapshot = await registry.snapshot()
    assert snapshot["entries_detail"][0]["dirty"] is True
    assert snapshot["entries_detail"][0]["covered_count"] == 2  # partial turn not committed
    assert len(_creates(seen)) == 1
    assert _deletes(seen) == []

    third_payload = _payload(
        SYSTEM,
        _user("hi"),
        _assistant("hello"),
        _user("next"),
        _assistant("partial"),
        _user("again"),
    )
    third = await service.chat(third_payload, chat_key=CHAT_KEY)

    assert third["choices"][0]["message"]["content"] == "recovered"
    assert len(_creates(seen)) == 2
    bodies = _completion_bodies(seen)
    assert bodies[2]["chat_session_id"] == "session-2"
    assert bodies[2]["parent_message_id"] is None
    assert bodies[2]["prompt"].startswith("be brief")


@pytest.mark.asyncio
async def test_truncated_nonstream_deletes_the_failed_new_chat(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    truncated = (
        b'data: {"v":{"response":{"message_id":"m1","fragments":'
        b'[{"type":"RESPONSE","content":"partial"}],"finish_reason":null}}}\n\n'
    )
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(_handler(seen, answers=[truncated])),
        chat_sessions=registry,
    )

    with pytest.raises(NativeError) as info:
        await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)

    assert (info.value.status_code, info.value.code) == (502, "stream_incomplete")
    assert len(_creates(seen)) == 1
    assert len(_deletes(seen)) == 1  # the unusable new chat is closed and removed
    assert (await registry.stats())["entries"] == 0


@pytest.mark.asyncio
async def test_native_route_returns_502_for_truncated_nonstream_turn(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    truncated = (
        b'data: {"v":{"response":{"message_id":"m1","fragments":'
        b'[{"type":"RESPONSE","content":"partial"}],"finish_reason":null}}}\n\n'
    )
    app = create_deepseek_app(
        store,
        transport=httpx.MockTransport(_handler(seen, answers=[truncated])),
        chat_sessions=ChatSessionRegistry(tmp_path / "chat_sessions.json"),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json=_payload(SYSTEM, _user("hi")),
            headers={"x-freeproxy-chat-key": CHAT_KEY},
        )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "stream_incomplete"
    assert "choices" not in response.json()


@pytest.mark.parametrize(
    "terminal_event",
    [
        pytest.param({"p": "response/status", "v": "FINISHED"}, id="path-finished"),
        pytest.param({"v": {"response": {"status": "FINISHED"}}}, id="response-finished"),
    ],
)
@pytest.mark.asyncio
async def test_terminal_status_finishes_stream_and_commits(tmp_path, terminal_event):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(
            _handler(seen, answers=[_reply_stream("m1", "hello", terminal_event)])
        ),
        chat_sessions=registry,
    )

    payload = _payload(SYSTEM, _user("hi"))
    completion = await service.open_stream(payload, chat_key=CHAT_KEY)
    chunks = [chunk async for chunk in service.stream_chat(payload, completion)]
    body = b"".join(chunks)

    assert b"stream_incomplete" not in body
    assert b'"finish_reason": "stop"' in body
    assert body.endswith(b"data: [DONE]\n\n")
    snapshot = await registry.snapshot()
    assert snapshot["entries"] == 1
    assert snapshot["entries_detail"][0]["dirty"] is False

    next_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    plan = await _plan(registry, next_payload, _epoch(store))
    assert plan.reuse is True
    assert plan.chat_id == "session-1"
    assert plan.parent_message_id == "m1"


@pytest.mark.asyncio
async def test_nonterminal_status_still_reports_incomplete(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    generating = _reply_stream(
        "m2",
        "partial",
        {"p": "response/status", "v": "GENERATING"},
    )
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(_handler(seen, answers=[_answer("m1", "hello"), generating])),
        chat_sessions=registry,
    )

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    second_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    completion = await service.open_stream(second_payload, chat_key=CHAT_KEY)
    chunks = [chunk async for chunk in service.stream_chat(second_payload, completion)]
    body = b"".join(chunks)

    assert b'"stream_incomplete"' in body
    assert completion.turn_committed is False
    assert completion.turn_dirty is True
    snapshot = await registry.snapshot()
    assert snapshot["entries_detail"][0]["dirty"] is True
    assert snapshot["entries_detail"][0]["covered_count"] == 2
    assert len(_creates(seen)) == 1


@pytest.mark.asyncio
async def test_nonstream_terminal_status_returns_success(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(
            _handler(
                seen,
                answers=[
                    _reply_stream(
                        "m1",
                        "hello",
                        {"v": {"response": {"status": "FINISHED"}}},
                    )
                ],
            )
        ),
        chat_sessions=registry,
    )

    payload = _payload(SYSTEM, _user("hi"))
    response = await service.chat(payload, chat_key=CHAT_KEY)

    assert response["choices"][0]["message"]["content"] == "hello"
    assert response["choices"][0]["finish_reason"] == "stop"
    assert len(_creates(seen)) == 1
    assert _deletes(seen) == []
    snapshot = await registry.snapshot()
    assert snapshot["entries"] == 1
    assert snapshot["entries_detail"][0]["dirty"] is False

    next_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    assert (await _plan(registry, next_payload, _epoch(store))).reuse is True


@pytest.mark.parametrize("stream", [False, True], ids=["nonstream", "stream"])
@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(_network_failure, id="network"),
        pytest.param(_http_failure(401, {"code": 40003, "msg": "session expired"}), id="http-401"),
    ],
)
@pytest.mark.asyncio
async def test_reused_session_open_failure_marks_dirty(tmp_path, stream, failure):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(
            _handler(
                seen,
                answers=[_answer("m1", "hello"), failure, _answer("m2", "recovered")],
            )
        ),
        chat_sessions=registry,
    )

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    extended = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    with pytest.raises((NativeError, httpx.HTTPError)):
        if stream:
            await service.open_stream(extended, chat_key=CHAT_KEY)
        else:
            await service.chat(extended, chat_key=CHAT_KEY)

    snapshot = await registry.snapshot()
    assert snapshot["entries_detail"][0]["dirty"] is True
    assert (await _plan(registry, extended, _epoch(store))).reuse is False
    assert len(_creates(seen)) == 1  # the failed open still reused the chat

    retried = await service.chat(extended, chat_key=CHAT_KEY)
    assert retried["choices"][0]["message"]["content"] == "recovered"
    assert len(_creates(seen)) == 2
    bodies = _completion_bodies(seen)
    assert bodies[2]["chat_session_id"] == "session-2"
    assert bodies[2]["parent_message_id"] is None
    assert bodies[2]["prompt"].startswith("be brief")


@pytest.mark.asyncio
async def test_new_session_is_deleted_when_stream_fails_before_commit(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(
            _handler(seen, answers=[_error_answer(), _answer("m2", "recovered")])
        ),
        chat_sessions=registry,
    )

    payload = _payload(SYSTEM, _user("hi"))
    completion = await service.open_stream(payload, chat_key=CHAT_KEY)
    chunks = [chunk async for chunk in service.stream_chat(payload, completion)]

    assert b'"error"' in b"".join(chunks)
    deletes = _deletes(seen)
    assert len(deletes) == 1
    assert json.loads(deletes[0].content) == {"chat_session_id": "session-1"}
    assert (await registry.stats())["entries"] == 0

    retried = await service.chat(payload, chat_key=CHAT_KEY)
    assert retried["choices"][0]["message"]["content"] == "recovered"
    assert len(_creates(seen)) == 2
    bodies = _completion_bodies(seen)
    assert bodies[1]["chat_session_id"] == "session-2"
    assert bodies[1]["parent_message_id"] is None
    assert bodies[1]["prompt"].startswith("be brief")


@pytest.mark.parametrize("message_id", [None, ""], ids=["missing", "empty"])
@pytest.mark.asyncio
async def test_missing_or_empty_parent_message_id_commits_but_forces_new_chat(tmp_path, message_id):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    response: dict[str, Any] = {
        "fragments": [{"type": "RESPONSE", "content": "hello"}],
        "finish_reason": "stop",
    }
    if message_id is not None:
        response["message_id"] = message_id
    no_message_id = [{"v": {"response": response}}]
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(
            _handler(seen, answers=[no_message_id, _answer("m2", "again")])
        ),
        chat_sessions=registry,
    )

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    snapshot = await registry.snapshot()
    assert snapshot["entries"] == 1
    assert snapshot["entries_detail"][0]["dirty"] is True

    extended = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    assert (await _plan(registry, extended, _epoch(store))).reuse is False
    await service.chat(extended, chat_key=CHAT_KEY)

    assert len(_creates(seen)) == 2
    bodies = _completion_bodies(seen)
    assert bodies[1]["chat_session_id"] == "session-2"
    assert bodies[1]["parent_message_id"] is None
    assert bodies[1]["prompt"].startswith("be brief")


@pytest.mark.asyncio
async def test_no_chat_key_keeps_stateless_behavior(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(
            _handler(seen, answers=[_answer("m1", "hello"), _answer("m2", "again")])
        ),
        chat_sessions=registry,
    )

    await service.chat(_payload(SYSTEM, _user("hi")))
    extended = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    await service.chat(extended)

    assert len(_creates(seen)) == 2
    assert len(_deletes(seen)) == 2
    bodies = _completion_bodies(seen)
    assert bodies[0]["chat_session_id"] == "session-1"
    assert bodies[0]["parent_message_id"] is None
    assert bodies[1]["chat_session_id"] == "session-2"
    assert bodies[1]["parent_message_id"] is None
    assert bodies[1]["prompt"].startswith("be brief")
    assert (await registry.stats())["entries"] == 0


@pytest.mark.asyncio
async def test_chat_key_without_registry_keeps_stateless_behavior(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(_handler(seen, answers=[_answer("m1", "hello")])),
        chat_sessions=None,
    )

    response = await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)

    assert response["choices"][0]["message"]["content"] == "hello"
    assert len(_creates(seen)) == 1
    assert len(_deletes(seen)) == 1
    bodies = _completion_bodies(seen)
    assert bodies[0]["chat_session_id"] == "session-1"
    assert bodies[0]["parent_message_id"] is None
    assert bodies[0]["prompt"] == "be brief\n\nUser: hi"


@pytest.mark.asyncio
async def test_stream_commit_precedes_done_and_survives_immediate_close(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(_handler(seen, answers=[_answer("m1", "hello")])),
        chat_sessions=registry,
    )

    payload = _payload(SYSTEM, _user("hi"))
    completion = await service.open_stream(payload, chat_key=CHAT_KEY)
    stream = service.stream_chat(payload, completion)
    done_seen = False
    try:
        async for chunk in stream:
            if chunk == b"data: [DONE]\n\n":
                done_seen = True
                # The record must already exist before the terminator is sent.
                assert (await registry.stats())["entries"] == 1
                break
    finally:
        # Closing immediately after [DONE] must not dirty a committed turn.
        await stream.aclose()

    assert done_seen is True
    assert completion.turn_committed is True
    assert completion.turn_dirty is False
    assert _deletes(seen) == []
    next_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    plan = await _plan(registry, next_payload, _epoch(store))
    assert plan.reuse is True
    assert plan.chat_id == "session-1"
    assert plan.parent_message_id == "m1"


class _BlockingSSEStream(httpx.AsyncByteStream):
    """Upstream stream that keeps the connection open after the first answer."""

    def __init__(self, events: list[dict[str, Any]]) -> None:
        self._body = _sse(events)
        self.closed = False

    async def __aiter__(self):
        yield self._body
        await asyncio.sleep(30)

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_stream_cancellation_marks_dirty_and_releases_upstream(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    blocking = _BlockingSSEStream(_answer("m2", "partial"))
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(
            _handler(seen, answers=[_answer("m1", "hello"), blocking, _answer("m3", "recovered")])
        ),
        chat_sessions=registry,
    )

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    second_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    completion = await service.open_stream(second_payload, chat_key=CHAT_KEY)
    stream = service.stream_chat(second_payload, completion)
    try:
        async for chunk in stream:
            if b'"partial"' in chunk:
                break
    finally:
        await stream.aclose()

    assert completion.client.is_closed is True
    assert blocking.closed is True
    assert len(_creates(seen)) == 1  # reuse, no create for the cancelled turn
    assert _deletes(seen) == []
    snapshot = await registry.snapshot()
    assert snapshot["entries_detail"][0]["dirty"] is True

    third_payload = _payload(
        SYSTEM,
        _user("hi"),
        _assistant("hello"),
        _user("next"),
        _assistant("cancelled"),
        _user("again"),
    )
    third = await service.chat(third_payload, chat_key=CHAT_KEY)
    assert third["choices"][0]["message"]["content"] == "recovered"
    assert len(_creates(seen)) == 2
    bodies = _completion_bodies(seen)
    assert bodies[2]["chat_session_id"] == "session-2"
    assert bodies[2]["parent_message_id"] is None
    assert bodies[2]["prompt"].startswith("be brief")


@pytest.mark.asyncio
async def test_cancelled_service_stateless_stream_without_chat_key_still_deletes_session(
    tmp_path,
):
    # No chat_key is the same DeepSeek stateless path the gateway uses when it
    # omits X-FreeProxy-Chat-Key (chat_reuse off or X-FreeProxy-Stateless).
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    blocking = _BlockingSSEStream(_answer("m1", "partial"))
    service = DeepSeekService(
        store,
        transport=httpx.MockTransport(_handler(seen, answers=[blocking])),
    )

    payload = _payload(SYSTEM, _user("hi"))
    completion = await service.open_stream(payload)
    stream = service.stream_chat(payload, completion)
    partial_seen = asyncio.Event()

    async def consume() -> None:
        async for chunk in stream:
            if b'"partial"' in chunk:
                partial_seen.set()

    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(partial_seen.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert completion.client.is_closed is True
    assert blocking.closed is True
    deletes = _deletes(seen)
    assert len(deletes) == 1
    assert json.loads(deletes[0].content) == {"chat_session_id": "session-1"}


@pytest.mark.asyncio
async def test_custom_provider_id_is_used_for_plan_commit_and_dirty(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    truncated = (
        b'data: {"v":{"response":{"message_id":"m2","fragments":'
        b'[{"type":"RESPONSE","content":"partial"}],"finish_reason":null}}}\n\n'
    )
    app = create_deepseek_app(
        store,
        transport=httpx.MockTransport(_handler(seen, answers=[_answer("m1", "hello"), truncated])),
        chat_sessions=registry,
        provider_id="ds2",
    )
    next_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        first = await client.post(
            "/v1/chat/completions",
            json=_payload(SYSTEM, _user("hi")),
            headers={"x-freeproxy-chat-key": CHAT_KEY},
        )
        assert first.status_code == 200
        assert (await _plan(registry, next_payload, _epoch(store), provider_id="ds2")).reuse
        assert not (
            await _plan(registry, next_payload, _epoch(store), provider_id="deepseek")
        ).reuse

        second = await client.post(
            "/v1/chat/completions",
            json={**next_payload, "stream": True},
            headers={"x-freeproxy-chat-key": CHAT_KEY},
        )

    snapshot = await registry.snapshot()
    assert snapshot["entries_detail"][0]["provider_id"] == "ds2"
    assert snapshot["entries_detail"][0]["dirty"] is True
    assert b'"stream_incomplete"' in second.content
    assert len(_creates(seen)) == 1
    assert (await _plan(registry, next_payload, _epoch(store), provider_id="ds2")).reuse is False


@pytest.mark.asyncio
async def test_native_route_reads_chat_key_header(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    app = create_deepseek_app(
        store,
        transport=httpx.MockTransport(
            _handler(seen, answers=[_answer("m1", "hello"), _answer("m2", "again")])
        ),
        chat_sessions=registry,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        first = await client.post(
            "/v1/chat/completions",
            json=_payload(SYSTEM, _user("hi")),
            headers={"x-freeproxy-chat-key": CHAT_KEY},
        )
        second = await client.post(
            "/v1/chat/completions",
            json=_payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next")),
            headers={"x-freeproxy-chat-key": CHAT_KEY},
        )

    assert first.status_code == 200
    assert second.status_code == 200
    assert len(_creates(seen)) == 1
    bodies = _completion_bodies(seen)
    assert bodies[0]["prompt"] == "be brief\n\nUser: hi"
    assert bodies[1]["chat_session_id"] == "session-1"
    assert bodies[1]["parent_message_id"] == "m1"
    assert bodies[1]["prompt"] == "User: next"


@pytest.mark.asyncio
async def test_gateway_sticky_deepseek_hides_header_and_reuses_chat(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    seen: list[httpx.Request] = []

    async def unused(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("unexpected HTTP transport call")

    native_handler = _handler(
        seen,
        answers=[_answer("m1", "hello"), _answer("m2", "again")],
    )
    provider = make_provider(
        "deepseek",
        base_url="http://deepseek.native",
        prefix="deepseek",
        models=["deepseek-chat"],
        default_model="deepseek-chat",
        auth_mode="none",
        auth_required=False,
        health_url="http://deepseek.native/health",
        native="deepseek",
        chat_path="/v1/chat/completions",
        models_path="/v1/models",
        chat_reuse=True,
    )
    config = ProxyConfig(
        providers=[provider],
        aliases={"auto": ["deepseek/deepseek-chat"]},
    )
    settings = make_settings(
        auth_store_path=store,
        chat_sessions_file=tmp_path / "chat_sessions.json",
    )

    anchor = "hello there, let us chat"
    async with gateway(
        settings,
        config,
        unused,
        native_http_transports={"deepseek": httpx.MockTransport(native_handler)},
        chat_sessions=registry,
    ) as (_app, client):
        first = await client.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": [SYSTEM, _user(anchor)]},
            headers={"Authorization": f"Bearer {CLIENT_KEY}"},
        )
        second = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "messages": [SYSTEM, _user(anchor), _assistant("hello"), _user("next")],
            },
            headers={"Authorization": f"Bearer {CLIENT_KEY}"},
        )

    assert first.status_code == 200
    assert second.status_code == 200
    assert len(_creates(seen)) == 1
    bodies = _completion_bodies(seen)
    assert bodies[1]["chat_session_id"] == "session-1"
    assert bodies[1]["parent_message_id"] == "m1"
    assert bodies[1]["prompt"] == "User: next"
    assert "x-freeproxy-chat-key" not in {key.lower() for key in second.headers}


@pytest.mark.asyncio
async def test_streaming_route_reports_chat_reuse_header(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    app = create_deepseek_app(
        store,
        transport=httpx.MockTransport(
            _handler(
                seen,
                answers=[
                    _answer("m1", "hello"),
                    _answer("m2", "again"),
                    _answer("m3", "fresh"),
                ],
            )
        ),
        chat_sessions=registry,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://native",
    ) as client:
        first = await client.post(
            "/v1/chat/completions",
            json={**_payload(SYSTEM, _user("hi")), "stream": True},
            headers={"x-freeproxy-chat-key": CHAT_KEY},
        )
        second = await client.post(
            "/v1/chat/completions",
            json={
                **_payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next")),
                "stream": True,
            },
            headers={"x-freeproxy-chat-key": CHAT_KEY},
        )
        stateless = await client.post(
            "/v1/chat/completions",
            json={**_payload(SYSTEM, _user("hi")), "stream": True},
        )

    assert first.status_code == 200
    assert second.status_code == 200
    assert stateless.status_code == 200
    # No record yet: sticky chat was requested but served with a full prompt.
    assert first.headers["x-freeproxy-chat-reused"] == "false"
    assert second.headers["x-freeproxy-chat-reused"] == "true"
    # Without the internal key sticky chat was never requested.
    assert "x-freeproxy-chat-reused" not in stateless.headers
