from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import re
import time
import urllib.parse
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..auth.paths import AuthPaths
from ..auth.store import AuthStoreError, TokenStore
from ..chat_sessions import ChatPlan
from .common import (
    NativeError,
    chat_reused_headers,
    clean_inline_message,
    format_delta_prompt,
    format_prompt,
    iter_sse_lines,
    looks_like_tool_markup,
    native_error_body,
    native_network_error,
    openai_chunk,
    openai_error_event,
    openai_response,
    parse_tool_call,
    read_bounded_body,
    retry_after_seconds,
)
from .glm_captcha.solver import CaptchaError, GlmCaptchaSolver

if TYPE_CHECKING:
    from ..chat_sessions import ChatSessionRegistry

logger = logging.getLogger("freeproxy.native.glm")


def _captcha_verification(message: str) -> tuple[str, str]:
    """Map a solver failure to (reason, action) without exposing secrets."""
    lowered = message.lower()
    if (
        "not configured" in lowered
        or "fp_aliyun_captcha" in lowered
        or "tokens.sqlite" in lowered
        or "credentials" in lowered
    ):
        return "captcha", "env_config"
    if "f001" in lowered:
        return "captcha", "browser_captcha"
    if "rgv587" in lowered or "too many requests" in lowered or "risk" in lowered:
        return "captcha", "wait"
    return "captcha", "browser_captcha"


BASE_URL = "https://chat.z.ai"
CHAT_PATH = "/api/v2/chat/completions"
SALT_KEY = "key-@@@@)))()((9))-xxxx&&&%%%%%"
FE_VERSION = "prod-fe-1.1.93"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"
)
DEFAULT_MODEL = "glm-5.3"
MAX_PROMPT_CHARS = 80_000
MODELS: tuple[str, ...] = (
    "glm-5.3",
    "glm-5.3-flash",
    "glm-5.2",
    "glm-5.1",
    "glm-5",
    "glm-4.7",
    "glm-4.6",
    "GLM-5v-Turbo",
)


def normalize_model(model: str | None) -> str:
    value = (model or DEFAULT_MODEL).strip()
    for known in MODELS:
        if value.lower() == known.lower():
            return known
    return value or DEFAULT_MODEL


def decode_jwt_user(token: str) -> str:
    parts = token.split(".")
    if len(parts) < 2:
        return ""
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, json.JSONDecodeError):
        return ""
    value = data.get("id") if isinstance(data, dict) else None
    return str(value) if value else ""


def generate_signature(
    prompt: str,
    token: str,
    user_id: str,
    *,
    now_ms: int | None = None,
    request_id: str | None = None,
) -> tuple[str, str]:
    """Return (x-signature, encoded URL query string)."""
    ts_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    timestamp = str(ts_ms)
    request_id = request_id or str(uuid.uuid4())
    bucket = ts_ms // 300_000

    w_key = hmac.new(
        SALT_KEY.encode("utf-8"), str(bucket).encode("ascii"), hashlib.sha256
    ).hexdigest()
    payload_parts = [
        ("requestId", request_id),
        ("timestamp", timestamp),
        ("user_id", user_id),
    ]
    payload_parts.sort(key=lambda item: item[0])
    sorted_payload = ",".join(f"{key},{value}" for key, value in payload_parts)
    prompt_b64 = base64.b64encode(prompt.strip().encode("utf-8")).decode("ascii")
    data_to_sign = f"{sorted_payload}|{prompt_b64}|{timestamp}"
    signature = hmac.new(
        w_key.encode("utf-8"), data_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    params = {
        "timestamp": timestamp,
        "requestId": request_id,
        "user_id": user_id,
        "version": "0.0.1",
        "platform": "web",
        "token": token,
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0",
        "language": "en-US",
        "screen_resolution": "1920x1080",
        "viewport_size": "1920x1080",
        "timezone": "Europe/Paris",
        "timezone_offset": "-60",
        "signature_timestamp": timestamp,
    }
    return signature, urllib.parse.urlencode(sorted(params.items()))


class GlmStreamParser:
    """Parses Z.AI's edit-based SSE stream into reasoning/content deltas."""

    def __init__(self, *, retry_after: int | None = None) -> None:
        self.raw = ""
        self.content = ""
        self.reasoning = ""
        self.finish_reason: str | None = None
        # Server-side completion id when the stream exposes one; used by the
        # sticky-chat probe as the parent of the next turn.
        self.message_id: str | None = None
        self.error: NativeError | None = None
        self.retry_after = retry_after
        self.finished = False
        self.saw_finish = False
        self._content_emitter = _Emitter()
        self._reasoning_emitter = _Emitter()

    def handle_line(self, raw_line: str) -> tuple[str, str]:
        line = raw_line.rstrip("\r")
        if not line.startswith("data:"):
            return "", ""
        payload = line[5:].lstrip()
        if not payload:
            return "", ""
        if payload == "[DONE]":
            self.finished = True
            self.saw_finish = True
            return self._flush(final=True)
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            return "", ""
        if not isinstance(event, dict):
            return "", ""

        code, message = _extract_error(event)
        if message:
            self.error = _native_error(code, message, retry_after=self.retry_after)
            self.finished = True
            return "", ""

        data = event.get("data")
        if isinstance(data, dict):
            for key in ("id", "message_id"):
                value = data.get(key)
                if isinstance(value, str) and value:
                    self.message_id = value
                    break
            if data.get("phase") == "done":
                self.finished = True
                self.saw_finish = True
                return self._flush(final=True)
            edit_content = data.get("edit_content")
            if isinstance(edit_content, str) and edit_content:
                index = data.get("edit_index")
                self._apply_edit(int(index) if isinstance(index, (int, float)) else 0, edit_content)
            else:
                content = data.get("content")
                if isinstance(content, str) and content:
                    self.raw = content
                else:
                    delta = data.get("delta_content")
                    if isinstance(delta, str) and delta:
                        self.raw += delta
        return self._flush(final=False)

    def _apply_edit(self, utf16_index: int, text: str) -> None:
        prefix = self.raw.encode("utf-16-le")[: max(0, utf16_index) * 2]
        before = prefix.decode("utf-16-le", "ignore")
        self.raw = before + text

    def _flush(self, *, final: bool) -> tuple[str, str]:
        if not final:
            # Z.AI's edit frames can rewrite text that was already emitted.
            # SSE cannot retract a delta, so buffer content/reasoning until the
            # final frame instead of sending text that may diverge from the
            # authoritative final payload.
            return "", ""
        reasoning, content, _open_block = _split_details(self.raw)
        reasoning = _strip_details_tags(reasoning)
        reasoning_delta = self._reasoning_emitter.delta(reasoning)
        content_delta = self._content_emitter.delta(content)
        self.content = self._content_emitter.view
        self.reasoning = self._reasoning_emitter.view
        return content_delta, reasoning_delta

    def finalize(self) -> str:
        if self.finish_reason:
            return self.finish_reason
        return "stop"

    def finish(self) -> tuple[str, str]:
        """Flush the tail at end-of-stream without marking an upstream finish frame."""
        self.finished = True
        return self._flush(final=True)

    def check_empty(self) -> None:
        """Reject a 200 SSE response that produced no content and no finish frame.

        A body with no recognizable ``data:`` frames (HTML login/WAF page, plain
        text) leaves the parser completely empty; without this guard it would
        become a successful completion with ``content: null``.
        """
        if self.error is not None:
            raise self.error
        if self.content or self.reasoning or self.saw_finish:
            return
        raise NativeError(
            502,
            "GLM empty upstream response",
            "upstream_error",
            retry_after=self.retry_after,
        )


class _Emitter:
    def __init__(self) -> None:
        self.view = ""

    def delta(self, target: str) -> str:
        if target == self.view:
            return ""
        if target.startswith(self.view):
            delta = target[len(self.view) :]
            self.view = target
            return delta
        common = 0
        limit = min(len(target), len(self.view))
        while common < limit and target[common] == self.view[common]:
            common += 1
        if common == len(target):
            return ""
        delta = target[common:]
        self.view = target
        return delta


_DETAILS_RE = re.compile(r"<details\b[^>]*>(.*?)</details>", re.IGNORECASE | re.DOTALL)
_DETAILS_OPEN_RE = re.compile(r"<details\b[^>]*>", re.IGNORECASE)


def _split_details(raw: str) -> tuple[str, str, bool]:
    reasoning_parts: list[str] = []
    cursor = 0
    content_parts: list[str] = []
    for match in _DETAILS_RE.finditer(raw):
        content_parts.append(raw[cursor : match.start()])
        reasoning_parts.append(match.group(1))
        cursor = match.end()
    content_parts.append(raw[cursor:])
    content = "".join(content_parts)
    reasoning = "\n".join(reasoning_parts)

    open_block = False
    opener = _DETAILS_OPEN_RE.search(content)
    if opener is not None:
        open_block = True
        reasoning += content[opener.end() :]
        content = content[: opener.start()]
    return reasoning, content, open_block


def _strip_details_tags(text: str) -> str:
    text = _DETAILS_OPEN_RE.sub("", text)
    text = re.sub(r"<summary\b[^>]*>.*?</summary>", "", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"</details>|</?summary\b[^>]*>", "", text, flags=re.IGNORECASE)
    lines = [re.sub(r"^\s*>\s?", "", line) for line in text.splitlines()]
    return "\n".join(lines).strip()


def _hold_back(text: str, count: int) -> str:
    if len(text) <= count:
        return ""
    return text[:-count]


_AUTH_HINTS = (
    "not authenticated",
    "unauthorized",
    "please login",
    "login",
    "expired",
    "token has expired",
    "session invalid",
)
_RATE_HINTS = ("rate limit", "too many", "频繁", "rate-limit")


def _as_code(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _message_from(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("detail", "message", "msg", "error"):
            nested = value.get(key)
            if isinstance(nested, str) and nested:
                return nested
            if isinstance(nested, dict):
                deeper = _message_from(nested)
                if deeper:
                    return deeper
        return json.dumps(value, ensure_ascii=False)
    if value is None:
        return ""
    return str(value)


def _native_error(
    code: int | None,
    message: str,
    *,
    retry_after: int | None = None,
) -> NativeError:
    """Map an inline GLM error to a structured NativeError."""
    text = clean_inline_message(message) or "GLM upstream error"
    lowered = text.lower()
    # Substring hints only apply when the upstream gave no explicit numeric code,
    # so a 500 whose message mentions "login"/"expired" stays a 502.
    if code in {401, 403, 40003} or (code is None and any(hint in lowered for hint in _AUTH_HINTS)):
        return NativeError(
            401,
            "GLM web session is invalid or expired; "
            "run `uv run freeproxy-auth login glm`. "
            f"Upstream: {text}",
            "upstream_auth_error",
        )
    if code == 429 or (code is None and any(hint in lowered for hint in _RATE_HINTS)):
        return NativeError(
            429,
            f"GLM rate limit: {text}",
            "upstream_rate_limited",
            retry_after=retry_after,
        )
    return NativeError(
        502,
        f"GLM error: {text}",
        "upstream_error",
        retry_after=retry_after,
    )


def _extract_error(event: dict[str, Any]) -> tuple[int | None, str]:
    """Return ``(code, message)`` for a GLM inline error event, else ``(None, "")``."""
    for key in ("error", "detail", "message"):
        value = event.get(key)
        if isinstance(value, dict) and value:
            message = _message_from(value)
            if message:
                return _as_code(value.get("code")), message
        elif isinstance(value, str) and value:
            if key == "message" and event.get("data"):
                continue
            return _as_code(event.get("code")), value

    code = _as_code(event.get("code"))
    message = event.get("message")
    if code is not None and code >= 400 and isinstance(message, str) and message:
        return code, message

    data = event.get("data")
    if isinstance(data, dict):
        value = data.get("error")
        if isinstance(value, dict) and value:
            return _as_code(value.get("code")) or _as_code(data.get("code")), _message_from(value)
        if isinstance(value, str) and value.strip():
            return _as_code(data.get("code")), value

        data_code = _as_code(data.get("code"))
        data_message = data.get("message") or data.get("detail")
        if isinstance(data_message, str) and data_message:
            if data_code is not None and data_code >= 400:
                return data_code, data_message
            if data_code is None and data.get("code") is not None:
                # Present but non-numeric code: keep the message and use a
                # sentinel so _native_error maps it to 502 without heuristics.
                return -1, data_message

        nested = data.get("data")
        if isinstance(nested, dict):
            value = nested.get("error")
            if isinstance(value, dict) and value:
                return (
                    _as_code(value.get("code")) or _as_code(nested.get("code")),
                    _message_from(value),
                )
            if isinstance(value, str) and value.strip():
                return _as_code(nested.get("code")), value
            nested_code = _as_code(nested.get("code"))
            nested_message = nested.get("message") or nested.get("detail")
            if (
                nested_code is not None
                and nested_code >= 400
                and isinstance(nested_message, str)
                and nested_message
            ):
                return nested_code, nested_message
    return None, ""


def _error_from_body(body: bytes, *, retry_after: int | None = None) -> NativeError:
    """Map a 2xx non-SSE body (JSON error envelope, HTML or plain text)."""
    text = body.decode("utf-8", "replace")
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError):
        payload = None

    if isinstance(payload, dict):
        code, message = _extract_error(payload)
        if message:
            return _native_error(code, message, retry_after=retry_after)
        snippet = clean_inline_message(text) or "<empty body>"
        return NativeError(
            502,
            f"GLM returned JSON instead of SSE: {snippet}",
            "upstream_error",
            retry_after=retry_after,
        )

    snippet = clean_inline_message(text) or "<empty body>"
    lowered = text.lower()
    hint = (
        " (HTML error page)"
        if any(marker in lowered for marker in ("<html", "<!doctype", "<body"))
        else ""
    )
    return NativeError(
        502,
        f"GLM returned a non-SSE/HTML error{hint}: {snippet}",
        "upstream_error",
        retry_after=retry_after,
    )


class GlmCompletion:
    """An already-opened upstream SSE response and its parser.

    Owns the server-side chat created for this completion and deletes it once
    on :meth:`aclose` unless ``delete_on_close`` was disabled for a sticky chat.
    ``turn_id`` is the client-generated completion id sent upstream; the sticky
    store records it as the parent of the next turn.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        response: httpx.Response,
        parser: GlmStreamParser,
        chat_id: str,
        headers: dict[str, str],
        *,
        delete_on_close: bool = True,
        turn_id: str | None = None,
    ) -> None:
        self.client = client
        self.response = response
        self.parser = parser
        self.chat_id = chat_id
        self.headers = headers
        self.delete_on_close = delete_on_close
        self.turn_id = turn_id
        # Sticky-chat state; assigned by the service after the plan is applied.
        self.sticky: _StickyTurn | None = None
        self.turn_committed = False
        self.turn_dirty = False
        self._closed = False
        self._response_closed = False

    async def close_response(self) -> None:
        """Close the upstream SSE response without deleting the chat yet."""
        if self._response_closed:
            return
        self._response_closed = True
        with contextlib.suppress(Exception):
            await self.response.aclose()

    async def deltas(self) -> AsyncIterator[tuple[str, str]]:
        async for line in iter_sse_lines(self.response):
            content_delta, reasoning_delta = self.parser.handle_line(line)
            if self.parser.error is not None:
                raise self.parser.error
            if content_delta or reasoning_delta:
                yield content_delta, reasoning_delta
            if self.parser.finished:
                break
        if not self.parser.finished and self.parser.error is None:
            content_delta, reasoning_delta = self.parser.finish()
            if content_delta or reasoning_delta:
                yield content_delta, reasoning_delta
        self.parser.check_empty()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self.close_response()
        finally:
            try:
                if self.chat_id and self.delete_on_close:
                    with contextlib.suppress(Exception):
                        await self.client.delete(
                            BASE_URL + f"/api/v1/chats/{self.chat_id}",
                            headers=self.headers,
                            timeout=10,
                        )
            finally:
                with contextlib.suppress(Exception):
                    await self.client.aclose()


class GlmTransport(Protocol):
    async def open_completion(
        self,
        prompt: str,
        model: str,
        tools: list[dict[str, Any]],
        *,
        chat_id: str | None = None,
        auth: dict[str, Any] | None = None,
        delete_on_close: bool = True,
        extra_body: dict[str, Any] | None = None,
    ) -> GlmCompletion: ...

    async def aclose(self) -> None: ...


class GlmHttpTransport:
    def __init__(
        self,
        store_path: Path,
        *,
        captcha_solver: GlmCaptchaSolver | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 600.0,
    ) -> None:
        self.store_path = Path(store_path)
        # ``None`` means the automatic solver is disabled; the transport then
        # fails closed in ``open_completion`` instead of minting a captcha.
        self.captcha_solver = captcha_solver
        self.transport = transport
        self.timeout_seconds = timeout_seconds

    def _auth(self) -> tuple[str, str]:
        try:
            data = TokenStore(self.store_path).provider("glm") or {}
        except AuthStoreError as exc:
            raise NativeError(
                503,
                f"GLM auth store is unreadable: {exc}",
                "provider_not_configured",
                verification_reason="auth",
                verification_action="browser_login",
            ) from exc
        token = str(data.get("token") or data.get("zai_token") or "")
        if not token:
            raise NativeError(
                503,
                "GLM token is not configured. Run `uv run freeproxy-auth login glm`.",
                "provider_not_configured",
                verification_reason="auth",
                verification_action="browser_login",
            )
        user_id = str(data.get("user_id") or "") or decode_jwt_user(token)
        if not user_id:
            raise NativeError(
                401,
                "GLM token has no user id; run `uv run freeproxy-auth login glm`.",
                "upstream_auth_error",
                verification_reason="auth",
                verification_action="browser_login",
            )
        return token, user_id

    async def _auth_async(self) -> tuple[str, str]:
        """Read the auth store off the event loop (it does blocking file I/O)."""
        return await asyncio.to_thread(self._auth)

    @staticmethod
    def _headers(token: str, signature: str) -> dict[str, str]:
        return {
            "authorization": f"Bearer {token}",
            "User-Agent": USER_AGENT,
            "content-type": "application/json",
            "Origin": BASE_URL,
            "Referer": BASE_URL + "/",
            "x-fe-Version": FE_VERSION,
            "x-region": "overseas",
            "x-signature": signature,
        }

    async def open_completion(
        self,
        prompt: str,
        model: str,
        tools: list[dict[str, Any]],
        *,
        chat_id: str | None = None,
        auth: dict[str, Any] | None = None,
        delete_on_close: bool = True,
        extra_body: dict[str, Any] | None = None,
    ) -> GlmCompletion:
        """Open a GLM completion, optionally continuing an existing chat.

        ``auth`` may carry the token store entry to avoid a second store read;
        ``chat_id`` continues a server-side chat instead of generating a fresh
        id, and ``delete_on_close=False`` keeps it for the sticky-chat store.
        ``extra_body`` merges provider-specific continuation fields (message
        ids, a reduced ``messages`` list) used by the diagnostic probe.
        """
        # Validate the auth store before the solver gate: a token that exists but
        # lacks a user id is an auth problem even though proactive captcha solving
        # is disabled and every request will still fail closed.
        if isinstance(auth, dict) and auth:
            token = str(auth.get("token") or auth.get("zai_token") or "")
            user_id = str(auth.get("user_id") or "") or (decode_jwt_user(token) if token else "")
            if not token or not user_id:
                raise NativeError(
                    401,
                    "GLM token has no user id; run `uv run freeproxy-auth login glm`.",
                    "upstream_auth_error",
                    verification_reason="auth",
                    verification_action="browser_login",
                )
        else:
            token, user_id = await self._auth_async()
        if self.captcha_solver is None:
            raise NativeError(
                503,
                "GLM automatic captcha solver is disabled. Set "
                "FP_GLM_CAPTCHA_SOLVER=1 to enable the legacy solver. GLM cannot "
                "complete requests without it.",
                "captcha_failed",
                verification_reason="captcha",
                verification_action="env_config",
            )
        try:
            captcha_param = await self.captcha_solver.get()
        except CaptchaError as exc:
            reason, action = _captcha_verification(str(exc))
            raise NativeError(
                503,
                str(exc),
                "captcha_failed",
                verification_reason=reason,
                verification_action=action,
            ) from exc
        signature, query = generate_signature(prompt, token, user_id)
        headers = self._headers(token, signature)
        session_chat_id = chat_id or str(uuid.uuid4())
        body = {
            "model": model,
            "chat_id": session_chat_id,
            "messages": [{"role": "user", "content": prompt}],
            "signature_prompt": prompt,
            "stream": True,
            "captcha_verify_param": captcha_param,
            "features": {"enable_thinking": True, "image_generation": False},
        }
        if extra_body:
            body.update(extra_body)
            # The tracked chat must stay the one we were asked to continue.
            body["chat_id"] = session_chat_id
        # The client-generated completion id is the parent of the next turn.
        raw_turn_id = body.get("id")
        turn_id = raw_turn_id if isinstance(raw_turn_id, str) and raw_turn_id else None
        client = httpx.AsyncClient(
            transport=self.transport,
            timeout=httpx.Timeout(self.timeout_seconds, connect=30.0),
            trust_env=False,
        )
        try:
            request = client.build_request(
                "POST",
                BASE_URL + CHAT_PATH + "?" + query,
                headers=headers,
                json=body,
            )
            response = await client.send(request, stream=True)
            if response.status_code >= 400:
                raw = (await read_bounded_body(response)).decode("utf-8", "replace")
                await response.aclose()
                snippet = re.sub(r"\s+", " ", raw)[:500]
                status = response.status_code
                if status in {401, 403} or "not authenticated" in snippet.lower():
                    raise NativeError(
                        401,
                        "GLM web session is invalid or expired; "
                        "run `uv run freeproxy-auth login glm`.",
                        "upstream_auth_error",
                        verification_reason="auth",
                        verification_action="browser_login",
                    )
                if status == 429:
                    raise NativeError(
                        429,
                        f"GLM rate limit: {snippet}",
                        "upstream_rate_limited",
                        retry_after=retry_after_seconds(response),
                    )
                if status == 405 or "blocked as it may cause potential" in snippet:
                    raise NativeError(
                        503,
                        "chat.z.ai WAF blocked this IP; wait and retry later.",
                        "upstream_waf_blocked",
                        verification_reason="waf_ip",
                        verification_action="wait",
                    )
                raise NativeError(
                    502, f"GLM completion failed (HTTP {status}): {snippet}", "upstream_error"
                )
            content_type = response.headers.get("content-type", "").lower()
            if "text/event-stream" not in content_type:
                retry_after = retry_after_seconds(response)
                body = await read_bounded_body(response)
                await response.aclose()
                raise _error_from_body(body, retry_after=retry_after)
            return GlmCompletion(
                client,
                response,
                GlmStreamParser(retry_after=retry_after_seconds(response)),
                session_chat_id,
                headers,
                delete_on_close=delete_on_close,
                turn_id=turn_id,
            )
        except BaseException:
            await client.aclose()
            raise

    async def delete_chat(self, chat_id: str) -> None:
        """Best-effort deletion of a sticky chat owned by this transport."""
        if not chat_id:
            return
        token, user_id = await self._auth_async()
        signature, _query = generate_signature("", token, user_id)
        headers = self._headers(token, signature)
        client = httpx.AsyncClient(
            transport=self.transport,
            timeout=httpx.Timeout(10.0, connect=10.0),
            trust_env=False,
        )
        try:
            with contextlib.suppress(Exception):
                await client.delete(
                    BASE_URL + f"/api/v1/chats/{chat_id}",
                    headers=headers,
                    timeout=10,
                )
        finally:
            await client.aclose()

    async def aclose(self) -> None:
        if self.captcha_solver is not None:
            await self.captcha_solver.aclose()


@dataclass(slots=True)
class _StickyTurn:
    """Sticky-chat state bound to one upstream completion.

    ``plan`` is the registry decision that produced this request, so the
    completion can be committed (or invalidated) without re-reading the store.
    """

    plan: ChatPlan
    chat_key: str
    auth_epoch: str
    payload: dict[str, Any]
    model: str


class GlmService:
    def __init__(
        self,
        store_path: Path,
        transport: GlmTransport,
        *,
        chat_sessions: ChatSessionRegistry | None = None,
        provider_id: str = "glm",
    ) -> None:
        self.store_path = Path(store_path)
        self.transport = transport
        self.chat_sessions = chat_sessions
        # Registry key; an embedder can run a second GLM account/alias with an
        # isolated sticky-chat namespace (``glm2``) without touching main.py.
        self.provider_id = provider_id

    def configured(self) -> bool:
        try:
            data = TokenStore(self.store_path).provider("glm") or {}
        except AuthStoreError:
            return False
        return bool(data.get("token") or data.get("zai_token"))

    def _auth(self) -> dict[str, Any]:
        try:
            data = TokenStore(self.store_path).provider("glm")
        except AuthStoreError as exc:
            raise NativeError(
                503,
                f"GLM auth store is unreadable: {exc}",
                "provider_not_configured",
                verification_reason="auth",
                verification_action="browser_login",
            ) from exc
        return data or {}

    async def _auth_async(self) -> dict[str, Any]:
        """Read the auth store off the event loop (it does blocking file I/O)."""
        return await asyncio.to_thread(self._auth)

    def _model(self, payload: dict[str, Any]) -> str:
        return normalize_model(str(payload.get("model") or DEFAULT_MODEL))

    async def _prepare_turn(
        self,
        payload: dict[str, Any],
        chat_key: str | None,
    ) -> tuple[ChatPlan, str, dict[str, Any], _StickyTurn | None]:
        """Resolve auth, the sticky plan and the effective model for one request.

        The token store is read exactly once here; ``open_completion`` receives
        the resolved auth so a sticky plan and the upstream request can never
        disagree about the credentials/epoch.
        """
        model = self._model(payload)
        auth = await self._auth_async()
        plan = ChatPlan(reuse=False)
        turn: _StickyTurn | None = None
        if chat_key and self.chat_sessions is not None:
            # Stores written before the auth-epoch change have no epoch; they
            # must keep working until the next login replaces it.
            auth_epoch = str(auth.get("auth_epoch") or "legacy")
            messages = payload.get("messages")
            if isinstance(messages, list):
                try:
                    plan = await self.chat_sessions.plan(
                        provider_id=self.provider_id,
                        conversation_key=chat_key,
                        payload=payload,
                        model=model,
                        auth_epoch=auth_epoch,
                    )
                except Exception:  # noqa: BLE001 - sticky chat must never fail a request
                    logger.warning("GLM chat-session plan failed; starting a new upstream chat")
                    plan = ChatPlan(reuse=False)
            turn = _StickyTurn(
                plan=plan,
                chat_key=chat_key,
                auth_epoch=auth_epoch,
                payload=payload,
                model=model,
            )
        return plan, model, auth, turn

    @staticmethod
    def _prompt(payload: dict[str, Any], plan: ChatPlan) -> str:
        messages = payload.get("messages")
        if plan.reuse and plan.delta_start is not None and isinstance(messages, list):
            return format_delta_prompt(messages, plan.delta_start)
        return format_prompt(payload, max_chars=MAX_PROMPT_CHARS)

    async def _open_turn(
        self,
        prompt: str,
        model: str,
        tools: list[dict[str, Any]],
        plan: ChatPlan,
        auth: dict[str, Any],
        turn: _StickyTurn | None,
    ) -> GlmCompletion:
        """Open one completion, applying the sticky plan when present.

        Every sticky turn gets fresh ``id``/``current_user_message_id`` values
        (the browser client's continuation fields) and, when continuing, the
        previous turn id as ``current_user_message_parent_id``.
        """
        extra_body: dict[str, Any] | None = None
        turn_id: str | None = None
        if turn is not None:
            turn_id = str(uuid.uuid4())
            extra_body = {
                "id": turn_id,
                "current_user_message_id": str(uuid.uuid4()),
            }
            if plan.parent_message_id:
                extra_body["current_user_message_parent_id"] = plan.parent_message_id
        try:
            completion = await self.transport.open_completion(
                prompt,
                model,
                tools,
                chat_id=plan.chat_id,
                auth=auth,
                delete_on_close=not plan.reuse,
                extra_body=extra_body,
            )
        except BaseException:
            if turn is not None and turn.plan.reuse:
                # The old record points at a chat we could not even open; force
                # a fresh chat next time instead of retrying the same broken id.
                await self._mark_dirty_key(turn)
            raise
        # The service owns the turn id used as the next parent.
        completion.turn_id = turn_id
        completion.sticky = turn
        return completion

    @staticmethod
    def _assistant_reply(content: str, tool_calls: list[dict[str, Any]] | None) -> dict[str, Any]:
        """The exact upstream answer the next client request must echo back."""
        reply: dict[str, Any] = {"role": "assistant", "content": content or None}
        if tool_calls:
            reply["tool_calls"] = tool_calls
        return reply

    async def _commit_turn(
        self,
        completion: GlmCompletion,
        reply_message: dict[str, Any],
    ) -> bool:
        """Persist a completed sticky turn; never break the delivered answer."""
        turn = getattr(completion, "sticky", None)
        if turn is None or self.chat_sessions is None:
            return False
        if getattr(completion, "turn_committed", False):
            return True
        parent_message_id = getattr(completion, "turn_id", None)
        try:
            await self.chat_sessions.commit(
                provider_id=self.provider_id,
                conversation_key=turn.chat_key,
                payload=turn.payload,
                model=turn.model,
                auth_epoch=turn.auth_epoch,
                chat_id=completion.chat_id,
                parent_message_id=parent_message_id,
                reply_message=reply_message,
            )
        except Exception:  # noqa: BLE001 - persistence must not fail a served turn
            logger.warning(
                "could not persist GLM chat session; the next turn will start a new chat"
            )
            await self._mark_dirty_turn(completion)
            return False
        if not parent_message_id:
            # Without the client-generated completion id GLM cannot reliably
            # continue the chat; keep the record but force a fresh chat next.
            await self._mark_dirty_turn(completion)
        else:
            # A committed chat must outlive its SSE response.
            completion.delete_on_close = False
        completion.turn_committed = True
        return True

    async def _mark_dirty_key(self, turn: _StickyTurn) -> None:
        """Best-effort invalidation by conversation key."""
        if self.chat_sessions is None:
            return
        try:
            await self.chat_sessions.mark_dirty(self.provider_id, turn.chat_key)
        except Exception:  # noqa: BLE001 - invalidation must not fail the request
            logger.warning("could not mark GLM chat session dirty; the record may stay reusable")

    async def _mark_dirty_turn(self, completion: GlmCompletion) -> None:
        """Invalidate the sticky chat after a failed/aborted turn (best effort)."""
        turn = getattr(completion, "sticky", None)
        if turn is None or self.chat_sessions is None:
            return
        if getattr(completion, "turn_committed", False) or getattr(completion, "turn_dirty", False):
            return
        await self._mark_dirty_key(turn)
        completion.turn_dirty = True

    async def open_stream(
        self,
        payload: dict[str, Any],
        *,
        chat_key: str | None = None,
    ) -> GlmCompletion:
        plan, model, auth, turn = await self._prepare_turn(payload, chat_key)
        tools = payload.get("tools") if isinstance(payload.get("tools"), list) else []
        return await self._open_turn(self._prompt(payload, plan), model, tools, plan, auth, turn)

    async def chat(
        self,
        payload: dict[str, Any],
        *,
        chat_key: str | None = None,
    ) -> dict[str, Any]:
        plan, model, auth, turn = await self._prepare_turn(payload, chat_key)
        tools = payload.get("tools") if isinstance(payload.get("tools"), list) else []
        prompt = self._prompt(payload, plan)
        completion = await self._open_turn(prompt, model, tools, plan, auth, turn)
        try:
            async for _content, _reasoning in completion.deltas():
                pass
            parser = completion.parser
            if not parser.saw_finish:
                # Mirror the streaming path: a clean EOF after content but
                # without a finish/[DONE] frame is a truncated upstream turn,
                # never a normal completion. Partial content is not committed.
                await self._mark_dirty_turn(completion)
                raise NativeError(
                    502,
                    "GLM stream ended before a terminal frame",
                    "stream_incomplete",
                )
            tool_calls: list[dict[str, Any]] | None = None
            content = parser.content
            finish_reason = parser.finalize()
            if tools:
                parsed = parse_tool_call(content)
                tool_calls = parsed[1] if parsed else None
                if tool_calls:
                    content = ""
                    finish_reason = "tool_calls"
                elif looks_like_tool_markup(content):
                    raise NativeError(
                        502,
                        "GLM returned malformed tool-call markup",
                        "malformed_tool_call",
                    )
            # Commit before closing the completion: a successful non-streaming
            # turn must outlive the upstream chat.
            if turn is not None:
                await self._commit_turn(
                    completion,
                    self._assistant_reply(content, tool_calls),
                )
            return openai_response(
                model, content, parser.reasoning, tool_calls, finish_reason, prompt
            )
        except BaseException:
            await self._mark_dirty_turn(completion)
            raise
        finally:
            await completion.aclose()

    async def stream_chat(
        self, payload: dict[str, Any], completion: GlmCompletion
    ) -> AsyncIterator[bytes]:
        """Stream the completion and finalize the sticky turn.

        A successful turn is committed in :meth:`_stream_chat_body` before the
        final ``[DONE]`` so a gateway that closes the native response right
        after the terminator cannot cancel the commit and mark a served turn
        dirty. The best-effort chat deletion (and HTTP client shutdown) runs in
        this wrapper's ``finally`` so final chunks are not delayed by it.
        """
        try:
            async for chunk in self._stream_chat_body(payload, completion):
                yield chunk
        except BaseException:
            await self._mark_dirty_turn(completion)
            raise
        else:
            # Committed turns no-op; error events and failed persistence leave
            # the chat dirty so the next request sends a full prompt.
            await self._mark_dirty_turn(completion)
        finally:
            await completion.aclose()

    async def _stream_chat_body(
        self, payload: dict[str, Any], completion: GlmCompletion
    ) -> AsyncIterator[bytes]:
        model = self._model(payload)
        turn = getattr(completion, "sticky", None)
        plan = turn.plan if turn is not None else ChatPlan(reuse=False)
        prompt = self._prompt(payload, plan)
        tools = payload.get("tools") if isinstance(payload.get("tools"), list) else []
        parser = completion.parser
        response_id = f"chatcmpl-{uuid.uuid4().hex}"
        created = int(time.time())

        buffered: list[str] = []
        failure: NativeError | None = None
        try:
            yield openai_chunk(response_id, created, model, {"role": "assistant"})
            async for content_delta, reasoning_delta in completion.deltas():
                if reasoning_delta:
                    yield openai_chunk(
                        response_id, created, model, {"reasoning_content": reasoning_delta}
                    )
                if content_delta:
                    if tools:
                        buffered.append(content_delta)
                    else:
                        yield openai_chunk(response_id, created, model, {"content": content_delta})
        except NativeError as exc:
            failure = exc
        except httpx.HTTPError as exc:
            failure = native_network_error("GLM", exc)
        finally:
            await completion.close_response()

        if failure is not None:
            yield openai_error_event(failure.message, failure.code)
            yield b"data: [DONE]\n\n"
            return

        # A clean EOF without a terminal frame is a truncated turn: never
        # report a normal finish or commit it, and force a full prompt next.
        if not parser.saw_finish:
            await self._mark_dirty_turn(completion)
            yield openai_error_event(
                "GLM stream ended before a terminal frame",
                "stream_incomplete",
            )
            yield b"data: [DONE]\n\n"
            return

        finish_reason = parser.finalize()
        tool_calls: list[dict[str, Any]] | None = None
        content = parser.content
        if tools:
            parsed = parse_tool_call(content)
            tool_calls = parsed[1] if parsed else None
            if tool_calls:
                content = ""
                finish_reason = "tool_calls"
            else:
                content = "".join(buffered)
                if looks_like_tool_markup(content):
                    # Malformed markup is never committed as a reusable turn.
                    await self._mark_dirty_turn(completion)
                    yield openai_error_event(
                        "GLM returned malformed tool-call markup",
                        "malformed_tool_call",
                    )
                    yield b"data: [DONE]\n\n"
                    return
            for start in range(0, len(content), 120):
                yield openai_chunk(
                    response_id, created, model, {"content": content[start : start + 120]}
                )
        if tool_calls:
            yield openai_chunk(
                response_id,
                created,
                model,
                {"tool_calls": [{"index": 0, **tool_calls[0]}]},
            )
        yield openai_chunk(
            response_id,
            created,
            model,
            {},
            finish_reason=finish_reason,
            usage={
                "prompt_tokens": max(1, len(prompt) // 4),
                "completion_tokens": max(0, (len(content) + len(parser.reasoning)) // 4),
                "total_tokens": max(1, len(prompt) // 4)
                + max(0, (len(content) + len(parser.reasoning)) // 4),
            },
        )
        # Commit before [DONE]: once the terminator is sent the gateway may
        # close this response and cancel the generator before the tail code.
        if turn is not None:
            await self._commit_turn(
                completion,
                self._assistant_reply(content, tool_calls),
            )
        yield b"data: [DONE]\n\n"


def create_glm_app(
    store_path: Path | str | None = None,
    *,
    transport: GlmTransport | None = None,
    captcha_solver: GlmCaptchaSolver | None = None,
    captcha_access_key: str = "",
    captcha_secret_key: str = "",
    tokens_db: Path | None = None,
    captcha_solver_enabled: bool = False,
    http_transport: httpx.AsyncBaseTransport | None = None,
    timeout_seconds: float = 600.0,
    chat_sessions: ChatSessionRegistry | None = None,
    provider_id: str = "glm",
) -> FastAPI:
    """Build the native GLM ASGI app.

    ``captcha_solver`` is an optional programmatic override and now requires
    ``captcha_solver_enabled=True``: pass both to opt in explicitly. Embedders
    that passed only ``captcha_solver`` must also set the flag (normally via
    ``FP_GLM_CAPTCHA_SOLVER=1``) or the call raises ``ValueError``.

    ``provider_id`` is the sticky-chat registry key (default ``glm``); the
    upstream auth store still uses the ``glm`` credentials.
    """
    paths = AuthPaths.from_env()
    resolved_store = Path(store_path or paths.store)
    if captcha_solver is not None and not captcha_solver_enabled:
        raise ValueError(
            "captcha_solver requires captcha_solver_enabled=True; "
            "set FP_GLM_CAPTCHA_SOLVER=1 to use a custom GLM captcha solver"
        )
    if transport is None:
        if captcha_solver is None and captcha_solver_enabled:
            captcha_solver = GlmCaptchaSolver(
                access_key=captcha_access_key,
                secret_key=captcha_secret_key,
                tokens_db=tokens_db,
            )
        if captcha_solver is None:
            logger.warning(
                "GLM automatic captcha solver is disabled; GLM requests will "
                "return 503 until FP_GLM_CAPTCHA_SOLVER=1 is set"
            )
        transport = GlmHttpTransport(
            resolved_store,
            captcha_solver=captcha_solver,
            transport=http_transport,
            timeout_seconds=timeout_seconds,
        )
    service = GlmService(
        resolved_store,
        transport,
        chat_sessions=chat_sessions,
        provider_id=provider_id,
    )
    solver_available = captcha_solver is not None or (
        getattr(transport, "captcha_solver", None) is not None
    )
    app = FastAPI()
    app.state.close = transport.aclose
    app.state.chat_sessions = chat_sessions

    @app.get("/health")
    async def health() -> JSONResponse:
        configured = await asyncio.to_thread(service.configured)
        # A token without a solver still guarantees a 503 on every GLM request,
        # so readiness must reflect both requirements instead of the token only.
        healthy = configured and solver_available
        return JSONResponse(
            status_code=200 if healthy else 503,
            content={
                "healthy": healthy,
                "mode": "native-glm",
                "captcha_solver": "enabled" if solver_available else "disabled",
            },
        )

    @app.get("/v1/models")
    async def models() -> dict[str, Any]:
        return {
            "object": "list",
            "data": [
                {"id": model, "object": "model", "created": 0, "owned_by": "glm"}
                for model in MODELS
            ],
        }

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> Any:
        try:
            payload = await request.json()
        except ValueError:
            return JSONResponse(
                status_code=400,
                content={"error": {"message": "Invalid JSON", "type": "invalid_request_error"}},
            )
        if not isinstance(payload, dict):
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "message": "Request body must be an object",
                        "type": "invalid_request_error",
                    }
                },
            )
        if not isinstance(payload.get("messages"), list) or not payload["messages"]:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "message": "messages must be a non-empty array",
                        "type": "invalid_request_error",
                    }
                },
            )
        try:
            if not await asyncio.to_thread(service.configured):
                raise NativeError(
                    503,
                    "GLM token is not configured. Run `uv run freeproxy-auth login glm`.",
                    "provider_not_configured",
                    verification_reason="auth",
                    verification_action="browser_login",
                )
            # Internal sticky-chat correlation. It is set by the gateway only
            # for chat_reuse providers and is never forwarded upstream.
            chat_key = request.headers.get("x-freeproxy-chat-key") or None
            if payload.get("stream") is True:
                completion = await service.open_stream(payload, chat_key=chat_key)
                return StreamingResponse(
                    service.stream_chat(payload, completion),
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "X-Accel-Buffering": "no",
                        **chat_reused_headers(completion, chat_key),
                    },
                )
            return await service.chat(payload, chat_key=chat_key)
        except NativeError as exc:
            headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
            return JSONResponse(
                status_code=exc.status_code,
                content=native_error_body(exc),
                headers=headers,
            )
        except httpx.HTTPError as exc:
            failure = native_network_error("GLM", exc)
            logger.warning("native GLM network error: %s", type(exc).__name__)
            return JSONResponse(
                status_code=failure.status_code,
                content=native_error_body(failure),
            )
        except Exception as exc:
            logger.exception("native GLM error")
            return JSONResponse(
                status_code=502,
                content={
                    "error": {
                        "message": f"Native GLM error: {exc}",
                        "type": "upstream_error",
                        "code": "native_error",
                        "param": None,
                    }
                },
            )

    return app
