"""Experimental native provider for Arena.ai (browser-driven, cookie auth).

Arena.ai is an evaluation platform, not an official inference API. This adapter
exists only as an opt-in experiment in this fork; it relies on a real signed-in
browser session. It is controlled by ``enabled`` in ``config/providers.json``;
the upstream project leaves it disabled.

The implementation intentionally mirrors the Qwen browser transport: Playwright
keeps one page inside ``arena.ai`` and every upstream call is executed with
``page.evaluate(fetch(...))`` so Cloudflare cookies and the page origin are
preserved. It does not bypass an interactive challenge: the user completes any
Cloudflare/reCAPTCHA challenge manually during ``freeproxy-auth login arena``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..auth.paths import AuthPaths
from ..auth.store import AuthStoreError, TokenStore, has_arena_cookies
from ..errors import EgressDestinationDenied
from ..retry import parse_retry_after
from .common import (
    NativeError,
    format_prompt,
    native_error_body,
    native_network_error,
    openai_chunk,
    openai_error_event,
    openai_response,
)
from .common import (
    is_proxy_error as _is_proxy_error,
)

logger = logging.getLogger(__name__)

BASE_URL = "https://arena.ai"
DIRECT_URL = BASE_URL + "/?mode=direct"
MODEL_CATALOG_PATH = "/nextjs-api/model-catalog"
CREATE_EVALUATION_PATH = "/nextjs-api/stream/create-evaluation"
POST_EVALUATION_PATH = "/nextjs-api/stream/post-to-evaluation"

RECAPTCHA_SITEKEY = "6LeTGMcsAAAAALuIlkVwIxaAuZA8VledA6d3Nnb0"
RECAPTCHA_ACTION = "chat_submit"

MODEL_CACHE_TTL_SECONDS = 300.0
# A failed catalog GET is a 15-second timeout; do not repeat it for every chat
# request while Arena is down.
MODEL_FAILURE_TTL_SECONDS = 10.0
FIRST_RESPONSE_TIMEOUT_SECONDS = 60.0
CLEANUP_TIMEOUT_SECONDS = 5.0
PROFILE_RELEASE_TIMEOUT_SECONDS = 10.0
# Per-event idle timeout, independent of FP_AUTH_TIMEOUT_SECONDS: a silent
# stream should fail before the browser session itself times out.
ARENA_IDLE_TIMEOUT_SECONDS = 90.0
MAX_SSE_LINE_CHARS = 1_000_000
MAX_PROMPT_CHARS = 80_000
DEFAULT_MODEL = "gemini-3.8-flash-high"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Static fallback. The live list is read from /nextjs-api/model-catalog.
MODELS: tuple[str, ...] = (
    "Max",
    "amazon-web-search-agent",
    "anonymous-0825",
    "claude-haiku-5.5-high",
    "claude-sonnet-5-5-high",
    "claude-sonnet-5-search",
    "deepseek-v4.1-flash-high",
    "deepseek-v4.1-flash-max",
    "ergo-1.0",
    "ernie-5.5-flash-preview",
    "gemini-3-flash-grounding",
    "gemini-3.8-flash-high",
    "gpt-6-luna-max",
    "gpt-6-luna-search-max",
    "gpt-6.1-terra-low",
    "grok-4.5-search",
    "grok-4.6",
    "inkling-medium",
    "kimi-k3",
    "mimo-v2.6-flash",
    "mimo-v2.6-pro",
    "muse-ember-max",
    "muse-spark-1.3-xhigh",
    "paisley",
    "qwen3.8-27b",
)

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


@dataclass(frozen=True)
class ArenaModel:
    id: str
    name: str
    arena: str


def parse_model_catalog(payload: Any) -> list[ArenaModel]:
    """Parse Arena's public model catalog, keeping text/code/search models."""
    if not isinstance(payload, list):
        return []
    models: dict[str, ArenaModel] = {}
    for section in payload:
        if not isinstance(section, dict):
            continue
        arena = str(section.get("arena") or "")
        if arena not in {"text", "code", "search"}:
            continue
        entries = section.get("models")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            model_id = str(entry.get("id") or "").strip()
            name = str(entry.get("publicName") or entry.get("name") or "").strip()
            if not model_id or not name:
                continue
            models.setdefault(name, ArenaModel(id=model_id, name=name, arena=arena))
    return list(models.values())


def uuid7() -> str:
    """Return a RFC 9562 UUIDv7 string (Arena uses time-ordered ids)."""
    timestamp = int(time.time() * 1000) & ((1 << 48) - 1)
    rand_a = secrets.randbits(12)
    rand_b = secrets.randbits(62)
    value = (timestamp << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    return str(uuid.UUID(int=value))


def build_evaluation_payload(
    prompt: str,
    model_id: str,
    recaptcha_token: str = "",
    *,
    conversation_id: str | None = None,
    user_message_id: str | None = None,
    model_message_id: str | None = None,
) -> dict[str, Any]:
    """Build the payload accepted by /nextjs-api/stream/create-evaluation."""
    new_conversation = conversation_id is None
    payload: dict[str, Any] = {
        "id": conversation_id or uuid7(),
        "modelAId": model_id,
        "userMessageId": user_message_id or uuid7(),
        "modelAMessageId": model_message_id or uuid7(),
        "userMessage": {
            "content": prompt,
            "experimental_attachments": [],
            "metadata": {},
        },
        "modality": "chat",
        "recaptchaV3Token": recaptcha_token,
    }
    if new_conversation:
        payload["mode"] = "direct-battle"
    return payload


def _finish_reason(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"length", "content_filter"}:
        return text
    if text in {"error", "failed"}:
        return "error"
    return "stop"


class ArenaStreamParser:
    """Parse Arena's Vercel AI SDK data stream (``a0:``, ``ag:``, ``ad:``)."""

    def __init__(self) -> None:
        self.content = ""
        self.reasoning = ""
        self.finish_reason = "stop"
        self.error: str | None = None
        self.saw_terminal = False

    def handle_line(self, line: Any) -> tuple[str, str]:
        text = str(line or "").strip()
        if text.startswith("data:"):
            text = text[5:].lstrip()
        if not text:
            return "", ""
        if text == "[DONE]":
            self.saw_terminal = True
            return "", ""

        try:
            if text.startswith("ag:"):
                value = json.loads(text[3:])
                if isinstance(value, str):
                    self.reasoning += value
                    return "", value
            elif text.startswith("a0:"):
                value = json.loads(text[3:])
                if isinstance(value, str):
                    self.content += value
                    return value, ""
            elif text.startswith("ad:"):
                value = json.loads(text[3:])
                if isinstance(value, dict):
                    self.saw_terminal = True
                    self.finish_reason = _finish_reason(value.get("finishReason"))
            elif text.startswith("a3:"):
                value = json.loads(text[3:])
                if isinstance(value, dict):
                    self.error = str(value.get("message") or value.get("detail") or value)
                else:
                    self.error = str(value)
            elif text.startswith("{"):
                value = json.loads(text)
                if isinstance(value, dict):
                    choices = value.get("choices")
                    if isinstance(choices, list) and choices:
                        choice = choices[0] if isinstance(choices[0], dict) else {}
                        delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
                        content = str(delta.get("content") or "")
                        reasoning = str(delta.get("reasoning_content") or "")
                        if content:
                            self.content += content
                        if reasoning:
                            self.reasoning += reasoning
                        if choice.get("finish_reason"):
                            self.saw_terminal = True
                            self.finish_reason = _finish_reason(choice["finish_reason"])
                        return content, reasoning
        except (json.JSONDecodeError, TypeError, ValueError):
            return "", ""
        return "", ""

    def finalize(self) -> str:
        if self.error and not self.content:
            return "error"
        return self.finish_reason


class ArenaCompletion(Protocol):
    parser: ArenaStreamParser

    def deltas(self) -> AsyncIterator[tuple[str, str]]: ...

    async def aclose(self) -> None: ...


class ArenaCatalog:
    """Caches the public Arena model catalog (no auth required)."""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        ttl_seconds: float = MODEL_CACHE_TTL_SECONDS,
    ) -> None:
        ttl = float(ttl_seconds)
        self.ttl_seconds = ttl if math.isfinite(ttl) and ttl > 0 else MODEL_CACHE_TTL_SECONDS
        self._client = httpx.AsyncClient(
            base_url=BASE_URL,
            transport=transport,
            timeout=15.0,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            trust_env=False,
        )
        self._models: list[ArenaModel] | None = None
        self._expires_at = 0.0
        self._failure_until = 0.0
        self._lock = asyncio.Lock()

    async def models(self) -> list[ArenaModel] | None:
        now = time.monotonic()
        if now < self._failure_until:
            return list(self._models) if self._models is not None else None
        if self._models is not None and now < self._expires_at:
            return list(self._models)
        async with self._lock:
            now = time.monotonic()
            if now < self._failure_until:
                return list(self._models) if self._models is not None else None
            if self._models is not None and now < self._expires_at:
                return list(self._models)
            try:
                response = await self._client.get(MODEL_CATALOG_PATH)
                response.raise_for_status()
                parsed = parse_model_catalog(response.json())
            except EgressDestinationDenied as exc:
                # Policy result, not catalog health. Log only the normalized
                # host: the exception never carries a full URL or credentials.
                logger.warning(
                    "Arena model catalog egress allowlist denied destination: %s",
                    exc.host or "unknown",
                )
                self._failure_until = time.monotonic() + MODEL_FAILURE_TTL_SECONDS
                return list(self._models) if self._models is not None else None
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                logger.warning("Arena model catalog is unavailable: %s", type(exc).__name__)
                self._failure_until = time.monotonic() + MODEL_FAILURE_TTL_SECONDS
                return list(self._models) if self._models is not None else None
            if parsed:
                self._models = parsed
                self._expires_at = time.monotonic() + self.ttl_seconds
                self._failure_until = 0.0
            return list(self._models) if self._models is not None else None

    async def model_id(self, name: str) -> str:
        if _UUID_RE.fullmatch(name):
            return name
        models = await self.models()
        for model in models or []:
            if model.name == name:
                return model.id
        return name

    async def aclose(self) -> None:
        await self._client.aclose()


class ArenaBrowserCompletion:
    def __init__(
        self,
        transport: ArenaBrowserTransport,
        task: asyncio.Task[Any],
        queue: asyncio.Queue[dict[str, Any]],
        request_id: str,
        parser: ArenaStreamParser,
        *,
        idle_seconds: float,
    ) -> None:
        self.transport = transport
        self.task = task
        self.queue = queue
        self.request_id = request_id
        self.parser = parser
        self.idle_seconds = max(idle_seconds, 0.001)
        self._aborted = False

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
                self._aborted = True
                # Invalidate before abort_request releases the request lock:
                # a queued request must never observe the page that is about
                # to be closed.  The active id is unchanged here, so
                # abort_request still owns the slot, cancels the reader and
                # releases the lock last.
                await self.transport._invalidate_browser_after_proxy_failure("stream stalled")
                await self.transport.abort_request(self.request_id, self.task)
                raise NativeError(
                    503,
                    "Arena stream stalled (timeout waiting for the next chunk)",
                    "upstream_unavailable",
                )
            getter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await getter
            if self.task.cancelled():
                raise NativeError(
                    503,
                    "Arena browser request was cancelled",
                    "upstream_unavailable",
                )
            exc = self.task.exception()
            if isinstance(exc, NativeError):
                raise exc
            if exc is not None:
                raise NativeError(
                    503,
                    f"Arena browser request failed: {type(exc).__name__}",
                    "upstream_unavailable",
                )
            return {"id": self.request_id, "done": True, "status": 200}
        finally:
            if not getter.done():
                getter.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await getter

    async def deltas(self) -> AsyncIterator[tuple[str, str]]:
        while True:
            item = await self._next()
            if item.get("done"):
                if item.get("error"):
                    raise NativeError(
                        502,
                        f"Arena stream failed: {str(item.get('error'))[:300]}",
                        "upstream_error",
                    )
                break
            content, reasoning = self.parser.handle_line(item.get("line"))
            if self.parser.error:
                raise NativeError(
                    502, f"Arena stream error: {self.parser.error[:300]}", "upstream_error"
                )
            if content or reasoning:
                yield content, reasoning

    async def aclose(self) -> None:
        if not self.task.done():
            self.task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(
                self.task,
                timeout=self.transport._cleanup_timeout_seconds,
            )
        if not self._aborted:
            await self.transport.finish_request(self.request_id)


class ArenaBrowserTransport:
    """Runs Arena requests inside a real signed-in browser page."""

    def __init__(
        self,
        store_path: Path,
        *,
        headless: bool = True,
        channel: str = "chrome",
        timeout_ms: int = 600_000,
        first_response_timeout_ms: int = 60_000,
        profile_dir: Path | None = None,
        proxy_provider: Callable[[], tuple[int, dict[str, str]] | None] | None = None,
        proxy_failure: Callable[[int, str], None] | None = None,
    ) -> None:
        self.store_path = Path(store_path)
        self.headless = headless
        self.channel = channel
        self.timeout_ms = timeout_ms
        self.first_response_timeout_ms = first_response_timeout_ms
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
        self._closed = False
        self._verification_paused = False

    def _auth(self) -> dict[str, Any]:
        try:
            data = TokenStore(self.store_path).provider("arena") or {}
        except AuthStoreError as exc:
            raise NativeError(
                503,
                f"Arena auth store is unreadable: {exc}",
                "provider_not_configured",
                verification_reason="auth",
                verification_action="browser_login",
            ) from exc
        if not has_arena_cookies(data):
            raise NativeError(
                503,
                "Arena session cookies are not configured. "
                "Run `uv run freeproxy-auth login arena`.",
                "provider_not_configured",
                verification_reason="auth",
                verification_action="browser_login",
            )
        return data

    async def _auth_async(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._auth)

    @property
    def _timeout_seconds(self) -> float:
        return max(self.timeout_ms / 1000.0, 0.001)

    @property
    def _cleanup_timeout_seconds(self) -> float:
        return min(self._timeout_seconds, CLEANUP_TIMEOUT_SECONDS)

    @property
    def _first_response_timeout_seconds(self) -> float:
        configured = max(self.first_response_timeout_ms / 1000.0, 0.001)
        return min(self._timeout_seconds, configured)

    def _timeout_error(self, action: str, seconds: float | None = None) -> NativeError:
        effective = self._timeout_seconds if seconds is None else max(seconds, 0.001)
        rounded = max(1, round(effective))
        return NativeError(
            503,
            f"Arena {action} timed out after {rounded}s (Cloudflare challenge or stalled upstream)",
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
        effective = self._timeout_seconds if timeout_seconds is None else timeout_seconds
        try:
            return await asyncio.wait_for(page.evaluate(script, arg), timeout=effective)
        except TimeoutError as exc:
            raise self._timeout_error(action, effective) from exc

    async def _drop_response_handle(self, request_id: str) -> None:
        page = self._page
        if page is None or not request_id:
            return
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await asyncio.wait_for(
                page.evaluate(
                    """({id}) => {
                        try {
                            const responses = window.__fp_arena_responses || {};
                            delete responses[id];
                        } catch (e) {}
                    }""",
                    {"id": request_id},
                ),
                timeout=self._cleanup_timeout_seconds,
            )

    async def abort_request(self, request_id: str, task: asyncio.Task[Any]) -> None:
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
                        "error": "Arena SSE line too large",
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
                        "error": "Arena event queue overflow",
                    }
                )
            self._queue = None

    async def _close_context(self) -> None:
        context, browser = self._context, self._browser
        self._page = None
        self._context = None
        self._browser = None
        if context is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(context.close(), timeout=self._cleanup_timeout_seconds)
        if browser is not None and browser is not context:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(browser.close(), timeout=self._cleanup_timeout_seconds)

    async def _close_browser(self) -> None:
        """Release page/context/browser/Playwright, tolerating partial startup.

        Every step is bounded and best-effort so a closed window or crashed
        browser cannot hang ``aclose`` or a restart. References are cleared
        before touching the objects, so a failed close cannot leave half-old
        state behind.
        """
        context, browser, playwright = self._context, self._browser, self._playwright
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None
        self._proxy_index = None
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
        logger.info("Arena: starting browser through egress proxy #%s", index)
        return index, proxy

    def _mark_proxy_failure(self, index: int, reason: str) -> None:
        if self._proxy_failure is None:
            return
        try:
            self._proxy_failure(index, reason)
        except Exception as exc:
            # Never log exc_info here: the callback receives Playwright's
            # credential-bearing proxy mapping.
            logger.warning("Arena: egress proxy failure callback failed: %s", type(exc).__name__)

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
        self._mark_proxy_failure(index, reason)
        await self._close_browser()

    async def _ensure_started(self) -> None:
        if self._closed:
            raise NativeError(503, "Arena browser transport is closed", "native_closed")
        if self._verification_paused:
            raise NativeError(
                503,
                "Arena browser profile is paused for manual verification; "
                "run `uv run freeproxy-verify` to finish it.",
                "verification_paused",
                verification_reason="waf",
                verification_action="browser_captcha",
            )
        if self._page is not None and not self._page.is_closed():
            return
        async with self._start_lock:
            if self._closed:
                raise NativeError(503, "Arena browser transport is closed", "native_closed")
            if self._verification_paused:
                raise NativeError(
                    503,
                    "Arena browser profile is paused for manual verification; "
                    "run `uv run freeproxy-verify` to finish it.",
                    "verification_paused",
                    verification_reason="waf",
                    verification_action="browser_captcha",
                )
            if self._page is not None and not self._page.is_closed():
                return
            # A closed page or a partially started browser must be released
            # before the new Playwright/browser/context/page are created; else
            # the new references orphan the old browser process. References are
            # cleared first, so a failed reopen cannot leave half-old state.
            if (
                self._page is not None
                or self._context is not None
                or self._browser is not None
                or self._playwright is not None
            ):
                await self._close_browser()
            auth = await self._auth_async()
            cookies = self._normalize_cookies(auth.get("cookies"))
            proxy_index, proxy = self._select_proxy()
            self._proxy_index = proxy_index
            from playwright.async_api import async_playwright

            try:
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
                            viewport={"width": 1920, "height": 1080},
                            **context_options,
                        )
                        self._browser = self._context.browser
                        if cookies:
                            with contextlib.suppress(Exception):
                                await self._context.add_cookies(cookies)
                        page = (
                            self._context.pages[0]
                            if self._context.pages
                            else await self._context.new_page()
                        )
                        await page.goto(
                            DIRECT_URL,
                            wait_until="domcontentloaded",
                            timeout=self._first_response_timeout_seconds * 1000,
                        )
                        await page.expose_function("__fp_arena_emit", self._emit)
                        self._page = page
                        return
                    except Exception as exc:
                        # Do not log exc_info here: Chromium's error text and
                        # the nearby context_options can contain proxy
                        # credentials. Only the type is safe.
                        logger.warning(
                            "Arena: persistent profile %s is unusable (%s); "
                            "using an isolated context",
                            self.profile_dir,
                            type(exc).__name__,
                        )
                        await self._close_context()

                try:
                    self._browser = await self._playwright.chromium.launch(
                        channel=self.channel,
                        headless=self.headless,
                        args=launch_args,
                    )
                except Exception:
                    logger.warning(
                        "Arena: Chrome channel %s is unavailable; falling back to Chromium",
                        self.channel,
                    )
                    self._browser = await self._playwright.chromium.launch(
                        headless=self.headless,
                        args=launch_args,
                    )
                self._context = await self._browser.new_context(
                    user_agent=USER_AGENT,
                    locale="en-US",
                    viewport={"width": 1920, "height": 1080},
                    **context_options,
                )
                if cookies:
                    with contextlib.suppress(Exception):
                        await self._context.add_cookies(cookies)
                page = await self._context.new_page()
                await page.goto(
                    DIRECT_URL,
                    wait_until="domcontentloaded",
                    timeout=self._first_response_timeout_seconds * 1000,
                )
                await page.expose_function("__fp_arena_emit", self._emit)
                self._page = page
            except BaseException as exc:
                if (
                    proxy_index is not None
                    and not isinstance(exc, asyncio.CancelledError)
                    and _is_proxy_error(exc)
                ):
                    self._mark_proxy_failure(proxy_index, type(exc).__name__)
                await self._close_browser()
                raise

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
                "domain": str(item.get("domain") or ".arena.ai"),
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

    async def _recaptcha_token(self) -> str:
        page = self._page
        if page is None:
            return ""
        try:
            token = await asyncio.wait_for(
                page.evaluate(
                    """async ({sitekey, action}) => {
                        try {
                            const g = window.grecaptcha && (window.grecaptcha.enterprise || window.grecaptcha);
                            if (!g || typeof g.execute !== 'function') return '';
                            await Promise.race([
                                new Promise((resolve) => { try { g.ready(resolve); } catch (e) { resolve(); } }),
                                new Promise((resolve) => setTimeout(resolve, 5000)),
                            ]);
                            return await g.execute(sitekey, {action});
                        } catch (e) {
                            return '';
                        }
                    }""",
                    {"sitekey": RECAPTCHA_SITEKEY, "action": RECAPTCHA_ACTION},
                ),
                timeout=self._first_response_timeout_seconds,
            )
        except Exception:
            logger.debug("Arena: reCAPTCHA token was not available", exc_info=True)
            return ""
        return str(token or "")

    async def open_completion(self, prompt: str, model_id: str) -> ArenaCompletion:
        await self._ensure_started()
        await self._request_lock.acquire()
        committed = False
        request_id: str | None = None
        try:
            if self._verification_paused:
                raise NativeError(
                    503,
                    "Arena browser profile is paused for manual verification; "
                    "run `uv run freeproxy-verify` to finish it.",
                    "verification_paused",
                    verification_reason="waf",
                    verification_action="browser_captcha",
                )
            if self._page is None or self._page.is_closed():
                # The previous request may have invalidated the browser after
                # this one queued for the request lock.
                await self._ensure_started()
            recaptcha_token = await self._recaptcha_token()
            payload = build_evaluation_payload(prompt, model_id, recaptcha_token)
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
                            const retryAfter = res.headers.get('retry-after');
                            if (!res.ok) {
                                const text = await res.text();
                                return {
                                    status: res.status,
                                    contentType,
                                    retryAfter,
                                    errorText: text.slice(0, 4000),
                                };
                            }
                            if (!contentType.toLowerCase().includes('text/event-stream') || !res.body) {
                                const text = await res.text();
                                return {status: res.status, contentType, nonStream: text.slice(0, 8000)};
                            }
                            window.__fp_arena_responses = window.__fp_arena_responses || {};
                            window.__fp_arena_responses[id] = res;
                            return {status: res.status, contentType, ok: true};
                        } catch (error) {
                            return {status: 0, error: String(error)};
                        }
                    }""",
                    {
                        "id": request_id,
                        "url": BASE_URL + CREATE_EVALUATION_PATH,
                        "payload": payload,
                        "headers": {
                            "Content-Type": "application/json",
                            "Accept": "text/event-stream",
                        },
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
                    f"Arena browser request failed: {str(started.get('error'))[:300]}",
                    "upstream_unavailable",
                )
            error_text = str(started.get("errorText") or "")
            retry_after = _retry_after(started.get("retryAfter"))
            if status in {401, 403}:
                hint = (
                    "Arena rejected the session (Cloudflare or reCAPTCHA). "
                    "Run `uv run freeproxy-auth login arena` and set FP_ARENA_HEADLESS=false "
                    "to pass the challenge manually."
                )
                if status == 403:
                    raise NativeError(
                        401,
                        hint,
                        "captcha_failed",
                        retry_after=retry_after,
                        verification_reason="waf",
                        verification_action="browser_captcha",
                    )
                raise NativeError(
                    401,
                    hint,
                    "upstream_auth_error",
                    retry_after=retry_after,
                    verification_reason="auth",
                    verification_action="browser_login",
                )
            if _looks_cloudflare(error_text):
                raise NativeError(
                    503,
                    "Arena returned a Cloudflare challenge; complete it manually "
                    "in the browser profile.",
                    "upstream_waf_blocked",
                    verification_reason="waf",
                    verification_action="browser_captcha",
                )
            if status == 429:
                raise NativeError(
                    429,
                    f"Arena rate limit: {error_text[:300] or 'slow down'}",
                    "upstream_rate_limited",
                    retry_after=retry_after,
                )
            if status >= 400:
                raise NativeError(
                    502,
                    f"Arena completion failed (HTTP {status}): {error_text[:300]}",
                    "upstream_error",
                    retry_after=retry_after,
                )
            if started.get("nonStream") is not None:
                if _looks_cloudflare(started.get("nonStream")):
                    raise NativeError(
                        503,
                        "Arena returned a Cloudflare challenge; complete it manually "
                        "in the browser profile.",
                        "upstream_waf_blocked",
                        verification_reason="waf",
                        verification_action="browser_captcha",
                    )
                raise NativeError(
                    502,
                    "Arena returned a non-streaming response",
                    "upstream_error",
                )
            queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1024)
            self._queue = queue
            self._active_id = request_id
            task = asyncio.create_task(self._read_stream(page, request_id))
            completion = ArenaBrowserCompletion(
                self,
                task,
                queue,
                request_id,
                ArenaStreamParser(),
                idle_seconds=min(self._timeout_seconds, ARENA_IDLE_TIMEOUT_SECONDS),
            )
            committed = True
            return completion
        finally:
            if not committed:
                self._queue = None
                self._active_id = None
                if request_id is not None:
                    await self._drop_response_handle(request_id)
                if self._request_lock.locked():
                    self._request_lock.release()

    async def _read_stream(self, page: Any, request_id: str) -> None:
        await page.evaluate(
            """async ({id}) => {
                const emit = (data) => window.__fp_arena_emit({id, ...data});
                try {
                    const responses = window.__fp_arena_responses || {};
                    const res = responses[id];
                    delete responses[id];
                    if (!res) {
                        emit({done: true, error: 'Arena response handle is missing'});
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
                            emit({line});
                        }
                        if (buffer.length > 1000000) throw new Error('SSE line buffer too large');
                    }
                    if (buffer.length > 1000000) throw new Error('SSE line buffer too large');
                    if (buffer) emit({line: buffer});
                    emit({done: true, status: res.status});
                } catch (error) {
                    emit({done: true, error: String(error)});
                }
            }""",
            {"id": request_id},
        )

    async def _bounded_cleanup(self, awaitable: Any, label: str) -> Any:
        try:
            return await asyncio.wait_for(awaitable, timeout=self._cleanup_timeout_seconds)
        except Exception:
            logger.debug("Arena cleanup step '%s' failed", label, exc_info=True)
            return None

    async def finish_request(self, request_id: str) -> None:
        owned = self._active_id == request_id
        try:
            if owned:
                self._queue = None
                self._active_id = None
            await self._bounded_cleanup(self._drop_response_handle(request_id), "response handle")
        finally:
            if owned and self._request_lock.locked():
                self._request_lock.release()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._close_browser()

    async def release_profile(self) -> None:
        """Close the browser and wait for any in-flight browser start.

        Lock order is ``_request_lock`` -> ``_start_lock``; ``_ensure_started``
        only takes ``_start_lock``, so the pair cannot deadlock.
        """
        if self._closed:
            raise NativeError(503, "Arena browser transport is closed", "native_closed")
        try:
            await asyncio.wait_for(
                self._request_lock.acquire(),
                timeout=PROFILE_RELEASE_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            raise NativeError(
                503,
                "Arena browser profile is still busy with an active request; retry shortly",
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
                    "Arena browser profile is still starting; retry shortly",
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


def _retry_after(raw: Any) -> int | None:
    """Parse a browser ``Retry-After`` value (delta-seconds or HTTP-date)."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        number = float(str(raw).strip())
    except (TypeError, ValueError):
        return parse_retry_after(str(raw))
    if not math.isfinite(number):
        return None
    value = int(number)
    return value if value > 0 else None


_WAF_MARKERS = (
    "just a moment",
    "cf-chl",
    "cf_chl",
    "cf_chl_opt",
    "cf-mitigated",
    "challenge-platform",
    "cloudflare",
    "recaptcha",
    "turnstile",
    "verify you are human",
    "attention required",
    "_____tmd_____",
    "punish",
)


def _looks_cloudflare(text: Any) -> bool:
    lowered = str(text or "").lower()
    if any(marker in lowered for marker in _WAF_MARKERS):
        return True
    # A bare word "challenge" is too broad for prose/HTML. Parse JSON
    # challenge envelopes explicitly instead of substring-matching them.
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return False
    if not isinstance(parsed, dict):
        return False
    candidates = [parsed.get("type"), parsed.get("code")]
    error = parsed.get("error")
    if isinstance(error, str):
        candidates.append(error)
    elif isinstance(error, dict):
        candidates.extend([error.get("type"), error.get("code")])
    return any(
        isinstance(value, str)
        and any(marker in value.lower() for marker in ("challenge", "waf", "captcha"))
        for value in candidates
    )


class ArenaService:
    def __init__(
        self,
        store_path: Path,
        transport: Any,
        catalog: ArenaCatalog,
        *,
        model_ttl_seconds: float = MODEL_CACHE_TTL_SECONDS,
    ) -> None:
        self.store_path = Path(store_path)
        self.transport = transport
        self.catalog = catalog
        self.model_ttl_seconds = model_ttl_seconds
        self._models: list[str] | None = None
        self._models_expires_at = 0.0
        self._models_lock = asyncio.Lock()

    def configured(self) -> bool:
        try:
            data = TokenStore(self.store_path).provider("arena") or {}
        except AuthStoreError:
            return False
        return has_arena_cookies(data)

    async def models(self) -> list[str]:
        now = time.monotonic()
        if self._models is not None and now < self._models_expires_at:
            return list(self._models)
        async with self._models_lock:
            now = time.monotonic()
            if self._models is not None and now < self._models_expires_at:
                return list(self._models)
            discovered = await self.catalog.models()
            names = [model.name for model in discovered] if discovered else list(MODELS)
            if names:
                self._models = names
                self._models_expires_at = now + max(float(self.model_ttl_seconds), 1.0)
            return list(self._models or MODELS)

    def _model(self, payload: dict[str, Any]) -> str:
        model = str(payload.get("model") or DEFAULT_MODEL).strip()
        if model.startswith("arena/"):
            model = model[6:]
        return model or DEFAULT_MODEL

    async def open_stream(self, payload: dict[str, Any]) -> ArenaCompletion:
        model = self._model(payload)
        if _UUID_RE.fullmatch(model):
            model_id = model
        else:
            catalog_models = await self.catalog.models()
            if catalog_models is None:
                raise NativeError(
                    503,
                    "Arena model catalog is unavailable; retry later",
                    "upstream_unavailable",
                )
            match = next((item for item in catalog_models if item.name == model), None)
            if catalog_models and match is None:
                raise NativeError(
                    404,
                    f"Arena model '{model}' is not available in the public catalog",
                    "model_not_found",
                )
            model_id = match.id if match is not None else await self.catalog.model_id(model)
        prompt = format_prompt(payload, max_chars=MAX_PROMPT_CHARS)
        return await self.transport.open_completion(prompt, model_id)

    async def _read(self, payload: dict[str, Any]) -> tuple[str, str, ArenaStreamParser]:
        model = self._model(payload)
        prompt = format_prompt(payload, max_chars=MAX_PROMPT_CHARS)
        completion = await self.open_stream(payload)
        try:
            async for _content, _reasoning in completion.deltas():
                pass
        finally:
            await completion.aclose()
        return model, prompt, completion.parser

    async def chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        model, prompt, parser = await self._read(payload)
        if parser.error and not parser.content:
            raise NativeError(502, f"Arena error: {parser.error[:300]}", "upstream_error")
        if not parser.content.strip() and not parser.reasoning.strip():
            raise NativeError(502, "Arena returned an empty response", "upstream_error")
        if not parser.saw_terminal:
            raise NativeError(
                502, "Arena stream ended before a terminal frame", "stream_incomplete"
            )
        return openai_response(
            model,
            parser.content,
            parser.reasoning,
            None,
            parser.finalize(),
            prompt,
        )

    async def stream_chat(
        self, payload: dict[str, Any], completion: ArenaCompletion
    ) -> AsyncIterator[bytes]:
        model = self._model(payload)
        prompt = format_prompt(payload, max_chars=MAX_PROMPT_CHARS)
        parser = completion.parser
        response_id = f"chatcmpl-{uuid.uuid4().hex}"
        created = int(time.time())

        failure: NativeError | None = None
        try:
            yield openai_chunk(response_id, created, model, {"role": "assistant"})
            async for content_delta, reasoning_delta in completion.deltas():
                if reasoning_delta:
                    yield openai_chunk(
                        response_id, created, model, {"reasoning_content": reasoning_delta}
                    )
                if content_delta:
                    yield openai_chunk(response_id, created, model, {"content": content_delta})
        except NativeError as exc:
            failure = exc
        except httpx.HTTPError as exc:
            failure = native_network_error("Arena", exc)
        finally:
            await completion.aclose()

        if failure is not None:
            yield openai_error_event(failure.message, failure.code)
            yield b"data: [DONE]\n\n"
            return

        content = parser.content
        reasoning = parser.reasoning
        if not content.strip() and not reasoning.strip():
            yield openai_error_event("Arena returned an empty response", "upstream_error")
            yield b"data: [DONE]\n\n"
            return
        if not parser.saw_terminal:
            yield openai_error_event(
                "Arena stream ended before a terminal frame", "stream_incomplete"
            )
            yield b"data: [DONE]\n\n"
            return
        finish_reason = parser.finalize()
        yield openai_chunk(
            response_id,
            created,
            model,
            {},
            finish_reason=finish_reason,
            usage={
                "prompt_tokens": max(1, len(prompt) // 4),
                "completion_tokens": max(0, (len(content) + len(reasoning)) // 4),
                "total_tokens": max(1, len(prompt) // 4)
                + max(0, (len(content) + len(reasoning)) // 4),
            },
        )
        yield b"data: [DONE]\n\n"

    async def aclose(self) -> None:
        await self.transport.aclose()
        await self.catalog.aclose()


def create_arena_app(
    store_path: Path | str | None = None,
    *,
    transport: Any | None = None,
    catalog: ArenaCatalog | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    headless: bool = True,
    model_ttl_seconds: float = MODEL_CACHE_TTL_SECONDS,
    proxy_provider: Callable[[], tuple[int, dict[str, str]] | None] | None = None,
    proxy_failure: Callable[[int, str], None] | None = None,
) -> FastAPI:
    paths = AuthPaths.from_env()
    resolved_store = Path(store_path or paths.store)
    if transport is None:
        transport = ArenaBrowserTransport(
            resolved_store,
            headless=headless,
            channel=paths.browser_channel,
            timeout_ms=paths.timeout_seconds * 1000,
            profile_dir=paths.browser_profile("arena"),
            proxy_provider=proxy_provider,
            proxy_failure=proxy_failure,
        )
    if catalog is None:
        catalog = ArenaCatalog(
            transport=http_transport,
            ttl_seconds=model_ttl_seconds,
        )
    service = ArenaService(
        resolved_store,
        transport,
        catalog,
        model_ttl_seconds=model_ttl_seconds,
    )
    app = FastAPI()

    async def close() -> None:
        await service.aclose()

    app.state.service = service
    app.state.close = close
    app.state.profile_controller = transport

    @app.get("/health")
    async def health() -> JSONResponse:
        configured = await asyncio.to_thread(service.configured)
        return JSONResponse(
            status_code=200 if configured else 503,
            content={"healthy": configured, "mode": "native-arena"},
        )

    @app.get("/v1/models")
    async def models() -> dict[str, Any]:
        available = await service.models()
        return {
            "object": "list",
            "data": [
                {"id": model, "object": "model", "created": 0, "owned_by": "arena"}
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
        try:
            if not await asyncio.to_thread(service.configured):
                raise NativeError(
                    503,
                    "Arena session cookies are not configured. "
                    "Run `uv run freeproxy-auth login arena`.",
                    "provider_not_configured",
                    verification_reason="auth",
                    verification_action="browser_login",
                )
            if payload.get("stream") is True:
                completion = await service.open_stream(payload)
                return StreamingResponse(
                    service.stream_chat(payload, completion),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                )
            return await service.chat(payload)
        except NativeError as exc:
            headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
            return JSONResponse(
                status_code=exc.status_code,
                content=native_error_body(exc),
                headers=headers,
            )
        except httpx.HTTPError as exc:
            failure = native_network_error("Arena", exc)
            logger.warning("native Arena network error: %s", type(exc).__name__)
            return JSONResponse(
                status_code=failure.status_code,
                content=native_error_body(failure),
            )
        except Exception:
            logger.exception("native Arena error")
            return JSONResponse(
                status_code=502,
                content={
                    "error": {
                        "message": "Native Arena error; check gateway logs",
                        "type": "upstream_error",
                        "code": "native_error",
                        "param": None,
                    }
                },
            )

    return app
