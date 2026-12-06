"""Normalized SSE stream for the UI playground test chat.

The browser never receives the gateway client key: the server sends the inner
``POST /v1/chat/completions`` through :class:`StreamingASGITransport`, which
returns the response on ``http.response.start`` instead of buffering it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ..native.transport import StreamingASGITransport
from ..sanitize import redact_text

logger = logging.getLogger("freeproxy.ui")

TEST_CHAT_TOTAL_TIMEOUT_SECONDS = 180.0
TEST_CHAT_CONNECT_TIMEOUT_SECONDS = 5.0
TEST_CHAT_READ_TIMEOUT_SECONDS = 120.0
TEST_CHAT_ERROR_BODY_LIMIT = 64_000
TEST_CHAT_MAX_TOKENS_CAP = 1024
_CODE_RE = re.compile(r"[a-z0-9_]{1,64}")
_SSE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Accel-Buffering": "no",
}


def test_chat_max_tokens(settings: Any) -> int:
    return min(settings.max_output_tokens, TEST_CHAT_MAX_TOKENS_CAP)


def sse_event(event: str, payload: dict[str, Any]) -> bytes:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {data}\n\n".encode()


def sse_response_headers() -> dict[str, str]:
    return dict(_SSE_HEADERS)


def _error_code(value: Any) -> str:
    if isinstance(value, str):
        candidate = value.strip().lower()
        if _CODE_RE.fullmatch(candidate):
            if candidate in {"stream_empty", "upstream_stream_absent"}:
                return "upstream_stream_empty"
            return candidate
    return "upstream_error"


def _error_from_body(raw: bytes) -> tuple[str, str]:
    if not raw:
        return "Провайдер вернул ошибку без тела ответа.", "upstream_error"
    try:
        payload = json.loads(raw[:TEST_CHAT_ERROR_BODY_LIMIT])
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        return "Провайдер вернул некорректный ответ.", "upstream_error"
    if not isinstance(payload, dict):
        return "Провайдер вернул некорректный ответ.", "upstream_error"
    error = payload.get("error")
    source = error if isinstance(error, dict) else payload
    message = source.get("message")
    if not isinstance(message, str) or not message.strip():
        message = "Провайдер вернул ошибку."
    return redact_text(message.strip(), limit=500), _error_code(source.get("code"))


async def _read_limited(response: httpx.Response, limit: int = TEST_CHAT_ERROR_BODY_LIMIT) -> bytes:
    buffer = bytearray()
    async for chunk in response.aiter_bytes():
        remaining = limit - len(buffer)
        if remaining <= 0:
            break
        buffer.extend(chunk[:remaining])
        if len(buffer) >= limit:
            break
    return bytes(buffer)


def _is_sse(content_type: str) -> bool:
    return content_type.split(";", 1)[0].strip().lower() == "text/event-stream"


def _delta_parts(payload: dict[str, Any]) -> tuple[str, str, str | None, dict[str, Any] | None]:
    choices = payload.get("choices")
    content = ""
    reasoning = ""
    finish_reason: str | None = None
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if isinstance(delta, dict):
                value = delta.get("content")
                if isinstance(value, str) and value:
                    content += value
                thought = delta.get("reasoning_content")
                if isinstance(thought, str) and thought:
                    reasoning += thought
            finish = choice.get("finish_reason")
            if isinstance(finish, str) and finish:
                finish_reason = finish
    usage = payload.get("usage")
    return content, reasoning, finish_reason, usage if isinstance(usage, dict) else None


async def test_chat_stream(
    app: Any,
    *,
    model: str,
    prompt: str,
    max_tokens: int,
    api_key: str | None,
) -> AsyncIterator[bytes]:
    """Yield ``meta``/``delta``/``reasoning``/``usage``/``done``/``error`` events."""
    transport = StreamingASGITransport(app, client=("127.0.0.1", 0))
    client = httpx.AsyncClient(
        transport=transport,
        base_url="http://ui.internal",
        timeout=httpx.Timeout(
            TEST_CHAT_READ_TIMEOUT_SECONDS,
            connect=TEST_CHAT_CONNECT_TIMEOUT_SECONDS,
            write=30.0,
            pool=10.0,
        ),
        trust_env=False,
    )
    headers = {"Accept": "text/event-stream"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = client.build_request(
        "POST",
        "/v1/chat/completions",
        json={
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": True,
            "max_tokens": max_tokens,
        },
        headers=headers,
    )
    upstream: httpx.Response | None = None
    terminal = False
    finish_reason: str | None = None
    saw_payload = False
    try:
        try:
            async with asyncio.timeout(TEST_CHAT_TOTAL_TIMEOUT_SECONDS):
                upstream = await client.send(request, stream=True)
                if upstream.status_code != 200:
                    raw = await _read_limited(upstream)
                    message, code = _error_from_body(raw)
                    terminal = True
                    yield sse_event("error", {"message": message, "code": code})
                    return
                if not _is_sse(upstream.headers.get("content-type", "")):
                    await _read_limited(upstream)
                    terminal = True
                    yield sse_event(
                        "error",
                        {
                            "message": "Провайдер вернул пустой поток.",
                            "code": "upstream_stream_empty",
                        },
                    )
                    return
                meta = {
                    "provider": safe_header(upstream, "x-freeproxy-provider"),
                    "model": safe_header(upstream, "x-freeproxy-model"),
                    "request_id": safe_header(upstream, "x-request-id"),
                    "max_tokens": max_tokens,
                }
                yield sse_event("meta", meta)
                async for line in upstream.aiter_lines():
                    stripped = line.strip()
                    if not stripped or stripped.startswith(":"):
                        continue
                    if not stripped.startswith("data:"):
                        continue
                    data = stripped[len("data:") :].strip()
                    if not data:
                        continue
                    if data == "[DONE]":
                        break
                    try:
                        payload = json.loads(data)
                    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
                        continue
                    if not isinstance(payload, dict):
                        continue
                    error = payload.get("error")
                    if isinstance(error, dict) or error:
                        message = (
                            error.get("message")
                            if isinstance(error, dict)
                            else "Провайдер вернул ошибку."
                        )
                        code_source = error.get("code") if isinstance(error, dict) else None
                        terminal = True
                        yield sse_event(
                            "error",
                            {
                                "message": redact_text(
                                    message if isinstance(message, str) else "", limit=500
                                )
                                or "Провайдер вернул ошибку.",
                                "code": _error_code(code_source),
                            },
                        )
                        return
                    content, reasoning, finish, usage = _delta_parts(payload)
                    if content or reasoning or finish or usage:
                        saw_payload = True
                    if content:
                        yield sse_event("delta", {"content": content})
                    if reasoning:
                        yield sse_event("reasoning", {"content": reasoning})
                    if usage:
                        yield sse_event("usage", usage)
                    if finish:
                        finish_reason = finish
            if terminal:
                return
            if not saw_payload:
                terminal = True
                yield sse_event(
                    "error",
                    {"message": "Провайдер вернул пустой поток.", "code": "upstream_stream_empty"},
                )
                return
            terminal = True
            yield sse_event("done", {"finish_reason": finish_reason or "stop"})
        except TimeoutError:
            if not terminal:
                terminal = True
                yield sse_event(
                    "error",
                    {
                        "message": "Превышено время ожидания ответа провайдера.",
                        "code": "upstream_timeout",
                    },
                )
        except httpx.HTTPError:
            if not terminal:
                terminal = True
                yield sse_event(
                    "error",
                    {
                        "message": "Не удалось получить ответ от шлюза.",
                        "code": "upstream_unavailable",
                    },
                )
        except Exception:  # noqa: BLE001 - a streaming endpoint must terminate cleanly
            logger.warning(
                "ui test-chat stream failed",
                extra={"event": "ui.test_chat.error", "status": "failed"},
            )
            if not terminal:
                terminal = True
                yield sse_event(
                    "error",
                    {
                        "message": "Внутренняя ошибка тестового запроса.",
                        "code": "ui_stream_error",
                    },
                )
    finally:
        if upstream is not None:
            try:
                await upstream.aclose()
            except Exception:  # noqa: BLE001 - cleanup must not mask the event stream
                logger.debug("error closing ui test-chat upstream", exc_info=True)
        await client.aclose()


def safe_header(response: httpx.Response, name: str) -> str | None:
    value = response.headers.get(name)
    if value is None:
        return None
    cleaned = "".join(ch for ch in value if ch.isascii() and (ch.isalnum() or ch in "._:-/"))
    return cleaned[:200] or None


__all__ = [
    "TEST_CHAT_MAX_TOKENS_CAP",
    "TEST_CHAT_TOTAL_TIMEOUT_SECONDS",
    "safe_header",
    "sse_event",
    "sse_response_headers",
    "test_chat_max_tokens",
    "test_chat_stream",
]
