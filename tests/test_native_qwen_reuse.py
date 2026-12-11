"""Sticky-chat tests for the native Qwen provider.

Everything is faked: no Playwright, browser or upstream network access.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from freeproxy.auth.store import TokenStore
from freeproxy.chat_sessions import ChatPlan, ChatSessionRegistry
from freeproxy.config import ProxyConfig
from freeproxy.native.common import NativeError
from freeproxy.native.qwen import QwenService, QwenStreamParser, create_qwen_app

from .conftest import gateway, make_provider, make_settings

CLIENT_KEY = "test-key-0123456789abcdef"
CHAT_KEY = "fp-conversation-qwen"
SYSTEM = {"role": "system", "content": "be brief"}


def _store(tmp_path: Path) -> Path:
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("qwen", {"token": "qwen-token", "cookies": []})
    return store.path


def _epoch(path: Path) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    return str(data["providers"]["qwen"]["auth_epoch"])


def _user(text: str) -> dict[str, Any]:
    return {"role": "user", "content": text}


def _assistant(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


def _payload(
    *messages: dict[str, Any],
    model: str = "qwen3.7-max",
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"model": model, "messages": list(messages)}
    payload.update(extra)
    return payload


@dataclass
class FakeTurn:
    content: str = ""
    response_id: str | None = "resp-1"
    finished: bool = True
    error: BaseException | None = None
    open_error: BaseException | None = None
    emit_created: bool = field(default=True)
    force_parser_response_id: bool = False


class FakeQwenCompletion:
    def __init__(
        self,
        transport: FakeQwenTransport,
        chat_id: str,
        prompt: str,
        turn: FakeTurn,
        *,
        delete_on_close: bool,
    ) -> None:
        self.transport = transport
        self.chat_id = chat_id
        self.prompt = prompt
        self.turn = turn
        self.parser = QwenStreamParser()
        self.delete_on_close = delete_on_close
        self.sticky: Any | None = None
        self.turn_committed = False
        self.turn_dirty = False
        self.closed = False

    async def deltas(self):
        if self.turn.emit_created:
            created: dict[str, Any] = {"chat_id": self.chat_id}
            if self.turn.response_id is not None:
                created["response_id"] = self.turn.response_id
            self.parser.handle_payload({"response.created": created})
        if self.turn.force_parser_response_id:
            self.parser.response_id = self.turn.response_id
        if self.turn.content:
            delta: dict[str, Any] = {"content": self.turn.content}
            if self.turn.finished:
                delta["status"] = "finished"
            content, reasoning = self.parser.handle_payload(
                {"choices": [{"index": 0, "delta": delta}]}
            )
            if content or reasoning:
                yield content, reasoning
        if self.turn.error is not None:
            raise self.turn.error
        self.parser.check_empty()

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.delete_on_close:
            self.transport.deleted.append(self.chat_id)


class FakeQwenTransport:
    def __init__(self, turns: list[FakeTurn]) -> None:
        self.turns = list(turns)
        self.calls: list[dict[str, Any]] = []
        self.created: list[str] = []
        self.deleted: list[str] = []
        self._chat_seq = 0

    async def open_completion(
        self,
        prompt: str,
        model: str,
        tools: list[dict[str, Any]],
        *,
        chat_id: str | None = None,
        parent_id: str | None = None,
        delete_on_close: bool = True,
    ) -> FakeQwenCompletion:
        self.calls.append(
            {
                "prompt": prompt,
                "model": model,
                "tools": tools,
                "chat_id": chat_id,
                "parent_id": parent_id,
                "delete_on_close": delete_on_close,
            }
        )
        if chat_id is None:
            self._chat_seq += 1
            chat_id = f"chat-{self._chat_seq}"
            self.created.append(chat_id)
        if not self.turns:
            raise AssertionError("unexpected upstream completion")
        turn = self.turns.pop(0)
        if turn.open_error is not None:
            raise turn.open_error
        return FakeQwenCompletion(
            self,
            chat_id,
            prompt,
            turn,
            delete_on_close=delete_on_close,
        )

    async def aclose(self) -> None:
        return None


async def _plan(
    registry: ChatSessionRegistry,
    payload: dict[str, Any],
    auth_epoch: str,
    *,
    conversation_key: str = CHAT_KEY,
    model: str = "qwen3.7-max",
    provider_id: str = "qwen",
) -> ChatPlan:
    return await registry.plan(
        provider_id=provider_id,
        conversation_key=conversation_key,
        payload=payload,
        model=model,
        auth_epoch=auth_epoch,
    )


def _content_events(chunks: list[bytes]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in b"".join(chunks).decode().splitlines():
        if not line.startswith("data: "):
            continue
        raw = line[len("data: ") :]
        if raw == "[DONE]":
            continue
        events.append(json.loads(raw))
    return events


@pytest.mark.asyncio
async def test_chat_creates_then_reuses_chat(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport(
        [
            FakeTurn("hello", "resp-1"),
            FakeTurn("again", "resp-2"),
        ]
    )
    service = QwenService(store, transport, chat_sessions=registry)

    first = await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    second_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    second = await service.chat(second_payload, chat_key=CHAT_KEY)

    assert first["choices"][0]["message"]["content"] == "hello"
    assert second["choices"][0]["message"]["content"] == "again"
    assert transport.created == ["chat-1"]
    assert transport.deleted == []

    first_call, second_call = transport.calls
    assert first_call["chat_id"] is None
    assert first_call["parent_id"] is None
    assert first_call["delete_on_close"] is True
    assert first_call["prompt"] == "be brief\n\nUser: hi"

    assert second_call["chat_id"] == "chat-1"
    assert second_call["parent_id"] == "resp-1"
    assert second_call["delete_on_close"] is False
    assert second_call["prompt"] == "User: next"

    third_payload = _payload(
        SYSTEM,
        _user("hi"),
        _assistant("hello"),
        _user("next"),
        _assistant("again"),
        _user("third"),
    )
    plan = await _plan(registry, third_payload, _epoch(store))
    assert plan.reuse is True
    assert plan.chat_id == "chat-1"
    assert plan.parent_message_id == "resp-2"
    assert plan.delta_start == 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "second_payload",
    [
        _payload(SYSTEM, _user("hi"), _assistant("tampered"), _user("next")),
        _payload(SYSTEM, _user("hi"), _user("next")),
    ],
    ids=["echo-mismatch", "no-echo"],
)
async def test_missing_or_mismatched_echo_starts_a_new_chat(tmp_path, second_payload):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport(
        [
            FakeTurn("hello", "resp-1"),
            FakeTurn("fresh", "resp-2"),
        ]
    )
    service = QwenService(store, transport, chat_sessions=registry)

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    await service.chat(second_payload, chat_key=CHAT_KEY)

    assert transport.created == ["chat-1", "chat-2"]
    second_call = transport.calls[1]
    assert second_call["chat_id"] is None
    assert second_call["parent_id"] is None
    assert second_call["prompt"].startswith("be brief")


@pytest.mark.asyncio
async def test_history_divergence_starts_a_new_chat(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport(
        [
            FakeTurn("hello", "resp-1"),
            FakeTurn("fresh", "resp-2"),
        ]
    )
    service = QwenService(store, transport, chat_sessions=registry)

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    diverged = _payload(SYSTEM, _user("different"), _assistant("old"), _user("next"))
    await service.chat(diverged, chat_key=CHAT_KEY)

    assert transport.created == ["chat-1", "chat-2"]
    second_call = transport.calls[1]
    assert second_call["chat_id"] is None
    assert second_call["parent_id"] is None
    assert second_call["prompt"].startswith("be brief")
    assert "User: different" in second_call["prompt"]


@pytest.mark.asyncio
async def test_auth_epoch_change_starts_a_new_chat(tmp_path):
    store = _store(tmp_path)
    first_epoch = _epoch(store)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport(
        [
            FakeTurn("hello", "resp-1"),
            FakeTurn("fresh", "resp-2"),
        ]
    )
    service = QwenService(store, transport, chat_sessions=registry)

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    TokenStore(store).upsert("qwen", {"token": "qwen-token", "cookies": []})
    assert _epoch(store) != first_epoch

    extended = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    await service.chat(extended, chat_key=CHAT_KEY)

    assert transport.created == ["chat-1", "chat-2"]
    second_call = transport.calls[1]
    assert second_call["chat_id"] is None
    assert second_call["parent_id"] is None
    assert second_call["prompt"].startswith("be brief")


@pytest.mark.asyncio
async def test_stream_failure_marks_dirty_and_next_turn_uses_full_prompt(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport(
        [
            FakeTurn("hello", "resp-1"),
            FakeTurn(
                "partial",
                "resp-2",
                finished=False,
                error=NativeError(502, "upstream exploded", "upstream_error"),
            ),
            FakeTurn("recovered", "resp-3"),
        ]
    )
    service = QwenService(store, transport, chat_sessions=registry)

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    second_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    completion = await service.open_stream(second_payload, chat_key=CHAT_KEY)
    chunks = [chunk async for chunk in service.stream_chat(second_payload, completion)]

    assert b'"error"' in b"".join(chunks)
    assert transport.created == ["chat-1"]  # the failed turn reused the chat
    assert transport.deleted == []
    assert completion.turn_committed is False
    assert completion.turn_dirty is True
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
    assert transport.created == ["chat-1", "chat-2"]
    third_call = transport.calls[2]
    assert third_call["chat_id"] is None
    assert third_call["parent_id"] is None
    assert third_call["prompt"].startswith("be brief")


@pytest.mark.asyncio
async def test_truncated_stream_reports_incomplete_without_commit(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport(
        [
            FakeTurn("hello", "resp-1"),
            FakeTurn("partial", "resp-2", finished=False),
        ]
    )
    service = QwenService(store, transport, chat_sessions=registry)

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    second_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    completion = await service.open_stream(second_payload, chat_key=CHAT_KEY)
    chunks = [chunk async for chunk in service.stream_chat(second_payload, completion)]
    body = b"".join(chunks)

    assert b'"stream_incomplete"' in body
    assert b'"finish_reason": "stop"' not in body
    assert completion.turn_committed is False
    assert completion.turn_dirty is True
    assert transport.created == ["chat-1"]  # reused chat is not deleted
    assert transport.deleted == []
    snapshot = await registry.snapshot()
    assert snapshot["entries_detail"][0]["dirty"] is True


@pytest.mark.asyncio
async def test_truncated_nonstream_raises_incomplete_without_commit(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport(
        [
            FakeTurn("hello", "resp-1"),
            FakeTurn("partial", "resp-2", finished=False),
            FakeTurn("recovered", "resp-3"),
        ]
    )
    service = QwenService(store, transport, chat_sessions=registry)

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    second_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    with pytest.raises(NativeError) as info:
        await service.chat(second_payload, chat_key=CHAT_KEY)

    # A clean EOF without a terminal frame is never returned as a successful
    # OpenAI completion; the partial turn is not committed.
    assert (info.value.status_code, info.value.code) == (502, "stream_incomplete")
    assert transport.created == ["chat-1"]
    assert transport.deleted == []
    snapshot = await registry.snapshot()
    assert snapshot["entries_detail"][0]["dirty"] is True
    assert snapshot["entries_detail"][0]["covered_count"] == 2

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
    assert transport.created == ["chat-1", "chat-2"]
    third_call = transport.calls[2]
    assert third_call["chat_id"] is None
    assert third_call["parent_id"] is None
    assert third_call["prompt"].startswith("be brief")


@pytest.mark.asyncio
async def test_stream_cancellation_marks_dirty_without_deleting_reused_chat(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport(
        [
            FakeTurn("hello", "resp-1"),
            FakeTurn("partial", "resp-2", finished=False),
        ]
    )
    service = QwenService(store, transport, chat_sessions=registry)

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

    assert completion.closed is True
    assert completion.turn_committed is False
    assert completion.turn_dirty is True
    assert transport.created == ["chat-1"]  # reuse, no create for the cancelled turn
    assert transport.deleted == []
    snapshot = await registry.snapshot()
    assert snapshot["entries_detail"][0]["dirty"] is True


@pytest.mark.asyncio
async def test_stream_commit_precedes_done(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport([FakeTurn("hello", "resp-1")])
    service = QwenService(store, transport, chat_sessions=registry)

    payload = _payload(SYSTEM, _user("hi"))
    next_payload = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    completion = await service.open_stream(payload, chat_key=CHAT_KEY)
    stream = service.stream_chat(payload, completion)
    done_seen = False
    plan_at_done = None
    try:
        async for chunk in stream:
            if chunk == b"data: [DONE]\n\n":
                done_seen = True
                # The record must already exist and be reusable before the
                # terminator is sent.
                assert (await registry.stats())["entries"] == 1
                plan_at_done = await _plan(registry, next_payload, _epoch(store))
                break
    finally:
        await stream.aclose()

    assert done_seen is True
    assert plan_at_done is not None
    assert plan_at_done.reuse is True
    assert plan_at_done.chat_id == "chat-1"
    assert plan_at_done.parent_message_id == "resp-1"
    assert completion.turn_committed is True
    assert completion.turn_dirty is False
    assert transport.deleted == []


@pytest.mark.asyncio
async def test_stream_commits_tool_call_reply_for_echo(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    tool_content = '{"tool_call":{"name":"read_file","arguments":{"path":"a.txt"}}}'
    transport = FakeQwenTransport(
        [
            FakeTurn(tool_content, "resp-1"),
            FakeTurn("summary", "resp-2"),
        ]
    )
    tools = [{"type": "function", "function": {"name": "read_file", "parameters": {}}}]
    service = QwenService(store, transport, chat_sessions=registry)

    first_payload = _payload(SYSTEM, _user("read a.txt"), tools=tools)
    completion = await service.open_stream(first_payload, chat_key=CHAT_KEY)
    chunks = [chunk async for chunk in service.stream_chat(first_payload, completion)]
    tool_calls = None
    for event in _content_events(chunks):
        delta = event["choices"][0]["delta"]
        if "tool_calls" in delta:
            tool_calls = [
                {key: value for key, value in call.items() if key != "index"}
                for call in delta["tool_calls"]
            ]
            break
    assert tool_calls

    echo = {"role": "assistant", "content": None, "tool_calls": tool_calls}
    tool_result = {
        "role": "tool",
        "tool_call_id": tool_calls[0]["id"],
        "content": "file text",
    }
    next_payload = _payload(
        SYSTEM,
        _user("read a.txt"),
        echo,
        tool_result,
        _user("summarize"),
        tools=tools,
    )
    plan = await _plan(registry, next_payload, _epoch(store))
    assert plan.reuse is True
    assert plan.chat_id == "chat-1"
    assert plan.parent_message_id == "resp-1"

    second = await service.chat(next_payload, chat_key=CHAT_KEY)
    assert second["choices"][0]["message"]["content"] == "summary"
    assert transport.created == ["chat-1"]
    second_call = transport.calls[1]
    assert second_call["chat_id"] == "chat-1"
    assert second_call["parent_id"] == "resp-1"
    assert "[Tool Result: read_file]" in second_call["prompt"]
    assert "User: summarize" in second_call["prompt"]
    assert "be brief" not in second_call["prompt"]


@pytest.mark.asyncio
async def test_nonstream_commits_tool_call_reply_for_echo(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    tool_content = '{"tool_call":{"name":"read_file","arguments":{"path":"a.txt"}}}'
    transport = FakeQwenTransport(
        [
            FakeTurn(tool_content, "resp-1"),
            FakeTurn("summary", "resp-2"),
        ]
    )
    tools = [{"type": "function", "function": {"name": "read_file", "parameters": {}}}]
    service = QwenService(store, transport, chat_sessions=registry)

    first = await service.chat(
        _payload(SYSTEM, _user("read a.txt"), tools=tools),
        chat_key=CHAT_KEY,
    )
    assistant = first["choices"][0]["message"]
    assert assistant["tool_calls"][0]["function"]["name"] == "read_file"

    next_payload = _payload(
        SYSTEM,
        _user("read a.txt"),
        assistant,
        {
            "role": "tool",
            "tool_call_id": assistant["tool_calls"][0]["id"],
            "content": "file text",
        },
        _user("summarize"),
        tools=tools,
    )
    plan = await _plan(registry, next_payload, _epoch(store))
    assert plan.reuse is True
    assert plan.chat_id == "chat-1"
    assert plan.parent_message_id == "resp-1"

    second = await service.chat(next_payload, chat_key=CHAT_KEY)
    assert second["choices"][0]["message"]["content"] == "summary"
    second_call = transport.calls[1]
    assert second_call["chat_id"] == "chat-1"
    assert "[Tool Result: read_file]" in second_call["prompt"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response_id", "force_parser_response_id"),
    [(None, False), ("", True)],
    ids=["none", "empty-string"],
)
async def test_missing_response_id_commits_dirty_and_forces_new_chat(
    tmp_path, response_id, force_parser_response_id
):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport(
        [
            FakeTurn(
                "hello",
                response_id,
                force_parser_response_id=force_parser_response_id,
            ),
            FakeTurn("again", "resp-2"),
        ]
    )
    service = QwenService(store, transport, chat_sessions=registry)

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    snapshot = await registry.snapshot()
    assert snapshot["entries"] == 1
    assert snapshot["entries_detail"][0]["dirty"] is True
    # The new chat cannot be continued without a parent id, so it is removed.
    assert transport.deleted == ["chat-1"]

    extended = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    assert (await _plan(registry, extended, _epoch(store))).reuse is False
    await service.chat(extended, chat_key=CHAT_KEY)

    assert transport.created == ["chat-1", "chat-2"]
    second_call = transport.calls[1]
    assert second_call["chat_id"] is None
    assert second_call["parent_id"] is None
    assert second_call["prompt"].startswith("be brief")


@pytest.mark.asyncio
async def test_new_chat_is_deleted_when_stream_fails_before_commit(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport(
        [
            FakeTurn(
                "partial",
                "resp-1",
                finished=False,
                error=NativeError(502, "upstream exploded", "upstream_error"),
            ),
            FakeTurn("recovered", "resp-2"),
        ]
    )
    service = QwenService(store, transport, chat_sessions=registry)

    payload = _payload(SYSTEM, _user("hi"))
    completion = await service.open_stream(payload, chat_key=CHAT_KEY)
    chunks = [chunk async for chunk in service.stream_chat(payload, completion)]

    assert b'"error"' in b"".join(chunks)
    assert transport.created == ["chat-1"]
    assert transport.deleted == ["chat-1"]
    assert (await registry.stats())["entries"] == 0

    retried = await service.chat(payload, chat_key=CHAT_KEY)
    assert retried["choices"][0]["message"]["content"] == "recovered"
    assert transport.created == ["chat-1", "chat-2"]
    second_call = transport.calls[1]
    assert second_call["chat_id"] is None
    assert second_call["parent_id"] is None
    assert second_call["prompt"].startswith("be brief")


@pytest.mark.asyncio
async def test_reused_chat_is_not_deleted_on_nonstream_failure(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport(
        [
            FakeTurn("hello", "resp-1"),
            FakeTurn(
                "partial",
                "resp-2",
                finished=False,
                error=NativeError(502, "upstream exploded", "upstream_error"),
            ),
        ]
    )
    service = QwenService(store, transport, chat_sessions=registry)

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    extended = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    with pytest.raises(NativeError):
        await service.chat(extended, chat_key=CHAT_KEY)

    assert transport.created == ["chat-1"]
    assert transport.deleted == []
    snapshot = await registry.snapshot()
    assert snapshot["entries_detail"][0]["dirty"] is True


@pytest.mark.asyncio
async def test_reused_chat_open_failure_marks_dirty_without_deleting_it(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport(
        [
            FakeTurn("hello", "resp-1"),
            FakeTurn(open_error=NativeError(502, "cannot continue", "upstream_error")),
            FakeTurn("recovered", "resp-3"),
        ]
    )
    service = QwenService(store, transport, chat_sessions=registry)

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    extended = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    with pytest.raises(NativeError):
        await service.chat(extended, chat_key=CHAT_KEY)

    assert transport.created == ["chat-1"]
    assert transport.deleted == []
    snapshot = await registry.snapshot()
    assert snapshot["entries_detail"][0]["dirty"] is True

    retried = await service.chat(extended, chat_key=CHAT_KEY)
    assert retried["choices"][0]["message"]["content"] == "recovered"
    assert transport.created == ["chat-1", "chat-2"]
    third_call = transport.calls[2]
    assert third_call["chat_id"] is None
    assert third_call["parent_id"] is None
    assert third_call["prompt"].startswith("be brief")


@pytest.mark.asyncio
@pytest.mark.parametrize("use_registry,use_key", [(True, False), (False, True)])
async def test_no_chat_key_or_registry_keeps_stateless_behavior(tmp_path, use_registry, use_key):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json") if use_registry else None
    transport = FakeQwenTransport(
        [
            FakeTurn("hello", "resp-1"),
            FakeTurn("again", "resp-2"),
        ]
    )
    service = QwenService(store, transport, chat_sessions=registry)
    chat_key = CHAT_KEY if use_key else None

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=chat_key)
    extended = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    await service.chat(extended, chat_key=chat_key)

    assert transport.created == ["chat-1", "chat-2"]
    assert transport.deleted == ["chat-1", "chat-2"]
    for call in transport.calls:
        assert call["chat_id"] is None
        assert call["parent_id"] is None
        assert call["delete_on_close"] is True
        assert call["prompt"].startswith("be brief")
    if registry is not None:
        assert (await registry.stats())["entries"] == 0


@pytest.mark.asyncio
async def test_native_route_reads_chat_key_header(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport(
        [
            FakeTurn("hello", "resp-1"),
            FakeTurn("again", "resp-2"),
        ]
    )
    app = create_qwen_app(store, transport=transport, chat_sessions=registry)
    assert app.state.service.chat_sessions is registry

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
    assert transport.created == ["chat-1"]
    first_call, second_call = transport.calls
    assert first_call["prompt"] == "be brief\n\nUser: hi"
    assert second_call["chat_id"] == "chat-1"
    assert second_call["parent_id"] == "resp-1"
    assert second_call["prompt"] == "User: next"


@pytest.mark.asyncio
async def test_custom_provider_id_scopes_registry_and_app(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport(
        [
            FakeTurn("hello", "resp-1"),
            FakeTurn("again", "resp-2"),
        ]
    )
    service = QwenService(
        store,
        transport,
        chat_sessions=registry,
        provider_id="qwen2",
    )
    app = create_qwen_app(
        store,
        transport=transport,
        chat_sessions=registry,
        provider_id="qwen2",
    )
    assert app.state.service.provider_id == "qwen2"

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    snapshot = await registry.snapshot()
    assert [entry["provider_id"] for entry in snapshot["entries_detail"]] == ["qwen2"]

    extended = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    plan = await _plan(registry, extended, _epoch(store), provider_id="qwen2")
    assert plan.reuse is True
    assert plan.chat_id == "chat-1"
    assert (await _plan(registry, extended, _epoch(store), provider_id="qwen")).reuse is False


@pytest.mark.asyncio
async def test_legacy_token_store_without_auth_epoch_reuses_chat(tmp_path):
    store = _store(tmp_path)
    data = json.loads(store.read_text(encoding="utf-8"))
    data["providers"]["qwen"].pop("auth_epoch", None)
    store.write_text(json.dumps(data), encoding="utf-8")

    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport(
        [
            FakeTurn("hello", "resp-1"),
            FakeTurn("again", "resp-2"),
        ]
    )
    service = QwenService(store, transport, chat_sessions=registry)

    await service.chat(_payload(SYSTEM, _user("hi")), chat_key=CHAT_KEY)
    extended = _payload(SYSTEM, _user("hi"), _assistant("hello"), _user("next"))
    plan = await _plan(registry, extended, "legacy")
    assert plan.reuse is True
    assert plan.chat_id == "chat-1"

    second = await service.chat(extended, chat_key=CHAT_KEY)
    assert second["choices"][0]["message"]["content"] == "again"
    assert transport.created == ["chat-1"]
    second_call = transport.calls[1]
    assert second_call["chat_id"] == "chat-1"
    assert second_call["parent_id"] == "resp-1"
    assert second_call["prompt"] == "User: next"


@pytest.mark.asyncio
async def test_gateway_sticky_qwen_hides_header_and_reuses_chat(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport(
        [
            FakeTurn("hello", "resp-1"),
            FakeTurn("again", "resp-2"),
        ]
    )
    provider = make_provider(
        "qwen",
        base_url="http://qwen.native",
        prefix="qwen",
        models=["qwen3.7-max"],
        default_model="qwen3.7-max",
        auth_mode="none",
        auth_required=False,
        health_url="http://qwen.native/health",
        native="qwen",
        chat_path="/v1/chat/completions",
        models_path="/v1/models",
        chat_reuse=True,
    )
    config = ProxyConfig(
        providers=[provider],
        aliases={"auto": ["qwen/qwen3.7-max"]},
    )
    settings = make_settings(
        auth_store_path=store,
        chat_sessions_file=tmp_path / "chat_sessions.json",
    )

    async def unused(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("unexpected HTTP transport call")

    async with gateway(
        settings,
        config,
        unused,
        native_transports={"qwen": transport},
        chat_sessions=registry,
    ) as (_app, client):
        first = await client.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": [SYSTEM, _user("hello sticky chat")]},
            headers={"Authorization": f"Bearer {CLIENT_KEY}"},
        )
        second = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "messages": [
                    SYSTEM,
                    _user("hello sticky chat"),
                    _assistant("hello"),
                    _user("next"),
                ],
            },
            headers={"Authorization": f"Bearer {CLIENT_KEY}"},
        )

    assert first.status_code == 200
    assert second.status_code == 200
    assert transport.created == ["chat-1"]
    second_call = transport.calls[1]
    assert second_call["chat_id"] == "chat-1"
    assert second_call["parent_id"] == "resp-1"
    assert second_call["prompt"] == "User: next"
    assert "x-freeproxy-chat-key" not in {key.lower() for key in second.headers}


@pytest.mark.asyncio
async def test_streaming_route_reports_chat_reuse_header(tmp_path):
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    transport = FakeQwenTransport(
        [
            FakeTurn("hello", "resp-1"),
            FakeTurn("again", "resp-2"),
            FakeTurn("fresh", "resp-3"),
        ]
    )
    app = create_qwen_app(store, transport=transport, chat_sessions=registry)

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
