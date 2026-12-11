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
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from ..native.transport import StreamingASGITransport
from ..sanitize import redact_text

logger = logging.getLogger("freeproxy.ui")

TEST_CHAT_TOTAL_TIMEOUT_SECONDS = 180.0
TEST_CHAT_CONNECT_TIMEOUT_SECONDS = 5.0
TEST_CHAT_READ_TIMEOUT_SECONDS = 120.0
TEST_CHAT_ERROR_BODY_LIMIT = 64_000
TEST_CHAT_MAX_TOKENS_CAP = 1024
# Closing the upstream response and the inner client is bounded: a wedged
# httpx/browser cleanup must not keep a client response (and its task) alive
# forever. The cleanup task is cancelled once this budget is spent.
TEST_CHAT_CLEANUP_TIMEOUT_SECONDS = 10.0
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


class UITestChatStream:
    """Owns the inner gateway request and all resources it acquires.

    ``messages`` carries the full Playground history; ``prompt`` is the
    one-shot fallback. ``conversation_id`` is forwarded as the gateway's
    ``X-FreeProxy-Session`` so a multi-turn conversation reuses one upstream
    chat. The async iterator yields normalized SSE frames. ``aclose`` is
    idempotent and is called both by the iterator's ``finally`` and by
    :class:`UITestChatResponse`, so a client disconnect at ``await send`` still
    closes the upstream response and the inner ``httpx.AsyncClient`` promptly.
    """

    def __init__(
        self,
        app: Any,
        *,
        model: str,
        max_tokens: int,
        api_key: str | None,
        prompt: str | None = None,
        messages: list[dict[str, Any]] | None = None,
        conversation_id: str | None = None,
    ) -> None:
        if messages is not None:
            chat_messages = messages
        elif prompt is not None:
            chat_messages = [{"role": "user", "content": prompt}]
        else:
            raise ValueError("test chat requires messages or prompt")
        self._transport = StreamingASGITransport(app, client=("127.0.0.1", 0))
        self._client = httpx.AsyncClient(
            transport=self._transport,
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
        if conversation_id is not None:
            # The gateway hashes this into the sticky-chat conversation key and
            # never forwards it upstream.
            headers["X-FreeProxy-Session"] = conversation_id
        self._request = self._client.build_request(
            "POST",
            "/v1/chat/completions",
            json={
                "model": model,
                "messages": chat_messages,
                "stream": True,
                "max_tokens": max_tokens,
            },
            headers=headers,
        )
        self._max_tokens = max_tokens
        self._upstream: httpx.Response | None = None
        self._closed = False
        self._task: asyncio.Task[Any] | None = None
        self._cleanup_task: asyncio.Task[None] | None = None

    @property
    def closed(self) -> bool:
        return self._closed

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[bytes]:
        self._task = asyncio.current_task()
        terminal = False
        finish_reason: str | None = None
        saw_payload = False
        saw_done = False
        pending_error: dict[str, str] | None = None

        def decided_terminal() -> tuple[str, dict[str, Any]] | None:
            """Terminal event when a stream failure follows a decided outcome.

            Mirrors the normal EOF predicate so an exception during drain does
            not flip a complete answer into an error (or an empty one into a
            completed answer). ``None`` means the outcome is still unknown and
            the caller keeps its transport-specific error.
            """
            if pending_error is not None:
                return "error", pending_error
            if saw_payload and (saw_done or finish_reason is not None):
                return "done", {"finish_reason": finish_reason or "stop"}
            if saw_done:
                return "error", {
                    "message": "Провайдер вернул пустой поток.",
                    "code": "upstream_stream_empty",
                }
            return None

        def failure_terminal(
            *,
            log_message: str,
            fallback: dict[str, str],
        ) -> tuple[str, dict[str, Any]]:
            """Terminal event for an exception raised while streaming.

            Calls :func:`decided_terminal` so an exception during the
            post-``[DONE]`` drain never flips an already decided outcome. A
            failure after a complete answer is logged as ``ui.test_chat.done``
            with ``completed`` (info) because the client already received the
            answer; a real failure stays ``ui.test_chat.error``/``failed``
            (warning) so alerts still fire.
            """
            decided = decided_terminal()
            if decided is None:
                logger.warning(
                    log_message,
                    extra={"event": "ui.test_chat.error", "status": "failed"},
                )
                return "error", fallback
            event, payload = decided
            if event == "done":
                logger.info(
                    log_message,
                    extra={"event": "ui.test_chat.done", "status": "completed"},
                )
            else:
                logger.warning(
                    log_message,
                    extra={"event": "ui.test_chat.error", "status": "failed"},
                )
            return event, payload

        try:
            try:
                async with asyncio.timeout(TEST_CHAT_TOTAL_TIMEOUT_SECONDS):
                    self._upstream = await self._client.send(self._request, stream=True)
                    upstream = self._upstream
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
                    yield sse_event(
                        "meta",
                        {
                            "provider": safe_header(upstream, "x-freeproxy-provider"),
                            "model": safe_header(upstream, "x-freeproxy-model"),
                            "request_id": safe_header(upstream, "x-request-id"),
                            "max_tokens": self._max_tokens,
                            "chat_reused": _chat_reused(upstream),
                        },
                    )
                    async for line in upstream.aiter_lines():
                        if saw_done:
                            # Keep draining to EOF: only then has the inner
                            # gateway finished its own cleanup. Frames after
                            # [DONE] are protocol noise and are not parsed.
                            continue
                        stripped = line.strip()
                        if not stripped or stripped.startswith(":"):
                            continue
                        if not stripped.startswith("data:"):
                            continue
                        data = stripped[len("data:") :].strip()
                        if not data:
                            continue
                        if data == "[DONE]":
                            # Never close the gateway just because [DONE] was
                            # seen: cancelling its response here skips
                            # runtime.record_success()/metrics and aborts the
                            # native completion's aclose(), which deletes the
                            # stateless upstream chat. Read until EOF instead;
                            # TEST_CHAT_TOTAL_TIMEOUT_SECONDS still bounds a
                            # stalled upstream.
                            saw_done = True
                            continue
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
                            pending_error = {
                                "message": redact_text(
                                    message if isinstance(message, str) else "",
                                    limit=500,
                                )
                                or "Провайдер вернул ошибку.",
                                "code": _error_code(code_source),
                            }
                            # Report the error only after the stream reaches
                            # EOF: closing now would cancel the inner gateway's
                            # failure metrics and the native provider's
                            # cleanup. Stop parsing; later frames are ignored.
                            saw_done = True
                            continue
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
                if pending_error is not None:
                    terminal = True
                    yield sse_event("error", pending_error)
                    return
                if not saw_payload:
                    terminal = True
                    yield sse_event(
                        "error",
                        {
                            "message": "Провайдер вернул пустой поток.",
                            "code": "upstream_stream_empty",
                        },
                    )
                    return
                if not saw_done and finish_reason is None:
                    terminal = True
                    yield sse_event(
                        "error",
                        {
                            "message": "Провайдер вернул незавершённый поток.",
                            "code": "upstream_stream_incomplete",
                        },
                    )
                    return
                terminal = True
                yield sse_event("done", {"finish_reason": finish_reason or "stop"})
            except TimeoutError:
                event, payload = failure_terminal(
                    log_message="ui test-chat stream timed out",
                    fallback={
                        "message": "Превышено время ожидания ответа провайдера.",
                        "code": "upstream_timeout",
                    },
                )
                if not terminal:
                    terminal = True
                    yield sse_event(event, payload)
            except httpx.TimeoutException:
                event, payload = failure_terminal(
                    log_message="ui test-chat stream timed out",
                    fallback={
                        "message": "Превышено время ожидания ответа провайдера.",
                        "code": "upstream_timeout",
                    },
                )
                if not terminal:
                    terminal = True
                    yield sse_event(event, payload)
            except httpx.HTTPError:
                event, payload = failure_terminal(
                    log_message="ui test-chat stream failed",
                    fallback={
                        "message": "Не удалось получить ответ от шлюза.",
                        "code": "upstream_unavailable",
                    },
                )
                if not terminal:
                    terminal = True
                    yield sse_event(event, payload)
            except Exception:  # noqa: BLE001 - a streaming endpoint must terminate cleanly
                event, payload = failure_terminal(
                    log_message="ui test-chat stream failed",
                    fallback={
                        "message": "Внутренняя ошибка тестового запроса.",
                        "code": "ui_stream_error",
                    },
                )
                if not terminal:
                    terminal = True
                    yield sse_event(event, payload)
        finally:
            self._task = None
            await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        task = self._task
        current = asyncio.current_task()
        if task is not None and task is not current and not task.done():
            task.cancel()

        cleanup = self._cleanup_task
        if cleanup is None:
            cleanup = asyncio.create_task(self._close_resources(), name="ui-test-chat-cleanup")
            self._cleanup_task = cleanup

        loop = asyncio.get_running_loop()
        deadline = loop.time() + TEST_CHAT_CLEANUP_TIMEOUT_SECONDS
        cancelled = False
        try:
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    cleanup.cancel()
                    logger.warning(
                        "ui test-chat cleanup timed out",
                        extra={"event": "ui.test_chat.error", "status": "failed"},
                    )
                    # Let the cancellation reach the cleanup task before returning.
                    await asyncio.sleep(0)
                    raise TimeoutError("ui test-chat cleanup timed out")
                try:
                    # Run cleanup in its own task so a cancellation of the response
                    # task cannot interrupt it between upstream and client close;
                    # the shield still keeps it bounded by the shared deadline.
                    await asyncio.wait_for(asyncio.shield(cleanup), timeout=remaining)
                    break
                except asyncio.CancelledError:
                    cancelled = True
                    if cleanup.done():
                        break
                    continue
                except TimeoutError:
                    cleanup.cancel()
                    logger.warning(
                        "ui test-chat cleanup timed out",
                        extra={"event": "ui.test_chat.error", "status": "failed"},
                    )
                    await asyncio.sleep(0)
                    raise TimeoutError("ui test-chat cleanup timed out") from None
        except (asyncio.CancelledError, TimeoutError):
            # Both are handled above and keep their existing meaning: a timeout
            # leaves the cancelled cleanup task referenced so the next aclose()
            # can surface it, and the caller's cancellation keeps propagating.
            raise
        except BaseException:
            # The cleanup task failed (for example an upstream aclose() raised
            # before the client was closed). Forget it so a repeated aclose()
            # starts a fresh attempt instead of re-raising the stored exception
            # forever. ``cleanup.result()`` below still handles failures that
            # surface after the wait returned normally.
            self._closed = False
            self._cleanup_task = None
            raise

        try:
            cleanup.result()
        except BaseException:
            self._closed = False
            self._cleanup_task = None
            raise
        self._closed = True
        if cancelled:
            raise asyncio.CancelledError

    async def _close_resources(self) -> None:
        first_error: BaseException | None = None
        upstream = self._upstream
        if upstream is not None:
            try:
                await upstream.aclose()
            except BaseException as exc:  # noqa: BLE001 - close the other resource too
                first_error = first_error or exc
                logger.debug("error closing ui test-chat upstream", exc_info=True)
        try:
            await self._client.aclose()
        except BaseException as exc:  # noqa: BLE001 - preserve the first error
            first_error = first_error or exc
            logger.debug("error closing ui test-chat client", exc_info=True)
        if first_error is not None:
            raise first_error


class UITestChatResponse(StreamingResponse):
    """Streaming response that always closes :class:`UITestChatStream`."""

    def __init__(self, stream: UITestChatStream, **kwargs: Any) -> None:
        self._ui_stream = stream
        super().__init__(stream, **kwargs)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._ui_stream.aclose()


def safe_header(response: httpx.Response, name: str) -> str | None:
    value = response.headers.get(name)
    if value is None:
        return None
    cleaned = "".join(ch for ch in value if ch.isascii() and (ch.isalnum() or ch in "._:-/"))
    return cleaned[:200] or None


def _chat_reused(response: httpx.Response) -> bool | None:
    """Read the gateway sticky-chat flag; anything but ``true``/``false`` is null."""
    value = response.headers.get("x-freeproxy-chat-reused")
    if value == "true":
        return True
    if value == "false":
        return False
    return None


__all__ = [
    "TEST_CHAT_CLEANUP_TIMEOUT_SECONDS",
    "TEST_CHAT_MAX_TOKENS_CAP",
    "TEST_CHAT_TOTAL_TIMEOUT_SECONDS",
    "UITestChatResponse",
    "UITestChatStream",
    "safe_header",
    "sse_event",
    "sse_response_headers",
    "test_chat_max_tokens",
]
