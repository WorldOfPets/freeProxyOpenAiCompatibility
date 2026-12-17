from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
import uuid
from collections.abc import AsyncIterator, Callable, Collection, Mapping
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
    format_delta_prompt,
    format_prompt,
    looks_like_tool_markup,
    native_error_body,
    native_network_error,
    openai_chunk,
    openai_error_event,
    openai_response,
    parse_tool_call,
)
from .common import (
    is_proxy_error as _is_proxy_error,
)

if TYPE_CHECKING:
    from ..chat_sessions import ChatSessionRegistry

logger = logging.getLogger("freeproxy.native.qwen")

BASE_URL = "https://chat.qwen.ai"
CHAT_API_PATH = "/api/v2/chat/completions"
CREATE_CHAT_PATH = "/api/v2/chats/new"
MODELS_PATH = "/api/v2/models"
DEFAULT_MODEL = "qwen3.7-max"
MAX_PROMPT_CHARS = 80_000
WAF_MARKERS = ("_____tmd_____", "punish")
# A phase-scoped ``status: finished`` only closes that phase: Qwen emits a
# ``thinking_summary`` finish first and the answer afterwards, so these phases
# must not terminate the whole completion. Any other phase (including none)
# still ends the stream.
NON_FINAL_PHASES = frozenset(
    {
        "thinking",
        "thinking_summary",
        "reasoning",
        "reasoning_summary",
        "search",
        "web_search",
    }
)
# Discovered models are cached per process. /v1/models never launches a
# browser: it reports the account list only while the page is already warm.
MODEL_CACHE_TTL_SECONDS = 300.0
MODEL_DISCOVERY_RETRY_SECONDS = 30.0
MODEL_NOT_FOUND_CODES = frozenset({"Not_Found", "Model_Not_Found"})
# Cleanup (handle removal, chat deletion) must never hang a request or a
# disconnect path, so every step shares this small hard deadline.
CLEANUP_TIMEOUT_SECONDS = 5.0
# First-response bound. The provider timeout (often 600s) allows long
# generations, but the *first* round-trip (token, create-chat, completion POST
# headers) must fail fast when the WAF challenges us or the page stalls.
FIRST_RESPONSE_TIMEOUT_SECONDS = 90.0
# Default idle window for QwenBrowserCompletion (overridden by open_completion
# with the provider timeout: the idle timeout is per-event, never per-stream).
DEFAULT_STREAM_IDLE_SECONDS = 60.0
MAX_SSE_LINE_CHARS = 1_000_000
# A manual verification must take over the persistent profile; a request stuck
# in page.evaluate must not block that hand-off forever.
PROFILE_RELEASE_TIMEOUT_SECONDS = 10.0


def _waf_hint(text: Any) -> str:
    """Return a short hint when a body looks like the Aliyun punish challenge."""
    lowered = str(text or "").lower()
    if any(marker in lowered for marker in WAF_MARKERS):
        return " (Aliyun WAF challenge)"
    return ""


def _error_facts(fragment: Any) -> tuple[str, str]:
    """Extract ``(code, details)`` from a Qwen error body or body fragment."""
    if isinstance(fragment, str):
        try:
            fragment = json.loads(fragment)
        except (json.JSONDecodeError, ValueError):
            return "", fragment
    if not isinstance(fragment, dict):
        return "", str(fragment or "")
    data = fragment.get("data")
    source = data if isinstance(data, dict) else fragment
    code = str(source.get("code") or fragment.get("code") or "")
    details = str(
        source.get("details")
        or source.get("detail")
        or source.get("message")
        or fragment.get("details")
        or fragment.get("detail")
        or fragment.get("message")
        or ""
    )
    return code, details


def _looks_model_not_found(*fragments: Any) -> bool:
    for fragment in fragments:
        if fragment is None:
            continue
        code, details = _error_facts(fragment)
        if code in MODEL_NOT_FOUND_CODES:
            return True
        text = details.lower()
        if isinstance(fragment, str):
            text += " " + fragment.lower()
        if "model not found" in text:
            return True
    return False


def _looks_auth_expired(*fragments: Any) -> bool:
    for fragment in fragments:
        if fragment is None:
            continue
        code, details = _error_facts(fragment)
        if code.lower() == "unauthorized":
            return True
        text = details.lower()
        if isinstance(fragment, str):
            text += " " + fragment.lower()
        if "token has expired" in text:
            return True
    return False


def _looks_waf(*fragments: Any) -> bool:
    for fragment in fragments:
        if fragment is None:
            continue
        _, details = _error_facts(fragment)
        text = details.lower()
        if isinstance(fragment, str):
            text += " " + fragment.lower()
        if any(marker in text for marker in WAF_MARKERS):
            return True
    return False


def _waf_error(*fragments: Any) -> NativeError:
    marker_text = " ".join(str(fragment) for fragment in fragments if fragment is not None)
    hint = _waf_hint(marker_text)
    detail = next((str(fragment) for fragment in fragments if fragment), "")[:300]
    message = f"Qwen WAF challenge{hint}"
    if detail:
        message += f": {detail}"
    return NativeError(
        503,
        message,
        "upstream_waf_blocked",
        verification_reason="waf",
        verification_action="browser_captcha",
    )


def _model_not_found_error(model: str) -> NativeError:
    # The model name is safe to echo; prompts and tokens are not.
    return NativeError(
        404,
        f"Qwen model '{model}' is not available for this account",
        "model_not_found",
    )


def _auth_expired_error() -> NativeError:
    return NativeError(
        401,
        "Qwen session token is missing or expired; run `uv run freeproxy-auth login qwen`.",
        "upstream_auth_error",
        verification_reason="auth",
        verification_action="browser_login",
    )


BROWSER_UNAVAILABLE_MESSAGE = (
    "Qwen browser could not start. Run `uv run playwright install chromium` "
    "(or install Google Chrome and set FP_AUTH_BROWSER_CHANNEL / "
    "FP_AUTH_CHROME_PATH; profile directory: FP_AUTH_BROWSER_DIR)."
)


def _browser_unavailable_error() -> NativeError:
    """Return a safe 503 for local Playwright/Chromium startup failures.

    The code is not a verification signal, so the gateway never opens a HITL
    session or parks the request for a browser it cannot launch. Raw Chromium
    text is intentionally omitted: it can contain proxy credentials or paths.
    """
    return NativeError(503, BROWSER_UNAVAILABLE_MESSAGE, "browser_unavailable")


def _parse_models_payload(payload: Any) -> list[str] | None:
    """Parse both observed ``/api/v2/models`` shapes, preserving order.

    - ``{"data": {"data": [{"id": ...}, ...]}}`` (v2 nested envelope, verified live)
    - ``{"data": [{"id": ...}, ...]}`` (top-level list shape)
    """
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if isinstance(data, dict):
        entries = data.get("data")
    elif isinstance(data, list):
        entries = data
    else:
        return None
    if not isinstance(entries, list):
        return None
    models: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        value = entry.get("id") if isinstance(entry, dict) else entry
        if not isinstance(value, str):
            continue
        model = value.strip()
        if not model or model in seen:
            continue
        seen.add(model)
        models.append(model)
    return models or None


# Static fallback for ``/v1/models`` while the browser page is cold. The
# account advertises its real list via ``/api/v2/models``; ``QwenService``
# prefers that discovered list and only falls back to this curated set of
# confirmed-working models otherwise.
MODELS: tuple[str, ...] = (
    "qwen3.8-max",
    "qwen3.7-max",
    "qwen3.7-plus",
)

# Every alias target must stay inside ``MODELS``: the account no longer
# accepts the old coder/VL/omni IDs, so those aliases resolve to the closest
# working model instead of a dead one. ``qwen-vl-plus`` is intentionally absent
# because no vision model is currently available; an explicit request for it is
# passed upstream and rejected with ``model_not_found`` (it is no longer
# silently replaced by ``DEFAULT_MODEL``).
MODEL_ALIASES: dict[str, str] = {
    "qwen-max": "qwen3.8-max",
    "qwen-max-latest": "qwen3.8-max",
    "qwen3": "qwen3.7-plus",
    "qwen3-coder": "qwen3.7-plus",
    "qwen-coder-plus": "qwen3.7-plus",
    "qwen3.7": "qwen3.7-plus",
    "qwen3.6": "qwen3.7-plus",
    "qwen3.5": "qwen3.7-plus",
}

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"
)

_FILTERED_HEADERS = {
    "cookie",
    "content-length",
    "host",
    "authorization",
    "accept-encoding",
    "connection",
    "origin",
    "referer",
}


def normalize_model(
    model: str | None,
    *,
    known: Collection[str] | None = None,
    strict: bool = False,
) -> str:
    """Resolve aliases and keep explicitly requested known models intact.

    ``known`` extends the static list with the account's discovered models and
    only affects non-strict mode; the comparison is case-insensitive. Unknown
    names fall back to ``DEFAULT_MODEL`` unless ``strict`` is set. Strict mode
    is used by the service for explicit model names (including a cold start
    before discovery), so an account-only model is passed upstream instead of
    being silently replaced; ``known`` is ignored there because discovery may
    still be empty. The transport then validates the name against the account
    list once the browser page is warm and the backend reports
    ``model_not_found`` when it is absent. Aliases always resolve first, and
    empty/missing input stays on ``DEFAULT_MODEL`` in both modes.
    """
    value = (model or "").strip().casefold()
    if not value:
        return DEFAULT_MODEL
    value = MODEL_ALIASES.get(value, value)
    allowed = MODELS if not known else (*MODELS, *known)
    if value in {candidate.casefold() for candidate in allowed}:
        return value
    return value if strict else DEFAULT_MODEL


def build_create_chat_payload(model: str, title: str = "New chat") -> dict[str, Any]:
    return {
        "title": title,
        "models": [model],
        "chat_mode": "normal",
        "chat_type": "t2t",
        "timestamp": int(time.time() * 1000),
    }


def build_chat_payload(
    prompt: str,
    model: str,
    chat_id: str,
    *,
    parent_id: str | None = None,
) -> dict[str, Any]:
    user_message_id = str(uuid.uuid4())
    assistant_child_id = str(uuid.uuid4())
    timestamp = int(time.time())
    return {
        "stream": True,
        "incremental_output": True,
        "chat_id": chat_id,
        "chat_mode": "normal",
        "messages": [
            {
                "fid": user_message_id,
                "parentId": parent_id,
                "parent_id": parent_id,
                "role": "user",
                "content": prompt,
                "chat_type": "t2t",
                "sub_chat_type": "t2t",
                "timestamp": timestamp,
                "user_action": "chat",
                "models": [model],
                "files": [],
                "childrenIds": [assistant_child_id],
                "extra": {"meta": {"subChatType": "t2t"}},
                "feature_config": {
                    "thinking_enabled": False,
                    "output_schema": "phase",
                },
            }
        ],
        "model": model,
        "parent_id": parent_id,
        "timestamp": timestamp,
    }


class QwenStreamParser:
    """Accumulates Qwen web SSE chunks and exposes provider-agnostic deltas."""

    def __init__(self, model: str = DEFAULT_MODEL) -> None:
        self.model = model
        self.content = ""
        self.reasoning = ""
        self.response_id: str | None = None
        # Continuation metadata from ``response.created``; kept for sticky
        # chats/probes. ``response_id`` is the parent id for the next turn.
        self.chat_id: str | None = None
        self.parent_id: str | None = None
        self.finish_reason: str | None = None
        self.usage: dict[str, Any] | None = None
        self.error: NativeError | None = None
        self.finished = False
        # Only a real answer/final finish counts as usable output for the
        # empty-stream guard; a phase-scoped ``thinking_summary`` finish does
        # not make an otherwise empty completion successful.
        self.saw_finish = False
        # Explicit upstream terminator. ``saw_finish`` and this flag decide
        # whether a sticky turn may be committed as complete.
        self.saw_done = False

    def _inline_error(self, data: dict[str, Any]) -> NativeError | None:
        """Map a top-level or nested Qwen error envelope.

        Callers only invoke this for frames without ``choices`` so ordinary
        answer deltas can never be mistaken for errors.
        """
        nested = data.get("data")
        nested_data = nested.get("data") if isinstance(nested, dict) else None
        nested_error = nested.get("error") if isinstance(nested, dict) else None
        nested_data_error = nested_data.get("error") if isinstance(nested_data, dict) else None
        fragments = (
            data,
            nested,
            data.get("error"),
            nested_error,
            nested_data,
            nested_data_error,
        )
        if _looks_model_not_found(*fragments):
            return _model_not_found_error(self.model)
        if _looks_waf(*fragments):
            return _waf_error(*fragments)
        if _looks_auth_expired(*fragments):
            return _auth_expired_error()
        code, details = _error_facts(data)
        if not code:
            for candidate in (
                data.get("error"),
                nested,
                nested_error,
                nested_data,
                nested_data_error,
            ):
                if isinstance(candidate, dict):
                    code, nested_details = _error_facts(candidate)
                    details = details or nested_details
                    if code:
                        break
        if code:
            normalized = code.casefold().replace("_", "").replace("-", "")
            if normalized in {"ratelimited", "ratelimitexceeded", "toomanyrequests"}:
                return NativeError(
                    429,
                    details or "Qwen rate limit",
                    "upstream_rate_limited",
                )
            return NativeError(502, details or "Qwen error", "upstream_error")
        if data.get("error"):
            error = data["error"]
            if isinstance(error, dict):
                _, nested_details = _error_facts(error)
                message = nested_details or json.dumps(error)[:500]
            else:
                message = str(error)
            return NativeError(502, message[:500], "upstream_error")
        if data.get("success") is False:
            return NativeError(502, details or "Qwen error", "upstream_error")
        return None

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
        raise NativeError(502, "Qwen empty upstream response", "upstream_error")

    def handle_payload(self, data: dict[str, Any]) -> tuple[str, str]:
        if not isinstance(data, dict):
            return "", ""

        choices = data.get("choices")
        has_choices = isinstance(choices, list) and bool(choices)
        if not has_choices:
            error = self._inline_error(data)
            if error is not None:
                self.error = error
                self.finished = True
                return "", ""

        created = data.get("response.created")
        if isinstance(created, dict):
            if created.get("response_id"):
                self.response_id = str(created["response_id"])
            if created.get("chat_id"):
                self.chat_id = str(created["chat_id"])
            if created.get("parent_id"):
                self.parent_id = str(created["parent_id"])

        content_delta = ""
        reasoning_delta = ""
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            choice = choices[0]
            delta = choice.get("delta")
            if isinstance(delta, dict):
                content = delta.get("content")
                if isinstance(content, str):
                    content_delta = content
                    self.content += content
                for key in ("reasoning_content", "thinking_content", "reasoning"):
                    reasoning = delta.get(key)
                    if isinstance(reasoning, str) and reasoning:
                        reasoning_delta += reasoning
                        self.reasoning += reasoning
                if delta.get("status") == "finished":
                    phase = str(delta.get("phase") or "").strip().casefold()
                    if phase not in NON_FINAL_PHASES:
                        self.finished = True
                        self.saw_finish = True
            finish_reason = choice.get("finish_reason")
            if isinstance(finish_reason, str) and finish_reason:
                # A summary phase may carry its own ``finish_reason``; do not
                # let it terminate the answer phase.
                phase = ""
                if isinstance(delta, dict):
                    phase = str(delta.get("phase") or "").strip().casefold()
                if phase not in NON_FINAL_PHASES:
                    self.finish_reason = finish_reason
                    self.finished = True
                    self.saw_finish = True

        usage = data.get("usage")
        if isinstance(usage, dict):
            self.usage = usage

        return content_delta, reasoning_delta

    def finalize(self) -> str:
        if self.finish_reason:
            return self.finish_reason
        return "stop"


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


class QwenCompletion(Protocol):
    parser: QwenStreamParser
    sticky: _StickyTurn | None
    prompt: str
    chat_id: str
    delete_on_close: bool
    turn_committed: bool
    turn_dirty: bool

    def deltas(self) -> AsyncIterator[tuple[str, str]]: ...

    async def aclose(self) -> None: ...


class QwenTransport(Protocol):
    async def open_completion(
        self,
        prompt: str,
        model: str,
        tools: list[dict[str, Any]],
        *,
        chat_id: str | None = None,
        parent_id: str | None = None,
        delete_on_close: bool = True,
    ) -> QwenCompletion: ...

    async def aclose(self) -> None: ...


class QwenBrowserCompletion:
    def __init__(
        self,
        transport: QwenBrowserTransport,
        task: asyncio.Task[Any],
        queue: asyncio.Queue[dict[str, Any]],
        request_id: str,
        chat_id: str,
        parser: QwenStreamParser,
        *,
        model: str = DEFAULT_MODEL,
        idle_seconds: float = DEFAULT_STREAM_IDLE_SECONDS,
        delete_on_close: bool = True,
        prompt: str = "",
    ) -> None:
        self.transport = transport
        self.task = task
        self.queue = queue
        self.request_id = request_id
        self.chat_id = chat_id
        self.parser = parser
        self.model = model
        # The exact prompt sent upstream; usage estimates must not re-format a
        # delta turn as if it had been a full prompt.
        self.prompt = prompt
        # Applied per event, not to the whole stream: a long completion that
        # keeps emitting chunks is fine, a silent one is not.
        self.idle_seconds = max(idle_seconds, 0.001)
        self.delete_on_close = delete_on_close
        # Sticky-chat state; assigned by the service after the plan is applied.
        self.sticky: _StickyTurn | None = None
        self.turn_committed = False
        self.turn_dirty = False
        self._closed = False

    async def _abort_stalled(self) -> None:
        """Drop the dead browser, then cancel the reader and release the lock.

        Invalidation must happen while this request still owns the slot:
        ``abort_request`` releases ``_request_lock``, and a request queued
        behind it must never see the page that is about to be closed.  By the
        time the lock is released ``_page`` is already ``None``, so
        ``_drop_response_handle`` is a no-op and the reader is cancelled.
        """
        # The page may still be alive but its proxy path is not: reuse would
        # pin every later request to a dead browser.
        await self.transport._invalidate_browser_after_proxy_failure("stream stalled")
        await self.transport.abort_request(self.request_id, self.task)

    async def _next(self) -> dict[str, Any]:
        getter = asyncio.create_task(self.queue.get())
        try:
            done, _ = await asyncio.wait(
                {getter, self.task},
                timeout=self.idle_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if getter in done:
                return getter.result()
            if not done:
                getter.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await getter
                await self._abort_stalled()
                seconds = max(1, round(self.idle_seconds))
                raise NativeError(
                    503,
                    f"Qwen stream stalled: no events for {seconds}s "
                    "(WAF challenge or stalled upstream)",
                    "upstream_unavailable",
                )
            getter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await getter
            if self.task.cancelled():
                raise NativeError(
                    503,
                    "Qwen browser request was cancelled",
                    "upstream_unavailable",
                )
            exc = self.task.exception()
            if isinstance(exc, NativeError):
                raise exc
            if exc is not None:
                raise NativeError(
                    503,
                    f"Qwen browser request failed: {type(exc).__name__}",
                    "upstream_unavailable",
                )
            return {"id": self.request_id, "done": True, "status": 200}
        finally:
            if not getter.done():
                getter.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await getter

    async def deltas(self) -> AsyncIterator[tuple[str, str]]:
        while not self._closed:
            item = await self._next()
            if item.get("id") not in {None, self.request_id}:
                continue
            if item.get("done"):
                status = int(item.get("status") or 0)
                fragments = (item.get("errorBody"), item.get("nonSse"))
                if _looks_model_not_found(*fragments):
                    raise _model_not_found_error(self.model)
                if _looks_waf(*fragments):
                    raise _waf_error(*fragments)
                if _looks_auth_expired(*fragments) or status in {401, 403}:
                    raise _auth_expired_error()
                if status >= 400:
                    raise NativeError(
                        429 if status == 429 else (502 if status < 500 else 503),
                        f"Qwen completion failed (HTTP {status}): "
                        f"{str(item.get('errorBody') or '')[:300]}",
                        "upstream_error",
                    )
                if item.get("error"):
                    raise NativeError(
                        503,
                        f"Qwen browser error: {str(item['error'])[:300]}",
                        "upstream_unavailable",
                    )
                non_sse = item.get("nonSse")
                if non_sse:
                    hint = _waf_hint(non_sse)
                    raise NativeError(
                        502,
                        f"Qwen returned a non-SSE response{hint}: {str(non_sse)[:300]}",
                        "upstream_error",
                    )
                break
            line = item.get("line")
            if not isinstance(line, str):
                continue
            if line == "[DONE]":
                self.parser.saw_done = True
                break
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            content_delta, reasoning_delta = self.parser.handle_payload(data)
            if self.parser.error is not None:
                raise self.parser.error
            if content_delta or reasoning_delta:
                yield content_delta, reasoning_delta
            if self.parser.finished:
                break
        # A 200 SSE body with no usable frames must not become an empty
        # successful completion.
        self.parser.check_empty()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if not self.task.done():
            self.task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(self.task, timeout=CLEANUP_TIMEOUT_SECONDS)
        # Always hand the request back, even after the idle/abort path freed the
        # slot: ``finish_request`` deletes the server-side chat and only releases
        # a lock it still owns, so this is safe and idempotent after abort.
        # The ``delete`` keyword is only passed on the sticky path so existing
        # transport implementations keep the historical call shape.
        if self.delete_on_close:
            await self.transport.finish_request(self.request_id, self.chat_id)
        else:
            await self.transport.finish_request(self.request_id, self.chat_id, delete=False)


class QwenBrowserTransport:
    """Runs Qwen web fetches inside a real browser page.

    Qwen's Aliyun WAF blocks plain HTTP and the short-lived token is refreshed
    by the web app itself. One page is kept for the process lifetime and requests
    are serialized; the provider config should therefore use max_concurrency=1.
    """

    def __init__(
        self,
        store_path: Path,
        *,
        headless: bool = True,
        channel: str = "chrome",
        timeout_ms: int = 60_000,
        profile_dir: Path | None = None,
        proxy_provider: Callable[[], tuple[int, dict[str, str]] | None] | None = None,
        proxy_failure: Callable[[int, str], None] | None = None,
    ) -> None:
        self.store_path = Path(store_path)
        self.headless = headless
        self.channel = channel
        self.timeout_ms = timeout_ms
        self.profile_dir = Path(profile_dir) if profile_dir else None
        # The pool hands out ``(index, playwright_proxy)``; only the index is
        # ever logged, never the credential-bearing mapping.
        self._proxy_provider = proxy_provider
        self._proxy_failure = proxy_failure
        self._proxy_index: int | None = None
        self._playwright: Any | None = None
        self._browser: Any | None = None
        self._context: Any | None = None
        self._page: Any | None = None
        self._start_lock = asyncio.Lock()
        self._request_lock = asyncio.Lock()
        self._queue: asyncio.Queue[dict[str, Any]] | None = None
        self._active_id: str | None = None
        # Server-side chat created for the in-flight request. Kept here so a
        # proxy failure can delete it before the page/browser is closed, when
        # ``finish_request`` can no longer reach the page.
        self._active_chat_id: str | None = None
        self._active_headers: dict[str, str] = {}
        self._closed = False
        self._verification_paused = False
        # Per-page discovery cache. A ``None`` result is cached too, for the
        # shorter retry window, so a failing discovery cannot add latency to
        # every request. A cold page never reads or writes this cache.
        self._models_cache: list[str] | None = None
        self._models_cache_expires = 0.0

    def _invalidate_models_cache(self) -> None:
        """Drop discovery state whenever the backing page/browser changes."""
        self._models_cache = None
        self._models_cache_expires = 0.0

    def _auth(self) -> dict[str, Any]:
        try:
            return TokenStore(self.store_path).provider("qwen") or {}
        except AuthStoreError as exc:
            raise NativeError(
                503,
                f"Qwen auth store is unreadable: {exc}",
                "provider_not_configured",
                verification_reason="auth",
                verification_action="browser_login",
            ) from exc

    async def _auth_async(self) -> dict[str, Any]:
        """Read the auth store off the event loop (it does blocking file I/O)."""
        return await asyncio.to_thread(self._auth)

    @property
    def _timeout_seconds(self) -> float:
        return max(self.timeout_ms / 1000.0, 0.001)

    @property
    def _cleanup_timeout_seconds(self) -> float:
        return min(self._timeout_seconds, CLEANUP_TIMEOUT_SECONDS)

    @property
    def _first_response_timeout_seconds(self) -> float:
        """Hard bound for the first round-trip, independent of long-gen timeout."""
        return min(self._timeout_seconds, FIRST_RESPONSE_TIMEOUT_SECONDS)

    def _timeout_error(self, action: str, seconds: float | None = None) -> NativeError:
        effective = self._timeout_seconds if seconds is None else max(seconds, 0.001)
        rounded = max(1, round(effective))
        return NativeError(
            503,
            f"Qwen {action} timed out after {rounded}s (WAF challenge or stalled upstream)",
            "upstream_unavailable",
        )

    async def _bounded_evaluate(
        self,
        page: Any,
        script: str,
        arg: dict[str, Any],
        *,
        action: str,
        timeout_seconds: float | None = None,
    ) -> Any:
        """Run one page.evaluate call with a hard deadline."""
        effective = self._timeout_seconds if timeout_seconds is None else timeout_seconds
        try:
            return await asyncio.wait_for(
                page.evaluate(script, arg),
                timeout=effective,
            )
        except TimeoutError as exc:
            raise self._timeout_error(action, effective) from exc

    async def _drop_response_handle(self, request_id: str) -> None:
        """Best-effort removal of the in-page response handle.

        Bounded and fully suppressed: it runs on error paths where the page is
        already suspected of being stuck.
        """
        page = self._page
        if page is None or not request_id:
            return
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await asyncio.wait_for(
                page.evaluate(
                    """({id}) => {
                        try {
                            const responses = window.__fp_qwen_responses || {};
                            delete responses[id];
                        } catch (e) {}
                    }""",
                    {"id": request_id},
                ),
                timeout=self._cleanup_timeout_seconds,
            )

    async def abort_request(self, request_id: str, task: asyncio.Task[Any]) -> None:
        """Tear down a stalled stream: cancel the reader and free the slot.

        Every step is best effort and bounded so a wedged page cannot hang the
        error path. The lock is released only when this request still owns it,
        so a later ``aclose`` cannot release a newer request's slot.
        """
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(task, timeout=self._cleanup_timeout_seconds)
        if self._active_id != request_id:
            return
        self._queue = None
        self._active_id = None
        await self._drop_response_handle(request_id)
        if self._request_lock.locked():
            self._request_lock.release()

    async def _emit(self, payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            return
        queue = self._queue
        if queue is None:
            return
        if payload.get("id") != self._active_id:
            return
        line = payload.get("line")
        if isinstance(line, str) and len(line) > MAX_SSE_LINE_CHARS:
            with contextlib.suppress(asyncio.QueueEmpty):
                queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(
                    {
                        "id": self._active_id,
                        "done": True,
                        "error": "Qwen SSE line too large",
                    }
                )
            self._queue = None
            return
        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            # The exposed browser callback must never block: bound pending
            # callbacks and fail the stream instead of buffering unbounded
            # deltas. The consumer still drains queued items before the error.
            with contextlib.suppress(asyncio.QueueEmpty):
                queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(
                    {
                        "id": self._active_id,
                        "done": True,
                        "error": "Qwen event queue overflow",
                    }
                )
            self._queue = None

    async def _close_context(self) -> None:
        """Close the current context/browser without stopping Playwright.

        Used when the persistent profile turns out to be unusable so the same
        Playwright instance can drive the isolated-context fallback.
        """
        context, browser = self._context, self._browser
        self._page = None
        self._context = None
        self._browser = None
        self._invalidate_models_cache()
        if context is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(context.close(), timeout=self._cleanup_timeout_seconds)
        if browser is not None and browser is not context:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(browser.close(), timeout=self._cleanup_timeout_seconds)

    async def _close_browser(self) -> None:
        """Release page/context/browser/Playwright, tolerating partial startup.

        Every step is bounded and best-effort: a page, context or browser that
        already crashed (or a closed window) must never hang ``aclose`` or a
        restart. References are cleared before touching the objects so a failed
        close cannot leave half-old state behind.
        """
        context, browser, playwright = self._context, self._browser, self._playwright
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None
        self._proxy_index = None
        # The page is gone, so a server-side chat can no longer be deleted.
        self._active_chat_id = None
        self._active_headers = {}
        self._invalidate_models_cache()
        if context is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(context.close(), timeout=self._cleanup_timeout_seconds)
        if browser is not None and browser is not context:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(browser.close(), timeout=self._cleanup_timeout_seconds)
        if playwright is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(playwright.stop(), timeout=self._cleanup_timeout_seconds)

    def _select_proxy(self) -> tuple[int | None, dict[str, str] | None]:
        """Resolve the egress proxy for this browser start.

        ``proxy_provider`` returns ``(pool_index, playwright_proxy)`` or
        ``None`` when no healthy proxy is available.  In the latter case the
        browser must not start: falling back to a direct connection would
        defeat the operator's egress policy.
        """
        if self._proxy_provider is None:
            return None, None
        selection = self._proxy_provider()
        if selection is None:
            raise NativeError(
                503,
                "No healthy egress proxy is available",
                "proxy_unavailable",
            )
        index, proxy = selection
        logger.info("Qwen: starting browser through egress proxy #%s", index)
        return index, proxy

    def _mark_proxy_failure(self, index: int, reason: str) -> None:
        if self._proxy_failure is None:
            return
        try:
            self._proxy_failure(index, reason)
        except Exception as exc:
            # Never log exc_info here: the callback receives Playwright's
            # credential-bearing proxy mapping.
            logger.warning("Qwen: egress proxy failure callback failed: %s", type(exc).__name__)

    async def _invalidate_browser_after_proxy_failure(self, reason: str) -> None:
        """Mark the selected proxy unhealthy and drop the dead browser.

        The next request calls ``_ensure_started`` again, so it performs a new
        proxy selection instead of reusing a page whose proxy path is gone.
        Direct mode (no proxy index) is a no-op: a local browser/WAF/stall
        failure must not close a healthy page or punish the pool.
        """
        index = self._proxy_index
        if index is None:
            return
        chat_id = self._active_chat_id
        headers = self._active_headers
        if chat_id and headers and self._page is not None:
            # Delete the server-side chat while the page can still send the
            # request; ``finish_request`` runs after the browser is gone.
            await self._bounded_cleanup(
                self._delete_chat(chat_id, headers),
                "chat delete",
            )
        self._active_chat_id = None
        self._active_headers = {}
        self._mark_proxy_failure(index, reason)
        await self._close_browser()

    async def _ensure_started(self) -> None:
        if self._closed:
            raise NativeError(503, "Qwen browser transport is closed", "native_closed")
        if self._verification_paused:
            raise NativeError(
                503,
                "Qwen browser profile is paused for manual verification; "
                "run `uv run freeproxy-verify` to finish it.",
                "verification_paused",
                verification_reason="waf",
                verification_action="browser_captcha",
            )
        if self._page is not None and not self._page.is_closed():
            return
        async with self._start_lock:
            if self._closed:
                raise NativeError(503, "Qwen browser transport is closed", "native_closed")
            if self._verification_paused:
                raise NativeError(
                    503,
                    "Qwen browser profile is paused for manual verification; "
                    "run `uv run freeproxy-verify` to finish it.",
                    "verification_paused",
                    verification_reason="waf",
                    verification_action="browser_captcha",
                )
            if self._page is not None and not self._page.is_closed():
                return
            # A closed page (for example the user closed the browser window) or
            # a partially started browser must be released *before* the new
            # Playwright/browser/context/page are created; otherwise the new
            # references overwrite the old ones and orphan a browser process.
            # ``_close_browser`` clears the references first, so a failed
            # reopen cannot leave half-old state behind.
            if (
                self._page is not None
                or self._context is not None
                or self._browser is not None
                or self._playwright is not None
            ):
                await self._close_browser()
            # Read the auth store before acquiring Playwright: the blocking read
            # must not happen after browser resources exist, so a slow or
            # cancelled read never leaves a half-started browser behind.
            auth = await self._auth_async()
            cookies = self._normalize_cookies(auth.get("cookies"))
            token = str(auth.get("token") or "")
            proxy_index, proxy = self._select_proxy()
            self._proxy_index = proxy_index

            try:
                from playwright.async_api import async_playwright

                self._playwright = await async_playwright().start()
                launch_args = ["--disable-blink-features=AutomationControlled"]
                context_options: dict[str, Any] = {}
                if proxy is None:
                    # No managed proxy: keep ambient HTTP(S)_PROXY variables out.
                    launch_args.append("--no-proxy-server")
                else:
                    context_options["proxy"] = proxy

                if self.profile_dir is not None and self.profile_dir.is_dir():
                    try:
                        self._context = await self._playwright.chromium.launch_persistent_context(
                            user_data_dir=str(self.profile_dir),
                            channel=self.channel,
                            headless=self.headless,
                            args=launch_args,
                            user_agent=USER_AGENT,
                            locale="en-US",
                            timezone_id="Europe/Paris",
                            viewport={"width": 1920, "height": 1080},
                            **context_options,
                        )
                        self._browser = self._context.browser
                        if cookies:
                            with contextlib.suppress(Exception):
                                await self._context.add_cookies(cookies)
                        if token:
                            await self._context.add_init_script(
                                "try { localStorage.setItem('token', "
                                + json.dumps(token)
                                + "); } catch (e) {}"
                            )
                        page = (
                            self._context.pages[0]
                            if self._context.pages
                            else await self._context.new_page()
                        )
                        await page.goto(
                            BASE_URL + "/",
                            wait_until="domcontentloaded",
                            timeout=self._first_response_timeout_seconds * 1000,
                        )
                        await page.expose_function("__fp_qwen_emit", self._emit)
                        self._page = page
                        self._invalidate_models_cache()
                        return
                    except Exception as exc:
                        # Do not log exc_info here: Chromium's error text and
                        # the nearby context_options can contain proxy
                        # credentials. Only the type is safe.
                        logger.warning(
                            "Qwen: persistent profile is unusable (%s); using an isolated context",
                            type(exc).__name__,
                        )
                        await self._close_context()

                try:
                    self._browser = await self._playwright.chromium.launch(
                        channel=self.channel, headless=self.headless, args=launch_args
                    )
                except Exception:
                    logger.warning(
                        "Qwen: Chrome channel %s is unavailable; falling back to Chromium",
                        self.channel,
                    )
                    self._browser = await self._playwright.chromium.launch(
                        headless=self.headless, args=launch_args
                    )
                self._context = await self._browser.new_context(
                    user_agent=USER_AGENT,
                    locale="en-US",
                    timezone_id="Europe/Paris",
                    viewport={"width": 1920, "height": 1080},
                    **context_options,
                )
                if cookies:
                    with contextlib.suppress(Exception):
                        await self._context.add_cookies(cookies)
                if token:
                    script = (
                        "try { localStorage.setItem('token', "
                        + json.dumps(token)
                        + "); } catch (e) {}"
                    )
                    await self._context.add_init_script(script)
                page = await self._context.new_page()
                await page.goto(
                    BASE_URL + "/",
                    wait_until="domcontentloaded",
                    timeout=self._first_response_timeout_seconds * 1000,
                )
                await page.expose_function("__fp_qwen_emit", self._emit)
                self._page = page
            except BaseException as exc:
                if (
                    proxy_index is not None
                    and not isinstance(exc, asyncio.CancelledError)
                    and _is_proxy_error(exc)
                ):
                    self._mark_proxy_failure(proxy_index, type(exc).__name__)
                self._invalidate_models_cache()
                await self._close_browser()
                if not isinstance(exc, Exception) or isinstance(exc, NativeError):
                    raise
                # Never log the exception text or a traceback here: Chromium
                # launch errors can embed proxy credentials and profile paths.
                logger.warning("Qwen: browser start failed (%s)", type(exc).__name__)
                raise _browser_unavailable_error() from exc

    @staticmethod
    def _normalize_cookies(raw: Any) -> list[dict[str, Any]]:
        if not isinstance(raw, list):
            return []
        out: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            value = item.get("value")
            if not name or value is None:
                continue
            cookie: dict[str, Any] = {
                "name": str(name),
                "value": str(value),
                "domain": str(item.get("domain") or ".qwen.ai"),
                "path": str(item.get("path") or "/"),
            }
            expires = item.get("expires")
            if isinstance(expires, (int, float)) and expires > 0:
                cookie["expires"] = float(expires)
            same_site = item.get("sameSite")
            if same_site in {"Strict", "Lax", "None"}:
                cookie["sameSite"] = same_site
            if isinstance(item.get("httpOnly"), bool):
                cookie["httpOnly"] = item["httpOnly"]
            if isinstance(item.get("secure"), bool):
                cookie["secure"] = item["secure"]
            out.append(cookie)
        return out

    async def _token(self) -> str:
        page = self._page
        if page is None:
            raise NativeError(503, "Qwen browser is not started", "upstream_unavailable")
        # Resolving the short-lived token is a first round-trip: bound it so a
        # wedged page cannot sit on the provider timeout.
        effective = self._first_response_timeout_seconds
        for attempt in range(30):
            try:
                token = await asyncio.wait_for(
                    page.evaluate("() => localStorage.getItem('token')"),
                    timeout=effective,
                )
            except TimeoutError as exc:
                raise self._timeout_error("token lookup", effective) from exc
            except Exception:
                token = None
            if token:
                return str(token)
            if attempt == 3:
                with contextlib.suppress(Exception):
                    await page.reload(
                        wait_until="domcontentloaded",
                        timeout=max(1, round(effective * 1000)),
                    )
            await asyncio.sleep(0.5)
        raise NativeError(
            401,
            "Qwen session token is missing or expired; run `uv run freeproxy-auth login qwen`.",
            "upstream_auth_error",
            verification_reason="auth",
            verification_action="browser_login",
        )

    def _remember_models(self, models: list[str] | None) -> list[str] | None:
        """Cache a discovery result: success TTL or short failure retry window."""
        if models:
            self._models_cache = list(models)
            self._models_cache_expires = time.monotonic() + MODEL_CACHE_TTL_SECONDS
            return list(models)
        self._models_cache = None
        self._models_cache_expires = time.monotonic() + MODEL_DISCOVERY_RETRY_SECONDS
        return None

    async def list_models(self) -> list[str] | None:
        """Read the account's model list from an already-started page.

        Never launches a browser: ``/v1/models`` must not start Playwright.
        A successful read is cached for ``MODEL_CACHE_TTL_SECONDS``; failures
        (page gone, WAF, timeout, malformed body) are cached for the shorter
        ``MODEL_DISCOVERY_RETRY_SECONDS`` so they do not add latency to every
        request. A cold page (``self._page is None``) is never cached.
        """
        page = self._page
        if page is None:
            return None
        if time.monotonic() < self._models_cache_expires:
            return None if self._models_cache is None else list(self._models_cache)
        try:
            result = await asyncio.wait_for(
                page.evaluate(
                    """async ({url}) => {
                        try {
                            const res = await fetch(url, {
                                method: 'GET',
                                credentials: 'include',
                                headers: {Accept: 'application/json'},
                            });
                            const text = await res.text();
                            let data = null;
                            try { data = JSON.parse(text); } catch (e) {}
                            return {status: res.status, data, text: text.slice(0, 4000)};
                        } catch (error) {
                            return {status: 0, error: String(error)};
                        }
                    }""",
                    {"url": BASE_URL + MODELS_PATH},
                ),
                timeout=self._first_response_timeout_seconds,
            )
        except Exception as exc:
            logger.debug("Qwen model discovery failed: %s", type(exc).__name__)
            return self._remember_models(None)
        if not isinstance(result, dict):
            return self._remember_models(None)
        status = int(result.get("status") or 0)
        body_text = result.get("text")
        if _waf_hint(body_text):
            logger.debug("Qwen model discovery hit an Aliyun WAF challenge")
            return self._remember_models(None)
        if status != 200:
            logger.debug("Qwen model discovery returned HTTP %s", status)
            return self._remember_models(None)
        data = result.get("data")
        if isinstance(data, dict) and data.get("success") is False:
            logger.debug("Qwen model discovery was rejected upstream")
            return self._remember_models(None)
        models = _parse_models_payload(data)
        if models is None:
            logger.debug("Qwen model discovery returned no model ids")
        return self._remember_models(models)

    def _headers(self, token: str, auth: dict[str, Any]) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "*/*",
            "Authorization": f"Bearer {token}",
            "X-Request-Id": str(uuid.uuid4()),
        }
        baxia = auth.get("baxia_headers")
        if isinstance(baxia, dict):
            for key, value in baxia.items():
                if not isinstance(key, str) or key.lower() in _FILTERED_HEADERS:
                    continue
                if value is None:
                    continue
                headers[key] = str(value)
        return headers

    async def _create_chat(self, model: str, headers: dict[str, str], title: str) -> str:
        page = self._page
        if page is None:
            raise NativeError(503, "Qwen browser is not started", "upstream_unavailable")
        payload = build_create_chat_payload(model, title)
        try:
            result = await self._bounded_evaluate(
                page,
                """async ({url, payload, headers}) => {
                    try {
                        const res = await fetch(url, {
                            method: 'POST',
                            credentials: 'include',
                            headers,
                            body: JSON.stringify(payload),
                        });
                        const text = await res.text();
                        let data = null;
                        try { data = JSON.parse(text); } catch (e) {}
                        return {status: res.status, data, text: text.slice(0, 4000)};
                    } catch (error) {
                        return {status: 0, error: String(error)};
                    }
                }""",
                {
                    "url": BASE_URL + CREATE_CHAT_PATH,
                    "payload": payload,
                    "headers": headers,
                },
                action="create-chat",
                timeout_seconds=self._first_response_timeout_seconds,
            )
        except NativeError as exc:
            if exc.code == "upstream_unavailable":
                await self._invalidate_browser_after_proxy_failure("browser request failed")
            raise
        status = int(result.get("status") or 0)
        data = result.get("data")
        if status == 0:
            await self._invalidate_browser_after_proxy_failure("browser request failed")
            raise NativeError(
                503,
                f"Qwen create-chat failed: {str(result.get('error'))[:300]}",
                "upstream_unavailable",
            )
        fragments = (data, result.get("text"))
        if _looks_model_not_found(*fragments):
            raise _model_not_found_error(model)
        if _looks_waf(*fragments):
            raise _waf_error(*fragments)
        if _looks_auth_expired(*fragments) or status in {401, 403}:
            raise _auth_expired_error()
        if status >= 400:
            raise NativeError(
                429 if status == 429 else 502,
                f"Qwen create-chat failed (HTTP {status}): {str(result.get('text') or '')[:300]}",
                "upstream_error",
            )
        if not isinstance(data, dict) or data.get("success") is False:
            detail = ""
            if isinstance(data, dict):
                detail = str(data.get("message") or data.get("detail") or data)[:300]
            else:
                detail = str(result.get("text") or "")[:300]
            raise NativeError(502, f"Qwen create-chat rejected: {detail}", "upstream_error")
        chat = data.get("data")
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        if not chat_id:
            raise NativeError(502, "Qwen create-chat response has no chat id", "upstream_error")
        return str(chat_id)

    async def _delete_chat(self, chat_id: str, headers: dict[str, str]) -> int | None:
        page = self._page
        if page is None or not chat_id:
            return None
        try:
            status = await asyncio.wait_for(
                page.evaluate(
                    """async ({url, headers}) => {
                        try {
                            const res = await fetch(url, {
                                method: 'DELETE',
                                credentials: 'include',
                                headers,
                            });
                            return res.status;
                        } catch (e) {
                            return 0;
                        }
                    }""",
                    {"url": BASE_URL + f"/api/v2/chats/{chat_id}", "headers": headers},
                ),
                timeout=self._cleanup_timeout_seconds,
            )
        except Exception as exc:
            logger.debug("Qwen chat cleanup failed: %s", type(exc).__name__)
            return None
        code = status if isinstance(status, int) else 0
        if not 200 <= code < 300:
            logger.debug("Qwen chat cleanup returned HTTP %s", code)
        return code

    async def delete_chat(self, chat_id: str) -> None:
        """Best-effort deletion of a chat created outside an active request."""
        if not chat_id:
            return
        await self._ensure_started()
        auth = await self._bounded_cleanup(self._auth_async(), "auth store")
        token = await self._bounded_cleanup(self._token(), "token lookup")
        if not token:
            return
        headers = self._headers(str(token), auth if isinstance(auth, dict) else {})
        await self._bounded_cleanup(self._delete_chat(chat_id, headers), "chat delete")

    async def open_completion(
        self,
        prompt: str,
        model: str,
        tools: list[dict[str, Any]],
        *,
        chat_id: str | None = None,
        parent_id: str | None = None,
        delete_on_close: bool = True,
    ) -> QwenCompletion:
        """Open a Qwen completion, optionally continuing an existing chat.

        ``chat_id``/``parent_id`` reuse a server-side chat (no create call) and
        ``delete_on_close=False`` keeps it after the stream ends. Only a chat
        created by this call is tracked for proxy-failure cleanup, so a reused
        chat is never deleted by this transport's error paths.
        """
        await self._ensure_started()
        await self._request_lock.acquire()
        committed = False
        request_id: str | None = None
        chat_id = chat_id or None
        reused = chat_id is not None
        headers: dict[str, str] = {}
        try:
            if self._verification_paused:
                raise NativeError(
                    503,
                    "Qwen browser profile is paused for manual verification; "
                    "run `uv run freeproxy-verify` to finish it.",
                    "verification_paused",
                    verification_reason="waf",
                    verification_action="browser_captcha",
                )
            if self._page is None or self._page.is_closed():
                # The previous request may have invalidated the browser after
                # this one queued for the request lock.
                await self._ensure_started()
            # An explicit model outside the static lineup is passed upstream as
            # requested (cold start cannot know the account list yet). Now that
            # the page is warm, one best-effort discovery call can reject a name
            # the account does not expose before a chat is created. The
            # transport cache keeps this off the hot path for account-only
            # models; a discovery exception is not allowed to turn the request
            # into a 500.
            if model.casefold() not in {candidate.casefold() for candidate in MODELS}:
                try:
                    known = await self.list_models()
                except Exception as exc:
                    logger.debug(
                        "Qwen model discovery failed on request path: %s",
                        type(exc).__name__,
                    )
                    known = None
                if known and model.casefold() not in {candidate.casefold() for candidate in known}:
                    raise _model_not_found_error(model)
            auth = await self._auth_async()
            try:
                token = await self._token()
            except NativeError as exc:
                if exc.code == "upstream_unavailable":
                    await self._invalidate_browser_after_proxy_failure("browser request failed")
                raise
            headers = self._headers(token, auth)
            if not reused:
                chat_id = await self._create_chat(model, headers, "OpenAI request")
                # Remember only a chat created here: proxy invalidation must
                # never delete a chat that a sticky session reused.
                self._active_chat_id = chat_id
                self._active_headers = dict(headers)
            assert chat_id is not None
            payload = build_chat_payload(prompt, model, chat_id, parent_id=parent_id)
            request_id = uuid.uuid4().hex
            page = self._page
            assert page is not None
            try:
                started = await self._bounded_evaluate(
                    page,
                    """async ({id, url, payload, headers}) => {
                        try {
                            const res = await fetch(url, {
                                method: 'POST',
                                credentials: 'include',
                                headers,
                                body: JSON.stringify(payload),
                            });
                            const contentType = res.headers.get('content-type') || '';
                            if (!res.ok) {
                                const text = await res.text();
                                return {status: res.status, contentType, errorText: text.slice(0, 4000)};
                            }
                            if (!contentType.toLowerCase().includes('text/event-stream')) {
                                const text = await res.text();
                                return {status: res.status, contentType, nonSse: text.slice(0, 4000)};
                            }
                            window.__fp_qwen_responses = window.__fp_qwen_responses || {};
                            window.__fp_qwen_responses[id] = res;
                            return {status: res.status, contentType, ok: true};
                        } catch (error) {
                            return {status: 0, error: String(error)};
                        }
                    }""",
                    {
                        "id": request_id,
                        "url": BASE_URL + f"{CHAT_API_PATH}?chat_id={chat_id}",
                        "payload": payload,
                        "headers": headers,
                    },
                    action="completion",
                    timeout_seconds=self._first_response_timeout_seconds,
                )
            except NativeError as exc:
                if exc.code == "upstream_unavailable":
                    await self._invalidate_browser_after_proxy_failure("browser request failed")
                raise
            status = int(started.get("status") or 0)
            if status == 0:
                await self._invalidate_browser_after_proxy_failure("browser request failed")
                raise NativeError(
                    503,
                    f"Qwen browser request failed: {str(started.get('error'))[:300]}",
                    "upstream_unavailable",
                )
            fragments = (started.get("errorText"), started.get("nonSse"))
            if _looks_model_not_found(*fragments):
                raise _model_not_found_error(model)
            if _looks_waf(*fragments):
                raise _waf_error(*fragments)
            if _looks_auth_expired(*fragments) or status in {401, 403}:
                raise _auth_expired_error()
            if status >= 400:
                hint = _waf_hint(started.get("errorText"))
                raise NativeError(
                    429 if status == 429 else 502,
                    f"Qwen completion failed (HTTP {status}){hint}: "
                    f"{str(started.get('errorText') or '')[:300]}",
                    "upstream_error",
                )
            if started.get("nonSse") is not None:
                hint = _waf_hint(started.get("nonSse"))
                raise NativeError(
                    502,
                    f"Qwen returned a non-SSE response{hint}: {str(started.get('nonSse'))[:300]}",
                    "upstream_error",
                )
            queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1024)
            self._queue = queue
            self._active_id = request_id
            task = asyncio.create_task(self._read_stream(page, request_id))
            completion = QwenBrowserCompletion(
                self,
                task,
                queue,
                request_id,
                chat_id,
                QwenStreamParser(model),
                model=model,
                idle_seconds=self._timeout_seconds,
                delete_on_close=delete_on_close,
                prompt=prompt,
            )
            committed = True
            return completion
        finally:
            if not committed:
                try:
                    # A chat created before the failed start would otherwise
                    # leak server-side; delete it while the slot is still ours,
                    # bounded so a wedged page cannot hang the error path. If a
                    # proxy invalidation already closed the browser it has
                    # cleared these fields and performed the delete itself.
                    if self._active_chat_id is not None:
                        delete_headers = {
                            **self._active_headers,
                            "X-Request-Id": str(uuid.uuid4()),
                        }
                        await self._bounded_cleanup(
                            self._delete_chat(self._active_chat_id, delete_headers),
                            "chat delete",
                        )
                finally:
                    # A second cancellation can land inside the bounded delete
                    # (CancelledError is BaseException, not Exception). Always
                    # clear state and release the slot before awaiting the
                    # response-handle cleanup, so a cancelled request cannot
                    # leave the transport locked.
                    self._active_chat_id = None
                    self._active_headers = {}
                    self._queue = None
                    self._active_id = None
                    if self._request_lock.locked():
                        self._request_lock.release()
                    if request_id is not None:
                        await self._drop_response_handle(request_id)

    async def _read_stream(self, page: Any, request_id: str) -> None:
        """Drain the in-page SSE body.

        No total deadline here: legitimate completions can stream for minutes.
        ``QwenBrowserCompletion`` enforces an idle timeout per event instead.
        """
        await page.evaluate(
            """async ({id}) => {
                const emit = (data) => window.__fp_qwen_emit({id, ...data});
                try {
                    const responses = window.__fp_qwen_responses || {};
                    const res = responses[id];
                    delete responses[id];
                    if (!res) {
                        emit({done: true, error: 'Qwen response handle is missing'});
                        return;
                    }
                    const reader = res.body.getReader();
                    const decoder = new TextDecoder();
                    let buffer = '';
                    while (true) {
                        const {done, value} = await reader.read();
                        if (done) break;
                        buffer += decoder.decode(value, {stream: true});
                        let index;
                        while ((index = buffer.indexOf('\\n')) >= 0) {
                            if (index > 1000000) throw new Error('SSE line too large');
                            let line = buffer.slice(0, index);
                            buffer = buffer.slice(index + 1);
                            if (line.endsWith('\\r')) line = line.slice(0, -1);
                            if (line.startsWith('data:')) {
                                emit({line: line.slice(5).trimStart()});
                            }
                        }
                        if (buffer.length > 1000000) throw new Error('SSE line buffer too large');
                    }
                    if (buffer.length > 1000000) throw new Error('SSE line buffer too large');
                    if (buffer.startsWith('data:')) {
                        emit({line: buffer.slice(5).trimStart()});
                    }
                    emit({done: true, status: res.status});
                } catch (error) {
                    emit({done: true, error: String(error)});
                }
            }""",
            {"id": request_id},
        )

    async def _bounded_cleanup(self, awaitable: Any, label: str) -> Any:
        """Await one cleanup step under the cleanup deadline, swallowing errors.

        Cleanup runs on normal completion, error paths and client disconnects.
        A wedged page or slow auth store must never turn teardown into a hang.
        """
        try:
            return await asyncio.wait_for(awaitable, timeout=self._cleanup_timeout_seconds)
        except Exception as exc:
            # Never log the exception text or a traceback: Playwright errors can
            # embed the request URL (and therefore the upstream chat id).
            logger.debug("Qwen cleanup step '%s' failed (%s)", label, type(exc).__name__)
            return None

    async def finish_request(self, request_id: str, chat_id: str, *, delete: bool = True) -> None:
        owned = self._active_id == request_id
        try:
            if owned:
                self._queue = None
                self._active_id = None
            await self._drop_response_handle(request_id)
            if delete:
                auth = await self._bounded_cleanup(self._auth_async(), "auth store")
                token = await self._bounded_cleanup(self._token(), "token lookup")
                if token and chat_id:
                    headers = self._headers(str(token), auth if isinstance(auth, dict) else {})
                    await self._bounded_cleanup(self._delete_chat(chat_id, headers), "chat delete")
        finally:
            if owned or self._active_chat_id == chat_id:
                self._active_chat_id = None
                self._active_headers = {}
            # Only release the slot we still own; a stalled request may have
            # freed it already and a newer request may hold it now.
            if owned and self._request_lock.locked():
                self._request_lock.release()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._close_browser()

    async def release_profile(self) -> None:
        """Hand the persistent Chrome profile to a human verifier.

        Waits for the current request and any in-flight browser start, then
        marks the transport paused and closes page/context/browser/Playwright.
        Lock order is ``_request_lock`` -> ``_start_lock``; ``_ensure_started``
        only takes ``_start_lock``, so the pair cannot deadlock.
        """
        if self._closed:
            raise NativeError(503, "Qwen browser transport is closed", "native_closed")
        try:
            await asyncio.wait_for(
                self._request_lock.acquire(),
                timeout=PROFILE_RELEASE_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            raise NativeError(
                503,
                "Qwen browser profile is still busy with an active request; retry shortly",
                "provider_busy",
            ) from None
        try:
            try:
                await asyncio.wait_for(
                    self._start_lock.acquire(),
                    timeout=PROFILE_RELEASE_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                raise NativeError(
                    503,
                    "Qwen browser profile is still starting; retry shortly",
                    "provider_busy",
                ) from None
            try:
                self._verification_paused = True
                self._queue = None
                self._active_id = None
                await self._close_browser()
            finally:
                if self._start_lock.locked():
                    self._start_lock.release()
        finally:
            if self._request_lock.locked():
                self._request_lock.release()

    async def resume_profile(self) -> None:
        """Un-pause the transport; the browser restarts lazily on the next request."""
        self._verification_paused = False


class QwenService:
    def __init__(
        self,
        store_path: Path,
        transport: QwenTransport,
        *,
        model_ttl_seconds: float = MODEL_CACHE_TTL_SECONDS,
        chat_sessions: ChatSessionRegistry | None = None,
        provider_id: str = "qwen",
    ) -> None:
        self.store_path = Path(store_path)
        self.transport = transport
        self.chat_sessions = chat_sessions
        self.provider_id = provider_id
        ttl = float(model_ttl_seconds)
        self.model_ttl_seconds = ttl if math.isfinite(ttl) and ttl > 0 else MODEL_CACHE_TTL_SECONDS
        self._models: list[str] | None = None
        self._models_expires_at = 0.0
        self._models_retry_at = 0.0
        self._models_lock = asyncio.Lock()
        self._models_task: asyncio.Task[None] | None = None

    def configured(self) -> bool:
        try:
            data = TokenStore(self.store_path).provider("qwen") or {}
        except AuthStoreError:
            return False
        return bool(data.get("token"))

    async def models(self) -> list[str]:
        """Return the account's discovered models, or the static fallback.

        Discovery is best-effort and bounded by the transport's first-response
        timeout. Failures are cached for a short retry window so a stalled page
        cannot add that latency to every ``/v1/models`` call.
        """
        now = time.monotonic()
        if self._models is not None and now < self._models_expires_at:
            return list(self._models)
        if now < self._models_retry_at:
            return list(self._models or MODELS)
        async with self._models_lock:
            now = time.monotonic()
            if self._models is not None and now < self._models_expires_at:
                return list(self._models)
            if now < self._models_retry_at:
                return list(self._models or MODELS)
            discovered = await self._discover_models()
            now = time.monotonic()
            if discovered:
                self._models = discovered
                self._models_expires_at = now + self.model_ttl_seconds
                self._models_retry_at = 0.0
                return list(discovered)
            self._models_retry_at = now + MODEL_DISCOVERY_RETRY_SECONDS
            return list(self._models or MODELS)

    async def _discover_models(self) -> list[str] | None:
        discover = getattr(self.transport, "list_models", None)
        if not callable(discover):
            return None
        try:
            discovered = await discover()
        except Exception as exc:
            logger.debug("Qwen model discovery failed: %s", type(exc).__name__)
            return None
        if not isinstance(discovered, list):
            return None
        models: list[str] = []
        seen: set[str] = set()
        for item in discovered:
            if not isinstance(item, str):
                continue
            model = item.strip()
            if not model or model in seen:
                continue
            seen.add(model)
            models.append(model)
        return models or None

    def _schedule_models_refresh(self) -> None:
        """Warm the cache after a chat made the browser page ready.

        Only runs against a started browser transport; the task is owned by
        the service and cancelled in :meth:`aclose` (app shutdown).
        """
        if getattr(self.transport, "_page", None) is None:
            return
        if not callable(getattr(self.transport, "list_models", None)):
            return
        now = time.monotonic()
        if self._models is not None and now < self._models_expires_at:
            return
        if self._models_task is not None and not self._models_task.done():
            return
        self._models_task = asyncio.create_task(self._refresh_models())

    async def _refresh_models(self) -> None:
        try:
            await self.models()
        except Exception as exc:
            logger.debug("Qwen background model discovery failed: %s", type(exc).__name__)

    async def aclose(self) -> None:
        task, self._models_task = self._models_task, None
        if task is None:
            return
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    def _model(self, payload: dict[str, Any]) -> str:
        # ``strict`` preserves an explicit account-only model on a cold start;
        # before discovery ``self._models`` is None, so the non-strict mode would
        # silently replace it with DEFAULT_MODEL. The transport validates the
        # name against the account list once the browser page is warm.
        return normalize_model(
            str(payload.get("model") or DEFAULT_MODEL),
            strict=True,
        )

    def _auth(self) -> dict[str, Any]:
        try:
            return TokenStore(self.store_path).provider("qwen") or {}
        except AuthStoreError as exc:
            raise NativeError(
                503,
                f"Qwen auth store is unreadable: {exc}",
                "provider_not_configured",
                verification_reason="auth",
                verification_action="browser_login",
            ) from exc

    async def _auth_async(self) -> dict[str, Any]:
        """Read auth once for a sticky plan off the event loop."""
        return await asyncio.to_thread(self._auth)

    async def _prepare_turn(
        self,
        payload: dict[str, Any],
        chat_key: str | None,
    ) -> tuple[str, str, _StickyTurn | None]:
        """Resolve auth, the sticky plan and the prompt for one request.

        Sticky chat is wired here but must stay disabled in ``providers.json``
        until ``scripts/probe_chat_reuse.py --provider qwen`` reports
        ``context_ok=true``: the Qwen ``t2t`` backend may accept ``chat_id``/
        ``parent_id`` without mixing the previous turns into the model context.
        """
        model = self._model(payload)
        plan = ChatPlan(reuse=False)
        turn: _StickyTurn | None = None
        if chat_key and self.chat_sessions is not None:
            auth = await self._auth_async()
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
                    logger.warning("Qwen chat-session plan failed; starting a new upstream chat")
                    plan = ChatPlan(reuse=False)
            turn = _StickyTurn(
                plan=plan,
                chat_key=chat_key,
                auth_epoch=auth_epoch,
                payload=payload,
                model=model,
            )
        return self._prompt(payload, plan), model, turn

    @staticmethod
    def _prompt(payload: dict[str, Any], plan: ChatPlan) -> str:
        messages = payload.get("messages")
        if plan.reuse and plan.delta_start is not None and isinstance(messages, list):
            return format_delta_prompt(messages, plan.delta_start, max_chars=MAX_PROMPT_CHARS)
        return format_prompt(payload, max_chars=MAX_PROMPT_CHARS)

    async def _open_completion(
        self,
        prompt: str,
        model: str,
        tools: list[dict[str, Any]],
        turn: _StickyTurn | None,
    ) -> QwenCompletion:
        if turn is None:
            # Keep the historical call shape for stateless transports.
            return await self.transport.open_completion(prompt, model, tools)
        plan = turn.plan
        try:
            completion = await self.transport.open_completion(
                prompt,
                model,
                tools,
                chat_id=plan.chat_id,
                parent_id=plan.parent_message_id,
                delete_on_close=not plan.reuse,
            )
        except BaseException:
            if plan.reuse:
                # The reused chat may now be in an unknown state; the next
                # request must rebuild context with a full prompt.
                await self._mark_dirty_key(turn.chat_key)
            raise
        completion.sticky = turn
        completion.prompt = prompt
        return completion

    @staticmethod
    def _reply_message(
        content: str,
        tool_calls: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        reply_message: dict[str, Any] = {
            "role": "assistant",
            "content": content or None,
        }
        if tool_calls:
            reply_message["tool_calls"] = tool_calls
        return reply_message

    async def _commit_turn(
        self,
        completion: QwenCompletion,
        *,
        reply_message: Mapping[str, Any],
    ) -> bool:
        """Persist a completed sticky turn; never break the delivered answer."""
        turn = getattr(completion, "sticky", None)
        if turn is None or self.chat_sessions is None:
            return False
        if getattr(completion, "turn_committed", False):
            return True
        parser = completion.parser
        try:
            await self.chat_sessions.commit(
                provider_id=self.provider_id,
                conversation_key=turn.chat_key,
                payload=turn.payload,
                model=turn.model,
                auth_epoch=turn.auth_epoch,
                chat_id=completion.chat_id,
                parent_message_id=parser.response_id,
                reply_message=reply_message,
            )
        except Exception:  # noqa: BLE001 - persistence must not fail a served turn
            logger.warning(
                "could not persist Qwen chat session; the next turn will start a new chat"
            )
            await self._mark_dirty_turn(completion)
            return False
        if not parser.response_id:
            # Qwen cannot reliably continue a chat without the upstream response
            # id; keep the record but force a fresh chat next turn.
            await self._mark_dirty_turn(completion)
        else:
            # A committed chat must outlive its stream.
            completion.delete_on_close = False
        completion.turn_committed = True
        return True

    async def _mark_dirty_key(self, chat_key: str) -> None:
        """Best-effort invalidation by conversation key."""
        if self.chat_sessions is None:
            return
        try:
            await self.chat_sessions.mark_dirty(self.provider_id, chat_key)
        except Exception:  # noqa: BLE001 - invalidation must not fail the request
            logger.warning("could not mark Qwen chat session dirty; the record may stay reusable")

    async def _mark_dirty_turn(self, completion: QwenCompletion) -> None:
        """Invalidate the sticky chat after a failed/aborted turn (best effort)."""
        turn = getattr(completion, "sticky", None)
        if turn is None or self.chat_sessions is None:
            return
        if getattr(completion, "turn_committed", False) or getattr(completion, "turn_dirty", False):
            return
        await self._mark_dirty_key(turn.chat_key)
        completion.turn_dirty = True

    async def open_stream(
        self,
        payload: dict[str, Any],
        *,
        chat_key: str | None = None,
    ) -> QwenCompletion:
        prompt, model, turn = await self._prepare_turn(payload, chat_key)
        tools: list[dict[str, Any]] = (
            payload["tools"] if isinstance(payload.get("tools"), list) else []
        )
        return await self._open_completion(prompt, model, tools, turn)

    async def _read(
        self,
        payload: dict[str, Any],
        *,
        chat_key: str | None = None,
    ) -> tuple[str, QwenCompletion]:
        prompt, model, turn = await self._prepare_turn(payload, chat_key)
        tools: list[dict[str, Any]] = (
            payload["tools"] if isinstance(payload.get("tools"), list) else []
        )
        completion = await self._open_completion(prompt, model, tools, turn)
        try:
            async for _content, _reasoning in completion.deltas():
                pass
            completion.parser.check_empty()
        except BaseException:
            await self._mark_dirty_turn(completion)
            await completion.aclose()
            raise
        return prompt, completion

    async def chat(
        self,
        payload: dict[str, Any],
        *,
        chat_key: str | None = None,
    ) -> dict[str, Any]:
        model = self._model(payload)
        prompt, completion = await self._read(payload, chat_key=chat_key)
        parser = completion.parser
        tools: list[dict[str, Any]] = (
            payload["tools"] if isinstance(payload.get("tools"), list) else []
        )
        try:
            if not (parser.saw_finish or getattr(parser, "saw_done", False)):
                # Mirror the streaming path: a clean EOF after content but
                # without a terminal frame is a truncated upstream turn, never
                # a normal completion. Partial content is not committed.
                await self._mark_dirty_turn(completion)
                raise NativeError(
                    502,
                    "Qwen stream ended before a terminal frame",
                    "stream_incomplete",
                )
            tool_calls = None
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
                        "Qwen returned malformed tool-call markup",
                        "malformed_tool_call",
                    )
            await self._commit_turn(
                completion,
                reply_message=self._reply_message(content, tool_calls),
            )
            response = openai_response(
                model, content, parser.reasoning, tool_calls, finish_reason, prompt
            )
            self._schedule_models_refresh()
            return response
        except BaseException:
            await self._mark_dirty_turn(completion)
            raise
        finally:
            # The commit above sets delete_on_close=False for a reusable chat,
            # so this close never removes it; a failed new chat is removed.
            await completion.aclose()

    async def stream_chat(
        self, payload: dict[str, Any], completion: QwenCompletion
    ) -> AsyncIterator[bytes]:
        """Stream the completion and finalize the sticky turn.

        A successful turn is committed in :meth:`_stream_chat_body` before the
        final ``[DONE]``. The body closes the upstream completion after that
        commit; this wrapper repeats the ``mark_dirty``/``aclose`` cleanup for
        cancellation and unexpected errors.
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
        self, payload: dict[str, Any], completion: QwenCompletion
    ) -> AsyncIterator[bytes]:
        model = self._model(payload)
        prompt = getattr(completion, "prompt", "") or format_prompt(
            payload, max_chars=MAX_PROMPT_CHARS
        )
        tools: list[dict[str, Any]] = (
            payload["tools"] if isinstance(payload.get("tools"), list) else []
        )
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
            parser.check_empty()
        except NativeError as exc:
            failure = exc
        except httpx.HTTPError as exc:
            failure = native_network_error("Qwen", exc)

        if failure is not None:
            await self._mark_dirty_turn(completion)
            await completion.aclose()
            yield openai_error_event(failure.message, failure.code)
            yield b"data: [DONE]\n\n"
            return

        if not (parser.saw_finish or getattr(parser, "saw_done", False)):
            # A clean EOF without a terminal frame is a truncated turn: never
            # report a normal finish or commit it as reusable.
            await self._mark_dirty_turn(completion)
            await completion.aclose()
            yield openai_error_event(
                "Qwen stream ended before a terminal frame",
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
                    await self._mark_dirty_turn(completion)
                    await completion.aclose()
                    yield openai_error_event(
                        "Qwen returned malformed tool-call markup",
                        "malformed_tool_call",
                    )
                    yield b"data: [DONE]\n\n"
                    return

        await self._commit_turn(
            completion,
            reply_message=self._reply_message(content, tool_calls),
        )
        # Commit first: it may disable deletion for a new chat. Then release the
        # upstream slot before the final OpenAI chunks are delivered.
        await completion.aclose()

        if tools:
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
            usage=(
                parser.usage
                if parser.usage
                else {
                    "prompt_tokens": max(1, len(prompt) // 4),
                    "completion_tokens": max(0, (len(content) + len(parser.reasoning)) // 4),
                    "total_tokens": max(1, len(prompt) // 4)
                    + max(0, (len(content) + len(parser.reasoning)) // 4),
                }
            ),
        )
        yield b"data: [DONE]\n\n"
        self._schedule_models_refresh()


def create_qwen_app(
    store_path: Path | str | None = None,
    *,
    transport: QwenTransport | None = None,
    headless: bool = True,
    model_ttl_seconds: float = MODEL_CACHE_TTL_SECONDS,
    proxy_provider: Callable[[], tuple[int, dict[str, str]] | None] | None = None,
    proxy_failure: Callable[[int, str], None] | None = None,
    chat_sessions: ChatSessionRegistry | None = None,
    provider_id: str = "qwen",
) -> FastAPI:
    paths = AuthPaths.from_env()
    resolved_store = Path(store_path or paths.store)
    if transport is None:
        transport = QwenBrowserTransport(
            resolved_store,
            headless=headless,
            channel=paths.browser_channel,
            timeout_ms=paths.timeout_seconds * 1000,
            profile_dir=paths.browser_profile("qwen"),
            proxy_provider=proxy_provider,
            proxy_failure=proxy_failure,
        )
    service = QwenService(
        resolved_store,
        transport,
        model_ttl_seconds=model_ttl_seconds,
        chat_sessions=chat_sessions,
        provider_id=provider_id,
    )
    app = FastAPI()

    async def close() -> None:
        await service.aclose()
        await transport.aclose()

    app.state.service = service
    app.state.close = close
    app.state.profile_controller = transport
    # Sticky chat stays opt-in through the provider's ``chat_reuse`` flag; the
    # registry is wired here so a gateway-supplied key enables plan/commit.
    app.state.chat_sessions = chat_sessions

    @app.get("/health")
    async def health() -> JSONResponse:
        configured = await asyncio.to_thread(service.configured)
        return JSONResponse(
            status_code=200 if configured else 503,
            content={"healthy": configured, "mode": "native-qwen"},
        )

    @app.get("/v1/models")
    async def models() -> dict[str, Any]:
        available = await service.models()
        return {
            "object": "list",
            "data": [
                {"id": model, "object": "model", "created": 0, "owned_by": "qwen"}
                for model in available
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
        # Internal sticky-chat correlation. It is set by the gateway only for
        # chat_reuse providers and is never forwarded upstream.
        chat_key = request.headers.get("x-freeproxy-chat-key") or None
        try:
            if not await asyncio.to_thread(service.configured):
                raise NativeError(
                    503,
                    "Qwen token is not configured. Run `uv run freeproxy-auth login qwen`.",
                    "provider_not_configured",
                    verification_reason="auth",
                    verification_action="browser_login",
                )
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
            failure = native_network_error("Qwen", exc)
            logger.warning("native Qwen network error: %s", type(exc).__name__)
            return JSONResponse(
                status_code=failure.status_code,
                content=native_error_body(failure),
            )
        except Exception as exc:
            logger.warning("native Qwen error: %s", type(exc).__name__)
            return JSONResponse(
                status_code=502,
                content={
                    "error": {
                        "message": "Native Qwen error; check gateway logs",
                        "type": "upstream_error",
                        "code": "native_error",
                        "param": None,
                    }
                },
            )

    return app
