"""Stateless OpenAI Responses API <-> Chat Completions adapter.

The gateway exposes a restricted, stateless subset of the OpenAI Responses API
(``POST /v1/responses``).  Modern Codex CLI and similar agents speak this wire
protocol.  Rather than re-implementing routing, auth, rate limiting, retries or
streaming cleanup, this module only translates between the two OpenAI shapes:

* :func:`responses_to_chat_payload` turns a Responses request into the exact
  Chat Completions payload the existing :class:`ProxyService` already knows how
  to forward to the native/external providers.
* :func:`chat_to_response` turns a non-streaming chat completion into a
  ``response`` object.
* :class:`ResponsesStreamConverter` incrementally turns Chat Completions SSE
  chunks into Responses SSE events (``response.created``,
  ``response.output_text.delta``, ``response.output_item.done``,
  ``response.completed`` …).

Everything here is pure and synchronous so it can be unit-tested without any
network or FastAPI plumbing.  Unsupported Responses features raise
:class:`~freeproxy.errors.InvalidRequest` with a clear message instead of being
silently emulated.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from ..config import Settings
from ..errors import InvalidRequest

# Values newer clients send that are safe to ignore in a stateless gateway.
_UNSUPPORTED_STATEFUL = ("previous_response_id", "conversation", "background")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _unsupported(message: str, *, code: str = "unsupported_parameter") -> InvalidRequest:
    return InvalidRequest(message, code=code)


# ---------------------------------------------------------------------------
# Request: Responses -> Chat Completions
# ---------------------------------------------------------------------------


def responses_to_chat_payload(payload: Any, settings: Settings) -> dict[str, Any]:
    """Convert a Responses request body into a Chat Completions payload."""
    if not isinstance(payload, dict):
        raise InvalidRequest("Request body must be a JSON object")

    _reject_unsupported(payload)

    messages = _input_to_messages(payload.get("input"))
    if not messages:
        raise InvalidRequest("'input' must contain at least one message")

    chat: dict[str, Any] = {
        "messages": messages,
        "stream": bool(payload.get("stream", False)),
    }

    model = payload.get("model")
    if model is not None:
        chat["model"] = model

    max_output_tokens = payload.get("max_output_tokens")
    if max_output_tokens is not None:
        chat["max_tokens"] = max_output_tokens

    for field in ("temperature", "top_p"):
        if payload.get(field) is not None:
            chat[field] = payload[field]

    response_format = _convert_text_format(payload.get("text"))
    if response_format is not None:
        chat["response_format"] = response_format

    tools, tool_choice = _convert_tools(payload.get("tools"), payload.get("tool_choice"))
    if tools:
        chat["tools"] = tools
        if tool_choice is not None:
            chat["tool_choice"] = tool_choice

    return chat


def _reject_unsupported(payload: dict[str, Any]) -> None:
    if payload.get("store") is True:
        raise _unsupported(
            "This gateway is stateless and does not support 'store': true. "
            "Send the full conversation in 'input' with 'store': false.",
            code="unsupported_store",
        )
    for field in _UNSUPPORTED_STATEFUL:
        value = payload.get(field)
        if value not in (None, False, ""):
            raise _unsupported(
                f"'{field}' is not supported; this gateway does not keep server-side "
                "state. Send the full conversation in 'input'.",
                code=f"unsupported_{field}",
            )
    # ``include`` is advisory. Modern Codex always asks for
    # ``reasoning.encrypted_content``; this stateless gateway neither produces nor
    # stores encrypted reasoning, so unknown entries are accepted and ignored
    # instead of failing the first request of every Codex turn.


def custom_tool_names(payload: Any) -> set[str]:
    """Names of freeform ``type: "custom"`` tools in a Responses request."""
    if not isinstance(payload, dict):
        return set()
    names: set[str] = set()
    tools = payload.get("tools")
    if not isinstance(tools, list):
        return names
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "custom":
            continue
        name = tool.get("name")
        if isinstance(name, str) and name:
            names.add(name)
    return names


def _convert_text_format(text: Any) -> dict[str, Any] | None:
    if not isinstance(text, dict):
        return None
    fmt = text.get("format")
    if not isinstance(fmt, dict):
        return None
    fmt_type = fmt.get("type")
    if fmt_type == "json_schema":
        schema = {
            "name": fmt.get("name") or "response",
            "schema": fmt.get("schema") or {},
        }
        if isinstance(fmt.get("strict"), bool):
            schema["strict"] = fmt["strict"]
        return {"type": "json_schema", "json_schema": schema}
    if fmt_type == "json_object":
        return {"type": "json_object"}
    return None


def _input_to_messages(raw_input: Any) -> list[dict[str, Any]]:
    if raw_input is None:
        raise InvalidRequest("'input' is required")
    if isinstance(raw_input, str):
        if not raw_input.strip():
            raise InvalidRequest("'input' must not be empty")
        return [{"role": "user", "content": raw_input}]
    if not isinstance(raw_input, list):
        raise InvalidRequest("'input' must be a string or an array of items")

    messages: list[dict[str, Any]] = []
    pending_tool_calls: list[dict[str, Any]] = []

    def flush_tool_calls() -> None:
        if pending_tool_calls:
            messages.append(
                {"role": "assistant", "content": None, "tool_calls": list(pending_tool_calls)}
            )
            pending_tool_calls.clear()

    for index, item in enumerate(raw_input):
        if not isinstance(item, dict):
            raise InvalidRequest(f"input[{index}] must be an object")
        item_type = item.get("type")
        if item_type is None:
            # Tolerate a bare chat-style message: {role, content}.
            if "role" in item:
                flush_tool_calls()
                messages.append(_convert_message_item(item, index))
                continue
            raise InvalidRequest(f"input[{index}] must have a 'type' or 'role'")

        if item_type == "message":
            flush_tool_calls()
            messages.append(_convert_message_item(item, index))
        elif item_type == "function_call":
            pending_tool_calls.append(_tool_call_from_function(item, index))
        elif item_type == "custom_tool_call":
            pending_tool_calls.append(_tool_call_from_custom(item, index))
        elif item_type in {"function_call_output", "custom_tool_call_output"}:
            flush_tool_calls()
            messages.append(_convert_tool_output(item, index))
        elif item_type in {"reasoning", "item_reference"}:
            if item_type == "item_reference":
                raise _unsupported(
                    "'item_reference' input requires server-side state, which this "
                    "gateway does not keep. Send the full item contents instead.",
                    code="unsupported_item_reference",
                )
            # Drop reasoning items: they are internal to the upstream model.
            continue
        else:
            raise InvalidRequest(
                f"input[{index}] has unsupported type '{item_type}'",
                code="unsupported_input_item",
            )

    flush_tool_calls()
    return messages


def _convert_message_item(item: dict[str, Any], index: int) -> dict[str, Any]:
    role = item.get("role")
    if not isinstance(role, str) or not role:
        raise InvalidRequest(f"input[{index}].role must be a non-empty string")
    if role == "developer":
        role = "system"
    tool_calls = item.get("tool_calls")
    raw_content = item.get("content")
    content = _convert_content(raw_content, index)
    message: dict[str, Any] = {
        "role": role,
        "content": None if raw_content is None and isinstance(tool_calls, list) else content,
    }
    # Bare chat-style history items may carry assistant tool calls or a tool
    # result linkage; do not drop them while normalising the Responses shape.
    if isinstance(tool_calls, list):
        message["tool_calls"] = tool_calls
    tool_call_id = item.get("tool_call_id")
    if isinstance(tool_call_id, str) and tool_call_id:
        message["tool_call_id"] = tool_call_id
    return message


def _convert_content(content: Any, index: int) -> Any:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise InvalidRequest(f"input[{index}].content must be a string or an array")
    parts: list[str] = []
    for part_index, part in enumerate(content):
        if isinstance(part, str):
            parts.append(part)
            continue
        if not isinstance(part, dict):
            raise InvalidRequest(f"input[{index}].content[{part_index}] must be an object")
        part_type = part.get("type")
        if part_type in {"input_text", "output_text", "text"}:
            text = part.get("text")
            if isinstance(text, str):
                parts.append(text)
        elif part_type in {"input_image", "image_url"}:
            raise _unsupported(
                "Image input is not supported by this gateway.",
                code="unsupported_image_input",
            )
        elif part_type == "input_audio":
            raise _unsupported(
                "Audio input is not supported by this gateway.",
                code="unsupported_audio_input",
            )
        elif part_type in {"input_file", "file"}:
            raise _unsupported(
                "File input is not supported by this gateway.",
                code="unsupported_file_input",
            )
        # Unknown content parts are ignored to stay forward-compatible.
    return "".join(parts)


def _tool_call_from_function(item: dict[str, Any], index: int) -> dict[str, Any]:
    name = item.get("name")
    if not isinstance(name, str) or not name:
        raise InvalidRequest(f"input[{index}].name must be a non-empty string")
    arguments = item.get("arguments")
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments or {}, ensure_ascii=False)
    call_id = item.get("call_id") or item.get("id") or _new_id("call")
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def _tool_call_from_custom(item: dict[str, Any], index: int) -> dict[str, Any]:
    name = item.get("name")
    if not isinstance(name, str) or not name:
        raise InvalidRequest(f"input[{index}].name must be a non-empty string")
    raw_input = item.get("input")
    if not isinstance(raw_input, str):
        raw_input = json.dumps(raw_input or "", ensure_ascii=False)
    # Present the freeform input as a single string argument for chat upstreams.
    arguments = json.dumps({"input": raw_input}, ensure_ascii=False)
    call_id = item.get("call_id") or item.get("id") or _new_id("call")
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def _convert_tool_output(item: dict[str, Any], index: int) -> dict[str, Any]:
    call_id = item.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        raise InvalidRequest(f"input[{index}].call_id must be a non-empty string")
    output = item.get("output")
    if output is None:
        text = ""
    elif isinstance(output, str):
        text = output
    elif isinstance(output, list):
        text = _convert_content(output, index)
    else:
        text = json.dumps(output, ensure_ascii=False)
    return {"role": "tool", "tool_call_id": call_id, "content": text}


def _convert_tools(raw_tools: Any, raw_choice: Any) -> tuple[list[dict[str, Any]] | None, Any]:
    if raw_tools is None:
        return None, None
    if not isinstance(raw_tools, list):
        raise InvalidRequest("'tools' must be an array")
    chat_tools: list[dict[str, Any]] = []
    for index, tool in enumerate(raw_tools):
        if not isinstance(tool, dict):
            raise InvalidRequest(f"tools[{index}] must be an object")
        tool_type = tool.get("type")
        if tool_type == "function":
            fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
            name = fn.get("name")
            if not isinstance(name, str) or not name:
                raise InvalidRequest(f"tools[{index}].name must be a non-empty string")
            parameters = fn.get("parameters")
            if not isinstance(parameters, dict):
                parameters = {"type": "object", "properties": {}}
            chat_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": fn.get("description") or "",
                        "parameters": parameters,
                    },
                }
            )
        elif tool_type == "custom":
            name = tool.get("name")
            if not isinstance(name, str) or not name:
                raise InvalidRequest(f"tools[{index}].name must be a non-empty string")
            description = tool.get("description") or ""
            chat_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": (
                            f"{description}\n\n"
                            "Provide the raw tool input as a single string in `input`."
                        ).strip(),
                        "parameters": {
                            "type": "object",
                            "properties": {"input": {"type": "string"}},
                            "required": ["input"],
                        },
                    },
                }
            )
        else:
            raise _unsupported(
                f"Tool type '{tool_type}' is not supported; only 'function' and "
                "'custom' tools can be bridged to chat completions.",
                code="unsupported_tool_type",
            )
    return (chat_tools or None), _convert_tool_choice(raw_choice)


def _convert_tool_choice(raw_choice: Any) -> Any:
    if raw_choice is None:
        return None
    if isinstance(raw_choice, str):
        if raw_choice in {"auto", "none", "required"}:
            return raw_choice
        raise InvalidRequest(f"Unsupported tool_choice '{raw_choice}'")
    if isinstance(raw_choice, dict):
        if raw_choice.get("type") == "function":
            name = raw_choice.get("name") or (raw_choice.get("function") or {}).get("name")
            if isinstance(name, str) and name:
                return {"type": "function", "function": {"name": name}}
        raise InvalidRequest("Unsupported tool_choice object")
    raise InvalidRequest("'tool_choice' must be a string or object")


# ---------------------------------------------------------------------------
# Chat Completions usage helper
# ---------------------------------------------------------------------------


def _convert_usage(usage: Any) -> dict[str, Any] | None:
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("prompt_tokens")
    if not isinstance(prompt, int):
        prompt = usage.get("input_tokens") if isinstance(usage.get("input_tokens"), int) else 0
    completion = usage.get("completion_tokens")
    if not isinstance(completion, int):
        completion = (
            usage.get("output_tokens") if isinstance(usage.get("output_tokens"), int) else 0
        )
    total = usage.get("total_tokens")
    if not isinstance(total, int):
        total = prompt + completion
    prompt_details = usage.get("prompt_tokens_details")
    completion_details = usage.get("completion_tokens_details")
    cached = prompt_details.get("cached_tokens", 0) if isinstance(prompt_details, dict) else 0
    reasoning = (
        completion_details.get("reasoning_tokens", 0) if isinstance(completion_details, dict) else 0
    )
    return {
        "input_tokens": prompt,
        "input_tokens_details": {"cached_tokens": cached if isinstance(cached, int) else 0},
        "output_tokens": completion,
        "output_tokens_details": {
            "reasoning_tokens": reasoning if isinstance(reasoning, int) else 0
        },
        "total_tokens": total,
    }


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


# ---------------------------------------------------------------------------
# Response: Chat Completions -> Responses (non-streaming)
# ---------------------------------------------------------------------------


def _response_object(
    *,
    response_id: str,
    created_at: int,
    model: str,
    status: str,
    output: list[dict[str, Any]],
    usage: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "id": response_id,
        "object": "response",
        "created_at": created_at,
        "status": status,
        "model": model,
        "output": output,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "usage": usage,
    }


def _message_output_item(text: str, *, item_id: str | None = None) -> dict[str, Any]:
    return {
        "type": "message",
        "id": item_id or _new_id("msg"),
        "status": "completed",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def _custom_tool_input(arguments: Any) -> str:
    """Extract the freeform ``input`` from a chat function-call argument string."""
    if isinstance(arguments, str):
        text = arguments
    elif arguments is None:
        return ""
    else:
        return json.dumps(arguments, ensure_ascii=False)
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return text
    if isinstance(parsed, dict) and isinstance(parsed.get("input"), str):
        return parsed["input"]
    if isinstance(parsed, str):
        return parsed
    return text


def _tool_output_item(
    *,
    name: str,
    arguments: str,
    call_id: str,
    item_id: str | None = None,
    custom_tools: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    if name in custom_tools:
        return {
            "type": "custom_tool_call",
            "id": item_id or _new_id("ctc"),
            "status": "completed",
            "name": name,
            "input": _custom_tool_input(arguments),
            "call_id": call_id,
        }
    return {
        "type": "function_call",
        "id": item_id or _new_id("fc"),
        "status": "completed",
        "name": name,
        "arguments": arguments,
        "call_id": call_id,
    }


def _function_output_item(
    tool_call: dict[str, Any], custom_tools: frozenset[str] = frozenset()
) -> dict[str, Any]:
    function = tool_call.get("function") or {}
    return _tool_output_item(
        name=function.get("name") or tool_call.get("name") or "",
        arguments=function.get("arguments") or tool_call.get("arguments") or "",
        call_id=tool_call.get("id") or _new_id("call"),
        custom_tools=custom_tools,
    )


def chat_to_response(
    chat: dict[str, Any],
    requested_model: str,
    *,
    custom_tools: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Convert a Chat Completions JSON body into a Responses API object."""
    choices = chat.get("choices") or []
    choice = choices[0] if choices else {}
    message = choice.get("message") or {}
    custom = frozenset(custom_tools or ())

    output: list[dict[str, Any]] = []
    text = _extract_text(message.get("content"))
    if text:
        output.append(_message_output_item(text))
    for tool_call in message.get("tool_calls") or []:
        if isinstance(tool_call, dict):
            output.append(_function_output_item(tool_call, custom))

    return _response_object(
        response_id=_new_id("resp"),
        created_at=int(time.time()),
        model=requested_model,
        status="completed",
        output=output,
        usage=_convert_usage(chat.get("usage")),
    )


# ---------------------------------------------------------------------------
# Response: Chat Completions SSE -> Responses SSE (streaming state machine)
# ---------------------------------------------------------------------------


def sse_bytes(event: dict[str, Any]) -> bytes:
    """Serialize a Responses event as an SSE frame."""
    return (
        b"event: "
        + str(event.get("type", "message")).encode()
        + b"\ndata: "
        + json.dumps(event, ensure_ascii=False).encode("utf-8")
        + b"\n\n"
    )


class ResponsesStreamConverter:
    """Translate Chat Completions SSE bytes into Responses SSE events.

    ``feed`` accepts arbitrarily split network chunks (the internal line buffer
    handles events that span multiple chunks).  ``finish`` flushes a final
    unterminated line and must be called once the upstream stream ends so the
    terminal ``response.completed`` event is always emitted, even for empty
    responses.
    """

    def __init__(
        self,
        *,
        requested_model: str,
        response_id: str | None = None,
        created_at: int | None = None,
        custom_tools: set[str] | frozenset[str] | None = None,
    ) -> None:
        self.response_id = response_id or _new_id("resp")
        self.created_at = created_at if created_at is not None else int(time.time())
        self.model = requested_model
        self.custom_tools = frozenset(custom_tools or ())
        self._seq = 0
        self._buffer = b""
        self._event_name: str | None = None
        self._next_output_index = 0
        self._text_parts: list[str] = []
        self._text_item_id: str | None = None
        self._text_output_index: int | None = None
        self._tools: dict[int, dict[str, Any]] = {}
        self._tool_order: list[int] = []
        self._usage: dict[str, Any] | None = None
        self._created_emitted = False
        self._failed = False

    @property
    def failed(self) -> bool:
        """True when an upstream error event was translated; suppresses completion."""
        return self._failed

    def _next(self, event_type: str, **fields: Any) -> dict[str, Any]:
        event: dict[str, Any] = {"type": event_type, "sequence_number": self._seq}
        event.update({key: value for key, value in fields.items() if value is not None})
        self._seq += 1
        return event

    def _alloc_output_index(self) -> int:
        """Reserve the next stable position in the terminal ``response.output``."""
        index = self._next_output_index
        self._next_output_index += 1
        return index

    def created_events(self) -> list[dict[str, Any]]:
        if self._created_emitted:
            return []
        self._created_emitted = True
        response = _response_object(
            response_id=self.response_id,
            created_at=self.created_at,
            model=self.model,
            status="in_progress",
            output=[],
            usage=None,
        )
        return [self._next("response.created", response=response)]

    def error_event(
        self,
        message: str,
        *,
        code: str = "upstream_error",
        param: Any = None,
    ) -> list[dict[str, Any]]:
        """Emit both error shapes and the terminal ``response.failed`` event.

        Stable Codex reads the nested ``error`` object; the documented shape has
        flat ``code``/``message``/``param``; the terminal event is
        ``response.failed`` with ``response.error``. Emitting all of them keeps
        the upstream message and never leaves the stream without a terminal
        event.
        """
        self._failed = True
        message = (message or "Upstream error").strip() or "Upstream error"
        nested: dict[str, Any] = {
            "type": "upstream_error",
            "code": code,
            "message": message,
        }
        flat: dict[str, Any] = {"code": code, "message": message}
        if param is not None:
            nested["param"] = param
            flat["param"] = param
        response = _response_object(
            response_id=self.response_id,
            created_at=self.created_at,
            model=self.model,
            status="failed",
            output=[],
            usage=None,
        )
        response["error"] = {"code": code, "message": message}
        if param is not None:
            response["error"]["param"] = param
        return [
            self._next("error", **flat, error=nested),
            self._next("response.failed", response=response),
        ]

    def feed(self, data: bytes) -> list[dict[str, Any]]:
        if self._failed:
            return []
        self._buffer += data
        events: list[dict[str, Any]] = []
        while b"\n" in self._buffer:
            raw_line, _, self._buffer = self._buffer.partition(b"\n")
            events.extend(self._handle_line(raw_line.rstrip(b"\r")))
            if self._failed:
                # The upstream error frame is terminal: ignore any later
                # delta or second error frame in the same chunk.
                self._buffer = b""
                break
        return events

    def _flush_buffer(self) -> list[dict[str, Any]]:
        """Process a final line that reached EOF without a trailing newline."""
        if not self._buffer or self._failed:
            return []
        line, self._buffer = self._buffer, b""
        return self._handle_line(line.rstrip(b"\r"))

    def _handle_line(self, line: bytes) -> list[dict[str, Any]]:
        if not line:
            self._event_name = None
            return []
        if line.startswith(b"event:"):
            self._event_name = line[len(b"event:") :].strip().decode("utf-8", "replace")
            return []
        if not line.startswith(b"data:"):
            return []
        payload = line[len(b"data:") :].strip()
        if payload == b"[DONE]":
            return []
        try:
            obj = json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return []
        if not isinstance(obj, dict):
            return []

        if isinstance(obj.get("usage"), dict):
            self._usage = obj["usage"]

        if "choices" not in obj:
            if self._event_name == "error" or isinstance(obj.get("error"), dict):
                return self._handle_error(obj)
            return []

        events: list[dict[str, Any]] = []
        for choice in obj.get("choices") or []:
            if not isinstance(choice, dict) or choice.get("index", 0) != 0:
                continue
            delta = choice.get("delta") or {}
            content = delta.get("content")
            if isinstance(content, str) and content:
                events.extend(self._on_text(content))
            for tool_call in delta.get("tool_calls") or []:
                if isinstance(tool_call, dict):
                    events.extend(self._on_tool_delta(tool_call))
        return events

    def _handle_error(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        error = obj.get("error")
        param: Any = None
        if isinstance(error, dict):
            message = error.get("message") or obj.get("message") or "Upstream error"
            code = error.get("code") or obj.get("code") or "upstream_error"
            param = error.get("param", obj.get("param"))
        else:
            # Some providers send a flat error event: {type, code, message}.
            message = obj.get("message") or error or "Upstream error"
            code = obj.get("code") or "upstream_error"
            param = obj.get("param")
        return self.error_event(str(message), code=str(code), param=param)

    def _on_text(self, text: str) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        if self._text_item_id is None:
            self._text_item_id = _new_id("msg")
            self._text_output_index = self._alloc_output_index()
            item = {
                "type": "message",
                "id": self._text_item_id,
                "status": "in_progress",
                "role": "assistant",
                "content": [],
            }
            events.append(
                self._next(
                    "response.output_item.added",
                    output_index=self._text_output_index,
                    item=item,
                )
            )
        assert self._text_output_index is not None
        self._text_parts.append(text)
        events.append(
            self._next(
                "response.output_text.delta",
                item_id=self._text_item_id,
                output_index=self._text_output_index,
                content_index=0,
                delta=text,
            )
        )
        return events

    def _on_tool_delta(self, tool_call: dict[str, Any]) -> list[dict[str, Any]]:
        index = tool_call.get("index")
        if not isinstance(index, int):
            index = len(self._tools)
        slot = self._tools.get(index)
        if slot is None:
            call_id = tool_call.get("id")
            slot = {
                "id": None,
                "call_id": call_id if isinstance(call_id, str) and call_id else _new_id("call"),
                "call_id_known": isinstance(call_id, str) and bool(call_id),
                "name": "",
                "arguments": "",
                "pending_chunks": [],
                "output_index": None,
                "added": False,
            }
            self._tools[index] = slot
            self._tool_order.append(index)
        if isinstance(tool_call.get("id"), str) and tool_call["id"] and not slot["added"]:
            # Once output_item.added is emitted the call_id is immutable in
            # the stream; ignore late conflicting ids instead of making the
            # terminal item disagree with the added item.
            slot["call_id"] = tool_call["id"]
            slot["call_id_known"] = True
        function = tool_call.get("function")
        events: list[dict[str, Any]] = []
        if isinstance(function, dict):
            if isinstance(function.get("name"), str) and function["name"]:
                slot["name"] = function["name"]
            chunk = function.get("arguments")
            if isinstance(chunk, str) and chunk:
                slot["arguments"] += chunk
                if not slot["added"]:
                    # Arguments can precede the name or call id.  Buffer the
                    # raw chunks so they can be replayed once the item type is
                    # known and output_item.added is emitted exactly once.
                    slot["pending_chunks"].append(chunk)
                elif slot["name"] not in self.custom_tools:
                    events.append(self._argument_delta_event(slot, chunk))
            if slot["name"] and slot["call_id_known"] and not slot["added"]:
                events.extend(self._add_tool_item(slot))
        return events

    def _argument_delta_event(self, slot: dict[str, Any], chunk: str) -> dict[str, Any]:
        return self._next(
            "response.function_call_arguments.delta",
            item_id=slot["id"],
            output_index=slot["output_index"],
            delta=chunk,
        )

    def _add_tool_item(self, slot: dict[str, Any]) -> list[dict[str, Any]]:
        """Emit ``response.output_item.added`` once the tool name is known."""
        if slot["added"]:
            return []
        name = slot["name"]
        custom = name in self.custom_tools
        slot["id"] = slot["id"] or _new_id("ctc" if custom else "fc")
        slot["output_index"] = self._alloc_output_index()
        slot["added"] = True
        if custom:
            item: dict[str, Any] = {
                "type": "custom_tool_call",
                "id": slot["id"],
                "status": "in_progress",
                "name": name,
                "input": "",
                "call_id": slot["call_id"],
            }
        else:
            item = {
                "type": "function_call",
                "id": slot["id"],
                "status": "in_progress",
                "name": name,
                "arguments": "",
                "call_id": slot["call_id"],
            }
        events = [
            self._next(
                "response.output_item.added",
                output_index=slot["output_index"],
                item=item,
            )
        ]
        if not custom:
            for chunk in slot["pending_chunks"]:
                events.append(self._argument_delta_event(slot, chunk))
        slot["pending_chunks"].clear()
        return events

    def finish(self) -> list[dict[str, Any]]:
        if self._failed:
            return []
        events = self._flush_buffer()
        if self._failed:
            return events

        # A tool whose name never arrived still needs a terminal item; emit its
        # deferred ``output_item.added`` before any finish events. We keep the
        # upstream arguments and use an empty name rather than dropping a
        # malformed tool call or inventing a function name.
        for index in self._tool_order:
            slot = self._tools[index]
            if not slot["added"]:
                events.extend(self._add_tool_item(slot))

        entries: list[tuple[int, dict[str, Any]]] = []
        if self._text_item_id is not None:
            text = "".join(self._text_parts)
            item = _message_output_item(text, item_id=self._text_item_id)
            assert self._text_output_index is not None
            entries.append((self._text_output_index, item))
        for index in self._tool_order:
            slot = self._tools[index]
            item = _tool_output_item(
                name=slot["name"],
                arguments=slot["arguments"],
                call_id=slot["call_id"],
                item_id=slot["id"],
                custom_tools=self.custom_tools,
            )
            assert slot["output_index"] is not None
            entries.append((slot["output_index"], item))
        entries.sort(key=lambda entry: entry[0])

        output: list[dict[str, Any]] = []
        for output_index, item in entries:
            if item["type"] == "message":
                events.append(
                    self._next(
                        "response.output_text.done",
                        item_id=item["id"],
                        output_index=output_index,
                        content_index=0,
                        text=item["content"][0]["text"],
                    )
                )
            elif item["type"] == "custom_tool_call":
                events.append(
                    self._next(
                        "response.custom_tool_call_input.done",
                        item_id=item["id"],
                        output_index=output_index,
                        input=item["input"],
                    )
                )
            else:
                events.append(
                    self._next(
                        "response.function_call_arguments.done",
                        item_id=item["id"],
                        output_index=output_index,
                        arguments=item["arguments"],
                    )
                )
            events.append(
                self._next("response.output_item.done", output_index=output_index, item=item)
            )
            output.append(item)

        response = _response_object(
            response_id=self.response_id,
            created_at=self.created_at,
            model=self.model,
            status="completed",
            output=output,
            usage=_convert_usage(self._usage),
        )
        events.append(self._next("response.completed", response=response))
        return events
