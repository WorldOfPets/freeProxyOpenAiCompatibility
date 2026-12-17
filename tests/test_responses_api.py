from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from freeproxy.errors import InvalidRequest
from freeproxy.services import responses as adapter

from .conftest import SlowSSEStream, completion, gateway, make_config, make_settings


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


def test_bare_chat_history_preserves_tool_calls_and_call_id():
    payload = {
        "input": [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "sunny"},
        ]
    }
    chat = adapter.responses_to_chat_payload(payload, _settings())
    assert chat["messages"][0]["tool_calls"][0]["id"] == "call_1"
    assert chat["messages"][0]["content"] is None
    assert chat["messages"][1]["tool_call_id"] == "call_1"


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


def test_codex_shaped_request_is_accepted():
    """Modern Codex always sends include=reasoning.encrypted_content, store=false."""
    payload = {
        "model": "glm/glm-4.7",
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "hello"}],
            }
        ],
        "tools": [
            {"type": "function", "name": "shell", "parameters": {"type": "object"}},
            {"type": "custom", "name": "apply_patch", "description": "Patch files"},
        ],
        "tool_choice": "auto",
        "parallel_tool_calls": True,
        "reasoning": {"effort": "medium", "summary": "auto"},
        "store": False,
        "stream": True,
        "include": ["reasoning.encrypted_content", "output.encrypted_content"],
        "prompt_cache_key": "session-1",
        "client_metadata": {"origin": "codex"},
        "text": {"verbosity": "low"},
    }

    chat = adapter.responses_to_chat_payload(payload, _settings())

    assert chat["stream"] is True
    assert [tool["function"]["name"] for tool in chat["tools"]] == ["shell", "apply_patch"]
    assert adapter.custom_tool_names(payload) == {"apply_patch"}
    assert "include" not in chat
    assert "reasoning" not in chat


def test_unknown_include_entries_are_ignored():
    payload = {"input": "hi", "include": ["some.future.feature"]}
    chat = adapter.responses_to_chat_payload(payload, _settings())
    assert chat["messages"] == [{"role": "user", "content": "hi"}]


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


def test_chat_to_response_custom_tool_call():
    chat = {
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_patch",
                            "type": "function",
                            "function": {
                                "name": "apply_patch",
                                "arguments": json.dumps(
                                    {"input": "*** Begin Patch\n*** End Patch"}
                                ),
                            },
                        }
                    ],
                },
            }
        ]
    }

    response = adapter.chat_to_response(chat, "auto", custom_tools={"apply_patch"})

    item = response["output"][0]
    assert item["type"] == "custom_tool_call"
    assert item["name"] == "apply_patch"
    assert item["call_id"] == "call_patch"
    assert item["input"] == "*** Begin Patch\n*** End Patch"


def test_chat_to_response_custom_tool_accepts_raw_arguments():
    chat = {
        "choices": [
            {
                "message": {
                    "tool_calls": [
                        {
                            "id": "call_patch",
                            "function": {"name": "apply_patch", "arguments": "*** Begin Patch"},
                        }
                    ]
                }
            }
        ]
    }

    response = adapter.chat_to_response(chat, "auto", custom_tools={"apply_patch"})
    assert response["output"][0]["input"] == "*** Begin Patch"


def test_chat_to_response_keeps_function_call_for_other_tools():
    chat = {
        "choices": [
            {
                "message": {
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "function": {"name": "shell", "arguments": '{"cmd":"ls"}'},
                        }
                    ]
                }
            }
        ]
    }

    response = adapter.chat_to_response(chat, "auto", custom_tools={"apply_patch"})
    assert response["output"][0]["type"] == "function_call"


# ---------------------------------------------------------------------------
# SSE state machine
# ---------------------------------------------------------------------------


def _feed_all(converter, chunks: list[bytes]):
    events = list(converter.created_events())
    for chunk in chunks:
        events.extend(converter.feed(chunk))
    events.extend(converter.finish())
    return events


def _sse_chunk(payload: dict) -> bytes:
    return ("data: " + json.dumps(payload) + "\n\n").encode()


def _sse_events(raw: bytes) -> list[dict]:
    events: list[dict] = []
    for frame in raw.decode().split("\n\n"):
        data = [line[6:] for line in frame.splitlines() if line.startswith("data: ")]
        if not data or data[-1] == "[DONE]":
            continue
        events.append(json.loads(data[-1]))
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


def test_stream_converter_flushes_final_frame_without_newline():
    converter = adapter.ResponsesStreamConverter(requested_model="auto")
    events = list(converter.created_events())
    events.extend(
        converter.feed(
            b'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"Hel"}}]}\n\n'
            b'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"lo"},'
            b'"finish_reason":"stop"}]}'
        )
    )
    assert converter.failed is False
    events.extend(converter.finish())

    deltas = [e["delta"] for e in events if e["type"] == "response.output_text.delta"]
    assert deltas == ["Hel", "lo"]
    assert events[-1]["type"] == "response.completed"
    assert events[-1]["response"]["output"][0]["content"][0]["text"] == "Hello"


def test_stream_converter_finish_flushes_final_error_without_newline():
    converter = adapter.ResponsesStreamConverter(requested_model="auto")
    events = converter.feed(b'data: {"error":{"message":"boom","code":"upstream_error"}}')
    assert events == []
    assert converter.failed is False

    events = converter.finish()
    assert converter.failed is True
    assert [event["type"] for event in events] == ["error", "response.failed"]
    assert events[0]["message"] == "boom"


def test_stream_converter_stops_after_first_error_in_chunk():
    converter = adapter.ResponsesStreamConverter(requested_model="auto")
    chunk = (
        b'event: error\ndata: {"error":{"message":"first","code":"overloaded"}}\n\n'
        b'data: {"choices":[{"index":0,"delta":{"content":"after"}}]}\n\n'
        b'event: error\ndata: {"error":{"message":"second","code":"overloaded"}}\n\n'
        b"data: [DONE]\n\n"
    )
    events = converter.feed(chunk)

    assert [event["type"] for event in events] == ["error", "response.failed"]
    assert events[0]["message"] == "first"
    assert converter.feed(b'data: {"choices":[{"delta":{"content":"later"}}]}\n\n') == []
    assert converter.finish() == []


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


def test_stream_converter_function_call_emits_added_and_arguments_events():
    converter = adapter.ResponsesStreamConverter(requested_model="auto")
    chunks = [
        _sse_chunk(
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "get_weather",
                                        "arguments": '{"city":',
                                    },
                                }
                            ]
                        },
                    }
                ]
            }
        ),
        _sse_chunk(
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [{"index": 0, "function": {"arguments": '"Paris"}'}}]
                        },
                    }
                ]
            }
        ),
        b"data: [DONE]\n\n",
    ]

    events = _feed_all(converter, chunks)

    added = [e for e in events if e["type"] == "response.output_item.added"]
    assert len(added) == 1
    added_item = added[0]["item"]
    assert added_item["type"] == "function_call"
    assert added_item["status"] == "in_progress"
    assert added_item["name"] == "get_weather"
    assert added_item["arguments"] == ""
    assert added_item["call_id"] == "call_1"

    deltas = [e for e in events if e["type"] == "response.function_call_arguments.delta"]
    assert [e["delta"] for e in deltas] == ['{"city":', '"Paris"}']
    assert "".join(e["delta"] for e in deltas) == '{"city":"Paris"}'

    arguments_done = [e for e in events if e["type"] == "response.function_call_arguments.done"]
    assert len(arguments_done) == 1
    assert arguments_done[0]["arguments"] == '{"city":"Paris"}'

    item_done = [e for e in events if e["type"] == "response.output_item.done"]
    assert len(item_done) == 1
    assert item_done[0]["item"]["id"] == added_item["id"]
    assert item_done[0]["item"] == events[-1]["response"]["output"][0]

    related = [*added, *deltas, *arguments_done, *item_done]
    assert {e["output_index"] for e in related} == {0}
    seqs = [e["sequence_number"] for e in events]
    assert seqs == sorted(seqs)
    assert len(set(seqs)) == len(seqs)


def test_stream_converter_defers_tool_added_until_name_is_known():
    converter = adapter.ResponsesStreamConverter(requested_model="auto")
    first = _sse_chunk(
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "function": {"arguments": '{"city":'},
                            }
                        ]
                    },
                }
            ]
        }
    )
    second = _sse_chunk(
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"name": "get_weather", "arguments": '"Paris"}'},
                            }
                        ]
                    },
                }
            ]
        }
    )

    events = list(converter.created_events())
    events.extend(converter.feed(first))
    assert not [e for e in events if e["type"] == "response.output_item.added"]
    events.extend(converter.feed(second))
    events.extend(converter.finish())

    added_positions = [
        position
        for position, event in enumerate(events)
        if event["type"] == "response.output_item.added"
    ]
    assert len(added_positions) == 1
    added_position = added_positions[0]
    assert events[added_position]["item"]["name"] == "get_weather"

    delta_positions = [
        (position, event)
        for position, event in enumerate(events)
        if event["type"] == "response.function_call_arguments.delta"
    ]
    assert [event["delta"] for _, event in delta_positions] == ['{"city":', '"Paris"}']
    assert all(position > added_position for position, _ in delta_positions)

    arguments_done = [e for e in events if e["type"] == "response.function_call_arguments.done"]
    assert arguments_done[0]["arguments"] == '{"city":"Paris"}'


def test_stream_converter_defers_added_until_call_id_is_known():
    converter = adapter.ResponsesStreamConverter(requested_model="auto")
    first = _sse_chunk(
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":',
                                },
                            }
                        ]
                    },
                }
            ]
        }
    )
    second = _sse_chunk(
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "function": {"arguments": '"Paris"}'},
                            }
                        ]
                    },
                }
            ]
        }
    )

    events = list(converter.created_events())
    events.extend(converter.feed(first))
    assert not [e for e in events if e["type"] == "response.output_item.added"]
    events.extend(converter.feed(second))
    events.extend(converter.finish())

    added = [e for e in events if e["type"] == "response.output_item.added"]
    assert len(added) == 1
    assert added[0]["item"]["call_id"] == "call_1"
    deltas = [e for e in events if e["type"] == "response.function_call_arguments.delta"]
    assert [e["delta"] for e in deltas] == ['{"city":', '"Paris"}']
    item_done = [e for e in events if e["type"] == "response.output_item.done"]
    assert item_done[0]["item"]["call_id"] == "call_1"
    assert events[-1]["response"]["output"][0]["call_id"] == "call_1"


def test_stream_converter_malformed_tool_without_name_is_preserved():
    converter = adapter.ResponsesStreamConverter(requested_model="auto")
    events = list(converter.created_events())
    events.extend(
        converter.feed(
            _sse_chunk(
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_1",
                                        "function": {"arguments": "{}"},
                                    }
                                ]
                            },
                        }
                    ]
                }
            )
        )
    )
    events.extend(converter.finish())

    added = [e for e in events if e["type"] == "response.output_item.added"]
    assert len(added) == 1
    assert added[0]["item"]["name"] == ""
    item_done = [e for e in events if e["type"] == "response.output_item.done"]
    assert item_done[0]["item"]["name"] == ""
    assert events[-1]["response"]["output"][0]["name"] == ""


def test_stream_converter_text_and_tool_keep_distinct_stable_indexes():
    converter = adapter.ResponsesStreamConverter(requested_model="auto")
    chunks = [
        _sse_chunk({"choices": [{"index": 0, "delta": {"content": "Hi"}}]}),
        _sse_chunk(
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {"name": "do_it", "arguments": "{}"},
                                }
                            ]
                        },
                    }
                ]
            }
        ),
        _sse_chunk({"choices": [{"index": 0, "delta": {"content": "!"}}]}),
        b"data: [DONE]\n\n",
    ]

    events = _feed_all(converter, chunks)

    added = [e for e in events if e["type"] == "response.output_item.added"]
    assert [(e["item"]["type"], e["output_index"]) for e in added] == [
        ("message", 0),
        ("function_call", 1),
    ]

    text_deltas = [e for e in events if e["type"] == "response.output_text.delta"]
    assert {e["output_index"] for e in text_deltas} == {0}
    tool_deltas = [e for e in events if e["type"] == "response.function_call_arguments.delta"]
    assert {e["output_index"] for e in tool_deltas} == {1}

    item_done = [e for e in events if e["type"] == "response.output_item.done"]
    assert [(e["item"]["type"], e["output_index"]) for e in item_done] == [
        ("message", 0),
        ("function_call", 1),
    ]
    assert [item["type"] for item in events[-1]["response"]["output"]] == [
        "message",
        "function_call",
    ]


def test_stream_converter_custom_tool_emits_added_and_input_done():
    converter = adapter.ResponsesStreamConverter(
        requested_model="auto", custom_tools={"apply_patch"}
    )
    arguments = json.dumps({"input": "*** Begin Patch\n*** End Patch"})
    chunks = [
        _sse_chunk(
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_patch",
                                    "function": {
                                        "name": "apply_patch",
                                        "arguments": arguments,
                                    },
                                }
                            ]
                        },
                    }
                ]
            }
        ),
        b"data: [DONE]\n\n",
    ]

    events = _feed_all(converter, chunks)

    added = [e for e in events if e["type"] == "response.output_item.added"]
    assert len(added) == 1
    added_item = added[0]["item"]
    assert added_item["type"] == "custom_tool_call"
    assert added_item["status"] == "in_progress"
    assert added_item["input"] == ""
    assert not [e for e in events if e["type"] == "response.function_call_arguments.delta"]

    input_done = [e for e in events if e["type"] == "response.custom_tool_call_input.done"]
    assert len(input_done) == 1
    assert input_done[0]["input"] == "*** Begin Patch\n*** End Patch"
    assert input_done[0]["item_id"] == added_item["id"]

    item_done = [e for e in events if e["type"] == "response.output_item.done"]
    assert len(item_done) == 1
    assert item_done[0]["item"]["id"] == added_item["id"]
    assert item_done[0]["item"]["input"] == "*** Begin Patch\n*** End Patch"


def test_stream_converter_custom_tool_call():
    converter = adapter.ResponsesStreamConverter(
        requested_model="auto", custom_tools={"apply_patch"}
    )
    arguments = json.dumps({"input": "*** Begin Patch\n*** End Patch"})
    chunks = [
        _sse_chunk(
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_patch",
                                    "type": "function",
                                    "function": {
                                        "name": "apply_patch",
                                        "arguments": arguments[:12],
                                    },
                                }
                            ]
                        },
                    }
                ]
            }
        ),
        _sse_chunk(
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "function": {"arguments": arguments[12:]},
                                }
                            ]
                        },
                    }
                ]
            }
        ),
        b"data: [DONE]\n\n",
    ]

    events = _feed_all(converter, chunks)

    done = [e for e in events if e["type"] == "response.output_item.done"]
    assert len(done) == 1
    item = done[0]["item"]
    assert item["type"] == "custom_tool_call"
    assert item["name"] == "apply_patch"
    assert item["call_id"] == "call_patch"
    assert item["input"] == "*** Begin Patch\n*** End Patch"
    assert events[-1]["type"] == "response.completed"


def test_stream_converter_error_event_is_flat_and_terminal():
    converter = adapter.ResponsesStreamConverter(requested_model="auto")
    events = list(converter.created_events())
    events.extend(
        converter.feed(
            b'event: error\ndata: {"error":{"message":"boom","type":"upstream_error",'
            b'"code":"auth_error"}}\n\n'
        )
    )

    assert converter.failed is True
    assert [event["type"] for event in events[-2:]] == ["error", "response.failed"]
    error, failed = events[-2], events[-1]
    assert error["code"] == "auth_error"
    assert error["message"] == "boom"
    assert error["error"]["code"] == "auth_error"
    assert error["error"]["message"] == "boom"
    assert failed["response"]["status"] == "failed"
    assert failed["response"]["error"] == {"code": "auth_error", "message": "boom"}
    assert converter.finish() == []


def test_stream_converter_flat_error_keeps_upstream_message():
    converter = adapter.ResponsesStreamConverter(requested_model="auto")
    events = converter.feed(
        b'event: error\ndata: {"type":"error","code":"overloaded","message":"later"}\n\n'
    )

    assert [event["type"] for event in events] == ["error", "response.failed"]
    assert events[0]["code"] == "overloaded"
    assert events[0]["message"] == "later"
    assert events[0]["error"]["message"] == "later"
    assert events[1]["response"]["error"]["message"] == "later"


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
async def test_responses_concurrency_rejection_does_not_consume_quota(auth_headers):
    started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("stream"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=SlowSSEStream(started),
            )
        return completion()

    settings = make_settings(client_max_concurrency=1)
    stream_payload = {"model": "glm/glm-4.7", "input": "hello", "stream": True}
    nonstream_payload = {**stream_payload, "stream": False}
    async with gateway(settings, make_config(), handler) as (app, client):

        async def consume_first() -> None:
            async with client.stream(
                "POST", "/v1/responses", json=stream_payload, headers=auth_headers
            ) as response:
                assert response.status_code == 200
                async for _chunk in response.aiter_bytes():
                    pass

        first = asyncio.create_task(consume_first())
        await asyncio.wait_for(started.wait(), timeout=1)
        second = await client.post("/v1/responses", json=stream_payload, headers=auth_headers)
        assert second.status_code == 429
        assert second.headers["x-ratelimit-scope"] == "client_concurrency"
        # The rejected concurrent request must not consume RPM/daily/global.
        snapshot = app.state.client_limiter.snapshot()
        assert snapshot["clients_rpm"][0]["used"] == 1
        assert snapshot["clients_daily"][0]["used"] == 1
        assert snapshot["global"][0]["used"] == 1
        assert snapshot["active_concurrency"][0]["used"] == 1
        await first
        third = await client.post("/v1/responses", json=nonstream_payload, headers=auth_headers)
        assert third.status_code == 200
        assert app.state.client_limiter.snapshot()["active_concurrency"] == []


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
async def test_responses_accepts_codex_shaped_request(auth_headers):
    seen: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
            },
        )

    payload = {
        "model": "glm/glm-4.7",
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "hello"}],
            }
        ],
        "tools": [{"type": "custom", "name": "apply_patch", "description": "Patch files"}],
        "tool_choice": "auto",
        "parallel_tool_calls": True,
        "reasoning": {"effort": "medium", "summary": "auto"},
        "store": False,
        "stream": False,
        "include": ["reasoning.encrypted_content"],
        "prompt_cache_key": "session-1",
    }
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/responses", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["status"] == "completed"
    assert "include" not in seen[0]
    assert seen[0]["tools"][0]["function"]["name"] == "apply_patch"


@pytest.mark.asyncio
async def test_responses_custom_tool_roundtrip(auth_headers):
    seen: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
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
                                    "id": "call_patch",
                                    "type": "function",
                                    "function": {
                                        "name": "apply_patch",
                                        "arguments": json.dumps({"input": "*** Begin Patch"}),
                                    },
                                }
                            ],
                        },
                    }
                ],
            },
        )

    payload = {
        "model": "glm/glm-4.7",
        "input": "patch it",
        "tools": [{"type": "custom", "name": "apply_patch", "description": "Patch files"}],
    }
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/responses", json=payload, headers=auth_headers)

    assert response.status_code == 200
    item = response.json()["output"][0]
    assert item["type"] == "custom_tool_call"
    assert item["input"] == "*** Begin Patch"
    assert item["call_id"] == "call_patch"
    assert seen[0]["tools"][0]["type"] == "function"


@pytest.mark.asyncio
async def test_responses_streaming_custom_tool_roundtrip(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        chunks = [
            _sse_chunk(
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_patch",
                                        "type": "function",
                                        "function": {
                                            "name": "apply_patch",
                                            "arguments": json.dumps({"input": "*** Begin Patch"}),
                                        },
                                    }
                                ]
                            },
                        }
                    ]
                }
            ),
            b"data: [DONE]\n\n",
        ]
        return httpx.Response(
            200,
            content=b"".join(chunks),
            headers={"content-type": "text/event-stream; charset=utf-8"},
        )

    payload = {
        "model": "glm/glm-4.7",
        "input": "patch it",
        "stream": True,
        "tools": [{"type": "custom", "name": "apply_patch", "description": "Patch files"}],
    }
    async with (
        gateway(make_settings(), make_config(), handler) as (_app, client),
        client.stream("POST", "/v1/responses", json=payload, headers=auth_headers) as response,
    ):
        assert response.status_code == 200
        raw = b"".join([chunk async for chunk in response.aiter_bytes()])

    done = [event for event in _sse_events(raw) if event.get("type") == "response.output_item.done"]
    assert done and done[0]["item"]["type"] == "custom_tool_call"
    assert done[0]["item"]["input"] == "*** Begin Patch"


@pytest.mark.asyncio
async def test_responses_stream_disconnect_releases_slots(auth_headers):
    started = asyncio.Event()
    closed = asyncio.Event()

    class HangingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            try:
                yield b'data: {"choices":[{"index":0,"delta":{"content":"first"}}]}\n\n'
                await asyncio.sleep(30)
            finally:
                closed.set()

        async def aclose(self) -> None:
            closed.set()

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=HangingStream(),
        )

    payload = {"model": "glm/glm-4.7", "input": "hello", "stream": True}
    body = json.dumps(payload).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/responses",
        "raw_path": b"/v1/responses",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"127.0.0.1"),
            (b"authorization", auth_headers["Authorization"].encode()),
            (b"content-type", b"application/json"),
        ],
        "server": ("127.0.0.1", 80),
        "client": ("127.0.0.1", 12345),
    }
    request_delivered = False
    disconnect = asyncio.Event()
    response_started = False

    async def receive():
        nonlocal request_delivered
        if not request_delivered:
            request_delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal response_started
        if message["type"] == "http.response.start":
            response_started = True
        elif message[
            "type"
        ] == "http.response.body" and b"response.output_text.delta" in message.get("body", b""):
            disconnect.set()

    async with gateway(make_settings(), make_config(), handler) as (app, _client):
        await asyncio.wait_for(app(scope, receive, send), timeout=5)
        await asyncio.wait_for(closed.wait(), timeout=2)
        assert response_started is True
        assert started.is_set()
        assert app.state.runtimes["glm"].active_requests == 0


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
async def test_responses_rejects_non_finite_json(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("upstream must not be called")

    body = b'{"model":"glm/glm-4.7","input":"hi","temperature":NaN}'
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post(
            "/v1/responses",
            content=body,
            headers={**auth_headers, "Content-Type": "application/json"},
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_request_error"


@pytest.mark.asyncio
async def test_responses_requires_auth(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("upstream must not be called")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/responses", json={"model": "auto", "input": "hi"})
        assert response.status_code == 401


@pytest.mark.asyncio
async def test_responses_200_inline_error_is_not_completed(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"error": {"message": "not logged in", "code": "upstream_error"}},
        )

    payload = {"model": "glm/glm-4.7", "input": "hello"}
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/responses", json=payload, headers=auth_headers)

    assert response.status_code == 503
    assert "response.completed" not in response.text


@pytest.mark.asyncio
async def test_responses_empty_stream_is_not_completed(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b"",
        )

    payload = {"model": "glm/glm-4.7", "input": "hello", "stream": True}
    async with (
        gateway(make_settings(), make_config(), handler) as (_app, client),
        client.stream("POST", "/v1/responses", json=payload, headers=auth_headers) as response,
    ):
        raw = b"".join([chunk async for chunk in response.aiter_bytes()])

    text = raw.decode()
    assert "response.completed" not in text
    assert "response.failed" in text or "event: error" in text


@pytest.mark.asyncio
async def test_responses_stream_error_frame_records_provider_failure(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                b'data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}\n\n'
                b'data: {"error":{"message":"upstream boom","code":"upstream_error"}}\n\n'
                b"data: [DONE]\n\n"
            ),
        )

    payload = {"model": "glm/glm-4.7", "input": "hello", "stream": True}
    async with gateway(make_settings(), make_config(), handler) as (app, client):
        async with client.stream(
            "POST", "/v1/responses", json=payload, headers=auth_headers
        ) as response:
            assert response.status_code == 200
            raw = b"".join([chunk async for chunk in response.aiter_bytes()])

        events = _sse_events(raw)
        errors = [event for event in events if event["type"] == "error"]
        failed = [event for event in events if event["type"] == "response.failed"]
        assert len(errors) == 1
        assert len(failed) == 1
        assert errors[0]["message"] == "upstream boom"
        assert failed[0]["response"]["status"] == "failed"
        assert "response.completed" not in raw.decode()

        provider = app.state.metrics.for_provider("glm")
        assert provider.successes == 0
        assert provider.errors == 1
        assert app.state.runtimes["glm"].breaker.status()["consecutive_failures"] == 1
        assert app.state.runtimes["glm"].active_requests == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "trailer",
    [
        b"",
        b"data: [DONE]\n\n",
        b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
    ],
)
async def test_responses_flat_event_error_records_provider_failure(auth_headers, trailer: bytes):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                b'event: error\ndata: {"type":"error","code":"overloaded","message":"later"}\n\n'
                + trailer
            ),
        )

    payload = {"model": "glm/glm-4.7", "input": "hello", "stream": True}
    async with gateway(make_settings(), make_config(), handler) as (app, client):
        async with client.stream(
            "POST", "/v1/responses", json=payload, headers=auth_headers
        ) as response:
            assert response.status_code == 200
            raw = b"".join([chunk async for chunk in response.aiter_bytes()])

        events = _sse_events(raw)
        errors = [event for event in events if event["type"] == "error"]
        failed = [event for event in events if event["type"] == "response.failed"]
        assert len(errors) == 1
        assert len(failed) == 1
        assert errors[0]["message"] == "later"
        assert errors[0]["code"] == "overloaded"
        assert failed[0]["response"]["status"] == "failed"
        assert "response.completed" not in raw.decode()

        provider = app.state.metrics.for_provider("glm")
        assert provider.successes == 0
        assert provider.errors == 1
        breaker = app.state.runtimes["glm"].breaker.status()
        assert breaker["consecutive_failures"] == 1
        assert breaker["last_status"] == 502
        assert app.state.runtimes["glm"].active_requests == 0


@pytest.mark.asyncio
async def test_responses_final_unterminated_error_frame_preserves_message(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                b'data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}\n\n'
                b'data: {"error":{"message":"upstream boom","code":"overloaded"}}'
            ),
        )

    payload = {"model": "glm/glm-4.7", "input": "hello", "stream": True}
    async with gateway(make_settings(), make_config(), handler) as (app, client):
        async with client.stream(
            "POST", "/v1/responses", json=payload, headers=auth_headers
        ) as response:
            assert response.status_code == 200
            raw = b"".join([chunk async for chunk in response.aiter_bytes()])

        events = _sse_events(raw)
        errors = [event for event in events if event["type"] == "error"]
        failed = [event for event in events if event["type"] == "response.failed"]
        assert len(errors) == 1
        assert len(failed) == 1
        assert errors[0]["message"] == "upstream boom"
        assert errors[0]["code"] == "overloaded"
        assert failed[0]["response"]["error"]["message"] == "upstream boom"
        assert "response.completed" not in raw.decode()

        provider = app.state.metrics.for_provider("glm")
        assert provider.successes == 0
        assert provider.errors == 1
        assert app.state.runtimes["glm"].breaker.status()["consecutive_failures"] == 1
        assert app.state.runtimes["glm"].active_requests == 0


@pytest.mark.asyncio
async def test_responses_final_unterminated_content_frame_is_preserved(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                b'data: {"choices":[{"index":0,"delta":{"content":"final"},'
                b'"finish_reason":"stop"}]}'
            ),
        )

    payload = {"model": "glm/glm-4.7", "input": "hello", "stream": True}
    async with gateway(make_settings(), make_config(), handler) as (app, client):
        async with client.stream(
            "POST", "/v1/responses", json=payload, headers=auth_headers
        ) as response:
            assert response.status_code == 200
            raw = b"".join([chunk async for chunk in response.aiter_bytes()])

        events = _sse_events(raw)
        deltas = [
            event["delta"] for event in events if event["type"] == "response.output_text.delta"
        ]
        assert deltas == ["final"]
        assert events[-1]["type"] == "response.completed"
        assert events[-1]["response"]["output"][0]["content"][0]["text"] == "final"
        assert "response.failed" not in raw.decode()
        provider = app.state.metrics.for_provider("glm")
        assert provider.successes == 1
        assert provider.errors == 0
        assert app.state.runtimes["glm"].active_requests == 0


@pytest.mark.asyncio
async def test_responses_multiple_error_frames_in_one_chunk_emit_single_error(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                b'data: {"error":{"message":"first","code":"overloaded"}}\n\n'
                b'data: {"choices":[{"index":0,"delta":{"content":"after"}}]}\n\n'
                b'data: {"error":{"message":"second","code":"overloaded"}}\n\n'
                b"data: [DONE]\n\n"
            ),
        )

    payload = {"model": "glm/glm-4.7", "input": "hello", "stream": True}
    async with gateway(make_settings(), make_config(), handler) as (app, client):
        async with client.stream(
            "POST", "/v1/responses", json=payload, headers=auth_headers
        ) as response:
            assert response.status_code == 200
            raw = b"".join([chunk async for chunk in response.aiter_bytes()])

        events = _sse_events(raw)
        errors = [event for event in events if event["type"] == "error"]
        failed = [event for event in events if event["type"] == "response.failed"]
        assert len(errors) == 1
        assert len(failed) == 1
        assert errors[0]["message"] == "first"
        assert not [event for event in events if event["type"] == "response.output_text.delta"]
        assert "response.completed" not in raw.decode()

        provider = app.state.metrics.for_provider("glm")
        assert provider.successes == 0
        assert provider.errors == 1
        assert app.state.runtimes["glm"].breaker.status()["consecutive_failures"] == 1
        assert app.state.runtimes["glm"].active_requests == 0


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
