from __future__ import annotations

import json

import httpx
import pytest

from freeproxy.errors import InvalidRequest
from freeproxy.services import responses as adapter

from .conftest import gateway, make_config, make_settings


def _settings():
    return make_settings()


# ---------------------------------------------------------------------------
# Request conversion: Responses -> Chat
# ---------------------------------------------------------------------------


def test_string_input_becomes_user_message():
    chat = adapter.responses_to_chat_payload({"input": "hello"}, _settings())
    assert chat["messages"] == [{"role": "user", "content": "hello"}]
    assert chat["stream"] is False


def test_message_input_items_are_converted():
    payload = {
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "hi there"}],
            }
        ]
    }
    chat = adapter.responses_to_chat_payload(payload, _settings())
    assert chat["messages"] == [{"role": "user", "content": "hi there"}]


def test_output_text_parts_and_developer_role():
    payload = {
        "input": [
            {"type": "message", "role": "developer", "content": "be terse"},
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "ok"}],
            },
        ]
    }
    chat = adapter.responses_to_chat_payload(payload, _settings())
    assert chat["messages"][0] == {"role": "system", "content": "be terse"}
    assert chat["messages"][1] == {"role": "assistant", "content": "ok"}


def test_function_call_and_output_pair_up_as_assistant_then_tool():
    payload = {
        "input": [
            {"type": "message", "role": "user", "content": "weather?"},
            {
                "type": "function_call",
                "call_id": "call_1",
                "name": "get_weather",
                "arguments": '{"city": "Paris"}',
            },
            {
                "type": "function_call_output",
                "call_id": "call_1",
                "output": "sunny",
            },
        ]
    }
    chat = adapter.responses_to_chat_payload(payload, _settings())
    roles = [m["role"] for m in chat["messages"]]
    assert roles == ["user", "assistant", "tool"]
    assistant = chat["messages"][1]
    assert assistant["content"] is None
    assert assistant["tool_calls"][0]["function"]["name"] == "get_weather"
    assert assistant["tool_calls"][0]["id"] == "call_1"
    tool = chat["messages"][2]
    assert tool["tool_call_id"] == "call_1"
    assert tool["content"] == "sunny"


def test_custom_tool_call_wrapped_as_string_argument():
    payload = {
        "input": [
            {"type": "custom_tool_call", "call_id": "c1", "name": "apply_patch", "input": "*** X"},
            {"type": "custom_tool_call_output", "call_id": "c1", "output": "done"},
        ]
    }
    chat = adapter.responses_to_chat_payload(payload, _settings())
    call = chat["messages"][0]["tool_calls"][0]
    assert call["function"]["name"] == "apply_patch"
    assert json.loads(call["function"]["arguments"]) == {"input": "*** X"}


def test_reasoning_items_are_dropped():
    payload = {
        "input": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "role": "user", "content": "hi"},
        ]
    }
    chat = adapter.responses_to_chat_payload(payload, _settings())
    assert chat["messages"] == [{"role": "user", "content": "hi"}]


def test_max_output_tokens_maps_to_max_tokens():
    chat = adapter.responses_to_chat_payload({"input": "hi", "max_output_tokens": 256}, _settings())
    assert chat["max_tokens"] == 256


def test_text_json_schema_maps_to_response_format():
    payload = {
        "input": "hi",
        "text": {
            "format": {
                "type": "json_schema",
                "name": "out",
                "schema": {"type": "object"},
                "strict": True,
            }
        },
    }
    chat = adapter.responses_to_chat_payload(payload, _settings())
    assert chat["response_format"]["type"] == "json_schema"
    assert chat["response_format"]["json_schema"]["name"] == "out"
    assert chat["response_format"]["json_schema"]["strict"] is True


@pytest.mark.parametrize(
    "payload",
    [
        {"input": "hi", "store": True},
        {"input": "hi", "previous_response_id": "resp_1"},
        {"input": "hi", "conversation": "conv_1"},
        {"input": "hi", "background": True},
    ],
)
def test_unsupported_stateful_fields_are_rejected(payload):
    with pytest.raises(InvalidRequest):
        adapter.responses_to_chat_payload(payload, _settings())


def test_image_input_is_rejected():
    payload = {
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [
                    {"type": "input_image", "image_url": "http://x/y.png"},
                ],
            }
        ]
    }
    with pytest.raises(InvalidRequest):
        adapter.responses_to_chat_payload(payload, _settings())


def test_function_tools_are_converted():
    payload = {
        "input": "hi",
        "tools": [
            {
                "type": "function",
                "name": "get_weather",
                "description": "Get weather",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
            }
        ],
        "tool_choice": "auto",
    }
    chat = adapter.responses_to_chat_payload(payload, _settings())
    assert chat["tools"][0]["function"]["name"] == "get_weather"
    assert chat["tool_choice"] == "auto"


def test_custom_tool_is_bridged_as_function():
    payload = {
        "input": "hi",
        "tools": [{"type": "custom", "name": "apply_patch", "description": "Patch files"}],
    }
    chat = adapter.responses_to_chat_payload(payload, _settings())
    fn = chat["tools"][0]["function"]
    assert fn["name"] == "apply_patch"
    assert "input" in fn["parameters"]["properties"]


def test_unknown_tool_type_is_rejected():
    payload = {"input": "hi", "tools": [{"type": "web_search"}]}
    with pytest.raises(InvalidRequest):
        adapter.responses_to_chat_payload(payload, _settings())


# ---------------------------------------------------------------------------
# Response conversion: Chat -> Responses (non-streaming)
# ---------------------------------------------------------------------------


def test_chat_to_response_text_and_usage():
    chat = {
        "id": "chatcmpl-1",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
    }
    response = adapter.chat_to_response(chat, "auto")
    assert response["object"] == "response"
    assert response["status"] == "completed"
    assert response["output"][0]["type"] == "message"
    assert response["output"][0]["content"][0]["text"] == "hello"
    assert response["usage"]["input_tokens"] == 5
    assert response["usage"]["output_tokens"] == 2
    assert response["usage"]["total_tokens"] == 7


def test_chat_to_response_tool_calls():
    chat = {
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_9",
                            "type": "function",
                            "function": {"name": "get_weather", "arguments": '{"city":"X"}'},
                        }
                    ],
                },
            }
        ]
    }
    response = adapter.chat_to_response(chat, "auto")
    item = response["output"][0]
    assert item["type"] == "function_call"
    assert item["name"] == "get_weather"
    assert item["call_id"] == "call_9"


# ---------------------------------------------------------------------------
# SSE state machine
# ---------------------------------------------------------------------------


def _feed_all(converter, chunks: list[bytes]):
    events = list(converter.created_events())
    for chunk in chunks:
        events.extend(converter.feed(chunk))
    events.extend(converter.finish())
    return events


def test_stream_converter_text_sequence():
    converter = adapter.ResponsesStreamConverter(requested_model="auto")
    chunks = [
        b'data: {"id":"c1","choices":[{"index":0,"delta":{"role":"assistant","content":"Hel"}}]}\n\n',
        b'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"lo"}}]}\n\n',
        b"data: [DONE]\n\n",
    ]
    events = _feed_all(converter, chunks)
    types = [e["type"] for e in events]
    assert types[0] == "response.created"
    assert "response.output_item.added" in types
    deltas = [e["delta"] for e in events if e["type"] == "response.output_text.delta"]
    assert deltas == ["Hel", "lo"]
    assert types[-1] == "response.completed"
    completed = events[-1]["response"]
    assert completed["output"][0]["content"][0]["text"] == "Hello"
    # sequence numbers strictly increase
    seqs = [e["sequence_number"] for e in events]
    assert seqs == sorted(seqs)
    assert len(set(seqs)) == len(seqs)


def test_stream_converter_handles_arbitrary_chunk_splits():
    converter = adapter.ResponsesStreamConverter(requested_model="auto")
    full = (
        b'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"split"}}]}\n\ndata: [DONE]\n\n'
    )
    # Fragment every byte separately.
    chunks = [bytes([b]) for b in full]
    events = _feed_all(converter, chunks)
    deltas = [e["delta"] for e in events if e["type"] == "response.output_text.delta"]
    assert deltas == ["split"]
    assert events[-1]["type"] == "response.completed"


def test_stream_converter_tool_calls():
    converter = adapter.ResponsesStreamConverter(requested_model="auto")
    chunks = [
        b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"get_weather","arguments":"{\\"city\\":"}}]}}]}\n\n',
        b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"Paris\\"}"}}]}}]}\n\n',
        b"data: [DONE]\n\n",
    ]
    events = _feed_all(converter, chunks)
    done = [e for e in events if e["type"] == "response.output_item.done"]
    assert len(done) == 1
    item = done[0]["item"]
    assert item["type"] == "function_call"
    assert item["name"] == "get_weather"
    assert json.loads(item["arguments"]) == {"city": "Paris"}
    assert events[-1]["type"] == "response.completed"


def test_stream_converter_suppresses_completion_after_error():
    converter = adapter.ResponsesStreamConverter(requested_model="auto")
    events = list(converter.created_events())
    events.extend(
        converter.feed(
            b'event: error\ndata: {"error":{"message":"boom","type":"upstream_error"}}\n\n'
        )
    )
    assert converter.failed is True
    assert events[-1]["type"] == "error"
    finish = converter.finish()
    assert all(e["type"] != "response.completed" for e in finish)


def test_stream_converter_empty_response_still_completes():
    converter = adapter.ResponsesStreamConverter(requested_model="auto")
    events = _feed_all(converter, [])
    assert events[-1]["type"] == "response.completed"
    assert events[-1]["response"]["output"] == []


# ---------------------------------------------------------------------------
# Integration through the gateway
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_responses_non_streaming_roundtrip(auth_headers):
    seen: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "hi"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
            },
        )

    payload = {"model": "glm/glm-4.7", "input": "hello"}
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/responses", json=payload, headers=auth_headers)
        assert response.status_code == 200
        body = response.json()
        assert body["object"] == "response"
        assert body["output"][0]["content"][0]["text"] == "hi"
        # The upstream received a chat payload, not a Responses payload.
        assert seen[0]["messages"] == [{"role": "user", "content": "hello"}]
        assert "input" not in seen[0]


@pytest.mark.asyncio
async def test_responses_streaming_roundtrip(auth_headers):
    def upstream():
        chunks = [
            b'data: {"id":"c1","choices":[{"index":0,"delta":{"role":"assistant","content":"Hel"}}]}\n\n',
            b'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"lo"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]
        return httpx.Response(
            200,
            content=b"".join(chunks),
            headers={"content-type": "text/event-stream; charset=utf-8"},
        )

    async def handler(request: httpx.Request) -> httpx.Response:
        return upstream()

    payload = {"model": "glm/glm-4.7", "input": "hello", "stream": True}
    async with gateway(make_settings(), make_config(), handler) as (app, client):
        async with client.stream(
            "POST", "/v1/responses", json=payload, headers=auth_headers
        ) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            raw = b"".join([chunk async for chunk in response.aiter_bytes()])
        text = raw.decode()
        assert "response.created" in text
        assert "response.output_text.delta" in text
        assert "response.completed" in text
        assert "Hel" in text and "lo" in text
        # slots released after stream completes
        assert app.state.runtimes["glm"].active_requests == 0


@pytest.mark.asyncio
async def test_responses_function_calling_json(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "get_weather",
                                        "arguments": '{"city":"Paris"}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            },
        )

    payload = {
        "model": "glm/glm-4.7",
        "input": "weather in Paris?",
        "tools": [{"type": "function", "name": "get_weather", "parameters": {"type": "object"}}],
    }
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/responses", json=payload, headers=auth_headers)
        assert response.status_code == 200
        item = response.json()["output"][0]
        assert item["type"] == "function_call"
        assert item["call_id"] == "call_1"
        assert item["name"] == "get_weather"


@pytest.mark.asyncio
async def test_responses_rejects_store_true(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("upstream must not be called")

    payload = {"model": "glm/glm-4.7", "input": "hi", "store": True}
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/responses", json=payload, headers=auth_headers)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "unsupported_store"


@pytest.mark.asyncio
async def test_responses_requires_auth(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("upstream must not be called")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/responses", json={"model": "auto", "input": "hi"})
        assert response.status_code == 401


@pytest.mark.asyncio
async def test_chat_completions_still_works_after_change(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    payload = {"model": "glm/glm-4.7", "messages": [{"role": "user", "content": "hi"}]}
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "ok"
