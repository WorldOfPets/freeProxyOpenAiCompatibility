from __future__ import annotations

import asyncio
import json
import os
import threading
from pathlib import Path

import pytest
from pydantic import ValidationError

from freeproxy.chat_sessions import (
    MAX_STORE_BYTES,
    ChatSessionError,
    ChatSessionRecord,
    ChatSessionRegistry,
    allows_sticky_chat,
    canonical_assistant_reply,
    canonical_messages,
    derive_conversation_key,
    has_explicit_session,
    history_hash,
    tools_fingerprint,
)
from freeproxy.config import ProviderConfig


def _payload(*messages: dict, tools: list[dict] | None = None) -> dict:
    payload: dict = {"messages": list(messages)}
    if tools is not None:
        payload["tools"] = tools
    return payload


def _user(text: str) -> dict:
    return {"role": "user", "content": text}


def _assistant(text: str) -> dict:
    return {"role": "assistant", "content": text}


# --- conversation keys ------------------------------------------------------


def test_explicit_session_header_wins_and_is_client_scoped():
    payload = _payload(_user("hi"))
    headers = {"X-FreeProxy-Session": "agent/one"}

    first = derive_conversation_key("client-a", payload, headers)
    second = derive_conversation_key("client-b", payload, headers)

    assert first.startswith("fp-")
    assert len(first) == 35
    assert first != second
    # The explicit header beats the fallback, which rejects the short message.
    assert derive_conversation_key("client-a", payload, {}) == ""


def test_explicit_header_works_without_any_user_anchor():
    headers = {"X-FreeProxy-Session": "session-1"}
    first = derive_conversation_key("client-a", {}, headers)
    second = derive_conversation_key("client-b", {}, headers)
    assert first.startswith("fp-")
    assert first != second


def test_explicit_header_sanitized_and_case_insensitive():
    payload = _payload(_user("hi"))
    mixed = derive_conversation_key("client-a", payload, {"x-agent-session": "abc/../def\nghi"})
    clean = derive_conversation_key("client-a", payload, {"X-Agent-Session": "abc..defghi"})
    assert mixed == clean


def test_invalid_explicit_header_with_short_anchor_returns_empty():
    payload = _payload(_user("hi"))
    key = derive_conversation_key("client-a", payload, {"x-agent-session": "///"})
    assert key == ""
    assert key == derive_conversation_key("client-a", payload, {})


def test_has_explicit_session_uses_sanitised_headers():
    assert has_explicit_session({"X-Agent-Session": "agent-1"}) is True
    assert has_explicit_session({"x-freeproxy-session": "a/b"}) is True
    assert has_explicit_session({"x-agent-session": "///"}) is False
    assert has_explicit_session({"x-agent-session": "   "}) is False
    assert has_explicit_session({"x-agent-session": "éé"}) is False
    assert has_explicit_session({}) is False


def test_allows_sticky_chat_route_policy():
    assert allows_sticky_chat(False, {}) is True
    assert allows_sticky_chat(True, {}) is False
    assert allows_sticky_chat(True, {"X-Agent-Session": "agent-1"}) is True
    assert allows_sticky_chat(True, {"X-Agent-Session": "///"}) is False


@pytest.mark.parametrize(
    "name",
    [
        "X-FreeProxy-Chat-Key",
        "x-freeproxy-chat-reused",
        "x-freeproxy-request-id",
        "X-FreeProxy-Session",
        "X-FreeProxy-Stateless",
        "x-agent-session",
    ],
)
def test_internal_headers_cannot_be_injected_through_extra_headers(name: str):
    with pytest.raises(ValidationError, match="reserved"):
        ProviderConfig(
            id="deepseek",
            name="DeepSeek",
            base_url="https://chat.deepseek.com",
            auth_mode="none",
            auth_required=False,
            default_model="deepseek-chat",
            extra_headers={name: "injected"},
        )


def test_fallback_requires_a_long_enough_first_user_message():
    assert derive_conversation_key("client-a", _payload(_user("hi")), {}) == ""
    assert derive_conversation_key("client-a", _payload(_user("hello")), {}) == ""
    assert derive_conversation_key("client-a", _payload(_user("   hi   ")), {}) == ""

    minimum = derive_conversation_key("client-a", _payload(_user("12345678")), {})
    assert minimum.startswith("fp-")
    assert len(minimum) == 35
    assert derive_conversation_key("client-a", _payload(_user("1234567")), {}) == ""


def test_fallback_requires_a_first_user_message():
    assert derive_conversation_key("client-a", {}, {}) == ""
    assert derive_conversation_key("client-a", {"messages": []}, {}) == ""
    assert (
        derive_conversation_key(
            "client-a",
            _payload(
                {"role": "system", "content": "rules"},
                {"role": "assistant", "content": "a sufficiently long answer"},
            ),
            {},
        )
        == ""
    )


def test_fallback_ignores_requested_model_and_alias():
    messages = [_user("hello there")]
    first = derive_conversation_key("client-a", {**_payload(*messages), "model": "auto"}, {})
    second = derive_conversation_key(
        "client-a", {**_payload(*messages), "model": "deepseek/deepseek-chat"}, {}
    )
    assert first.startswith("fp-")
    assert first == second


def test_fallback_uses_only_the_first_user_message():
    first = derive_conversation_key(
        "client-a", _payload(_user("first question"), _user("second question")), {}
    )
    second = derive_conversation_key("client-a", _payload(_user("first question")), {})
    assert first.startswith("fp-")
    assert first == second
    assert first != derive_conversation_key("client-a", _payload(_user("second question")), {})


def test_fallback_content_parts_and_system_prefix():
    payload = _payload(
        {"role": "system", "content": "rules"},
        {"role": "user", "content": [{"type": "text", "text": "hello there"}]},
    )
    assert derive_conversation_key("c", payload, {}) == derive_conversation_key(
        "c", _payload(_user("hello there")), {}
    )


# --- canonicalisation -------------------------------------------------------


def test_canonical_messages_drops_volatile_fields():
    messages = [
        {
            "role": "assistant",
            "content": "answer",
            "reasoning_content": "private chain",
            "refusal": None,
        }
    ]
    assert canonical_messages(messages) == [{"role": "assistant", "content": "answer"}]


def test_canonical_messages_normalises_content_parts_and_images():
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look"},
                {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}},
                {"type": "input_image", "input_image": {"file_id": "f"}},
            ],
        }
    ]
    assert canonical_messages(messages) == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look"},
                {"type": "image"},
                {"type": "image"},
            ],
        }
    ]


def test_canonical_assistant_reply_drops_volatile_fields_and_empty_values():
    expected = {"role": "assistant", "content": ""}
    assert (
        canonical_assistant_reply(
            {
                "role": "assistant",
                "content": None,
                "reasoning_content": "private chain",
                "refusal": None,
                "tool_calls": [],
            }
        )
        == expected
    )
    assert canonical_assistant_reply({"role": "assistant", "content": ""}) == expected
    assert canonical_assistant_reply({"content": ""}) == expected
    assert canonical_assistant_reply(None) == expected


def test_canonical_assistant_reply_keeps_content_and_tool_calls():
    message = {
        "role": "assistant",
        "content": "answer",
        "reasoning_content": "private chain",
        "tool_calls": [
            {
                "id": "call-1",
                "type": "function",
                "function": {"name": "lookup", "arguments": {"q": "x"}},
            }
        ],
    }
    canonical = canonical_assistant_reply(message)
    assert canonical["content"] == "answer"
    assert canonical["tool_calls"] == [
        {
            "id": "call-1",
            "type": "function",
            "function": {"name": "lookup", "arguments": '{"q":"x"}'},
        }
    ]
    # Volatile fields never change the canonical answer.
    assert (
        canonical_assistant_reply(
            {**message, "reasoning_content": "other chain", "refusal": "nope"}
        )
        == canonical
    )


def test_canonical_tool_calls_normalise_argument_json():
    def assistant(arguments: object) -> dict:
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "search", "arguments": arguments},
                }
            ],
        }

    unordered = canonical_messages([assistant('{"b":2,"a":1}')])
    ordered = canonical_messages([assistant('{"a": 1, "b": 2}')])
    as_object = canonical_messages([assistant({"a": 1, "b": 2})])
    expected = '{"a":1,"b":2}'
    assert unordered == ordered == as_object
    assert unordered[0]["tool_calls"][0]["function"]["arguments"] == expected

    assert (
        canonical_messages([assistant("[2, 1]")])[0]["tool_calls"][0]["function"]["arguments"]
        == "[2,1]"
    )
    # Non-JSON and scalar JSON strings keep their original representation.
    assert (
        canonical_messages([assistant("not json")])[0]["tool_calls"][0]["function"]["arguments"]
        == "not json"
    )
    assert (
        canonical_messages([assistant("42")])[0]["tool_calls"][0]["function"]["arguments"] == "42"
    )


def test_history_hash_ignores_tool_argument_encoding():
    def history(arguments: object) -> list[dict]:
        return [
            _user("one"),
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": arguments},
                    }
                ],
            },
        ]

    first = history_hash(canonical_messages(history('{"b":2,"a":1}')), "salt")
    second = history_hash(canonical_messages(history({"a": 1, "b": 2})), "salt")
    different = history_hash(canonical_messages(history('{"a":1,"b":3}')), "salt")
    assert first == second
    assert first != different


def test_canonical_messages_ignore_unknown_fields_and_non_objects():
    base = _payload(
        {"role": "user", "content": "hi", "extra": {"volatile": True}},
        "not-a-message",
    )
    assert canonical_messages(base["messages"]) == [{"role": "user", "content": "hi"}]


def test_history_hash_is_stable_and_salted():
    canonical = canonical_messages([_user("hi")])
    assert history_hash(canonical, "salt") == history_hash(canonical, "salt")
    assert history_hash(canonical, "salt") != history_hash(canonical, "other")
    assert history_hash(canonical, "salt") != history_hash(
        canonical_messages([_user("hi!")]), "salt"
    )


def test_tools_fingerprint_treats_missing_none_and_empty_alike():
    expected = tools_fingerprint(None)
    assert tools_fingerprint([]) == expected
    assert tools_fingerprint(()) == expected
    assert tools_fingerprint([{"type": "function", "function": {"name": "a"}}]) != expected


def test_tools_fingerprint_is_key_order_independent():
    first = [
        {
            "type": "function",
            "function": {
                "name": "search",
                "description": "d",
                "parameters": {"type": "object", "properties": {"a": {"type": "string"}}},
            },
        }
    ]
    second = [
        {
            "function": {
                "parameters": {"properties": {"a": {"type": "string"}}, "type": "object"},
                "description": "d",
                "name": "search",
            },
            "type": "function",
        }
    ]
    assert tools_fingerprint(first) == tools_fingerprint(second)


# --- records ----------------------------------------------------------------


def test_record_roundtrip_and_validation():
    record = ChatSessionRecord(
        provider_id="deepseek",
        conversation_key="fp-abc",
        chat_id="chat-1",
        parent_message_id="msg-1",
        auth_epoch="epoch-1",
        covered_count=2,
        covered_hash="hash",
        tools_fingerprint="tools",
        model="deepseek-chat",
        dirty=False,
        created_at=1.0,
        last_used_at=2.0,
        reply_hash="reply",
    )
    assert ChatSessionRecord.from_dict(record.to_dict()) == record
    with pytest.raises(ChatSessionError):
        ChatSessionRecord.from_dict({"provider_id": "deepseek"})
    with pytest.raises(ChatSessionError):
        ChatSessionRecord.from_dict({**record.to_dict(), "covered_count": -1})
    with pytest.raises(ChatSessionError):
        ChatSessionRecord.from_dict({**record.to_dict(), "reply_hash": 1})


def test_record_from_legacy_dict_without_reply_hash():
    record = ChatSessionRecord(
        provider_id="deepseek",
        conversation_key="fp-abc",
        chat_id="chat-1",
        parent_message_id=None,
        auth_epoch="epoch-1",
        covered_count=1,
        covered_hash="hash",
        tools_fingerprint="tools",
        model="deepseek-chat",
        dirty=False,
        created_at=1.0,
        last_used_at=2.0,
    )
    legacy = record.to_dict()
    legacy.pop("reply_hash")
    loaded = ChatSessionRecord.from_dict(legacy)
    assert loaded.reply_hash == ""


# --- registry ---------------------------------------------------------------


def _registry(tmp_path: Path, **kwargs: object) -> ChatSessionRegistry:
    return ChatSessionRegistry(tmp_path / "chat_sessions.json", **kwargs)


async def _commit(
    registry: ChatSessionRegistry,
    payload: dict,
    *,
    provider_id: str = "deepseek",
    conversation_key: str = "fp-conversation",
    model: str = "deepseek-chat",
    auth_epoch: str = "epoch-1",
    chat_id: str = "chat-1",
    parent_message_id: str | None = "msg-1",
    reply_message: dict | None = None,
) -> ChatSessionRecord:
    return await registry.commit(
        provider_id=provider_id,
        conversation_key=conversation_key,
        payload=payload,
        model=model,
        auth_epoch=auth_epoch,
        chat_id=chat_id,
        parent_message_id=parent_message_id,
        reply_message=reply_message,
    )


async def _plan(
    registry: ChatSessionRegistry,
    payload: dict,
    *,
    provider_id: str = "deepseek",
    conversation_key: str = "fp-conversation",
    model: str = "deepseek-chat",
    auth_epoch: str = "epoch-1",
):
    return await registry.plan(
        provider_id=provider_id,
        conversation_key=conversation_key,
        payload=payload,
        model=model,
        auth_epoch=auth_epoch,
    )


async def test_load_without_file_writes_nothing(tmp_path):
    path = tmp_path / "chat_sessions.json"
    registry = ChatSessionRegistry(path)
    await registry.load()
    await registry.aclose()
    assert not path.exists()
    assert (await registry.stats())["entries"] == 0


def test_registry_expands_home_in_path(monkeypatch, tmp_path):
    # ``Path.expanduser()`` reads HOME on POSIX and USERPROFILE on Windows.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    registry = ChatSessionRegistry("~/chat_sessions.json")
    assert registry.path == tmp_path / "chat_sessions.json"


async def test_plan_without_record_is_full(tmp_path):
    plan = await _plan(_registry(tmp_path), _payload(_user("hi")))
    assert plan.reuse is False
    assert plan.delta_start is None
    assert plan.chat_id is None


async def test_plan_reuses_chat_for_next_user_turn(tmp_path):
    registry = _registry(tmp_path)
    await _commit(registry, _payload(_user("one")), reply_message=_assistant("answer"))

    plan = await _plan(registry, _payload(_user("one"), _assistant("answer"), _user("two")))

    assert plan.reuse is True
    assert plan.chat_id == "chat-1"
    assert plan.parent_message_id == "msg-1"
    # The echoed assistant answer was skipped, the new user turn starts at 2.
    assert plan.delta_start == 2
    assert plan.record is not None
    assert plan.record.covered_count == 1


async def test_plan_reuses_chat_for_tool_turn(tmp_path):
    registry = _registry(tmp_path)
    tool_reply = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call-1",
                "type": "function",
                "function": {"name": "lookup", "arguments": "{}"},
            }
        ],
    }
    await _commit(registry, _payload(_user("one")), reply_message=tool_reply)

    plan = await _plan(
        registry,
        _payload(
            _user("one"),
            tool_reply,
            {"role": "tool", "tool_call_id": "call-1", "content": "42"},
        ),
    )

    assert plan.reuse is True
    assert plan.delta_start == 2


async def test_plan_matches_tool_reply_with_reordered_arguments(tmp_path):
    registry = _registry(tmp_path)
    reply = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call-1",
                "type": "function",
                "function": {"name": "lookup", "arguments": '{"b":2,"a":1}'},
            }
        ],
    }
    await _commit(registry, _payload(_user("one")), reply_message=reply)

    echo = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call-1",
                "type": "function",
                "function": {"name": "lookup", "arguments": {"a": 1, "b": 2}},
            }
        ],
    }
    plan = await _plan(
        registry,
        _payload(
            _user("one"),
            echo,
            {"role": "tool", "tool_call_id": "call-1", "content": "42"},
        ),
    )
    assert plan.reuse is True
    assert plan.delta_start == 2

    different = {
        **echo,
        "tool_calls": [
            {
                "id": "call-1",
                "type": "function",
                "function": {"name": "lookup", "arguments": '{"a":1,"b":3}'},
            }
        ],
    }
    rejected = await _plan(
        registry,
        _payload(
            _user("one"),
            different,
            {"role": "tool", "tool_call_id": "call-1", "content": "42"},
        ),
    )
    assert rejected.reuse is False


async def test_plan_requires_echo_of_the_committed_reply(tmp_path):
    registry = _registry(tmp_path)
    await _commit(registry, _payload(_user("one")), reply_message=_assistant("first"))
    await _commit(
        registry,
        _payload(_user("one")),
        reply_message=_assistant("second"),
        chat_id="chat-2",
        parent_message_id="msg-2",
    )

    stale = await _plan(registry, _payload(_user("one"), _assistant("first"), _user("two")))
    assert stale.reuse is False

    fresh = await _plan(registry, _payload(_user("one"), _assistant("second"), _user("two")))
    assert fresh.reuse is True
    assert fresh.chat_id == "chat-2"
    assert fresh.delta_start == 2


async def test_plan_requires_echo_instead_of_tolerating_a_missing_one(tmp_path):
    registry = _registry(tmp_path)
    await _commit(registry, _payload(_user("one")), reply_message=_assistant("answer"))

    # The next request starts with another user turn instead of the echoed
    # answer: without the echo the conversation cannot be proven identical.
    plan = await _plan(registry, _payload(_user("one"), _user("two")))
    assert plan.reuse is False


async def test_plan_matches_reply_after_volatile_fields_are_dropped(tmp_path):
    registry = _registry(tmp_path)
    await _commit(
        registry,
        _payload(_user("one")),
        reply_message={
            "role": "assistant",
            "content": "answer",
            "reasoning_content": "private chain",
            "refusal": None,
        },
    )

    plan = await _plan(registry, _payload(_user("one"), _assistant("answer"), _user("two")))
    assert plan.reuse is True
    assert plan.delta_start == 2


async def test_plan_falls_back_on_duplicate_or_retry(tmp_path):
    registry = _registry(tmp_path)
    payload = _payload(_user("one"))
    await _commit(registry, payload, reply_message=_assistant("answer"))

    assert (await _plan(registry, payload)).reuse is False
    assert (await _plan(registry, _payload(_user("one"), _assistant("answer")))).reuse is False


async def test_commit_without_reply_never_reuses(tmp_path):
    registry = _registry(tmp_path)
    record = await _commit(registry, _payload(_user("one")))
    assert record.reply_hash == ""

    plan = await _plan(registry, _payload(_user("one"), _assistant("answer"), _user("two")))
    assert plan.reuse is False


@pytest.mark.parametrize(
    "reply",
    [
        {"role": "assistant", "content": ""},
        {"role": "assistant", "content": None},
        {"role": "assistant", "content": None, "reasoning_content": "only reasoning"},
    ],
)
async def test_commit_empty_assistant_reply_is_dirty_and_never_reused(tmp_path, reply):
    registry = _registry(tmp_path)
    record = await _commit(registry, _payload(_user("one")), reply_message=reply)

    # An empty echo proves nothing: the record stays usable only as a full
    # prompt and must not be reusable by another empty answer.
    assert record.reply_hash == ""
    assert record.dirty is True

    plan = await _plan(
        registry,
        _payload(_user("one"), _assistant(""), _user("two")),
    )
    assert plan.reuse is False


async def test_plan_falls_back_when_covered_history_diverges(tmp_path):
    registry = _registry(tmp_path)
    await _commit(registry, _payload(_user("one")), reply_message=_assistant("answer"))
    plan = await _plan(registry, _payload(_user("different"), _assistant("answer"), _user("two")))
    assert plan.reuse is False


async def test_plan_falls_back_on_new_system_or_extra_assistant_turn(tmp_path):
    registry = _registry(tmp_path)
    await _commit(registry, _payload(_user("one")), reply_message=_assistant("answer"))

    system = await _plan(
        registry,
        _payload(_user("one"), _assistant("answer"), {"role": "system", "content": "new"}),
    )
    assert system.reuse is False

    assistant = await _plan(
        registry,
        _payload(
            _user("one"),
            _assistant("answer"),
            _assistant("another assistant turn"),
            _user("two"),
        ),
    )
    assert assistant.reuse is False


async def test_plan_falls_back_on_epoch_model_tools_or_dirty(tmp_path):
    registry = _registry(tmp_path)
    payload = _payload(_user("one"))
    await _commit(registry, payload, reply_message=_assistant("answer"))
    next_turn = _payload(_user("one"), _assistant("answer"), _user("two"))

    assert (await _plan(registry, next_turn, auth_epoch="epoch-2")).reuse is False
    assert (await _plan(registry, next_turn, model="deepseek-reasoner")).reuse is False
    tools_turn = {**next_turn, "tools": [{"type": "function", "function": {"name": "x"}}]}
    assert (await _plan(registry, tools_turn)).reuse is False

    assert await registry.mark_dirty("deepseek", "fp-conversation") is True
    assert (await _plan(registry, next_turn)).reuse is False


async def test_plan_falls_back_when_only_echoed_answer_is_sent(tmp_path):
    registry = _registry(tmp_path)
    await _commit(registry, _payload(_user("one")), reply_message=_assistant("answer"))
    plan = await _plan(registry, _payload(_user("one"), _assistant("answer")))
    assert plan.reuse is False


async def test_plan_requires_echo_when_record_has_no_reply_hash(tmp_path):
    path = tmp_path / "chat_sessions.json"
    record = ChatSessionRecord(
        provider_id="deepseek",
        conversation_key="fp-conversation",
        chat_id="chat-1",
        parent_message_id="msg-1",
        auth_epoch="epoch-1",
        covered_count=1,
        covered_hash=history_hash(canonical_messages([_user("one")]), "salt"),
        tools_fingerprint=tools_fingerprint(None),
        model="deepseek-chat",
        dirty=False,
        created_at=1.0,
        last_used_at=1.0,
    )
    legacy = record.to_dict()
    legacy.pop("reply_hash")
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "salt": "salt",
                "sessions": {"deepseek": {"fp-conversation": legacy}},
            }
        ),
        encoding="utf-8",
    )
    registry = ChatSessionRegistry(path)
    await registry.load()

    plan = await _plan(registry, _payload(_user("one"), _assistant("answer"), _user("two")))
    assert plan.reuse is False


async def test_persistence_roundtrip_keeps_salt_and_record(tmp_path):
    path = tmp_path / "chat_sessions.json"
    registry = ChatSessionRegistry(path)
    await _commit(registry, _payload(_user("one")), reply_message=_assistant("answer"))
    await registry.flush()

    reloaded = ChatSessionRegistry(path)
    await reloaded.load()
    plan = await _plan(reloaded, _payload(_user("one"), _assistant("answer"), _user("two")))

    assert plan.reuse is True
    assert plan.chat_id == "chat-1"
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600


async def test_corrupt_store_starts_empty_and_is_rewritten(tmp_path):
    path = tmp_path / "chat_sessions.json"
    path.write_text("{not json", encoding="utf-8")
    registry = ChatSessionRegistry(path)
    await registry.load()
    assert (await registry.stats())["entries"] == 0

    await _commit(registry, _payload(_user("one")))
    # Commits only mark memory dirty; the file is written by the background
    # writer, so a reader must flush first.
    await registry.flush()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert data["salt"]
    assert "deepseek" in data["sessions"]


async def test_reload_persists_pending_commits_before_reading(tmp_path):
    path = tmp_path / "chat_sessions.json"
    registry = ChatSessionRegistry(path)
    await _commit(registry, _payload(_user("one")))

    # A reload of a live registry must not drop commits that the background
    # writer has not persisted yet.
    await registry.load()

    assert (await registry.snapshot())["entries"] == 1
    assert path.exists()


async def test_commit_does_not_wait_for_slow_store_write(tmp_path, monkeypatch):
    path = tmp_path / "chat_sessions.json"
    registry = ChatSessionRegistry(path)
    started = threading.Event()
    release = threading.Event()
    original = ChatSessionRegistry._write_payload

    def slow_write(self: ChatSessionRegistry, payload: dict) -> None:
        started.set()
        assert release.wait(timeout=5)
        original(self, payload)

    monkeypatch.setattr(ChatSessionRegistry, "_write_payload", slow_write)
    try:
        # The hot path must return while the worker thread is still blocked on
        # the store write.
        await asyncio.wait_for(
            _commit(
                registry,
                _payload(_user("one")),
                conversation_key="fp-one",
                reply_message=_assistant("first"),
            ),
            timeout=1,
        )
        # Give the scheduled writer a turn to take its snapshot and block in
        # the actual write (outside the registry lock).
        assert await asyncio.to_thread(started.wait, 5)
        # A second commit during the blocked write must not wait for the disk.
        await asyncio.wait_for(
            _commit(registry, _payload(_user("two")), conversation_key="fp-two"),
            timeout=1,
        )
        assert not path.exists()
    finally:
        release.set()

    # flush waits for the coalescing writer and guarantees persistence.
    await registry.flush()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert set(data["sessions"]["deepseek"]) == {"fp-one", "fp-two"}


async def test_flush_persists_all_coalesced_commits(tmp_path):
    path = tmp_path / "chat_sessions.json"
    registry = ChatSessionRegistry(path)
    await _commit(
        registry,
        _payload(_user("one")),
        conversation_key="fp-one",
        reply_message=_assistant("first"),
    )
    await _commit(registry, _payload(_user("two")), conversation_key="fp-two")
    await registry.flush()

    data = json.loads(path.read_text(encoding="utf-8"))
    assert set(data["sessions"]["deepseek"]) == {"fp-one", "fp-two"}


async def test_flush_propagates_a_store_write_error(tmp_path, monkeypatch):
    def failing_write(self: ChatSessionRegistry, payload: dict) -> None:
        raise ChatSessionError("disk full")

    monkeypatch.setattr(ChatSessionRegistry, "_write_payload", failing_write)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    await _commit(registry, _payload(_user("one")))

    with pytest.raises(ChatSessionError, match="disk full"):
        await registry.flush()


async def test_lease_serializes_and_times_out(tmp_path):
    registry = _registry(tmp_path)
    lease = await registry.acquire("deepseek", "fp-key")

    with pytest.raises(TimeoutError):
        await registry.acquire("deepseek", "fp-key", timeout=0.05)
    stats = await registry.stats()
    assert stats["active_leases"] == 1
    assert stats["locks"] == 1

    lease.release()
    lease.release()
    stats = await registry.stats()
    assert lease.released is True
    assert stats["active_leases"] == 0
    assert stats["locks"] == 0

    second = await registry.acquire("deepseek", "fp-key", timeout=0.05)
    second.release()


async def test_unique_lease_churn_does_not_grow_locks(tmp_path):
    registry = _registry(tmp_path)
    for index in range(1_000):
        lease = await registry.acquire("deepseek", f"fp-{index}")
        lease.release()

    stats = await registry.stats()
    assert stats["active_leases"] == 0
    assert stats["locks"] == 0


async def test_synchronous_lease_release_survives_task_cancellation(tmp_path):
    registry = _registry(tmp_path)
    started = asyncio.Event()

    async def worker() -> None:
        lease = await registry.acquire("deepseek", "fp-key")
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            # A synchronous release still runs in a cancelled task. An awaited
            # release would raise CancelledError immediately and leak the lease.
            lease.release()

    task = asyncio.create_task(worker())
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    stats = await registry.stats()
    assert stats["active_leases"] == 0
    assert stats["locks"] == 0

    again = await registry.acquire("deepseek", "fp-key", timeout=0.05)
    again.release()


async def test_concurrent_acquire_for_one_key_serialises(tmp_path):
    registry = _registry(tmp_path)
    first = await registry.acquire("deepseek", "fp-key")
    waiter = asyncio.create_task(registry.acquire("deepseek", "fp-key", timeout=1.0))
    await asyncio.sleep(0)
    assert waiter.done() is False
    assert (await registry.stats())["locks"] == 1

    first.release()
    second = await waiter
    second.release()
    assert (await registry.stats())["locks"] == 0


async def test_cancelled_waiter_releases_its_lock_reference(tmp_path):
    registry = _registry(tmp_path)
    lease = await registry.acquire("deepseek", "fp-key")
    waiter = asyncio.create_task(registry.acquire("deepseek", "fp-key"))
    await asyncio.sleep(0)

    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    lease.release()

    stats = await registry.stats()
    assert stats["active_leases"] == 0
    assert stats["locks"] == 0


async def test_max_entries_evicts_oldest_but_not_active(tmp_path):
    registry = _registry(tmp_path, max_entries=2)
    await _commit(
        registry,
        _payload(_user("one")),
        conversation_key="fp-1",
        reply_message=_assistant("answer"),
    )
    await _commit(registry, _payload(_user("two")), conversation_key="fp-2")

    lease = await registry.acquire("deepseek", "fp-1")
    await _commit(registry, _payload(_user("three")), conversation_key="fp-3")

    stats = await registry.stats()
    assert stats["entries"] == 2
    assert (
        await _plan(
            registry,
            _payload(_user("one"), _assistant("answer"), _user("next")),
            conversation_key="fp-1",
        )
    ).reuse is True
    assert (await _plan(registry, _payload(_user("two")), conversation_key="fp-2")).reuse is False
    lease.release()


async def test_reset_provider_drops_only_that_provider(tmp_path):
    registry = _registry(tmp_path)
    await _commit(registry, _payload(_user("one")), provider_id="deepseek")
    await _commit(
        registry,
        _payload(_user("two")),
        provider_id="qwen",
        reply_message=_assistant("answer"),
    )

    removed = await registry.reset_provider("deepseek")

    assert removed == 1
    assert (await _plan(registry, _payload(_user("one")), provider_id="deepseek")).reuse is False
    qwen = await _plan(
        registry,
        _payload(_user("two"), _assistant("answer"), _user("next")),
        provider_id="qwen",
    )
    assert qwen.reuse is True


async def test_reset_provider_keeps_active_lock_until_release(tmp_path):
    registry = _registry(tmp_path)
    await _commit(registry, _payload(_user("one")))
    lease = await registry.acquire("deepseek", "fp-conversation")

    assert await registry.reset_provider("deepseek") == 1
    lease.release()

    stats = await registry.stats()
    assert stats["entries"] == 0
    assert stats["locks"] == 0


async def test_snapshot_hides_upstream_chat_ids(tmp_path):
    registry = _registry(tmp_path)
    await _commit(registry, _payload(_user("one")), chat_id="secret-chat-id")

    snapshot = await registry.snapshot()
    serialized = json.dumps(snapshot)

    assert snapshot["entries"] == 1
    assert snapshot["active_leases"] == 0
    assert "secret-chat-id" not in serialized
    assert snapshot["entries_detail"][0]["provider_id"] == "deepseek"


# --- store guards -----------------------------------------------------------


def _stored_record(index: int, last_used_at: float) -> dict:
    record = ChatSessionRecord(
        provider_id="deepseek",
        conversation_key=f"fp-{index}",
        chat_id=f"chat-{index}",
        parent_message_id=None,
        auth_epoch="epoch-1",
        covered_count=1,
        covered_hash="hash",
        tools_fingerprint=tools_fingerprint(None),
        model="deepseek-chat",
        dirty=False,
        created_at=last_used_at,
        last_used_at=last_used_at,
    )
    return record.to_dict()


def _write_store(path: Path, sessions: dict[str, dict]) -> None:
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "salt": "salt",
                "sessions": {"deepseek": sessions},
            }
        ),
        encoding="utf-8",
    )


async def test_oversized_store_is_ignored(tmp_path):
    path = tmp_path / "chat_sessions.json"
    path.write_bytes(b"{" + b" " * MAX_STORE_BYTES + b"}")

    registry = ChatSessionRegistry(path)
    await registry.load()

    stats = await registry.stats()
    assert stats["entries"] == 0
    assert stats["loaded"] is True


async def test_load_trims_store_to_max_entries(tmp_path):
    path = tmp_path / "chat_sessions.json"
    _write_store(path, {f"fp-{index}": _stored_record(index, float(index)) for index in range(3)})

    registry = ChatSessionRegistry(path, max_entries=2)
    await registry.load()

    snapshot = await registry.snapshot()
    keys = {entry["conversation_key"] for entry in snapshot["entries_detail"]}
    assert keys == {"fp-1", "fp-2"}


async def test_load_does_not_evict_active_records(tmp_path):
    path = tmp_path / "chat_sessions.json"
    _write_store(path, {f"fp-{index}": _stored_record(index, float(index)) for index in range(3)})

    registry = ChatSessionRegistry(path, max_entries=2)
    lease = await registry.acquire("deepseek", "fp-0")
    await registry.load()

    snapshot = await registry.snapshot()
    keys = {entry["conversation_key"] for entry in snapshot["entries_detail"]}
    assert keys == {"fp-0", "fp-2"}
    assert snapshot["locks"] == 1

    lease.release()
    assert (await registry.stats())["locks"] == 0
