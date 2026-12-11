from __future__ import annotations

import asyncio
from collections.abc import Callable

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..config import Settings

_JSON_METHODS = frozenset({"POST", "PUT", "PATCH"})
_LIMITED_PREFIXES = ("/admin", "/ui/api")
_MAX_CHUNKS = 10_000
# The Playground sends the whole chat history, and the route's character
# budget (256 000 symbols) can exceed the default 512 KiB control limit once
# the history is CJK/emoji (3-4 UTF-8 bytes per symbol). This route therefore
# gets its own body budget so a long history ends in the route's
# ``422 messages_too_long`` instead of an early ``413 payload_too_large``.
# Every other UI/admin JSON route keeps the control limit, and the override is
# still capped by ``FP_MAX_BODY_BYTES``.
_ROUTE_BODY_LIMITS = {"/ui/api/test-chat": 4 * 1024 * 1024}

_PAYLOAD_TOO_LARGE = {
    "error": {
        "message": "Request body too large",
        "type": "invalid_request_error",
        "code": "payload_too_large",
        "param": None,
    }
}
_REQUEST_TIMEOUT = {
    "error": {
        "message": "Timed out while reading the request body",
        "type": "invalid_request_error",
        "code": "request_timeout",
        "param": None,
    }
}


class _BodyTooLarge(Exception):
    pass


class _BodyTimeout(Exception):
    pass


class _BodyDisconnected(Exception):
    pass


def _path_is_limited(path: str) -> bool:
    return any(path == prefix or path.startswith(f"{prefix}/") for prefix in _LIMITED_PREFIXES)


def _body_limit(path: str, settings: Settings) -> int:
    """Return the JSON body budget for ``path`` in bytes.

    A route-specific override may raise the control limit (the Playground
    history), but never above ``FP_MAX_BODY_BYTES``.
    """
    override = _ROUTE_BODY_LIMITS.get(path)
    if override is not None:
        return min(override, settings.max_body_bytes)
    return min(settings.control_max_body_bytes, settings.max_body_bytes)


def _content_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers", []):
        if name.lower() != b"content-length":
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    return None


async def _read_body(receive: Receive, limit: int, timeout_seconds: float) -> bytes:
    body = bytearray()
    chunks = 0
    try:
        async with asyncio.timeout(timeout_seconds):
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    raise _BodyDisconnected
                if message["type"] != "http.request":
                    continue
                chunks += 1
                chunk = message.get("body", b"")
                if len(body) + len(chunk) > limit or chunks > _MAX_CHUNKS:
                    raise _BodyTooLarge
                body.extend(chunk)
                if not message.get("more_body", False):
                    return bytes(body)
    except TimeoutError:
        raise _BodyTimeout from None


def connection_close_headers(scope: Scope) -> dict[str, str]:
    """Close HTTP/1.x after an early body-limit error.

    HTTP/2 forbids the ``Connection`` header; h2 is terminated by the reverse
    proxy/edge, which must close or reset the stream itself.
    """
    if scope.get("http_version") == "2":
        return {}
    return {"Connection": "close"}


async def _send_json(send: Send, scope: Scope, status_code: int, payload: dict) -> None:
    response = JSONResponse(
        status_code=status_code,
        content=payload,
        headers=connection_close_headers(scope),
    )
    await response({"type": "http"}, _empty_receive, send)


async def _empty_receive() -> Message:
    return {"type": "http.disconnect"}


class BodyLimitMiddleware:
    """Bound JSON request bodies before FastAPI parses Pydantic models.

    ``require_csrf``/``require_authenticated`` run after FastAPI has read the
    request body, so an unauthenticated caller could make the worker buffer an
    arbitrarily large JSON document first. ``/v1`` keeps using
    ``read_limited_body``; this guard is only for the UI and admin JSON APIs.
    """

    def __init__(self, app: ASGIApp, *, settings_getter: Callable[[], Settings]) -> None:
        self.app = app
        self._settings_getter = settings_getter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope.get("method") not in _JSON_METHODS
            or not _path_is_limited(scope.get("path", ""))
        ):
            await self.app(scope, receive, send)
            return

        settings = self._settings_getter()
        limit = _body_limit(scope.get("path", ""), settings)
        declared = _content_length(scope)
        if declared is not None and declared > limit:
            await _send_json(send, scope, 413, _PAYLOAD_TOO_LARGE)
            return

        try:
            body = await _read_body(
                receive,
                limit,
                settings.body_read_timeout_seconds,
            )
        except _BodyTooLarge:
            await _send_json(send, scope, 413, _PAYLOAD_TOO_LARGE)
            return
        except _BodyTimeout:
            await _send_json(send, scope, 408, _REQUEST_TIMEOUT)
            return
        except _BodyDisconnected:
            return

        sent = False

        async def replay_receive() -> Message:
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay_receive, send)


__all__ = ["BodyLimitMiddleware", "connection_close_headers"]
