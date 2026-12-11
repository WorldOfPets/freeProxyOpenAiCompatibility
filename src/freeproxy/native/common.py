"""Shared OpenAI-compatible plumbing for native providers."""

from __future__ import annotations

import contextlib
import html
import json
import re
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ..errors import EgressDestinationDenied
from ..retry import parse_retry_after

MAX_TOOL_SCHEMA_CHARS = 24_000
MAX_PROMPT_CHARS = 80_000
TOOL_CALL_FORMAT = '{"tool_call":{"name":"<function_name>","arguments":{...}}}'
INLINE_ERROR_BODY_LIMIT = 64 * 1024
INLINE_ERROR_MESSAGE_LIMIT = 500
MAX_JSON_BODY_BYTES = 2 * 1024 * 1024
MAX_SSE_LINE_BYTES = 1_000_000
CHAT_REUSED_HEADER = "X-FreeProxy-Chat-Reused"


def chat_reused_headers(completion: Any, chat_key: str | None) -> dict[str, str]:
    """Return the sticky-chat reuse header for a native streaming response.

    The header is only meaningful when the gateway asked for sticky chat and
    sent an internal ``X-FreeProxy-Chat-Key``: without the key the header is
    omitted so a client can distinguish "not requested" (absent) from
    "requested but served with a full prompt" (``false``).
    """
    if chat_key is None:
        return {}
    plan = getattr(getattr(completion, "sticky", None), "plan", None)
    reused = bool(plan is not None and getattr(plan, "reuse", False))
    return {CHAT_REUSED_HEADER: "true" if reused else "false"}


# Playwright surfaces proxy/tunnel failures as the Chromium network error name
# embedded in the exception text.  A local Chrome/profile/WAF failure does not
# contain these markers, so the egress pool only punishes the proxy for a
# genuine proxy path failure.
PROXY_ERROR_MARKERS: tuple[str, ...] = (
    "ERR_PROXY_CONNECTION_FAILED",
    "ERR_TUNNEL_CONNECTION_FAILED",
    "ERR_PROXY_AUTH_UNSUPPORTED",
    "ERR_PROXY_AUTH_REQUESTED",
    "ERR_PROXY_CERTIFICATE_INVALID",
    "ERR_MANDATORY_PROXY_CONFIGURATION_FAILED",
    "ERR_SOCKS_CONNECTION_FAILED",
    "ERR_SOCKS_CONNECTION_HOST_UNREACHABLE",
)


def is_proxy_error(exc: BaseException) -> bool:
    """Return True when *exc* reports a Chromium proxy/tunnel failure."""
    text = str(exc)
    return any(marker in text for marker in PROXY_ERROR_MARKERS)


class NativeError(RuntimeError):
    def __init__(
        self,
        status_code: int,
        message: str,
        code: str,
        retry_after: int | None = None,
        *,
        verification_reason: str | None = None,
        verification_action: str | None = None,
        verification_retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.code = code
        self.retry_after = retry_after
        self.verification_reason = verification_reason
        self.verification_action = verification_action
        self.verification_retryable = verification_retryable


def egress_destination_error(exc: BaseException) -> NativeError | None:
    """Map an egress allowlist denial to a stable native 403.

    The provider allowlist is a gateway policy, not an upstream auth/WAF
    failure.  Keeping the dedicated code lets the gateway skip verification
    and breaker penalties while still returning an OpenAI-shaped error.
    """
    if isinstance(exc, EgressDestinationDenied):
        return NativeError(403, exc.message, "egress_destination_denied")
    return None


def native_network_error(provider: str, exc: BaseException) -> NativeError:
    """Translate a transport failure without hiding egress policy denials."""
    denial = egress_destination_error(exc)
    if denial is not None:
        return denial
    return NativeError(
        503,
        f"{provider} network error: {type(exc).__name__}",
        "upstream_unavailable",
    )


def native_error_body(exc: NativeError) -> dict[str, Any]:
    """OpenAI-shaped error body, including optional verification signals."""
    error: dict[str, Any] = {
        "message": exc.message,
        "type": "upstream_error",
        "code": exc.code,
        "param": None,
    }
    if exc.verification_reason is not None:
        error["verification_reason"] = exc.verification_reason
    if exc.verification_action is not None:
        error["verification_action"] = exc.verification_action
    if exc.verification_retryable is not None:
        error["verification_retryable"] = exc.verification_retryable
    return {"error": error}


def retry_after_seconds(response: Any) -> int | None:
    return parse_retry_after(response.headers.get("retry-after"))


async def read_bounded_body(
    response: httpx.Response, limit: int = INLINE_ERROR_BODY_LIMIT
) -> bytes:
    """Read at most ``limit`` bytes from a streamed response.

    Upstreams sometimes answer a completion request with an HTML login/WAF page
    or a small JSON error envelope instead of SSE. Cap the read so a huge body
    cannot be buffered in memory while we try to find the embedded error.
    """
    chunks: list[bytes] = []
    total = 0
    try:
        async for chunk in response.aiter_bytes():
            if not chunk:
                continue
            remaining = limit - total
            if remaining <= 0:
                break
            if len(chunk) > remaining:
                chunks.append(chunk[:remaining])
                break
            chunks.append(chunk)
            total += len(chunk)
    except httpx.HTTPError:
        pass
    return b"".join(chunks)


async def iter_sse_lines(
    response: httpx.Response,
    *,
    limit: int = MAX_SSE_LINE_BYTES,
) -> AsyncIterator[str]:
    """Yield SSE lines while bounding the internal line buffer."""
    buffer = b""
    async for chunk in response.aiter_bytes():
        if b"\n" not in chunk and len(buffer) + len(chunk) > limit:
            raise NativeError(502, "Upstream SSE line is too large", "upstream_error")
        buffer += chunk
        while b"\n" in buffer:
            raw_line, _, buffer = buffer.partition(b"\n")
            if len(raw_line) > limit:
                raise NativeError(502, "Upstream SSE line is too large", "upstream_error")
            yield raw_line.rstrip(b"\r").decode("utf-8", "replace")
        if len(buffer) > limit:
            raise NativeError(502, "Upstream SSE line is too large", "upstream_error")
    if buffer:
        if len(buffer) > limit:
            raise NativeError(502, "Upstream SSE line is too large", "upstream_error")
        yield buffer.rstrip(b"\r").decode("utf-8", "replace")


def clean_inline_message(text: Any, limit: int = INLINE_ERROR_MESSAGE_LIMIT) -> str:
    """Collapse whitespace and truncate an upstream error snippet."""
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def content_text(content: Any) -> str:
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
                elif part.get("type") in {"image_url", "input_image"}:
                    parts.append("[image]")
        return "\n".join(parts)
    return ""


def tool_call_text(tool_call: dict[str, Any]) -> str:
    function = tool_call.get("function") if isinstance(tool_call, dict) else None
    if not isinstance(function, dict):
        function = tool_call if isinstance(tool_call, dict) else {}
    name = str(function.get("name") or "")
    arguments = function.get("arguments") or {}
    if isinstance(arguments, str):
        with contextlib.suppress(json.JSONDecodeError):
            arguments = json.loads(arguments or "{}")
    return json.dumps(
        {"tool_call": {"name": name, "arguments": arguments}},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def tool_definitions(tools: list[dict[str, Any]]) -> str:
    if not tools:
        return ""
    text = (
        "\n\n--- TOOL REQUEST SYSTEM ---\n"
        "You can request exactly one local tool execution. "
        "Reply with ONLY this JSON envelope and no Markdown fences:\n"
        f"{TOOL_CALL_FORMAT}\n"
        "The client application executes the function and sends its result back as "
        "[Tool Result: name]. Never invent a tool result.\n"
        "When no tool is needed, answer normally without tool_call JSON.\n"
        "Available functions:\n"
    )
    schema_budget = MAX_TOOL_SCHEMA_CHARS
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            continue
        function = tool.get("function")
        if not isinstance(function, dict):
            continue
        name = str(function.get("name") or "")
        description = re.sub(r"\s+", " ", str(function.get("description") or ""))[:500]
        parameters = function.get("parameters") or {}
        schema_text = json.dumps(parameters, ensure_ascii=False, separators=(",", ":"))
        if len(schema_text) > schema_budget:
            schema_text = '{"type":"object","additionalProperties":true}'
        schema_budget = max(0, schema_budget - len(schema_text))
        text += f"\n## {name}\n{description}\nParameters: {schema_text}\n"
    text += "\n--- END TOOL REQUEST SYSTEM ---\n"
    return text


def format_prompt(payload: dict[str, Any], *, max_chars: int = MAX_PROMPT_CHARS) -> str:
    messages = [message for message in payload.get("messages", []) if isinstance(message, dict)]
    tools = payload.get("tools") if isinstance(payload.get("tools"), list) else []
    system_parts: list[str] = []
    conversation: list[str] = []
    tool_names: dict[str, str] = {}

    for message in messages:
        if message.get("role") == "assistant" and isinstance(message.get("tool_calls"), list):
            for tool_call in message["tool_calls"]:
                function = tool_call.get("function") if isinstance(tool_call, dict) else None
                if isinstance(function, dict) and tool_call.get("id"):
                    tool_names[str(tool_call["id"])] = str(function.get("name") or "")

    for message in messages:
        role = message.get("role")
        text = content_text(message.get("content"))
        if role in {"system", "developer"}:
            if text:
                system_parts.append(text)
        elif role == "user":
            if text:
                conversation.append(f"User: {text}")
        elif role == "assistant":
            if text:
                conversation.append(f"Assistant: {text}")
            tool_calls = message.get("tool_calls")
            if isinstance(tool_calls, list):
                for tool_call in tool_calls:
                    if isinstance(tool_call, dict):
                        conversation.append(f"Assistant: {tool_call_text(tool_call)}")
        elif role in {"tool", "function"}:
            name = message.get("name") or tool_names.get(str(message.get("tool_call_id") or ""), "")
            label = f"[Tool Result: {name}]" if name else "[Tool Result]"
            conversation.append(f"{label}\n{text}")

    full = "\n".join(system_parts).strip() + tool_definitions(tools)
    if conversation:
        full += "\n\n" + "\n\n".join(conversation)
    full = full.strip()
    if len(full) > max_chars:
        head = full[:4_000]
        tail = full[-(max_chars - 4_100) :]
        full = head + "\n...[context compacted]...\n" + tail
    return full


def format_delta_prompt(
    messages: list[dict[str, Any]],
    start: int,
    *,
    max_chars: int = MAX_PROMPT_CHARS,
) -> str:
    """Format only the new turn of a continued chat, without system/tools.

    ``start`` is the absolute index returned by ``ChatSessionRegistry.plan``.
    The whole history is still scanned for assistant ``tool_calls`` so a tool
    result in the delta can name the function it answers. System/developer
    messages are skipped: their content is already part of the upstream chat
    and re-sending it would inject a second system prompt.
    """
    conversation: list[str] = []
    tool_names: dict[str, str] = {}
    history = [message for message in messages if isinstance(message, dict)]
    for message in history:
        if message.get("role") == "assistant" and isinstance(message.get("tool_calls"), list):
            for tool_call in message["tool_calls"]:
                function = tool_call.get("function") if isinstance(tool_call, dict) else None
                if isinstance(function, dict) and tool_call.get("id"):
                    tool_names[str(tool_call["id"])] = str(function.get("name") or "")

    start = max(0, min(int(start), len(history)))
    for message in history[start:]:
        role = message.get("role")
        text = content_text(message.get("content"))
        if role == "user":
            if text:
                conversation.append(f"User: {text}")
        elif role == "assistant":
            if text:
                conversation.append(f"Assistant: {text}")
            tool_calls = message.get("tool_calls")
            if isinstance(tool_calls, list):
                for tool_call in tool_calls:
                    if isinstance(tool_call, dict):
                        conversation.append(f"Assistant: {tool_call_text(tool_call)}")
        elif role in {"tool", "function"}:
            name = message.get("name") or tool_names.get(str(message.get("tool_call_id") or ""), "")
            label = f"[Tool Result: {name}]" if name else "[Tool Result]"
            conversation.append(f"{label}\n{text}")

    full = "\n\n".join(conversation).strip()
    if len(full) > max_chars:
        head = full[:4_000]
        tail = full[-(max_chars - 4_100) :]
        full = head + "\n...[context compacted]...\n" + tail
    return full


def _find_json_object(text: str) -> dict[str, Any] | None:
    starts = [index for index, char in enumerate(text) if char == "{"]
    for start in starts[:32]:
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, min(len(text), start + 256 * 1024)):
            char = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    try:
                        value = json.loads(text[start : index + 1])
                    except json.JSONDecodeError:
                        break
                    if isinstance(value, dict):
                        return value
                    break
    return None


# DeepSeek sometimes emits its native DSML tool markup with fullwidth vertical
# bars (U+FF5C) instead of ASCII ``|``. Normalise before detection and parsing.
FULLWIDTH_VERTICAL_BAR = "\uff5c"
_DSML_OPEN = r"<\s*\|+\s*DSML\s*\|+"
_DSML_CLOSE = r"</\s*\|+\s*DSML\s*\|+"
_DSML_INVOKE_RE = re.compile(
    _DSML_OPEN + r"\s*invoke\b(?P<attrs>[^>]*)>(?P<body>.*?)" + _DSML_CLOSE + r"\s*invoke\s*>",
    re.DOTALL | re.IGNORECASE,
)
_DSML_PARAMETER_RE = re.compile(
    _DSML_OPEN
    + r"\s*parameter\b(?P<attrs>[^>]*)>(?P<body>.*?)"
    + _DSML_CLOSE
    + r"\s*parameter\s*>",
    re.DOTALL | re.IGNORECASE,
)
_DSML_ATTR_RE = re.compile(r"""([A-Za-z_][\w.-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""")


def _normalize_tool_markup(text: str) -> str:
    return (text or "").replace(FULLWIDTH_VERTICAL_BAR, "|")


def _dsml_attrs(raw: str) -> dict[str, str]:
    attributes: dict[str, str] = {}
    for match in _DSML_ATTR_RE.finditer(raw):
        value = match.group(2) if match.group(2) is not None else (match.group(3) or "")
        attributes[match.group(1).casefold()] = html.unescape(value)
    return attributes


def _dsml_value(raw: str, string_attr: str | None) -> Any:
    """Convert a DSML parameter body to a JSON-friendly argument value."""
    if string_attr is not None and string_attr.strip().casefold() in {"true", "1", "yes", "on"}:
        return raw
    text = raw.strip()
    if not text:
        return ""
    if (
        text in {"true", "false", "null"}
        or text[0] in '{["'
        or re.fullmatch(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?", text)
    ):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return raw
    return raw


def _parse_dsml_tool_calls(text: str) -> list[dict[str, Any]] | None:
    """Parse DeepSeek ``<||DSML|| invoke>`` blocks into OpenAI tool calls.

    Returns ``None`` when any ``invoke`` lacks a name, so callers report the
    whole response as malformed instead of forwarding a partial call list.
    """
    calls: list[dict[str, Any]] = []
    for invoke in _DSML_INVOKE_RE.finditer(_normalize_tool_markup(text)):
        name = _dsml_attrs(invoke.group("attrs")).get("name", "").strip()
        if not name:
            return None
        arguments: dict[str, Any] = {}
        for parameter in _DSML_PARAMETER_RE.finditer(invoke.group("body")):
            attributes = _dsml_attrs(parameter.group("attrs"))
            parameter_name = attributes.get("name", "").strip()
            if not parameter_name:
                continue
            arguments[parameter_name] = _dsml_value(
                parameter.group("body"), attributes.get("string")
            )
        calls.append(
            {
                "id": f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(arguments, ensure_ascii=False, separators=(",", ":")),
                },
            }
        )
    return calls


def looks_like_tool_markup(text: str, *, allow_dsml: bool = False) -> bool:
    """Detect tool-call markup; ``allow_dsml`` also recognizes fullwidth DSML."""
    stripped = text or ""
    if allow_dsml:
        stripped = _normalize_tool_markup(stripped)
    stripped = stripped.strip()
    if not stripped:
        return False
    if stripped.startswith("```"):
        match = re.match(r"^```[\w.+-]*\s*(.*?)\s*```$", stripped, re.DOTALL)
        if match:
            stripped = match.group(1)
            if allow_dsml:
                stripped = _normalize_tool_markup(stripped)
            stripped = stripped.strip()
    if not stripped:
        return False
    if allow_dsml and re.search(r"[|]+\s*DSML\s*[|]+", stripped, re.IGNORECASE):
        return True
    if stripped[0] not in '{"<[' and not stripped.upper().startswith("TOOL_CALL"):
        return False
    return bool(
        re.search(
            r"TOOL_CALL:\s*[\w-]+|<\s*tool_call\b|[|]+\s*DSML\s*[|]+|"
            r"[<<]\s*/?\s*(?:DSML)?(?:[\w.-]+:)?"
            r"(?:tool[\s_-]*calls|function[\s_-]*calls|invoke)\b|"
            r"[\"'](?:tool_call|tool_calls|function_call)[\"']\s*:",
            stripped,
            re.IGNORECASE,
        )
    )


def parse_tool_call(
    content: str, *, allow_dsml: bool = False
) -> tuple[str, list[dict[str, Any]]] | None:
    """Parse OpenAI-style tool-call JSON.

    ``allow_dsml`` opts a provider into DeepSeek's native ``<||DSML|| invoke>``
    markup; the default keeps GLM and Qwen on the JSON-only behaviour.
    Malformed DSML also returns ``None``; callers use
    ``looks_like_tool_markup`` to distinguish "no markup" from "malformed
    markup".
    """
    if not content:
        return None
    cleaned = re.sub(r"```(?:json)?", "", content).replace("```", "").strip()
    candidates = [cleaned]
    extracted = _find_json_object(cleaned)
    if extracted is not None:
        candidates.append(json.dumps(extracted))
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(value, dict):
            continue
        raw = value.get("tool_call") or value.get("function_call")
        if (
            raw is None
            and isinstance(value.get("tool_calls"), list)
            and len(value["tool_calls"]) == 1
        ):
            raw = value["tool_calls"][0]
        if not isinstance(raw, dict):
            continue
        function = raw.get("function") if isinstance(raw.get("function"), dict) else raw
        name = str(function.get("name") or "")
        if not name:
            continue
        arguments = function.get("arguments") or {}
        if isinstance(arguments, str):
            try:
                json.loads(arguments)
                argument_text = arguments
            except json.JSONDecodeError:
                argument_text = "{}"
        else:
            argument_text = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
        return content, [
            {
                "id": f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {"name": name, "arguments": argument_text},
            }
        ]
    if allow_dsml:
        dsml_calls = _parse_dsml_tool_calls(content)
        if dsml_calls:
            return content, dsml_calls
    return None


def estimate_usage(prompt: str, content: str, reasoning: str = "") -> dict[str, int]:
    prompt_tokens = max(1, len(prompt) // 4)
    completion_tokens = max(0, (len(content) + len(reasoning)) // 4)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }


def openai_chunk(
    response_id: str,
    created: int,
    model: str,
    delta: dict[str, Any],
    finish_reason: str | None = None,
    usage: dict[str, int] | None = None,
) -> bytes:
    payload: dict[str, Any] = {
        "id": response_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage is not None:
        payload["usage"] = usage
    return b"data: " + json.dumps(payload, ensure_ascii=False).encode() + b"\n\n"


def openai_error_event(message: str, code: str) -> bytes:
    return (
        b"data: "
        + json.dumps(
            {
                "error": {
                    "message": message,
                    "type": "upstream_error",
                    "code": code,
                    "param": None,
                }
            },
            ensure_ascii=False,
        ).encode()
        + b"\n\n"
    )


def openai_response(
    model: str,
    content: str,
    reasoning: str,
    tool_calls: list[dict[str, Any]] | None,
    finish_reason: str,
    prompt: str,
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content or None}
    if reasoning:
        message["reasoning_content"] = reasoning
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": estimate_usage(prompt, content, reasoning),
    }
