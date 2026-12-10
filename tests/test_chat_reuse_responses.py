"""End-to-end sticky chat through the Responses API (Codex CLI wire path).

The sticky-chat core is covered by ``test_chat_sessions.py`` and the native
DeepSeek provider by ``test_native_deepseek_reuse.py``. This test proves both
still work when the client speaks ``POST /v1/responses``: the first turn opens
one upstream chat, and the next turn (whose ``input`` echoes the previous
``output`` items) continues it with a delta prompt instead of replaying the
history.

The plain JSON path and the SSE path Codex CLI uses by default are both
covered, plus the tool-call echo (``function_call`` -> ``function_call_output``)
the reply hash must accept.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from freeproxy.chat_sessions import ChatSessionRegistry
from freeproxy.config import ProxyConfig
from freeproxy.native.pow import PowSolver

from .conftest import gateway, make_provider, make_settings
from .test_native_deepseek_reuse import (
    _answer,
    _completion_bodies,
    _creates,
    _deletes,
    _handler,
    _store,
)

CLIENT_KEY = "test-key-0123456789abcdef"
ANCHOR = "hello sticky chat"
TOOL_CALL = '{"tool_call":{"name":"read_file","arguments":{"path":"a.txt"}}}'


@pytest.fixture(autouse=True)
def _fast_pow(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_solve(self: PowSolver, challenge: dict[str, Any]) -> int:
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)


async def _unused_handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
    raise AssertionError("unexpected HTTP transport call")


def _sticky_env(tmp_path, answers):
    """Native DeepSeek on a mock transport plus a temp sticky-chat store."""
    store = _store(tmp_path)
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    seen: list[httpx.Request] = []
    native_handler = _handler(seen, answers=answers)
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
    return registry, seen, native_handler, config, settings


def _user_item(text: str) -> dict[str, Any]:
    return {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text}],
    }


def _read_file_tools() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": "read_file",
            "description": "Read one file",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        }
    ]


def _sse_events(raw: bytes) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for frame in raw.decode().split("\n\n"):
        data = [line[6:] for line in frame.splitlines() if line.startswith("data: ")]
        if not data or data[-1] == "[DONE]":
            continue
        events.append(json.loads(data[-1]))
    return events


async def _post_response(
    client: httpx.AsyncClient,
    payload: dict[str, Any],
    *,
    stream: bool,
) -> tuple[int, dict[str, Any]]:
    """POST one Responses request and return ``(status, response object)``.

    For SSE replies the terminal ``response.completed`` object is returned so
    both modes can be asserted the same way, exactly like a client library.
    """
    headers = {"Authorization": f"Bearer {CLIENT_KEY}"}
    if not stream:
        response = await client.post("/v1/responses", json=payload, headers=headers)
        return response.status_code, response.json()
    async with client.stream("POST", "/v1/responses", json=payload, headers=headers) as response:
        raw = b"".join([chunk async for chunk in response.aiter_bytes()])
    completed = [
        event
        for event in _sse_events(raw)
        if event.get("type") == "response.completed" and isinstance(event.get("response"), dict)
    ]
    assert completed, "stream must end with response.completed"
    return response.status_code, completed[-1]["response"]


async def _assert_one_upstream_chat(registry: ChatSessionRegistry, seen: list[httpx.Request]):
    # One upstream chat for both turns; it is sticky, so it is never deleted.
    assert len(_creates(seen)) == 1
    assert _deletes(seen) == []
    bodies = _completion_bodies(seen)
    assert len(bodies) == 2
    assert bodies[0]["chat_session_id"] == "session-1"
    assert bodies[0]["parent_message_id"] is None
    snapshot = await registry.snapshot()
    assert snapshot["entries"] == 1
    assert snapshot["entries_detail"][0]["dirty"] is False
    return bodies


@pytest.mark.parametrize("stream", [False, True], ids=["nonstream", "stream"])
@pytest.mark.asyncio
async def test_responses_sticky_chat_reuses_upstream_session(tmp_path, stream):
    registry, seen, native_handler, config, settings = _sticky_env(
        tmp_path,
        [_answer("m1", "hello answer"), _answer("m2", "second answer")],
    )
    first_user_item = _user_item(ANCHOR)

    async with gateway(
        settings,
        config,
        _unused_handler,
        native_http_transports={"deepseek": httpx.MockTransport(native_handler)},
        chat_sessions=registry,
    ) as (_app, client):
        first_status, first_body = await _post_response(
            client,
            {"model": "auto", "input": [first_user_item], "stream": stream},
            stream=stream,
        )
        assert first_status == 200
        assert first_body["object"] == "response"
        assert first_body["output"][0]["content"][0]["text"] == "hello answer"

        # A Responses client replays the previous output items verbatim before
        # the new user turn; the adapter must turn that back into the chat
        # assistant echo the sticky reply hash checks.
        second_status, second_body = await _post_response(
            client,
            {
                "model": "auto",
                "input": [
                    first_user_item,
                    *first_body["output"],
                    _user_item("second question"),
                ],
                "stream": stream,
            },
            stream=stream,
        )
        assert second_status == 200
        assert second_body["output"][0]["content"][0]["text"] == "second answer"

    bodies = await _assert_one_upstream_chat(registry, seen)

    # First turn: a new chat, full prompt, no parent to continue from.
    assert bodies[0]["prompt"] == f"User: {ANCHOR}"
    # Second turn: same upstream chat, parented to the first answer and only
    # the new user turn. The echoed assistant answer matched the reply hash, so
    # this is a delta, not a replayed history on a fresh chat.
    assert bodies[1]["chat_session_id"] == "session-1"
    assert bodies[1]["parent_message_id"] == "m1"
    assert bodies[1]["prompt"] == "User: second question"
    assert ANCHOR not in bodies[1]["prompt"]
    assert (await registry.snapshot())["entries_detail"][0]["covered_count"] == 3


@pytest.mark.asyncio
async def test_responses_tool_call_echo_reuses_upstream_session(tmp_path):
    registry, seen, native_handler, config, settings = _sticky_env(
        tmp_path,
        [_answer("m1", TOOL_CALL), _answer("m2", "done")],
    )
    tools = _read_file_tools()
    first_user_item = _user_item("read a.txt please")

    async with gateway(
        settings,
        config,
        _unused_handler,
        native_http_transports={"deepseek": httpx.MockTransport(native_handler)},
        chat_sessions=registry,
    ) as (_app, client):
        first_status, first_body = await _post_response(
            client,
            {
                "model": "auto",
                "input": [first_user_item],
                "stream": False,
                "tools": tools,
            },
            stream=False,
        )
        assert first_status == 200
        calls = [item for item in first_body["output"] if item["type"] == "function_call"]
        assert len(calls) == 1

        second_status, second_body = await _post_response(
            client,
            {
                "model": "auto",
                "input": [
                    first_user_item,
                    *first_body["output"],
                    {
                        "type": "function_call_output",
                        "call_id": calls[0]["call_id"],
                        "output": "file body",
                    },
                ],
                "stream": False,
                "tools": tools,
            },
            stream=False,
        )
        assert second_status == 200
        assert second_body["output"][0]["content"][0]["text"] == "done"

    bodies = await _assert_one_upstream_chat(registry, seen)

    # The echoed ``function_call`` item (id/name/arguments) matched the reply
    # hash, so the tool result continues the existing upstream chat.
    assert bodies[1]["chat_session_id"] == "session-1"
    assert bodies[1]["parent_message_id"] == "m1"
    assert bodies[1]["prompt"] == "[Tool Result: read_file]\nfile body"
