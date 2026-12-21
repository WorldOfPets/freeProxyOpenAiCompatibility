from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from ..chat_sessions import (
    ChatSessionLease,
    ChatSessionRegistry,
    derive_conversation_key,
    explicit_session_value,
)
from ..config import ProviderConfig, Settings, is_safe_model_id
from ..egress import host_matches_allowlist
from ..errors import (
    MODEL_NOT_FOUND_HINT,
    PROVIDER_NOT_FOUND_HINT,
    ChatBusy,
    EgressDestinationDenied,
    GatewayBusy,
    InvalidRequest,
    ProviderBusy,
    ProviderUnavailable,
    RateLimitExceeded,
    UpstreamError,
    VerificationParkedLimit,
    VerificationRequired,
)
from ..metrics import Metrics
from ..providers.base import ProviderRuntime, ProviderSlot
from ..providers.http import ProviderHTTP
from ..rate_limit import ClientLimitResult
from ..verification.broker import VerificationBroker, WaitOutcome
from ..verification.detector import VerificationSignal, classify_error
from ..verification.instructions import (
    instruction_for,
    provider_not_configured_hint,
    provider_not_configured_instruction,
)
from ..verification.models import VerificationAction, VerificationReason
from .routing import ModelRouter, ModelTarget

if TYPE_CHECKING:
    from ..egress import ProxyPool

logger = logging.getLogger("freeproxy.proxy")
stream_logger = logging.getLogger("freeproxy.stream")
_MAX_ERROR_BODY_BYTES = 64 * 1024
_MODEL_MISMATCH_CODES = frozenset({"model_not_found", "invalid_model"})
_SSE_MEDIA_TYPE = "text/event-stream"
# Inline 2xx errors must be handled like the equivalent non-2xx response. Only
# codes with an unambiguous HTTP class are mapped; everything else is treated
# as a protocol/upstream failure (502) so the alias may fall back.
_INLINE_ERROR_STATUS = {
    "bad_request": 400,
    "invalid_request_error": 400,
    "invalid_model": 404,
    "model_not_found": 404,
    "authentication_error": 401,
    "auth_required": 401,
    "invalid_api_key": 401,
    "unauthorized": 401,
    "upstream_auth_error": 401,
    "captcha_failed": 403,
    "captcha_required": 403,
    "egress_destination_denied": 403,
    "forbidden": 403,
    "permission_error": 403,
    "upstream_waf_blocked": 403,
    "waf_challenge": 403,
    "insufficient_quota": 429,
    "rate_limit_error": 429,
    "rate_limit_exceeded": 429,
    "rate_limited": 429,
    "upstream_rate_limited": 429,
    "too_many_requests": 429,
    "malformed_tool_call": 400,
}


class _InlineUpstreamFailure(Exception):
    """A nominal 2xx upstream body that is really an error or protocol failure."""

    def __init__(self, status_code: int, raw: bytes, *, detail: str | None = None) -> None:
        super().__init__(detail or f"HTTP {status_code}")
        self.status_code = status_code
        self.raw = raw
        self.detail = detail or f"HTTP {status_code}"


class _InlineProtocolFailure(_InlineUpstreamFailure):
    """A 2xx body that cannot be decoded; fall back, then surface 502.

    ``_forward`` records the failure and tries the next alias target. On the
    last target it raises the original client-facing :class:`UpstreamError`,
    preserving the non-stream 502 contract. A body carrying a verification
    marker is classified as a verification signal before this guard runs, so
    it surfaces 503 ``verification_required`` instead.
    """

    def __init__(
        self,
        raw: bytes,
        *,
        detail: str,
        client_code: str,
        client_message: str,
    ) -> None:
        super().__init__(502, raw, detail=detail)
        self.client_code = client_code
        self.client_message = client_message


def _is_sse_content_type(value: str) -> bool:
    return value.split(";", 1)[0].strip().lower() == _SSE_MEDIA_TYPE


_STATELESS_HEADER = "x-freeproxy-stateless"
_STATELESS_TRUE_VALUES = frozenset({"1", "true"})


def _is_stateless_request(headers: Any) -> bool:
    """True when the client asked for a stateless request via header.

    Handles Starlette/httpx headers and plain mappings case-insensitively.
    """
    value: Any = None
    getter = getattr(headers, "get", None)
    if callable(getter):
        value = getter(_STATELESS_HEADER)
        if value is None:
            items = getattr(headers, "items", None)
            if callable(items):
                for key, candidate in items():
                    if isinstance(key, str) and key.lower() == _STATELESS_HEADER:
                        value = candidate
                        break
    if not isinstance(value, str):
        return False
    return value.strip().lower() in _STATELESS_TRUE_VALUES


class _StrictJSONError(ValueError):
    """Upstream JSON contains a value ``JSONResponse`` cannot render safely."""


def _reject_json_constant(value: str) -> Any:
    raise _StrictJSONError(f"unsupported JSON constant {value}")


def _strict_json_loads(raw: bytes) -> Any:
    """Parse upstream JSON, rejecting values that break response rendering.

    ``NaN``/``Infinity`` constants, overflowing floats such as ``1e400`` and
    strings (keys included) carrying lone UTF-16 surrogates all decode in
    stdlib ``json`` but fail later in ``JSONResponse`` (``allow_nan=False`` /
    UTF-8 encoding). Rejecting them here keeps the failure on the protocol
    fallback path. Arbitrary-precision integers are preserved.
    """
    value = json.loads(raw, parse_constant=_reject_json_constant)
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                raise _StrictJSONError("string is not valid UTF-8") from None
        elif isinstance(item, float):
            if not math.isfinite(item):
                raise _StrictJSONError("non-finite number")
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            for key, child in item.items():
                stack.append(key)
                stack.append(child)
    return value


def _has_completion_body(payload: dict[str, Any]) -> bool:
    """True when a 2xx payload carries at least one chat/responses result."""
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        return True
    output = payload.get("output")
    if isinstance(output, list) and output:
        return True
    return isinstance(output, str) and bool(output)


def _payload_from_bytes(raw: bytes) -> dict[str, Any] | None:
    try:
        payload = json.loads(raw[:_MAX_ERROR_BODY_BYTES])
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


def _inline_error_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Return the error object for an inline 2xx error, or ``None``.

    Handles the OpenAI ``{"error": {...}}`` envelope plus the flat error shape
    that ``_error_facts_from_body`` understands (top-level ``code``/
    ``verification_*`` without a completion body).
    """
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        return None
    output = payload.get("output")
    if isinstance(output, list) and output:
        return None
    if isinstance(output, str) and output:
        return None

    error = payload.get("error")
    if isinstance(error, dict) and error:
        return error
    if isinstance(error, str) and error.strip():
        return {"message": error.strip()}
    if any(payload.get(key) for key in ("code", "verification_reason", "verification_action")):
        return payload
    return None


def _inline_error_code(error: dict[str, Any]) -> str | None:
    key = str(error.get("code") or error.get("type") or "").strip().lower()
    return key or None


def _inline_error_status(error: dict[str, Any]) -> int:
    return _INLINE_ERROR_STATUS.get(_inline_error_code(error) or "", 502)


def _stream_terminal_frame(obj: dict[str, Any]) -> bool:
    if obj.get("error"):
        return False
    choices = obj.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if isinstance(choice, dict) and choice.get("finish_reason"):
                return True
    # Responses-style providers may terminate with an explicit event.
    return obj.get("type") == "response.completed"


def _scan_sse_line(
    line: bytes, *, event_name: str = ""
) -> tuple[bool, bool, int | None, str | None]:
    """Return ``(has_data, is_terminal, error_status, error_code)`` for one SSE line."""
    stripped = line.strip()
    if not stripped.startswith(b"data:"):
        return False, False, None, None
    data = stripped[len(b"data:") :].strip()
    if not data:
        return False, False, None, None
    if data == b"[DONE]":
        return False, True, None, None
    try:
        obj = json.loads(data)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        return False, False, None, None
    if not isinstance(obj, dict):
        return False, False, None, None
    error = obj.get("error")
    if isinstance(error, dict) and error:
        return True, False, _inline_error_status(error), _inline_error_code(error)
    if error and not isinstance(error, dict):
        return True, False, 502, None
    if event_name == "error" and "choices" not in obj:
        # Flat ``event: error`` frames carry the error fields at top level.
        error_code = _inline_error_code(obj)
        if error_code in {None, "error"}:
            error_code = "upstream_error"
        return True, False, _inline_error_status(obj), error_code
    return True, _stream_terminal_frame(obj), None, None


class ProxyStreamingResponse(StreamingResponse):
    """Streaming response that always releases provider and gateway slots."""

    def __init__(
        self,
        content: AsyncIterator[bytes],
        *,
        upstream: httpx.Response,
        slot: ProviderSlot,
        release_global: Callable[[], None],
        release_chat: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(content, **kwargs)
        self._upstream = upstream
        self._slot = slot
        self._release_global = release_global
        self._release_chat = release_chat
        self._cleaned = False

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            if not self._cleaned:
                self._cleaned = True
                self._slot.release()
                self._release_global()
                try:
                    await self._upstream.aclose()
                except (Exception, asyncio.CancelledError):
                    # Cleanup must not mask the response outcome, but a
                    # cancellation while closing the upstream must not skip
                    # the conversation lease below.
                    stream_logger.debug("error closing upstream stream", exc_info=True)
                finally:
                    if self._release_chat is not None:
                        try:
                            # Release the conversation lease last: the upstream
                            # turn is over only after its response is closed.
                            # The release is synchronous and idempotent so a
                            # cancelled cleanup still frees the lease.
                            self._release_chat()
                        except Exception:
                            stream_logger.debug("error releasing chat lease", exc_info=True)


def _error_code_from_body(raw: bytes) -> str | None:
    """Safely extract ``error.code`` from a bounded upstream JSON error body."""
    return _error_facts_from_body(raw)[0]


_BROWSER_UNAVAILABLE_CODE = "browser_unavailable"
_BROWSER_UNAVAILABLE_FALLBACK_MESSAGE = (
    "Qwen browser could not start. Run `uv run playwright install chromium` "
    "(or install Google Chrome and set FP_AUTH_BROWSER_CHANNEL / "
    "FP_AUTH_CHROME_PATH; profile directory: FP_AUTH_BROWSER_DIR)."
)


def _error_facts_from_body(
    raw: bytes,
) -> tuple[str | None, str | None, str | None, bool | None, str]:
    """Extract verification facts from a bounded upstream JSON error body.

    Returns ``(code, reason, action, retryable, text)``. The text is only used
    for conservative challenge-marker heuristics, never for prompt content.
    """
    if not raw:
        return None, None, None, None, ""
    text = raw[:_MAX_ERROR_BODY_BYTES].decode("utf-8", "replace")
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        return None, None, None, None, text
    if not isinstance(payload, dict):
        return None, None, None, None, text
    error = payload.get("error")
    source = error if isinstance(error, dict) else payload
    code = source.get("code")
    reason = source.get("verification_reason")
    action = source.get("verification_action")
    retryable = source.get("verification_retryable")
    return (
        code.strip() if isinstance(code, str) and code.strip() else None,
        reason.strip() if isinstance(reason, str) and reason.strip() else None,
        action.strip() if isinstance(action, str) and action.strip() else None,
        retryable if isinstance(retryable, bool) else None,
        text,
    )


def _extract_text(content: Any, limit: int = 4000) -> str:
    if isinstance(content, str):
        return content[:limit]
    if isinstance(content, list):
        parts: list[str] = []
        total = 0
        for index, part in enumerate(content):
            if index >= 1000 or total >= limit:
                break
            text = part.get("text") if isinstance(part, dict) else part
            if not isinstance(text, str) or not text:
                continue
            taken = text[: limit - total]
            parts.append(taken)
            total += len(taken)
        return "".join(parts)[:limit]
    return ""


_IMAGE_PART_TYPES = frozenset({"image_url", "input_image", "image"})
_REWRITE_MAX_DEPTH = 32
_REWRITE_MAX_NODES = 20_000


def payload_has_image(payload: dict[str, Any]) -> bool:
    """Return True when any message carries an image part.

    Every message and every content part is inspected. The request body is
    already size-bounded, so a full scan is safe and a large text-only chat is
    never misclassified as an image request.
    """
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return False
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            part_type = part.get("type")
            if isinstance(part_type, str) and part_type in _IMAGE_PART_TYPES:
                return True
            if "image_url" in part:
                return True
    return False


def _rewrite_model_in_value(
    value: Any,
    upstream_model: str,
    public_model: str,
    *,
    folder_id: str = "",
    api_key: str = "",
    depth: int = 0,
    budget: list[int] | None = None,
) -> Any:
    """Replace the upstream model string and folder ID inside a bounded JSON value.

    Both keys and values are rewritten. Very deep or very large payloads are
    returned partly unchanged once the budget is exhausted; the response is
    never corrupted. A key collision keeps the already-public key and skips the
    transformed key instead of silently overwriting data.
    """
    if budget is None:
        budget = [_REWRITE_MAX_NODES]
    if budget[0] <= 0 or depth > _REWRITE_MAX_DEPTH:
        return value
    budget[0] -= 1
    if isinstance(value, str):
        if upstream_model:
            value = value.replace(upstream_model, public_model)
        if folder_id:
            value = value.replace(folder_id, "[folder]")
            # A truncated/malformed URI can lose the exact model suffix but
            # still expose the scheme and folder. Keep only the redacted marker.
            value = value.replace("gpt://", "[upstream]/")
        if api_key:
            value = value.replace(api_key, "[api-key]")
        return value
    if isinstance(value, list):
        return [
            _rewrite_model_in_value(
                item,
                upstream_model,
                public_model,
                folder_id=folder_id,
                api_key=api_key,
                depth=depth + 1,
                budget=budget,
            )
            for item in value
        ]
    if isinstance(value, dict):
        rewritten: dict[Any, Any] = {}
        public_keys: set[Any] = set()
        for key, item in value.items():
            new_key = _rewrite_model_in_value(
                key,
                upstream_model,
                public_model,
                folder_id=folder_id,
                api_key=api_key,
                depth=depth + 1,
                budget=budget,
            )
            if new_key in rewritten:
                if new_key == key:
                    # The original public key wins over an earlier rewritten
                    # upstream key with the same name.
                    rewritten[new_key] = _rewrite_model_in_value(
                        item,
                        upstream_model,
                        public_model,
                        folder_id=folder_id,
                        api_key=api_key,
                        depth=depth + 1,
                        budget=budget,
                    )
                    public_keys.add(new_key)
                elif new_key in public_keys:
                    logger.warning("response rewrite key collision; keeping the public key")
                else:
                    logger.warning(
                        "response rewrite key collision; keeping the first rewritten key"
                    )
                continue
            rewritten[new_key] = _rewrite_model_in_value(
                item,
                upstream_model,
                public_model,
                folder_id=folder_id,
                api_key=api_key,
                depth=depth + 1,
                budget=budget,
            )
            if new_key == key:
                public_keys.add(new_key)
        return rewritten
    return value


def _holdback_length(buffer: bytes, patterns: list[bytes]) -> int:
    """Longest suffix of ``buffer`` that is a prefix of any pattern."""
    keep = 0
    for pattern in patterns:
        for length in range(min(len(pattern) - 1, len(buffer)), keep, -1):
            if pattern.startswith(buffer[-length:]):
                keep = length
                break
    return keep


async def _replace_stream_patterns(
    source: AsyncIterator[bytes],
    replacements: list[tuple[bytes, bytes]],
) -> AsyncIterator[bytes]:
    """Stream-replace several byte patterns, including split matches."""
    patterns = [old for old, _ in replacements if old]
    if not patterns:
        async for chunk in source:
            yield chunk
        return
    buffer = b""
    async for chunk in source:
        buffer += chunk
        output = bytearray()
        while True:
            best_index = -1
            best_old = b""
            best_new = b""
            for old, new in replacements:
                if not old:
                    continue
                index = buffer.find(old)
                if index < 0:
                    continue
                if (
                    best_index < 0
                    or index < best_index
                    or (index == best_index and len(old) > len(best_old))
                ):
                    best_index, best_old, best_new = index, old, new
            if best_index < 0:
                break
            deferred = False
            if best_old:
                remainder = buffer[best_index:]
                for old, _new in replacements:
                    if (
                        len(old) > len(best_old)
                        and old.startswith(best_old)
                        and best_index + len(old) > len(buffer)
                        and old.startswith(remainder)
                    ):
                        # A shorter prefix may be the start of a model URI that
                        # is split across chunks. Defer only when the entire
                        # remainder is still a prefix of the longer pattern;
                        # otherwise replace the short pattern now.
                        deferred = True
                        break
            if deferred:
                break
            output += buffer[:best_index] + best_new
            buffer = buffer[best_index + len(best_old) :]
        keep = _holdback_length(buffer, patterns)
        if keep:
            output += buffer[:-keep]
            buffer = buffer[-keep:]
        else:
            output += buffer
            buffer = b""
        if output:
            yield bytes(output)
    for old, new in replacements:
        if old:
            buffer = buffer.replace(old, new)
    if buffer:
        yield buffer


async def _rewrite_stream_model(
    source: AsyncIterator[bytes],
    upstream_model: str,
    public_model: str,
    folder_id: str = "",
    api_key: str = "",
) -> AsyncIterator[bytes]:
    """Replace the upstream model string, folder ID and API key in a stream.

    Applied after ``_stream_body`` so SSE framing, ``[DONE]`` and terminal
    detection are unchanged. Model strings are ASCII; exact folder/key values
    are byte patterns too. JSON may escape slashes
    (``gpt:\\/\\/folder\\/model``), so that form is replaced as well.
    """
    replacements: list[tuple[bytes, bytes]] = []
    if upstream_model:
        old = upstream_model.encode("utf-8")
        replacements.append((old, public_model.encode("utf-8")))
        escaped_old = upstream_model.replace("/", "\\/").encode("utf-8")
        if escaped_old != old:
            replacements.append((escaped_old, public_model.encode("utf-8")))
    if folder_id:
        replacements.append((folder_id.encode("utf-8"), b"[folder]"))
        replacements.append((b"gpt://", b"[upstream]/"))
        replacements.append((b"gpt:\\/\\/", b"[upstream]/"))
    if api_key:
        replacements.append((api_key.encode("utf-8"), b"[api-key]"))
    if not replacements:
        async for chunk in source:
            yield chunk
        return
    async for chunk in _replace_stream_patterns(source, replacements):
        yield chunk


def derive_session_id(
    client_id: str,
    payload: dict[str, Any],
    inbound_headers: Any,
    requested_model: str,
) -> str:
    safe = explicit_session_value(inbound_headers)
    if safe:
        digest = hashlib.sha256(f"{client_id}|explicit|{safe}".encode()).hexdigest()
        return "fp-" + digest[:32]

    first_user = ""
    for message in payload.get("messages", []):
        if isinstance(message, dict) and message.get("role") == "user":
            first_user = _extract_text(message.get("content"))
            break
    basis = f"{client_id}|{requested_model}|{first_user}".encode()
    return "fp-" + hashlib.sha256(basis).hexdigest()[:32]


DEMO_MAX_PROMPT_CHARS = 12000
DEMO_MAX_MESSAGE_CHARS = 2000


def trim_demo_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep a public no-auth request inside Pollinations' prompt limit.

    Heavy OpenCode agents send tool schemas and long system prompts. The free
    Classic endpoint rejects those with ``413`` before generation, so the demo
    route strips tool metadata and keeps only recent plain-text messages.
    """
    result = dict(payload)
    for key in ("tools", "tool_choice", "functions", "function_call"):
        result.pop(key, None)

    messages: list[dict[str, str]] = []
    for message in payload.get("messages", []):
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "")
        if role not in {"system", "developer", "user", "assistant"}:
            continue
        text = _extract_text(message.get("content"))
        if not text:
            continue
        messages.append({"role": role, "content": text[:DEMO_MAX_MESSAGE_CHARS]})

    selected: list[dict[str, str]] = []
    total = 0
    for message in reversed(messages):
        length = len(message["content"])
        if total + length > DEMO_MAX_PROMPT_CHARS:
            if selected:
                break
            message = {
                "role": message["role"],
                "content": message["content"][:DEMO_MAX_PROMPT_CHARS],
            }
            length = len(message["content"])
        selected.append(message)
        total += length
    selected.reverse()

    if not any(message["role"] == "user" for message in selected):
        last_user = next((m for m in reversed(messages) if m["role"] == "user"), None)
        if last_user is not None:
            selected = [last_user]

    result["messages"] = selected or [
        {"role": "user", "content": "Привет!"[:DEMO_MAX_PROMPT_CHARS]}
    ]
    requested_max = result.get("max_tokens")
    result["max_tokens"] = (
        min(int(requested_max), 1024)
        if isinstance(requested_max, int) and not isinstance(requested_max, bool)
        else 1024
    )
    result.pop("max_completion_tokens", None)
    return result


def validate_chat_payload(payload: Any, settings: Settings) -> None:
    if not isinstance(payload, dict):
        raise InvalidRequest("Request body must be a JSON object")

    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise InvalidRequest("'messages' must be a non-empty array")
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            raise InvalidRequest(f"messages[{index}] must be an object")
        role = message.get("role")
        if not isinstance(role, str) or not role:
            raise InvalidRequest(f"messages[{index}].role must be a non-empty string")
        if "content" not in message and "tool_calls" not in message:
            raise InvalidRequest(f"messages[{index}] must contain content or tool_calls")

    model = payload.get("model")
    if model is not None:
        if not isinstance(model, str) or not model.strip():
            raise InvalidRequest("'model' must be a non-empty string")
        model = model.strip()
        payload["model"] = model
        if not is_safe_model_id(model):
            raise InvalidRequest("'model' must be a safe ASCII model ID without '://'")

    stream = payload.get("stream", False)
    if not isinstance(stream, bool):
        raise InvalidRequest("'stream' must be a boolean")

    for field in ("max_tokens", "max_completion_tokens"):
        value = payload.get(field)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise InvalidRequest(f"'{field}' must be a positive integer")
        if value > settings.max_output_tokens:
            raise InvalidRequest(
                f"'{field}' exceeds the gateway limit of {settings.max_output_tokens} tokens",
                code="max_tokens_too_large",
            )

    tools = payload.get("tools")
    if tools is not None and not isinstance(tools, list):
        raise InvalidRequest("'tools' must be an array")


class ProxyService:
    def __init__(
        self,
        settings: Settings,
        router: ModelRouter,
        runtimes: dict[str, ProviderRuntime],
        metrics: Metrics,
        *,
        global_max_concurrency: int | None = None,
        verification: VerificationBroker | None = None,
        egress_pool: ProxyPool | None = None,
        chat_sessions: ChatSessionRegistry | None = None,
    ) -> None:
        self.settings = settings
        self.router = router
        self.runtimes = runtimes
        self.metrics = metrics
        self.verification = verification
        self.chat_sessions = chat_sessions
        # Used only to reject a denied chat destination before a provider slot
        # and its rate limits are consumed. The proxy transport remains the
        # authoritative enforcement point.
        self._egress_pool = egress_pool
        self._global_semaphore = asyncio.Semaphore(
            global_max_concurrency or settings.global_max_concurrency
        )
        self._global_max_concurrency = global_max_concurrency or settings.global_max_concurrency
        self._desired_global_max_concurrency = self._global_max_concurrency
        self._global_active = 0
        self._global_queued = 0
        # Requests currently parked in a HITL verification hold, per client.
        # The holds keep request bodies in memory, so they are capped.
        self._parked_by_client: dict[str, int] = {}

    def _apply_max_tokens(self, payload: dict[str, Any], config: ProviderConfig) -> None:
        """Convert the token field and apply the gateway default when allowed.

        Field conversion follows ``max_tokens_field`` even when
        ``inject_max_tokens`` is false; the flag only controls substituting
        ``default_max_tokens``. Providers such as Yandex AI Studio only accept
        ``max_completion_tokens``. An explicit client value in that field is
        never overwritten; a lone ``max_tokens`` is moved over.
        """
        field = config.max_tokens_field
        if field == "max_completion_tokens":
            if "max_tokens" in payload:
                if (
                    payload.get("max_completion_tokens") is None
                    and payload.get("max_tokens") is not None
                ):
                    payload["max_completion_tokens"] = payload["max_tokens"]
                payload.pop("max_tokens", None)
            if config.inject_max_tokens and payload.get("max_completion_tokens") is None:
                payload["max_completion_tokens"] = self.settings.default_max_tokens
            return
        if (
            config.inject_max_tokens
            and "max_tokens" not in payload
            and "max_completion_tokens" not in payload
        ):
            payload["max_tokens"] = self.settings.default_max_tokens

    @property
    def global_max_concurrency(self) -> int:
        return self._global_max_concurrency

    @property
    def pending_global_concurrency(self) -> bool:
        return self._desired_global_max_concurrency != self._global_max_concurrency

    async def _acquire_global(self) -> None:
        """Acquire one global permit and keep the bookkeeping in one place."""
        self._global_queued += 1
        try:
            await asyncio.wait_for(
                self._global_semaphore.acquire(),
                timeout=self.settings.global_queue_timeout_seconds,
            )
        except TimeoutError:
            raise GatewayBusy() from None
        finally:
            self._global_queued = max(0, self._global_queued - 1)
        self._global_active += 1

    def _release_global(self) -> None:
        self._global_active = max(0, self._global_active - 1)
        self._global_semaphore.release()
        self._apply_pending_global_concurrency()

    def _release_parked_client(self, identity_id: str) -> None:
        remaining = self._parked_by_client.get(identity_id, 0) - 1
        if remaining > 0:
            self._parked_by_client[identity_id] = remaining
        else:
            self._parked_by_client.pop(identity_id, None)

    def _apply_pending_global_concurrency(self) -> None:
        desired = self._desired_global_max_concurrency
        if desired == self._global_max_concurrency:
            return
        if self._global_active or self._global_queued:
            return
        self._global_max_concurrency = desired
        self._global_semaphore = asyncio.Semaphore(desired)

    def apply_global_max_concurrency(self, value: int) -> bool:
        """Apply a new global concurrency live; False means it is pending."""
        value = max(1, value)
        self._desired_global_max_concurrency = value
        if value == self._global_max_concurrency:
            return True
        if self._global_active or self._global_queued:
            return False
        self._global_max_concurrency = value
        self._global_semaphore = asyncio.Semaphore(value)
        return True

    @staticmethod
    def _client_concurrency_lease(request: Request) -> Any:
        state = getattr(request, "state", None)
        return getattr(state, "client_concurrency_lease", None) if state is not None else None

    def _release_client_concurrency(self, request: Request) -> None:
        lease = self._client_concurrency_lease(request)
        if lease is not None:
            lease.release()

    def _reacquire_client_concurrency(self, request: Request) -> None:
        lease = self._client_concurrency_lease(request)
        if lease is None:
            return
        try:
            lease.acquire()
        except RateLimitExceeded:
            self.metrics.record_client_rate_limit()
            raise

    def _egress_denied_host(self, runtime: ProviderRuntime) -> str | None:
        """Return the chat host when policy forbids proxying it, else ``None``.

        Checked before the provider slot is acquired so a policy denial does
        not consume provider rate limits or count as an upstream attempt.
        Native providers contact their real hosts inside the native app, so
        there the proxy transport raises the denial and the native error is
        handled after the response.
        """
        pool = self._egress_pool
        config = runtime.config
        if (
            pool is None
            or not pool.enabled
            or config.native is not None
            or not config.egress_proxy
            or config.egress_allow_hosts is None
        ):
            return None
        host = urlsplit(config.chat_url).hostname
        if host is None or host_matches_allowlist(host, config.egress_allow_hosts):
            return None
        return host

    async def chat(
        self,
        request: Request,
        payload: dict[str, Any],
        *,
        identity_id: str,
        limits: ClientLimitResult,
        request_id: str,
        # Defence in depth: callers must opt in explicitly. The HTTP routes pass
        # ``allows_sticky_chat(identity.anonymous, headers)`` so authenticated
        # and explicitly pinned anonymous clients stay sticky.
        allow_chat_reuse: bool = False,
    ) -> Response:
        return await self._forward(
            request,
            payload,
            identity_id=identity_id,
            limits=limits,
            request_id=request_id,
            transform_response=None,
            transform_stream=None,
            allow_chat_reuse=allow_chat_reuse,
        )

    async def forward_translated(
        self,
        request: Request,
        payload: dict[str, Any],
        *,
        identity_id: str,
        limits: ClientLimitResult,
        request_id: str,
        transform_response: Callable[[dict[str, Any]], dict[str, Any]],
        transform_stream: Callable[[AsyncIterator[bytes]], AsyncIterator[bytes]],
        allow_chat_reuse: bool = False,
    ) -> Response:
        """Forward a chat payload and translate the upstream response.

        Reuses every routing, retry, slot and cleanup guarantee of
        :meth:`chat`; only the response body (JSON or SSE) is passed through
        the supplied translation callbacks.  Used by the Responses API router.
        """
        return await self._forward(
            request,
            payload,
            identity_id=identity_id,
            limits=limits,
            request_id=request_id,
            transform_response=transform_response,
            transform_stream=transform_stream,
            allow_chat_reuse=allow_chat_reuse,
        )

    async def _forward(
        self,
        request: Request,
        payload: dict[str, Any],
        *,
        identity_id: str,
        limits: ClientLimitResult,
        request_id: str,
        transform_response: Callable[[dict[str, Any]], dict[str, Any]] | None,
        transform_stream: Callable[[AsyncIterator[bytes]], AsyncIterator[bytes]] | None,
        allow_chat_reuse: bool = False,
    ) -> Response:
        self.metrics.gateway_requests += 1
        stream = bool(payload.get("stream", False))
        requested_model = str(payload.get("model") or self.settings.default_alias)
        forced_provider = request.headers.get("x-freeproxy-provider")
        targets = self.router.resolve(requested_model, forced_provider)
        tools = payload.get("tools")
        if isinstance(tools, list) and tools:
            targets = [
                target
                for target in targets
                if self.runtimes[target.provider_id].config.supports_tools
                or self.runtimes[target.provider_id].config.demo
            ]
            if not targets:
                raise ProviderUnavailable(
                    "No tool-capable provider is available for this request",
                    provider="gateway",
                )
        if payload_has_image(payload):
            targets = [
                target
                for target in targets
                if self.runtimes[target.provider_id].config.supports_vision
            ]
            if not targets:
                raise InvalidRequest(
                    "No image-capable provider is available for this request",
                    code="unsupported_image_input",
                )
        session_id = derive_session_id(identity_id, payload, request.headers, requested_model)
        # Anonymous clients are identified by their peer address only, so
        # several clients behind NAT/proxies share one identity; reusing an
        # upstream chat across them would mix unrelated conversations. The
        # routes opt them in only with an explicit session header.
        stateless_request = _is_stateless_request(request.headers)
        sticky_targets = (
            allow_chat_reuse
            and not stateless_request
            and self.chat_sessions is not None
            and any(self.runtimes[target.provider_id].config.chat_reuse for target in targets)
        )
        # The core returns an empty key when the fallback first message is
        # shorter than its minimum anchor length; an empty key means "stateless".
        conversation_key = (
            (derive_conversation_key(identity_id, payload, request.headers) or None)
            if sticky_targets
            else None
        )
        sticky_requested = conversation_key is not None
        request.state.rate_limit_profile = self.settings.rate_limit_profile.value

        # The global permit is acquired per alias target, only after the
        # conversation lease: a duplicate request waiting for a busy chat must
        # not occupy a gateway concurrency slot while it waits.
        global_owned = False
        attempts = 0
        failures: list[dict[str, Any]] = []
        retry_afters: list[int] = []
        had_rate_limit = False
        had_other_failure = False
        had_policy_denial = False
        denied_provider: str | None = None
        denied_host: str | None = None
        try:
            for target_index, target in enumerate(targets):
                runtime = self.runtimes[target.provider_id]
                request.state.provider_rate_limit_profile = runtime.limit_policy.profile.value
                upstream_payload = dict(payload)
                upstream_payload["model"] = runtime.config.upstream_model(target.model)
                self._apply_max_tokens(upstream_payload, runtime.config)
                if runtime.config.demo:
                    upstream_payload = trim_demo_payload(upstream_payload)

                headers = runtime.http.chat_headers(
                    stream=stream,
                    session_id=session_id if runtime.config.session_header else None,
                )
                if runtime.config.native is not None:
                    # Internal correlation only; the ASGI app never exposes it
                    # to the upstream and client auth headers are not forwarded.
                    headers["X-FreeProxy-Request-ID"] = request_id
                    if conversation_key is not None and runtime.config.chat_reuse:
                        # Internal sticky-chat key for the native app. It is
                        # derived from the client identity and never forwarded
                        # to the upstream nor echoed to the client.
                        headers["X-FreeProxy-Chat-Key"] = conversation_key
                upstream_request = runtime.http.client.build_request(
                    "POST",
                    runtime.config.chat_url,
                    json=upstream_payload,
                    headers=headers,
                    timeout=httpx.Timeout(
                        read=runtime.config.timeout_seconds,
                        connect=self.settings.request_connect_timeout_seconds,
                        write=30.0,
                        pool=10.0,
                    ),
                )

                request.state.provider = target.provider_id
                request.state.model = target.model
                request.state.route = target.route_label

                denied = self._egress_denied_host(runtime)
                if denied is not None:
                    # Policy, not provider health: no slot, no rate-limit
                    # consumption, no breaker/metrics penalty. A later alias
                    # target may still serve the request.
                    had_policy_denial = True
                    denied_provider = target.provider_id
                    denied_host = denied
                    failures.append(
                        {
                            "provider": target.provider_id,
                            "status": 403,
                            "kind": "egress_destination_denied",
                        }
                    )
                    continue

                chat_lease: ChatSessionLease | None = None
                if (
                    self.chat_sessions is not None
                    and conversation_key is not None
                    and runtime.config.chat_reuse
                ):
                    # Serialise the whole target (every retry attempt and the
                    # streaming turn) before consuming a provider slot: two
                    # requests must never drive the same upstream chat
                    # concurrently. A timeout is a conversation conflict, not
                    # an upstream failure.
                    lease_started = time.monotonic()
                    try:
                        chat_lease = await self.chat_sessions.acquire(
                            target.provider_id,
                            conversation_key,
                            timeout=self.settings.chat_lock_timeout_seconds,
                        )
                    except TimeoutError:
                        # Advertise only the wait that is actually left, not the
                        # full lock timeout: a duplicate may have already spent
                        # most of it waiting.
                        elapsed = time.monotonic() - lease_started
                        remaining = max(1.0, self.settings.chat_lock_timeout_seconds - elapsed)
                        retry_after = min(math.ceil(remaining), 30)
                        if target_index + 1 >= len(targets):
                            raise ChatBusy(target.provider_id, retry_after=retry_after) from None
                        # Another request owns this conversation: let the next
                        # alias target serve the request. A busy conversation
                        # is not a provider failure, so its health is untouched.
                        failures.append(
                            {
                                "provider": target.provider_id,
                                "status": 429,
                                "kind": "chat_busy",
                            }
                        )
                        retry_afters.append(retry_after)
                        continue

                try:
                    await self._acquire_global()
                    global_owned = True
                    for attempt in range(runtime.config.max_retries + 1):
                        slot: ProviderSlot | None = None
                        try:
                            try:
                                slot = await runtime.acquire()
                            except RateLimitExceeded as exc:
                                had_rate_limit = True
                                failures.append(
                                    {
                                        "provider": target.provider_id,
                                        "status": exc.status_code,
                                        "kind": exc.code,
                                    }
                                )
                                if exc.retry_after:
                                    retry_afters.append(exc.retry_after)
                                break
                            except (ProviderUnavailable, ProviderBusy) as exc:
                                had_other_failure = True
                                failures.append(
                                    {
                                        "provider": target.provider_id,
                                        "status": exc.status_code,
                                        "kind": exc.code,
                                    }
                                )
                                if exc.retry_after:
                                    retry_afters.append(exc.retry_after)
                                break

                            attempts += 1
                            self.metrics.record_attempt(target.provider_id, stream=stream)
                            started = time.perf_counter()
                            try:
                                upstream = await runtime.http.client.send(
                                    upstream_request, stream=True
                                )
                            except EgressDestinationDenied as exc:
                                # The pre-check above normally catches this; keep the
                                # transport denial authoritative and treat it as a
                                # policy result, never as a provider failure.
                                had_policy_denial = True
                                denied_provider = target.provider_id
                                denied_host = denied_host or exc.host
                                failures.append(
                                    {
                                        "provider": target.provider_id,
                                        "status": 403,
                                        "kind": "egress_destination_denied",
                                    }
                                )
                                break
                            except httpx.TimeoutException:
                                had_other_failure = True
                                runtime.record_failure(status_code=None, detail="timeout")
                                self.metrics.record_error(target.provider_id)
                                failures.append(
                                    {
                                        "provider": target.provider_id,
                                        "status": None,
                                        "kind": "timeout",
                                    }
                                )
                                if attempt < runtime.config.max_retries:
                                    await asyncio.sleep(0.5 * (attempt + 1))
                                    continue
                                break
                            except httpx.RequestError as exc:
                                had_other_failure = True
                                runtime.record_failure(
                                    status_code=None,
                                    detail=type(exc).__name__,
                                )
                                self.metrics.record_error(target.provider_id)
                                failures.append(
                                    {
                                        "provider": target.provider_id,
                                        "status": None,
                                        "kind": type(exc).__name__,
                                    }
                                )
                                if attempt < runtime.config.max_retries:
                                    await asyncio.sleep(0.5 * (attempt + 1))
                                    continue
                                break

                            failure: _InlineUpstreamFailure | None = None
                            if upstream.status_code >= 300:
                                failure = _InlineUpstreamFailure(
                                    upstream.status_code,
                                    await self._read_response(upstream),
                                )
                            else:
                                try:
                                    response, transferred = await self._success_response(
                                        upstream,
                                        slot=slot,
                                        runtime=runtime,
                                        target=target,
                                        started=started,
                                        request_id=request_id,
                                        limits=limits,
                                        target_index=target_index,
                                        stream=stream,
                                        transform_response=transform_response,
                                        transform_stream=transform_stream,
                                        chat_lease=chat_lease,
                                        sticky_requested=sticky_requested,
                                    )
                                except _InlineUpstreamFailure as exc:
                                    failure = exc
                                else:
                                    if transferred:
                                        slot = None
                                        global_owned = False
                                        # The streaming response now owns the lease
                                        # and releases it when the upstream stream
                                        # ends, including client disconnects.
                                        chat_lease = None
                                    runtime.clear_verification()
                                    return response

                            assert failure is not None
                            status_code = failure.status_code
                            raw = failure.raw
                            if (
                                runtime.config.native is not None
                                and status_code == 403
                                and _error_code_from_body(raw) == "egress_destination_denied"
                            ):
                                # Native providers surface the transport allowlist
                                # denial as a 403 JSON envelope. It is a policy
                                # result, not an auth/WAF failure: no verification
                                # session, breaker or metrics penalty.
                                had_policy_denial = True
                                denied_provider = target.provider_id
                                failures.append(
                                    {
                                        "provider": target.provider_id,
                                        "status": 403,
                                        "kind": "egress_destination_denied",
                                    }
                                )
                                break
                            upstream_retry_after = ProviderHTTP.retry_after_seconds(upstream)
                            signal = self._verification_signal(runtime, status_code, raw)
                            if signal is not None:
                                if slot is not None:
                                    slot.release()
                                    slot = None
                                if global_owned:
                                    self._release_global()
                                    global_owned = False
                                verification_retry_state: dict[str, Any] = {}
                                (
                                    response,
                                    slot,
                                    global_owned,
                                    chat_lease,
                                ) = await self._handle_verification(
                                    request=request,
                                    identity_id=identity_id,
                                    target=target,
                                    runtime=runtime,
                                    signal=signal,
                                    stream=stream,
                                    request_id=request_id,
                                    limits=limits,
                                    target_index=target_index,
                                    has_next_target=target_index + 1 < len(targets),
                                    status_code=status_code,
                                    retry_after=upstream_retry_after,
                                    transform_response=transform_response,
                                    transform_stream=transform_stream,
                                    upstream_request=upstream_request,
                                    failures=failures,
                                    retry_afters=retry_afters,
                                    retry_state=verification_retry_state,
                                    chat_lease=chat_lease,
                                    sticky_requested=sticky_requested,
                                )
                                attempts += int(verification_retry_state.get("attempts") or 0)
                                if response is not None:
                                    return response
                                if verification_retry_state.get("rate_limited"):
                                    had_rate_limit = True
                                elif verification_retry_state.get("egress_denied"):
                                    had_policy_denial = True
                                    denied_provider = target.provider_id
                                    denied_host = (
                                        verification_retry_state.get("egress_host") or denied_host
                                    )
                                else:
                                    had_other_failure = True
                                break
                            runtime.record_failure(
                                status_code=status_code,
                                retry_after=upstream_retry_after,
                                detail=failure.detail,
                            )
                            self.metrics.record_error(
                                target.provider_id,
                                rate_limited=status_code == 429,
                            )
                            if isinstance(
                                failure, _InlineProtocolFailure
                            ) and target_index + 1 >= len(targets):
                                # A marker body (captcha/WAF/login HTML) was
                                # already classified above as a verification
                                # signal; only plain protocol failures reach
                                # this 502. Nothing was sent to the client yet,
                                # so the last target keeps the pre-fallback 502
                                # instead of the generic "all providers down".
                                raise UpstreamError(
                                    failure.client_message,
                                    provider=target.provider_id,
                                    code=failure.client_code,
                                )
                            if _error_code_from_body(raw) == _BROWSER_UNAVAILABLE_CODE:
                                # A local browser startup error is never solved
                                # by retrying the same target, regardless of
                                # max_retries. On the last target return the
                                # fixed sanitized 503 (never trust upstream
                                # message); otherwise fall back immediately.
                                if target_index + 1 >= len(targets):
                                    raise UpstreamError(
                                        _BROWSER_UNAVAILABLE_FALLBACK_MESSAGE,
                                        provider=target.provider_id,
                                        status_code=503,
                                        code=_BROWSER_UNAVAILABLE_CODE,
                                    )
                                had_other_failure = True
                                if upstream_retry_after:
                                    retry_afters.append(upstream_retry_after)
                                failures.append(
                                    {
                                        "provider": target.provider_id,
                                        "status": status_code,
                                        "kind": _BROWSER_UNAVAILABLE_CODE,
                                    }
                                )
                                break
                            if status_code == 429:
                                had_rate_limit = True
                            else:
                                had_other_failure = True
                            if upstream_retry_after:
                                retry_afters.append(upstream_retry_after)
                            failures.append(
                                {
                                    "provider": target.provider_id,
                                    "status": status_code,
                                    "kind": "http",
                                }
                            )
                            if 400 <= status_code < 500 and status_code not in {
                                401,
                                403,
                                408,
                                429,
                            }:
                                if (
                                    status_code == 404
                                    and target_index + 1 < len(targets)
                                    and _error_code_from_body(raw) in _MODEL_MISMATCH_CODES
                                ):
                                    # The alias listed a model this provider no
                                    # longer has; try the next target instead of
                                    # failing the whole request.
                                    break
                                return self._client_error_response(
                                    status_code,
                                    raw,
                                    target,
                                    request_id,
                                    limits,
                                    target_index,
                                    retry_after=upstream_retry_after,
                                )
                            if status_code == 429:
                                break
                            if attempt < runtime.config.max_retries:
                                await asyncio.sleep(0.5 * (attempt + 1))
                                continue
                            break
                        finally:
                            if slot is not None:
                                slot.release()
                finally:
                    # The streaming response takes ownership of the lease on
                    # success; every other exit (retry exhaustion, fallback,
                    # final error, exception) releases it here. The release is
                    # synchronous so cancellation cannot skip it, and the
                    # global permit is returned before the next target waits
                    # for its own conversation lease.
                    if chat_lease is not None:
                        chat_lease.release()
                        chat_lease = None
                    if global_owned:
                        self._release_global()
                        global_owned = False

            summary = ", ".join(
                f"{item['provider']}={item.get('status') or item.get('kind')}"
                for item in failures[:4]
            )
            if had_policy_denial and not had_other_failure and not had_rate_limit:
                destination = f" for provider '{denied_provider}'" if denied_provider else ""
                host = f" (host '{denied_host}')" if denied_host else ""
                raise EgressDestinationDenied(
                    f"Egress proxy allowlist denied every alias target{destination}{host}",
                    provider=denied_provider,
                    host=denied_host,
                )
            if had_rate_limit and not had_other_failure and not had_policy_denial:
                raise RateLimitExceeded(
                    f"All candidate providers are rate limited ({summary})",
                    retry_after=max(1, min(retry_afters or [5])),
                    scope="providers",
                    headers={"X-FreeProxy-Attempts": str(attempts)},
                )
            raise ProviderUnavailable(
                f"No provider could serve the request ({summary or 'no attempts'})",
                provider="gateway",
                retry_after=min(retry_afters) if retry_afters else 5,
            )
        finally:
            if global_owned:
                self._release_global()

    def _verification_signal(
        self,
        runtime: ProviderRuntime,
        status_code: int,
        raw: bytes,
    ) -> VerificationSignal | None:
        if self.verification is None or self.settings.verification_mode == "off":
            return None
        if (
            not runtime.config.verification
            and runtime.config.native != "giga"
            and runtime.id != "giga"
        ):
            return None
        code, reason, action, retryable, text = _error_facts_from_body(raw)
        return classify_error(
            runtime.id,
            status_code=status_code,
            code=code,
            verification_reason=reason,
            verification_action=action,
            verification_retryable=retryable,
            body=text,
        )

    def _is_non_parkable(self, signal: VerificationSignal) -> bool:
        """Signals a human browser step cannot solve, so no session is opened.

        An IP-level WAF block, an env-only fix (GigaChat), a plain "wait" or a
        missing/unreadable credential store (``provider_not_configured``) must
        never create a PENDING session or a second hold. Even when a native
        provider labels the latter as ``auth``/``browser_login``, the request
        must fall through to the next alias target immediately.
        """
        return (
            signal.code == "provider_not_configured"
            or signal.reason is VerificationReason.WAF_IP
            or signal.action
            in {
                VerificationAction.ENV_CONFIG,
                VerificationAction.WAIT,
                VerificationAction.NONE,
            }
        )

    def _verification_error(self, session: Any) -> VerificationRequired:
        payload = session.to_dict()
        return VerificationRequired(
            provider=session.provider,
            reason=session.reason,
            action=session.action,
            instruction=instruction_for(session.provider, session.reason, session.action),
            session_id=session.id,
            status=session.status.value,
            expires_at=payload.get("expires_at"),
            command=session.command(),
            retry_after=self.settings.verification_retry_after_seconds,
        )

    def _verification_error_without_session(
        self,
        provider: str,
        signal: VerificationSignal,
    ) -> VerificationRequired:
        if signal.code == "provider_not_configured":
            return VerificationRequired(
                provider=provider,
                reason=signal.reason,
                action=signal.action,
                instruction=provider_not_configured_instruction(provider, signal.action),
                status="failed",
                retry_after=self.settings.verification_retry_after_seconds,
                hint=provider_not_configured_hint(provider, signal.action),
                message=f"Provider '{provider}' is not configured: no usable credentials",
            )
        return VerificationRequired(
            provider=provider,
            reason=signal.reason,
            action=signal.action,
            instruction=instruction_for(provider, signal.reason, signal.action),
            status="failed",
            retry_after=self.settings.verification_retry_after_seconds,
        )

    async def _handle_verification(
        self,
        *,
        request: Request,
        identity_id: str,
        target: ModelTarget,
        runtime: ProviderRuntime,
        signal: VerificationSignal,
        stream: bool,
        request_id: str,
        limits: ClientLimitResult,
        target_index: int,
        has_next_target: bool,
        status_code: int,
        retry_after: int | None,
        transform_response: Callable[[dict[str, Any]], dict[str, Any]] | None,
        transform_stream: Callable[[AsyncIterator[bytes]], AsyncIterator[bytes]] | None,
        upstream_request: httpx.Request,
        failures: list[dict[str, Any]],
        retry_afters: list[int],
        retry_state: dict[str, Any],
        chat_lease: ChatSessionLease | None,
        sticky_requested: bool,
    ) -> tuple[Response | None, ProviderSlot | None, bool, ChatSessionLease | None]:
        """Cap parked requests per client, then wait for a human.

        A request parked in a HITL hold keeps its body and upstream request in
        memory, so one client may hold only a bounded number of them.
        """
        # An IP-level WAF block, an env-only fix (GigaChat) or a plain "wait"
        # cannot be solved by opening a browser profile: no session is created.
        # If another alias target exists, record the real upstream status and let
        # the loop try it instead of failing the whole request on the first
        # provider.
        if self._is_non_parkable(signal):
            if has_next_target:
                runtime.record_failure(
                    status_code=status_code,
                    retry_after=retry_after,
                    detail=signal.code,
                )
                self.metrics.record_error(runtime.id, rate_limited=status_code == 429)
                failures.append(
                    {"provider": runtime.id, "status": status_code, "kind": signal.code}
                )
                if status_code == 429:
                    retry_state["rate_limited"] = True
                if retry_after:
                    retry_afters.append(retry_after)
                return None, None, False, chat_lease
            raise self._verification_error_without_session(runtime.id, signal)

        parked = self._parked_by_client.get(identity_id, 0)
        if parked >= self.settings.verification_max_parked_per_client:
            # Reject before marking the provider as verifying: nothing is parked,
            # so a stale "verification pending" flag must not survive.
            raise VerificationParkedLimit(
                runtime.id,
                limit=self.settings.verification_max_parked_per_client,
                retry_after=self.settings.verification_retry_after_seconds,
            )
        self.metrics.record_verification_request(runtime.id, signal.reason.value)
        runtime.record_verification(signal.reason.value)
        parks = self.settings.verification_mode != "async"
        if parks:
            self._parked_by_client[identity_id] = parked + 1
        try:
            return await self._handle_verification_body(
                request=request,
                target=target,
                runtime=runtime,
                signal=signal,
                stream=stream,
                request_id=request_id,
                limits=limits,
                target_index=target_index,
                has_next_target=has_next_target,
                transform_response=transform_response,
                transform_stream=transform_stream,
                upstream_request=upstream_request,
                failures=failures,
                retry_afters=retry_afters,
                retry_state=retry_state,
                chat_lease=chat_lease,
                sticky_requested=sticky_requested,
            )
        finally:
            if parks:
                self._release_parked_client(identity_id)

    async def _handle_verification_body(
        self,
        *,
        request: Request,
        target: ModelTarget,
        runtime: ProviderRuntime,
        signal: VerificationSignal,
        stream: bool,
        request_id: str,
        limits: ClientLimitResult,
        target_index: int,
        has_next_target: bool,
        transform_response: Callable[[dict[str, Any]], dict[str, Any]] | None,
        transform_stream: Callable[[AsyncIterator[bytes]], AsyncIterator[bytes]] | None,
        upstream_request: httpx.Request,
        failures: list[dict[str, Any]],
        retry_afters: list[int],
        retry_state: dict[str, Any],
        chat_lease: ChatSessionLease | None,
        sticky_requested: bool,
    ) -> tuple[Response | None, ProviderSlot | None, bool, ChatSessionLease | None]:
        """Pause for a human, then retry the same target once per attempt.

        The normal caller ``finally`` must not release them twice. A return of
        ``(None, slot, global_owned, chat_lease)`` means "continue with the
        next alias"; a ``chat_lease`` of ``None`` means a streaming response
        now owns the conversation lease.
        """
        slot: ProviderSlot | None = None
        global_owned = False

        assert self.verification is not None
        session = await self.verification.request(
            provider=runtime.id,
            signal=signal,
            request_id=request_id,
            model=target.model,
            route=target.route_label,
        )
        if session.is_terminal:
            # A late ``verification_paused`` after complete/cancel/failure must
            # not start another wait/retry loop, and must not leave a stale
            # "verification pending" flag in /admin/status.
            runtime.clear_verification()
            raise self._verification_error(session)
        if self.settings.verification_mode == "async":
            raise self._verification_error(session)

        while True:
            # A held request is parked: release the client concurrency slot so
            # the same client can keep working. It is reacquired before the
            # upstream retry; a failure is returned as a normal 429.
            self._release_client_concurrency(request)
            if slot is not None:
                slot.release()
                slot = None
            if global_owned:
                self._release_global()
                global_owned = False

            result = await self.verification.wait(
                session.id,
                self.settings.verification_hold_seconds,
                request=request,
            )
            session = result.session
            if result.outcome is WaitOutcome.COMPLETED:
                try:
                    self._reacquire_client_concurrency(request)
                except BaseException:
                    runtime.clear_verification()
                    raise
            elif result.outcome is WaitOutcome.TIMEOUT:
                if self.settings.verification_fallback_on_timeout:
                    self._reacquire_client_concurrency(request)
                    self.verification.note_fallback(session, request_id=request_id)
                    if has_next_target:
                        return None, None, False, chat_lease
                    # The alias has no target left: surface the existing
                    # verification_required 503 with the session id instead of
                    # losing it in a generic "no attempts" provider_unavailable.
                    raise self._verification_error(session)
                raise self._verification_error(session)
            elif result.outcome is WaitOutcome.OVERLOADED:
                raise ProviderBusy(runtime.id, retry_after=2)
            else:
                if session.is_terminal:
                    runtime.clear_verification()
                raise self._verification_error(session)

            try:
                await self._acquire_global()
            except GatewayBusy:
                runtime.clear_verification()
                raise
            global_owned = True
            try:
                slot = await runtime.acquire()
            except BaseException:
                self._release_global()
                global_owned = False
                runtime.clear_verification()
                raise

            # Everything below owns a provider slot and the global semaphore.
            # Any exception (including CancelledError while reading the retry
            # response) must return both to the pool; normal returns transfer
            # ownership to the caller/streaming response.
            try:
                retry_state["attempts"] = int(retry_state.get("attempts") or 0) + 1
                self.metrics.record_attempt(target.provider_id, stream=stream)
                started = time.perf_counter()
                try:
                    upstream = await runtime.http.client.send(upstream_request, stream=True)
                except EgressDestinationDenied as exc:
                    # Policy denial on the post-verification retry: no provider
                    # health or metrics penalty, no second session. Let the
                    # caller continue with the next alias target.
                    retry_state["egress_denied"] = True
                    retry_state["egress_host"] = exc.host
                    failures.append(
                        {
                            "provider": target.provider_id,
                            "status": 403,
                            "kind": "egress_destination_denied",
                        }
                    )
                    slot.release()
                    slot = None
                    self._release_global()
                    global_owned = False
                    runtime.clear_verification()
                    return None, None, False, chat_lease
                except httpx.TimeoutException:
                    runtime.record_failure(status_code=None, detail="timeout")
                    self.metrics.record_error(target.provider_id)
                    failures.append(
                        {"provider": target.provider_id, "status": None, "kind": "timeout"}
                    )
                    slot.release()
                    slot = None
                    self._release_global()
                    global_owned = False
                    runtime.clear_verification()
                    return None, None, False, chat_lease
                except httpx.RequestError as exc:
                    runtime.record_failure(status_code=None, detail=type(exc).__name__)
                    self.metrics.record_error(target.provider_id)
                    failures.append(
                        {
                            "provider": target.provider_id,
                            "status": None,
                            "kind": type(exc).__name__,
                        }
                    )
                    slot.release()
                    slot = None
                    self._release_global()
                    global_owned = False
                    runtime.clear_verification()
                    return None, None, False, chat_lease

                failure: _InlineUpstreamFailure | None = None
                if upstream.status_code >= 300:
                    failure = _InlineUpstreamFailure(
                        upstream.status_code,
                        await self._read_response(upstream),
                    )
                else:
                    try:
                        response, transferred = await self._success_response(
                            upstream,
                            slot=slot,
                            runtime=runtime,
                            target=target,
                            started=started,
                            request_id=request_id,
                            limits=limits,
                            target_index=target_index,
                            stream=stream,
                            transform_response=transform_response,
                            transform_stream=transform_stream,
                            chat_lease=chat_lease,
                            sticky_requested=sticky_requested,
                        )
                    except _InlineUpstreamFailure as exc:
                        failure = exc
                    else:
                        if transferred:
                            slot = None
                            global_owned = False
                            chat_lease = None
                        runtime.clear_verification()
                        return response, slot, global_owned, chat_lease

                assert failure is not None
                status_code = failure.status_code
                raw = failure.raw
                if (
                    runtime.config.native is not None
                    and status_code == 403
                    and _error_code_from_body(raw) == "egress_destination_denied"
                ):
                    # A native allowlist denial after a HITL retry is still a
                    # policy result: no breaker/metrics penalty, no second
                    # session, no verification error for the client.
                    retry_state["egress_denied"] = True
                    failures.append(
                        {
                            "provider": target.provider_id,
                            "status": 403,
                            "kind": "egress_destination_denied",
                        }
                    )
                    runtime.clear_verification()
                    if slot is not None:
                        slot.release()
                        slot = None
                    if global_owned:
                        self._release_global()
                        global_owned = False
                    return None, None, False, chat_lease
                retry_after = ProviderHTTP.retry_after_seconds(upstream)
                repeated = self._verification_signal(runtime, status_code, raw)
                if repeated is not None:
                    if self._is_non_parkable(repeated):
                        # A solved captcha that exposes an IP-level block or an
                        # env-only/wait signal must not open a second session or
                        # hold. If another alias target remains, record the real
                        # status and let the caller continue the alias; only the
                        # last target raises.
                        runtime.clear_verification()
                        if slot is not None:
                            slot.release()
                            slot = None
                        if global_owned:
                            self._release_global()
                            global_owned = False
                        if has_next_target:
                            runtime.record_failure(
                                status_code=status_code,
                                retry_after=retry_after,
                                detail=repeated.code,
                            )
                            self.metrics.record_error(runtime.id, rate_limited=status_code == 429)
                            failures.append(
                                {
                                    "provider": runtime.id,
                                    "status": status_code,
                                    "kind": repeated.code,
                                }
                            )
                            if status_code == 429:
                                retry_state["rate_limited"] = True
                            if retry_after:
                                retry_afters.append(retry_after)
                            return None, None, False, chat_lease
                        raise self._verification_error_without_session(runtime.id, repeated)
                    session = await self.verification.request(
                        provider=runtime.id,
                        signal=repeated,
                        request_id=request_id,
                        model=target.model,
                        route=target.route_label,
                    )
                    self.verification.note_retried(session, request_id=request_id)
                    if session.is_terminal:
                        runtime.clear_verification()
                        raise self._verification_error(session)
                    continue

                runtime.record_failure(
                    status_code=status_code,
                    retry_after=retry_after,
                    detail=failure.detail,
                )
                self.metrics.record_error(
                    target.provider_id,
                    rate_limited=status_code == 429,
                )
                failures.append(
                    {
                        "provider": target.provider_id,
                        "status": status_code,
                        "kind": "http",
                    }
                )
                if status_code == 429:
                    retry_state["rate_limited"] = True
                    if retry_after:
                        retry_afters.append(retry_after)
                if 400 <= status_code < 500 and status_code not in {
                    401,
                    403,
                    408,
                    429,
                }:
                    runtime.clear_verification()
                    return (
                        self._client_error_response(
                            status_code,
                            raw,
                            target,
                            request_id,
                            limits,
                            target_index,
                            retry_after=retry_after,
                        ),
                        slot,
                        global_owned,
                        chat_lease,
                    )
                runtime.clear_verification()
                return None, slot, global_owned, chat_lease
            except BaseException:
                if slot is not None:
                    slot.release()
                    slot = None
                if global_owned:
                    self._release_global()
                    global_owned = False
                runtime.clear_verification()
                raise

    async def _success_response(
        self,
        upstream: httpx.Response,
        *,
        slot: ProviderSlot,
        runtime: ProviderRuntime,
        target: ModelTarget,
        started: float,
        request_id: str,
        limits: ClientLimitResult,
        target_index: int,
        stream: bool,
        transform_response: Callable[[dict[str, Any]], dict[str, Any]] | None,
        transform_stream: Callable[[AsyncIterator[bytes]], AsyncIterator[bytes]] | None,
        chat_lease: ChatSessionLease | None = None,
        sticky_requested: bool = False,
    ) -> tuple[Response, bool]:
        """Build a JSON/SSE response; the bool is True when slots transferred."""
        rewrite_model = (
            runtime.config.upstream_model(target.model)
            if runtime.config.rewrite_response_model
            else ""
        )
        folder_id = runtime.config.folder_id
        api_key = runtime.config.api_key.get_secret_value().strip()
        if stream:
            if not _is_sse_content_type(upstream.headers.get("content-type", "")):
                # A nominal 2xx that is not an SSE stream must not be committed:
                # read a bounded body so inline errors/verification still work
                # and an alias may fall back before the first byte is sent.
                raw = await self._read_response(upstream)
                payload = _payload_from_bytes(raw)
                error = _inline_error_payload(payload) if payload is not None else None
                status_code = _inline_error_status(error) if error is not None else 502
                raise _InlineUpstreamFailure(
                    status_code,
                    raw,
                    detail=f"non-SSE stream ({status_code})",
                )
            headers_out = self._response_headers(
                target, request_id, limits, target_index, stream=True
            )
            headers_out.update(
                self._native_chat_reused_headers(
                    runtime, upstream, stream=True, sticky_requested=sticky_requested
                )
            )
            if transform_stream is not None:
                headers_out["Content-Type"] = "text/event-stream; charset=utf-8"
            generator = self._stream_body(
                upstream,
                runtime,
                target,
                started,
                request_id,
                self.settings.max_upstream_bytes,
            )
            content: AsyncIterator[bytes] = generator
            if rewrite_model or folder_id or api_key:
                content = _rewrite_stream_model(
                    content,
                    rewrite_model,
                    target.model,
                    folder_id,
                    api_key,
                )
            if transform_stream is not None:
                content = transform_stream(content)
            return (
                ProxyStreamingResponse(
                    content,
                    upstream=upstream,
                    slot=slot,
                    release_global=self._release_global,
                    release_chat=chat_lease.release if chat_lease is not None else None,
                    status_code=upstream.status_code,
                    media_type=upstream.headers.get("content-type", "text/event-stream"),
                    headers=headers_out,
                ),
                True,
            )

        try:
            raw = await self._read_full_response(
                upstream,
                self.settings.max_upstream_bytes,
                target.provider_id,
            )
        except UpstreamError as exc:
            if exc.code != "upstream_response_too_large":
                runtime.record_failure(status_code=502, detail="response_read")
                self.metrics.record_error(target.provider_id)
                raise
            # The body cannot be used, but the failure is a protocol result:
            # let an alias target serve the request before surfacing 502.
            raise _InlineProtocolFailure(
                b"",
                detail="response_too_large",
                client_code=exc.code,
                client_message=str(exc),
            ) from exc
        latency_ms = (time.perf_counter() - started) * 1000
        try:
            response_payload = _strict_json_loads(raw)
        except (ValueError, RecursionError):
            raise _InlineProtocolFailure(
                raw,
                detail="invalid_json",
                client_code="upstream_error",
                client_message="Upstream returned a non-JSON response",
            ) from None
        if not isinstance(response_payload, dict):
            raise _InlineProtocolFailure(
                raw,
                detail="invalid_payload",
                client_code="upstream_error",
                client_message="Upstream returned an unexpected JSON payload",
            )
        inline_error = _inline_error_payload(response_payload)
        if inline_error is not None:
            # A 2xx error envelope is a failure: never reset the breaker, record
            # usage or report success for it.
            status_code = _inline_error_status(inline_error)
            raise _InlineUpstreamFailure(
                status_code,
                raw,
                detail=f"inline error ({status_code})",
            )
        if not _has_completion_body(response_payload):
            raise _InlineProtocolFailure(
                raw,
                detail="missing_completion",
                client_code="upstream_error",
                client_message="Upstream returned a response without a completion",
            )
        usage_payload = response_payload
        if transform_response is not None:
            response_payload = transform_response(response_payload)
        if rewrite_model or folder_id or api_key:
            response_payload = _rewrite_model_in_value(
                response_payload,
                rewrite_model,
                target.model,
                folder_id=folder_id,
                api_key=api_key,
            )
        headers_out = {
            **self._response_headers(target, request_id, limits, target_index, stream=False),
            **self._native_chat_reused_headers(
                runtime, upstream, stream=False, sticky_requested=sticky_requested
            ),
        }
        try:
            rendered = JSONResponse(
                content=response_payload,
                status_code=upstream.status_code,
                headers=headers_out,
            )
        except (TypeError, ValueError, RecursionError):
            raise _InlineProtocolFailure(
                raw,
                detail="invalid_payload",
                client_code="upstream_error",
                client_message="Upstream returned an unexpected JSON payload",
            ) from None
        runtime.record_success()
        self.metrics.record_success(target.provider_id, latency_ms)
        self._record_usage(target.provider_id, usage_payload)
        return rendered, False

    @staticmethod
    async def _read_response(response: httpx.Response) -> bytes:
        """Read a bounded upstream error body; never let it escape as a 500."""
        chunks: list[bytes] = []
        total = 0
        try:
            async for chunk in response.aiter_bytes():
                if total >= _MAX_ERROR_BODY_BYTES:
                    break
                part = chunk[: _MAX_ERROR_BODY_BYTES - total]
                chunks.append(part)
                total += len(part)
        except httpx.HTTPError:
            pass
        finally:
            with suppress(httpx.HTTPError):
                await response.aclose()
        return b"".join(chunks)

    @staticmethod
    async def _read_full_response(
        response: httpx.Response,
        limit: int,
        provider: str,
    ) -> bytes:
        chunks: list[bytes] = []
        total = 0
        try:
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > limit:
                    raise UpstreamError(
                        f"Upstream response exceeds the {limit} byte limit",
                        provider=provider,
                        code="upstream_response_too_large",
                    )
                chunks.append(chunk)
        except httpx.HTTPError as exc:
            raise UpstreamError(
                "Failed to read the upstream response",
                provider=provider,
            ) from exc
        finally:
            with suppress(httpx.HTTPError):
                await response.aclose()
        return b"".join(chunks)

    async def _stream_body(
        self,
        upstream: httpx.Response,
        runtime: ProviderRuntime,
        target: ModelTarget,
        started: float,
        request_id: str,
        max_bytes: int,
    ) -> AsyncIterator[bytes]:
        ok = False
        sent = 0
        saw_data = False
        saw_terminal = False
        saw_error_status: int | None = None
        saw_error_code: str | None = None
        sse_event_name = ""
        buffer = b""

        def consume(line: bytes) -> None:
            nonlocal saw_data, saw_terminal, saw_error_status, saw_error_code, sse_event_name
            stripped = line.strip()
            if not stripped:
                sse_event_name = ""
                return
            if stripped.startswith(b"event:"):
                sse_event_name = (
                    stripped[len(b"event:") :].strip().decode("utf-8", "replace").lower()
                )
                return
            has_data, is_terminal, error_status, error_code = _scan_sse_line(
                line, event_name=sse_event_name
            )
            saw_data = saw_data or has_data
            saw_terminal = saw_terminal or is_terminal
            if error_status is not None:
                saw_error_status = error_status
                saw_error_code = error_code or saw_error_code

        try:
            async for chunk in upstream.aiter_bytes():
                if not chunk:
                    continue
                sent += len(chunk)
                if sent > max_bytes:
                    runtime.record_failure(status_code=502, detail="stream_too_large")
                    self.metrics.record_error(target.provider_id)
                    error_payload = {
                        "error": {
                            "message": "Upstream stream exceeded the byte limit",
                            "type": "upstream_error",
                            "code": "stream_too_large",
                            "param": None,
                            "provider": target.provider_id,
                        }
                    }
                    yield (b"event: error\ndata: " + json.dumps(error_payload).encode() + b"\n\n")
                    return
                buffer += chunk
                while b"\n" in buffer:
                    line, _, buffer = buffer.partition(b"\n")
                    consume(line)
                yield chunk
            had_unterminated = False
            if buffer.strip():
                consume(buffer)
                buffer = b""
                had_unterminated = True
            if saw_error_status is not None:
                # An SSE error frame is terminal even if the provider appends
                # [DONE]/finish_reason after it. Never record success for a
                # stream the client already saw as an error. Use the frame's
                # code so client/request errors do not open the provider
                # breaker.
                if saw_error_code == "egress_destination_denied":
                    # Local egress policy result surfaced by a native/upstream
                    # stream: do not punish provider health or metrics.
                    error_payload = {
                        "error": {
                            "message": "Upstream stream was blocked by the egress "
                            "destination allowlist",
                            "type": "permission_error",
                            "code": "egress_destination_denied",
                            "param": None,
                            "provider": target.provider_id,
                        }
                    }
                    if had_unterminated:
                        yield b"\n\n"
                    yield (b"event: error\ndata: " + json.dumps(error_payload).encode() + b"\n\n")
                    return
                runtime.record_failure(status_code=saw_error_status, detail="stream_error")
                self.metrics.record_error(target.provider_id)
                error_payload = {
                    "error": {
                        "message": "Upstream stream contained an error frame",
                        "type": "upstream_error",
                        "code": "stream_error",
                        "param": None,
                        "provider": target.provider_id,
                    }
                }
                if had_unterminated:
                    # Terminate the buffered final SSE line so a translating
                    # downstream can parse its upstream message before this
                    # synthetic frame is appended to the same buffer.
                    yield b"\n\n"
                yield b"event: error\ndata: " + json.dumps(error_payload).encode() + b"\n\n"
                return
            if not saw_data or not saw_terminal:
                # An empty stream or a clean EOF without a terminal frame is a
                # truncated response, not a successful completion.
                code = "stream_empty" if not saw_data else "stream_incomplete"
                message = (
                    "Upstream stream ended without any SSE data"
                    if not saw_data
                    else "Upstream stream ended without a terminal frame"
                )
                runtime.record_failure(status_code=502, detail=code)
                self.metrics.record_error(target.provider_id)
                error_payload = {
                    "error": {
                        "message": message,
                        "type": "upstream_error",
                        "code": code,
                        "param": None,
                        "provider": target.provider_id,
                    }
                }
                if had_unterminated:
                    yield b"\n\n"
                yield b"event: error\ndata: " + json.dumps(error_payload).encode() + b"\n\n"
                return
            ok = True
        except asyncio.CancelledError:
            raise
        except httpx.HTTPError as exc:
            runtime.record_failure(status_code=None, detail=type(exc).__name__)
            self.metrics.record_error(target.provider_id)
            stream_logger.warning(
                "upstream stream interrupted",
                extra={
                    "request_id": request_id,
                    "provider": target.provider_id,
                    "model": target.model,
                    "route": target.route_label,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                    "upstream_status": type(exc).__name__,
                },
            )
            # Do not end a 200 SSE response silently: emit a terminal error
            # event so OpenAI-compatible clients can distinguish truncation.
            error_payload = {
                "error": {
                    "message": "Upstream stream was interrupted",
                    "type": "upstream_error",
                    "code": "stream_interrupted",
                    "param": None,
                    "provider": target.provider_id,
                }
            }
            yield b"event: error\ndata: " + json.dumps(error_payload).encode() + b"\n\n"
        finally:
            if ok:
                latency_ms = (time.perf_counter() - started) * 1000
                runtime.record_success()
                self.metrics.record_success(target.provider_id, latency_ms)
            stream_logger.info(
                "stream finished",
                extra={
                    "request_id": request_id,
                    "provider": target.provider_id,
                    "model": target.model,
                    "route": target.route_label,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                    "stream": True,
                },
            )

    def _record_usage(self, provider_id: str, payload: dict[str, Any]) -> None:
        usage = payload.get("usage")
        if not isinstance(usage, dict):
            return
        prompt = usage.get("prompt_tokens") or usage.get("input_tokens")
        completion = usage.get("completion_tokens") or usage.get("output_tokens")
        self.metrics.record_usage(
            provider_id,
            prompt_tokens=prompt if isinstance(prompt, int) else None,
            completion_tokens=completion if isinstance(completion, int) else None,
        )

    def _response_headers(
        self,
        target: ModelTarget,
        request_id: str,
        limits: ClientLimitResult,
        target_index: int,
        *,
        stream: bool,
    ) -> dict[str, str]:
        headers = {
            "X-Request-ID": request_id,
            "X-FreeProxy-Provider": target.provider_id,
            "X-FreeProxy-Model": target.model,
            "X-FreeProxy-Route": target.route_label,
            "X-FreeProxy-Requested-Model": target.requested_model,
            "X-FreeProxy-Fallback": "true" if target_index else "false",
        }
        headers.update(limits.headers())
        if stream:
            headers["Cache-Control"] = "no-cache"
            headers["X-Accel-Buffering"] = "no"
        else:
            headers["Cache-Control"] = "no-store"
        return headers

    @staticmethod
    def _native_chat_reused_headers(
        runtime: ProviderRuntime,
        upstream: httpx.Response,
        *,
        stream: bool,
        sticky_requested: bool,
    ) -> dict[str, str]:
        """Forward the native sticky-chat reuse flag, and nothing else.

        The flag is streaming-only (the public contract in ``docs/api.md``):
        JSON completions never carry it. Only a native target with
        ``chat_reuse`` enabled that actually requested sticky chat for this
        request may report reuse, and only the exact ``true`` / ``false``
        values are forwarded; arbitrary upstream headers stay internal. The
        header belongs to the successful target, so fallback and retry
        attempts that failed never contribute one.
        """
        if (
            not stream
            or not sticky_requested
            or runtime.config.native is None
            or not runtime.config.chat_reuse
        ):
            return {}
        value = upstream.headers.get("x-freeproxy-chat-reused")
        if value in {"true", "false"}:
            return {"X-FreeProxy-Chat-Reused": value}
        return {}

    def _client_error_response(
        self,
        status_code: int,
        raw: bytes,
        target: ModelTarget,
        request_id: str,
        limits: ClientLimitResult,
        target_index: int,
        *,
        retry_after: int | None = None,
    ) -> JSONResponse:
        payload: Any = None
        try:
            payload = _strict_json_loads(raw[:65536])
        except (ValueError, RecursionError):
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            content = payload
        else:
            message = "Upstream rejected the request"
            if isinstance(payload, dict):
                error = payload.get("error")
                if isinstance(error, str) and error.strip():
                    message = error[:500]
                else:
                    message = str(payload.get("message") or payload.get("detail") or message)[:500]
            content = {
                "error": {
                    "message": message,
                    "type": "invalid_request_error",
                    "code": f"upstream_http_{status_code}",
                    "param": None,
                    "provider": target.provider_id,
                }
            }
        error = content.get("error")
        if status_code == 404 and isinstance(error, dict):
            code = error.get("code")
            hint = PROVIDER_NOT_FOUND_HINT if code == "provider_not_found" else None
            if hint is None and code in {
                "model_not_found",
                "invalid_model",
                f"upstream_http_{status_code}",
            }:
                hint = MODEL_NOT_FOUND_HINT
            if hint is not None:
                error.setdefault("hint", hint)
        if status_code == 402 and isinstance(error, dict):
            hint = (
                "The upstream free quota is exhausted or a paid tier is required. "
                "Retry after Retry-After."
            )
            runtime = self.runtimes.get(target.provider_id)
            if runtime is not None and runtime.config.demo:
                hint += " Or disable the demo provider."
            error.setdefault("hint", hint)
        runtime = self.runtimes.get(target.provider_id)
        api_key = runtime.config.api_key.get_secret_value().strip() if runtime is not None else ""
        if runtime is not None and (
            runtime.config.rewrite_response_model or runtime.config.folder_id or api_key
        ):
            content = _rewrite_model_in_value(
                content,
                (
                    runtime.config.upstream_model(target.model)
                    if runtime.config.rewrite_response_model
                    else ""
                ),
                target.model,
                folder_id=runtime.config.folder_id,
                api_key=api_key,
            )
        headers = self._response_headers(target, request_id, limits, target_index, stream=False)
        headers["X-FreeProxy-Upstream-Status"] = str(status_code)
        if retry_after is not None:
            headers["Retry-After"] = str(max(1, retry_after))
        return JSONResponse(content=content, status_code=status_code, headers=headers)
