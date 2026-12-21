"""OpenAI Responses API compatibility router (``POST /v1/responses``).

This is a stateless bridge over the existing chat completions stack: the
request is translated to a chat payload, forwarded through
:meth:`ProxyService.forward_translated` (which keeps auth, rate limits,
routing, retries and streaming cleanup intact) and the upstream chat
response/stream is translated back to the Responses API shape.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from ..chat_sessions import allows_sticky_chat
from ..errors import InvalidRequest
from ..rate_limit import ClientLimitResult
from ..services import responses as adapter
from ..services.proxy import validate_chat_payload
from .dependencies import (
    ClientIdentity,
    authenticate,
    enforce_client_concurrency,
    enforce_client_limits,
)
from .utils import parse_json_object, read_limited_body

router = APIRouter()

_ERROR_RESPONSES = {
    400: {"description": "Invalid request"},
    401: {"description": "Invalid or missing API key"},
    404: {"description": "Unknown model or provider"},
    408: {"description": "Request body read timeout"},
    413: {"description": "Request body too large"},
    429: {"description": "Client or provider rate limit"},
    500: {"description": "Internal error"},
    502: {"description": "Invalid upstream response"},
    503: {"description": "Provider unavailable or busy"},
}

_RESPONSES_REQUEST_SCHEMA = {
    "type": "object",
    "required": ["model", "input"],
    "properties": {
        "model": {
            "type": "string",
            "description": "Alias such as auto/coding, or a namespaced ID such as glm/glm-4.7",
        },
        "input": {
            "description": "A string or an array of Responses input items",
            "oneOf": [
                {"type": "string"},
                {"type": "array", "items": {"type": "object"}},
            ],
        },
        "instructions": {"type": "string"},
        "stream": {"type": "boolean", "default": False},
        "max_output_tokens": {"type": "integer", "minimum": 1},
        "temperature": {"type": "number"},
        "top_p": {"type": "number"},
        "tools": {"type": "array", "items": {"type": "object"}},
        "tool_choice": {},
        "text": {"type": "object"},
        "store": {"type": "boolean", "default": False},
        "include": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Advisory include values; encrypted reasoning is accepted and ignored",
        },
    },
    "additionalProperties": True,
}


def _translate_json(
    chat: dict[str, Any], requested_model: str, custom_tools: frozenset[str]
) -> dict[str, Any]:
    return adapter.chat_to_response(chat, requested_model, custom_tools=custom_tools)


def _make_stream_translator(requested_model: str, custom_tools: frozenset[str]):
    async def translate(source: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        converter = adapter.ResponsesStreamConverter(
            requested_model=requested_model,
            custom_tools=custom_tools,
        )
        for event in converter.created_events():
            yield adapter.sse_bytes(event)
        async for chunk in source:
            if converter.failed:
                # Drain the rest of the upstream stream without translating:
                # the proxy stream wrapper records provider errors and breaker
                # state only after it reaches EOF, and its synthetic error
                # frame must not emit a second Responses error pair.
                continue
            for event in converter.feed(chunk):
                yield adapter.sse_bytes(event)
        if converter.failed:
            return
        for event in converter.finish():
            yield adapter.sse_bytes(event)

    return translate


@router.post(
    "/v1/responses",
    response_model=None,
    tags=["OpenAI compatible"],
    summary="Create a model response",
    responses=_ERROR_RESPONSES,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": _RESPONSES_REQUEST_SCHEMA}},
        }
    },
)
@router.post(
    "/responses",
    response_model=None,
    include_in_schema=False,
    responses=_ERROR_RESPONSES,
)
async def create_response(
    request: Request,
    _identity: Annotated[ClientIdentity, Depends(authenticate)],
    # Same admission order as chat: concurrency before quota consumption.
    _concurrency: Annotated[None, Depends(enforce_client_concurrency)],
    limits: Annotated[ClientLimitResult, Depends(enforce_client_limits)],
) -> Response:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise InvalidRequest("Content-Type must be application/json")

    settings = request.app.state.settings
    raw = await read_limited_body(
        request,
        settings.max_body_bytes,
        timeout_seconds=settings.body_read_timeout_seconds,
    )
    payload = parse_json_object(raw)

    chat_payload = adapter.responses_to_chat_payload(payload, settings)
    _apply_instructions(payload, chat_payload)
    validate_chat_payload(chat_payload, settings)

    requested_model = str(chat_payload.get("model") or settings.default_alias)
    custom_tools = frozenset(adapter.custom_tool_names(payload))
    request_id = getattr(request.state, "request_id", "")

    return await request.app.state.proxy.forward_translated(
        request,
        chat_payload,
        identity_id=_identity.id,
        limits=limits,
        request_id=request_id,
        transform_response=lambda chat: _translate_json(chat, requested_model, custom_tools),
        transform_stream=_make_stream_translator(requested_model, custom_tools),
        allow_chat_reuse=allows_sticky_chat(_identity.anonymous, request.headers),
    )


def _apply_instructions(payload: dict[str, Any], chat_payload: dict[str, Any]) -> None:
    """Prepend top-level ``instructions`` as a system message (Codex uses it)."""
    instructions = payload.get("instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        return
    messages = chat_payload.setdefault("messages", [])
    # Insert after an existing leading system/developer message, else at the front.
    insert_at = 0
    if (
        messages
        and isinstance(messages[0], dict)
        and messages[0].get("role")
        in {
            "system",
            "developer",
        }
    ):
        existing = messages[0].get("content")
        if isinstance(existing, str) and existing:
            messages[0] = {
                "role": "system",
                "content": f"{instructions}\n\n{existing}",
            }
            return
        insert_at = 1
    messages.insert(insert_at, {"role": "system", "content": instructions})


__all__ = ["router"]
