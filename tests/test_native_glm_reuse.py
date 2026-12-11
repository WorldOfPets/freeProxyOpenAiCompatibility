from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from freeproxy.auth.store import TokenStore
from freeproxy.chat_sessions import ChatSessionRegistry
from freeproxy.config import ProxyConfig
from freeproxy.native.common import NativeError
from freeproxy.native.glm import GlmHttpTransport, GlmService, create_glm_app

from .conftest import gateway, make_provider, make_settings

CLIENT_KEY = "test-key-0123456789abcdef"
CHAT_KEY = "fp-conversation-1"
SYSTEM = {"role": "system", "content": "be brief"}


def _store(tmp_path: Path) -> Path:
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("glm", {"token": "glm-token", "user_id": "user-1"})
    return store.path


def _epoch(path: Path) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    return str(data["providers"]["glm"]["auth_epoch"])


def _user(text: str) -> dict[str, str]:
    return {"role": "user", "content": text}


def _assistant(text: str) -> dict[str, str]:
    return {"role": "assistant", "content": text}


def _payload(*messages: dict[str, str], model: str = "glm-5.3") -> dict[str, Any]:
    return {"model": model, "messages": list(messages)}


def _sse(answer: str) -> bytes:
    event = {"data": {"id": "server-message-id", "delta_content": answer}}
    return b"data: " + json.dumps(event).encode() + b"\n\ndata: [DONE]\n\n"


def _error_sse() -> bytes:
    return b'data: {"error": {"code": 500, "message": "boom"}}\n\n'


class _BlockingSSEStream(httpx.AsyncByteStream):
    """Upstream stream that keeps the connection open after the first frame."""

    def __init__(self) -> None:
        self.closed = False

    async def __aiter__(self):
        yield b'data: {"data": {"delta_content": "partial"}}\n\n'
        await asyncio.sleep(30)

    async def aclose(self) -> None:
        self.closed = True


def _handler(
    seen: list[httpx.Request],
    answers: list[bytes | httpx.AsyncByteStream | httpx.Response],
):
    """Mock GLM upstream; one completion answer per chat/completions call."""
    completed = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal completed
        seen.append(request)
        path = request.url.path
        if path.endswith("/api/v2/chat/completions"):
            answer = answers[min(completed, len(answers) - 1)]
            completed += 1
            if isinstance(answer, httpx.Response):
                return answer
            if isinstance(answer, httpx.AsyncByteStream):
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=answer,
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=answer,
            )
        if path.startswith("/api/v1/chats/"):
            return httpx.Response(200, text="true")
        raise AssertionError(f"unexpected upstream path: {path}")

    return handler


def _service(
    store: Path,
    handler: Any,
    registry: ChatSessionRegistry | None,
) -> GlmService:
    transport = GlmHttpTransport(
        store,
        captcha_param="captcha-param",
        transport=httpx.MockTransport(handler),
    )
    return GlmService(store, transport, chat_sessions=registry)


def _completion_bodies(seen: list[httpx.Request]) -> list[dict[str, Any]]:
    return [
        json.loads(request.content)
        for request in seen
        if request.url.path.endswith("/chat/completions")
    ]


def _deletes(seen: list[httpx.Request]) -> list[httpx.Request]:
    return [request for request in seen if request.url.path.startswith("/api/v1/chats/")]


@pytest.mark.asyncio
async def test_chat_creates_and_commits_then_reuses_chat(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = _service(store, _handler(seen, [_sse("hello"), _sse("again")]), registry)

    first_payload = _payload(SYSTEM, _user("hi"))
    first = await service.chat(first_payload, chat_key=CHAT_KEY)
    second_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    second = await service.chat(second_payload, chat_key=CHAT_KEY)

    assert first["choices"][0]["message"]["content"] == "hello"
    assert second["choices"][0]["message"]["content"] == "again"

    bodies = _completion_bodies(seen)
    assert len(bodies) == 2
    first_body, second_body = bodies

    # First turn: full prompt plus the browser client's continuation ids.
    assert first_body["messages"] == [{"role": "user", "content": "be brief\n\nUser: hi"}]
    assert first_body["signature_prompt"] == "be brief\n\nUser: hi"
    uuid.UUID(first_body["chat_id"])
    uuid.UUID(first_body["id"])
    uuid.UUID(first_body["current_user_message_id"])
    assert "current_user_message_parent_id" not in first_body

    # Second turn: same chat, delta-only prompt, parent = previous turn id.
    assert second_body["chat_id"] == first_body["chat_id"]
    assert second_body["messages"] == [{"role": "user", "content": "User: next"}]
    assert second_body["signature_prompt"] == "User: next"
    assert second_body["id"] != first_body["id"]
    uuid.UUID(second_body["id"])
    uuid.UUID(second_body["current_user_message_id"])
    assert second_body["current_user_message_parent_id"] == first_body["id"]
    assert _deletes(seen) == []

    extended = _payload(
        SYSTEM,
        _user("hi"),
        _assistant("hello"),
        _user("next"),
        _assistant("again"),
        _user("third"),
    )
    plan = await registry.plan(
        provider_id="glm",
        conversation_key=CHAT_KEY,
        payload=extended,
        model="glm-5.3",
        auth_epoch=_epoch(store),
    )
    assert plan.reuse is True
    assert plan.chat_id == first_body["chat_id"]
    assert plan.parent_message_id == second_body["id"]
    assert plan.delta_start == 5


@pytest.mark.parametrize("echo", [None, "tampered"])
@pytest.mark.asyncio
async def test_missing_or_mismatched_echo_sends_full_prompt(tmp_path, echo):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = _service(store, _handler(seen, [_sse("hello"), _sse("fresh")]), registry)

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    if echo is None:
        second = _payload(SYSTEM, _user("hi"), _user("next"))
    else:
        second = _payload(SYSTEM, _user("hi"), _assistant(echo), _user("next"))
    await service.chat(second, chat_key=CHAT_KEY)

    bodies = _completion_bodies(seen)
    assert len(bodies) == 2
    assert bodies[1]["chat_id"] != bodies[0]["chat_id"]
    assert "current_user_message_parent_id" not in bodies[1]
    assert bodies[1]["messages"][0]["content"].startswith("be brief")


@pytest.mark.asyncio
async def test_history_divergence_starts_a_new_chat(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = _service(store, _handler(seen, [_sse("hello"), _sse("fresh")]), registry)

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    diverged = _payload(SYSTEM, _user("different"), _assistant("old"), _user("next"))
    await service.chat(diverged, chat_key=CHAT_KEY)

    bodies = _completion_bodies(seen)
    assert len(bodies) == 2
    assert bodies[1]["chat_id"] != bodies[0]["chat_id"]
    assert "current_user_message_parent_id" not in bodies[1]
    assert bodies[1]["messages"][0]["content"].startswith("be brief")
    assert "User: different" in bodies[1]["messages"][0]["content"]
    assert _deletes(seen) == []


@pytest.mark.asyncio
async def test_auth_epoch_change_starts_a_new_chat(tmp_path):
    store = _store(tmp_path)
    first_epoch = _epoch(store)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = _service(store, _handler(seen, [_sse("hello"), _sse("fresh")]), registry)

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    TokenStore(store).upsert("glm", {"token": "glm-token", "user_id": "user-1"})
    assert _epoch(store) != first_epoch

    extended = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    await service.chat(extended, chat_key=CHAT_KEY)

    bodies = _completion_bodies(seen)
    assert bodies[1]["chat_id"] != bodies[0]["chat_id"]
    assert "current_user_message_parent_id" not in bodies[1]
    assert bodies[1]["messages"][0]["content"].startswith("be brief")


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.asyncio
async def test_reused_chat_open_failure_marks_dirty_and_next_turn_rebuilds(tmp_path, stream):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    unauthorized = httpx.Response(
        401,
        headers={"content-type": "application/json"},
        json={"message": "session expired"},
    )
    service = _service(
        store,
        _handler(seen, [_sse("hello"), unauthorized, _sse("recovered")]),
        registry,
    )

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    second_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    with pytest.raises(NativeError) as info:
        if stream:
            await service.open_stream(second_payload, chat_key=CHAT_KEY)
        else:
            await service.chat(second_payload, chat_key=CHAT_KEY)
    assert info.value.status_code == 401

    snapshot = await registry.snapshot()
    assert snapshot["entries_detail"][0]["dirty"] is True
    assert _deletes(seen) == []  # a reused chat is not deleted on open failure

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
    bodies = _completion_bodies(seen)
    assert len(bodies) == 3
    assert bodies[2]["chat_id"] != bodies[0]["chat_id"]
    assert "current_user_message_parent_id" not in bodies[2]
    assert bodies[2]["messages"][0]["content"].startswith("be brief")


@pytest.mark.asyncio
async def test_stream_failure_marks_dirty_and_next_turn_uses_full_prompt(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = _service(
        store,
        _handler(seen, [_sse("hello"), _error_sse(), _sse("recovered")]),
        registry,
    )

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    second_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    completion = await service.open_stream(second_payload, chat_key=CHAT_KEY)
    chunks = [chunk async for chunk in service.stream_chat(second_payload, completion)]

    assert b'"error"' in b"".join(chunks)
    assert len(_deletes(seen)) == 0  # a reused chat is never deleted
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
    bodies = _completion_bodies(seen)
    assert len(bodies) == 3
    assert bodies[2]["chat_id"] != bodies[0]["chat_id"]
    assert "current_user_message_parent_id" not in bodies[2]
    assert bodies[2]["messages"][0]["content"].startswith("be brief")


@pytest.mark.asyncio
async def test_new_chat_is_deleted_when_stream_fails_before_commit(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = _service(store, _handler(seen, [_error_sse(), _sse("recovered")]), registry)

    payload = _payload(SYSTEM, _user("hi"))
    completion = await service.open_stream(payload, chat_key=CHAT_KEY)
    chunks = [chunk async for chunk in service.stream_chat(payload, completion)]

    assert b'"error"' in b"".join(chunks)
    bodies = _completion_bodies(seen)
    deletes = _deletes(seen)
    assert len(deletes) == 1
    assert deletes[0].url.path.endswith(f"/api/v1/chats/{bodies[0]['chat_id']}")
    assert (await registry.stats())["entries"] == 0

    retried = await service.chat(payload, chat_key=CHAT_KEY)
    assert retried["choices"][0]["message"]["content"] == "recovered"
    bodies = _completion_bodies(seen)
    assert bodies[1]["chat_id"] != bodies[0]["chat_id"]
    assert bodies[1]["messages"][0]["content"].startswith("be brief")


@pytest.mark.asyncio
async def test_stream_cancellation_marks_dirty_and_keeps_reused_chat(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    blocking = _BlockingSSEStream()
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = _service(
        store, _handler(seen, [_sse("hello"), blocking, _sse("recovered")]), registry
    )

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    second_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    completion = await service.open_stream(second_payload, chat_key=CHAT_KEY)
    stream = service.stream_chat(second_payload, completion)
    try:
        async for _chunk in stream:
            break
    finally:
        await stream.aclose()

    assert completion.client.is_closed is True
    assert blocking.closed is True
    assert completion.turn_dirty is True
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
    bodies = _completion_bodies(seen)
    assert bodies[2]["chat_id"] != bodies[0]["chat_id"]
    assert bodies[2]["messages"][0]["content"].startswith("be brief")


@pytest.mark.asyncio
async def test_no_chat_key_keeps_stateless_behavior(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = _service(store, _handler(seen, [_sse("hello"), _sse("again")]), registry)

    await service.chat(_payload(SYSTEM, _user("hi")))
    await service.chat(_payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next")))

    bodies = _completion_bodies(seen)
    assert len(bodies) == 2
    assert bodies[0]["chat_id"] != bodies[1]["chat_id"]
    assert "id" not in bodies[0]
    assert "current_user_message_id" not in bodies[0]
    assert bodies[0]["messages"] == [{"role": "user", "content": "be brief\n\nUser: hi"}]
    assert bodies[1]["messages"][0]["content"].startswith("be brief")
    assert len(_deletes(seen)) == 2
    assert (await registry.stats())["entries"] == 0


@pytest.mark.asyncio
async def test_chat_key_without_registry_keeps_stateless_behavior(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    service = _service(store, _handler(seen, [_sse("hello")]), None)

    response = await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)

    assert response["choices"][0]["message"]["content"] == "hello"
    bodies = _completion_bodies(seen)
    assert "id" not in bodies[0]
    assert bodies[0]["messages"] == [{"role": "user", "content": "be brief\n\nUser: hi"}]
    assert len(_deletes(seen)) == 1


@pytest.mark.asyncio
async def test_stream_commit_precedes_done_and_survives_immediate_close(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = _service(store, _handler(seen, [_sse("hello")]), registry)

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
    plan = await registry.plan(
        provider_id="glm",
        conversation_key=CHAT_KEY,
        payload=next_payload,
        model="glm-5.3",
        auth_epoch=_epoch(store),
    )
    assert plan.reuse is True
    assert plan.chat_id == _completion_bodies(seen)[0]["chat_id"]
    assert plan.parent_message_id == _completion_bodies(seen)[0]["id"]


@pytest.mark.asyncio
async def test_custom_provider_id_uses_its_own_registry_namespace(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = GlmHttpTransport(
        store,
        captcha_param="captcha-param",
        transport=httpx.MockTransport(_handler(seen, [_sse("hello")])),
    )
    app = create_glm_app(
        store,
        transport=transport,
        chat_sessions=registry,
        provider_id="glm2",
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

    assert response.status_code == 200
    snapshot = await registry.snapshot()
    assert snapshot["entries"] == 1
    assert snapshot["entries_detail"][0]["provider_id"] == "glm2"

    extended = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    common = {
        "conversation_key": CHAT_KEY,
        "payload": extended,
        "model": "glm-5.3",
        "auth_epoch": _epoch(store),
    }
    assert (await registry.plan(provider_id="glm2", **common)).reuse is True
    assert (await registry.plan(provider_id="glm", **common)).reuse is False


@pytest.mark.asyncio
async def test_legacy_store_without_auth_epoch_reuses_as_legacy(tmp_path):
    store = _store(tmp_path)
    data = json.loads(store.read_text(encoding="utf-8"))
    data["providers"]["glm"].pop("auth_epoch", None)
    store.write_text(json.dumps(data), encoding="utf-8")

    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = _service(store, _handler(seen, [_sse("hello"), _sse("again")]), registry)

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    extended = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    common = {
        "provider_id": "glm",
        "conversation_key": CHAT_KEY,
        "payload": extended,
        "model": "glm-5.3",
    }
    assert (await registry.plan(auth_epoch="legacy", **common)).reuse is True
    assert (await registry.plan(auth_epoch="rotated", **common)).reuse is False

    second = await service.chat(extended, chat_key=CHAT_KEY)
    assert second["choices"][0]["message"]["content"] == "again"
    bodies = _completion_bodies(seen)
    assert bodies[1]["chat_id"] == bodies[0]["chat_id"]
    assert bodies[1]["current_user_message_parent_id"] == bodies[0]["id"]


@pytest.mark.asyncio
async def test_truncated_stream_emits_incomplete_and_stays_dirty(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    truncated = b'data: {"data": {"delta_content": "partial"}}\n\n'
    service = _service(
        store,
        _handler(seen, [_sse("hello"), truncated, _sse("recovered")]),
        registry,
    )

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    second_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    completion = await service.open_stream(second_payload, chat_key=CHAT_KEY)
    body = b"".join([chunk async for chunk in service.stream_chat(second_payload, completion)])

    assert b'"partial"' in body
    assert b'"stream_incomplete"' in body
    assert b'"finish_reason": "stop"' not in body
    assert completion.turn_committed is False
    snapshot = await registry.snapshot()
    assert snapshot["entries_detail"][0]["dirty"] is True
    assert snapshot["entries_detail"][0]["covered_count"] == 2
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
    bodies = _completion_bodies(seen)
    assert bodies[2]["chat_id"] != bodies[0]["chat_id"]
    assert bodies[2]["messages"][0]["content"].startswith("be brief")


@pytest.mark.asyncio
async def test_truncated_nonstream_raises_incomplete_and_stays_dirty(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    truncated = b'data: {"data": {"delta_content": "partial"}}\n\n'
    service = _service(
        store,
        _handler(seen, [_sse("hello"), truncated, _sse("recovered")]),
        registry,
    )

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    second_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    with pytest.raises(NativeError) as info:
        await service.chat(second_payload, chat_key=CHAT_KEY)

    # A clean EOF without a finish/[DONE] frame is never returned as a
    # successful OpenAI completion; the partial turn is not committed.
    assert (info.value.status_code, info.value.code) == (502, "stream_incomplete")
    snapshot = await registry.snapshot()
    assert snapshot["entries_detail"][0]["dirty"] is True
    assert snapshot["entries_detail"][0]["covered_count"] == 2
    assert _deletes(seen) == []

    retry_payload = _payload(
        SYSTEM,
        _user("hi"),
        _assistant("hello"),
        _user("next"),
        _assistant("partial"),
        _user("again"),
    )
    retry = await service.chat(retry_payload, chat_key=CHAT_KEY)

    assert retry["choices"][0]["message"]["content"] == "recovered"
    bodies = _completion_bodies(seen)
    assert len(bodies) == 3
    assert bodies[2]["chat_id"] != bodies[0]["chat_id"]
    assert "current_user_message_parent_id" not in bodies[2]
    assert bodies[2]["messages"][0]["content"].startswith("be brief")


@pytest.mark.asyncio
async def test_missing_turn_id_commits_but_forces_new_chat(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    service = _service(store, _handler(seen, [_sse("hello")]), registry)

    payload = _payload(SYSTEM, _user("hi"))
    completion = await service.open_stream(payload, chat_key=CHAT_KEY)
    # Simulate a transport that did not expose the client-generated turn id.
    completion.turn_id = None
    body = b"".join([chunk async for chunk in service.stream_chat(payload, completion)])

    assert b"[DONE]" in body
    assert completion.turn_committed is True
    snapshot = await registry.snapshot()
    assert snapshot["entries"] == 1
    assert snapshot["entries_detail"][0]["dirty"] is True

    extended = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    plan = await registry.plan(
        provider_id="glm",
        conversation_key=CHAT_KEY,
        payload=extended,
        model="glm-5.3",
        auth_epoch=_epoch(store),
    )
    assert plan.reuse is False


@pytest.mark.asyncio
async def test_tool_call_reply_is_committed_for_echo_reuse(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "read a file",
                "parameters": {"type": "object"},
            },
        }
    ]
    call = '{"tool_call":{"name":"read_file","arguments":{"path":"a.txt"}}}'
    service = _service(store, _handler(seen, [_sse(call), _sse("done")]), registry)

    first_payload = _payload(SYSTEM, _user("hi"))
    first_payload["tools"] = tools
    first = await service.chat(first_payload, chat_key=CHAT_KEY)
    tool_calls = first["choices"][0]["message"]["tool_calls"]
    assert tool_calls

    second_payload = {
        "model": "glm-5.3",
        "tools": tools,
        "messages": [
            SYSTEM,
            _user("hi"),
            {"role": "assistant", "content": None, "tool_calls": tool_calls},
            {"role": "tool", "tool_call_id": tool_calls[0]["id"], "content": "ok"},
        ],
    }
    second = await service.chat(second_payload, chat_key=CHAT_KEY)

    assert second["choices"][0]["message"]["content"] == "done"
    bodies = _completion_bodies(seen)
    assert bodies[1]["chat_id"] == bodies[0]["chat_id"]
    assert bodies[1]["current_user_message_parent_id"] == bodies[0]["id"]
    assert bodies[1]["messages"] == [{"role": "user", "content": "[Tool Result: read_file]\nok"}]


@pytest.mark.asyncio
async def test_malformed_tool_markup_is_not_committed(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "read a file",
                "parameters": {"type": "object"},
            },
        }
    ]
    service = _service(store, _handler(seen, [_sse("hello"), _sse('{"tool_call":')]), registry)

    first_payload = _payload(SYSTEM, _user("hi"))
    first_payload["tools"] = tools
    await service.chat(first_payload, chat_key=CHAT_KEY)

    second_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    second_payload["tools"] = tools
    completion = await service.open_stream(second_payload, chat_key=CHAT_KEY)
    body = b"".join([chunk async for chunk in service.stream_chat(second_payload, completion)])

    assert b'"malformed_tool_call"' in body
    assert completion.turn_committed is False
    snapshot = await registry.snapshot()
    assert snapshot["entries_detail"][0]["dirty"] is True
    # The failed turn was not committed over the previous record.
    assert snapshot["entries_detail"][0]["covered_count"] == 2
    assert _deletes(seen) == []


@pytest.mark.asyncio
async def test_native_route_reads_chat_key_header(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = GlmHttpTransport(
        store,
        captcha_param="captcha-param",
        transport=httpx.MockTransport(_handler(seen, [_sse("hello"), _sse("again")])),
    )
    app = create_glm_app(store, transport=transport, chat_sessions=registry)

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
    bodies = _completion_bodies(seen)
    assert bodies[1]["chat_id"] == bodies[0]["chat_id"]
    assert bodies[1]["current_user_message_parent_id"] == bodies[0]["id"]
    assert bodies[1]["messages"] == [{"role": "user", "content": "User: next"}]
    assert _deletes(seen) == []


@pytest.mark.asyncio
async def test_open_completion_auth_dict_without_user_id_fails_closed(tmp_path):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    transport = GlmHttpTransport(
        _store(tmp_path),
        captcha_param="captcha-param",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(NativeError) as info:
        await transport.open_completion(
            "hello",
            "glm-5.3",
            [],
            auth={"token": "not-a-jwt"},
        )
    error = info.value
    assert error.status_code == 401
    assert error.code == "upstream_auth_error"
    assert error.verification_reason == "auth"
    assert error.verification_action == "none"


@pytest.mark.asyncio
async def test_captcha_disabled_stays_fail_closed_with_sticky(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise AssertionError("no upstream call expected without captcha_verify_param")

    app = create_glm_app(
        store,
        http_transport=httpx.MockTransport(handler),
        chat_sessions=registry,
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

    body = response.json()["error"]
    assert response.status_code == 503
    assert body["code"] == "captcha_failed"
    assert body["verification_reason"] == "captcha"
    assert body["verification_action"] == "none"
    assert requests == []
    assert (await registry.stats())["entries"] == 0


@pytest.mark.asyncio
async def test_gateway_reports_verification_required_without_captcha_param(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    requests: list[httpx.Request] = []

    async def unused(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise AssertionError("unexpected upstream call")

    transport = GlmHttpTransport(store, transport=httpx.MockTransport(unused))
    provider = make_provider(
        "glm",
        base_url="http://glm.native",
        prefix="glm",
        models=["glm-5.3"],
        default_model="glm-5.3",
        auth_mode="none",
        auth_required=False,
        health_url="http://glm.native/health",
        native="glm",
        chat_reuse=True,
        verification=True,
        chat_path="/v1/chat/completions",
        models_path="/v1/models",
    )
    config = ProxyConfig(providers=[provider], aliases={"auto": ["glm/glm-5.3"]})
    settings = make_settings(
        auth_store_path=store,
        chat_sessions_file=tmp_path / "chat_sessions.json",
    )

    async with gateway(
        settings,
        config,
        unused,
        native_transports={"glm": transport},
        chat_sessions=registry,
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": [SYSTEM, _user("hello sticky chat")]},
            headers={"Authorization": f"Bearer {CLIENT_KEY}"},
        )

    body = response.json()["error"]
    assert response.status_code == 503
    assert body["type"] == "verification_required"
    assert body["verification"]["reason"] == "captcha"
    assert body["verification"]["action"] == "none"
    assert body["verification"]["status"] == "failed"
    assert requests == []
    assert (await registry.stats())["entries"] == 0


@pytest.mark.asyncio
async def test_streaming_route_reports_chat_reuse_header(tmp_path):
    store = _store(tmp_path)
    seen: list[httpx.Request] = []
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = GlmHttpTransport(
        store,
        captcha_param="captcha-param",
        transport=httpx.MockTransport(
            _handler(seen, [_sse("hello"), _sse("again"), _sse("fresh")])
        ),
    )
    app = create_glm_app(store, transport=transport, chat_sessions=registry)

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
    assert first.headers["x-freeproxy-chat-reused"] == "false"
    assert second.headers["x-freeproxy-chat-reused"] == "true"
    assert "x-freeproxy-chat-reused" not in stateless.headers
