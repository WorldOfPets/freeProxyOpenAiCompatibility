from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..auth.paths import AuthPaths
from ..auth.store import AuthStoreError, TokenStore
from ..chat_sessions import ChatPlan
from ..retry import parse_retry_after
from .common import (
    NativeError,
    chat_reused_headers,
    clean_inline_message,
    egress_destination_error,
    iter_sse_lines,
    looks_like_tool_markup,
    native_error_body,
    native_network_error,
    parse_tool_call,
    read_bounded_body,
)
from .pow import POW_DEFAULT_WASM, PowError, PowSolver

if TYPE_CHECKING:
    from ..chat_sessions import ChatSessionRegistry

logger = logging.getLogger("freeproxy.native.deepseek")

BASE_URL = "https://chat.deepseek.com"
COMPLETION_PATH = "/api/v0/chat/completion"
SESSION_DELETE_PATH = "/api/v0/chat_session/delete"
SESSION_DELETE_TIMEOUT_SECONDS = 3.0
MAX_PROMPT_CHARS = 80_000
TOOL_CALL_FORMAT = '{"tool_call":{"name":"<function_name>","arguments":{...}}}'
# The web client signals completion through response status instead of a
# finish_reason/[DONE] frame. Only these values terminate a turn; in-progress
# statuses such as GENERATING/RUNNING/THINKING must not.
TERMINAL_STATUSES = frozenset({"FINISHED", "INCOMPLETE", "COMPLETE", "COMPLETED"})


def _model_config(*, thinking: bool = False, search: bool = False) -> dict[str, Any]:
    return {"thinking": thinking, "search": search, "model_type": "default"}


# DeepSeek Web merged its modes; these aliases only toggle DeepThink/search.
MODEL_CONFIGS: dict[str, dict[str, Any]] = {
    "deepseek-chat": _model_config(),
    "deepseek-default": _model_config(),
    "deepseek-v4-flash": _model_config(),
    "deepseek-v4.1-flash": _model_config(),
    "deepseek-v3": _model_config(),
    "deepseek-reasoner": _model_config(thinking=True),
    "deepseek-r1": _model_config(thinking=True),
    "deepseek-expert": _model_config(thinking=True),
    "deepseek-v4-pro": _model_config(thinking=True),
    "deepseek-chat-search": _model_config(search=True),
    "deepseek-default-search": _model_config(search=True),
    "deepseek-reasoner-search": _model_config(thinking=True, search=True),
    "deepseek-r1-search": _model_config(thinking=True, search=True),
    "deepseek-expert-search": _model_config(thinking=True, search=True),
}


def _retry_after(response: httpx.Response) -> int | None:
    return parse_retry_after(response.headers.get("retry-after"))


async def _delete_session(
    client: httpx.AsyncClient,
    session_id: str,
    headers: dict[str, str],
) -> None:
    """Best-effort removal of a server-side chat; never raises or logs secrets."""
    with contextlib.suppress(Exception):
        await client.post(
            BASE_URL + SESSION_DELETE_PATH,
            headers=headers,
            json={"chat_session_id": session_id},
            timeout=SESSION_DELETE_TIMEOUT_SECONDS,
        )


_AUTH_HINTS = (
    "not authenticated",
    "not logged in",
    "please login",
    "login",
    "expired",
    "unauthorized",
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


def _event_message(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if isinstance(value, dict):
        for key in ("biz_msg", "msg", "message", "detail", "error", "content"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate:
                return candidate
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _native_error(
    code: int | None,
    message: Any,
    *,
    retry_after: int | None = None,
) -> NativeError:
    """Map an inline DeepSeek error to a structured NativeError."""
    text = clean_inline_message(message) or "DeepSeek upstream error"
    lowered = text.lower()
    # Substring hints only apply when the upstream gave no explicit numeric code,
    # so a 500 whose message mentions "login"/"expired" stays a 502.
    if code in {401, 403, 40003} or (code is None and any(hint in lowered for hint in _AUTH_HINTS)):
        return NativeError(
            401,
            "DeepSeek web session is invalid or expired; "
            "run `uv run freeproxy-auth login deepseek`. "
            f"Upstream: {text}",
            "upstream_auth_error",
        )
    if code == 429 or (code is None and any(hint in lowered for hint in _RATE_HINTS)):
        return NativeError(
            429,
            f"DeepSeek rate limit: {text}",
            "upstream_rate_limited",
            retry_after=retry_after,
        )
    return NativeError(
        502,
        f"DeepSeek error: {text}",
        "upstream_error",
        retry_after=retry_after,
    )


def _error_from_event(
    event: dict[str, Any], *, retry_after: int | None = None
) -> NativeError | None:
    """Detect DeepSeek errors that arrive as SSE/JSON events instead of HTTP 4xx."""
    if event.get("type") == "error":
        return _native_error(
            _as_code(event.get("code")),
            event.get("content") or event.get("message") or event.get("msg"),
            retry_after=retry_after,
        )

    code = _as_code(event.get("code"))
    if code is not None and (code >= 40000 or code == 429):
        return _native_error(code, _event_message(event), retry_after=retry_after)

    data = event.get("data")
    if isinstance(data, dict):
        biz_code = _as_code(data.get("biz_code"))
        if biz_code is not None and (biz_code >= 40000 or biz_code == 429):
            return _native_error(biz_code, _event_message(data), retry_after=retry_after)

        error = data.get("error")
        if isinstance(error, dict) and error:
            return _native_error(
                _as_code(error.get("code")),
                _event_message(error),
                retry_after=retry_after,
            )
        if isinstance(error, str) and error.strip():
            return _native_error(None, error, retry_after=retry_after)

        nested = data.get("data")
        if isinstance(nested, dict):
            error = nested.get("error")
            if isinstance(error, dict) and error:
                return _native_error(
                    _as_code(error.get("code")),
                    _event_message(error),
                    retry_after=retry_after,
                )
            if isinstance(error, str) and error.strip():
                return _native_error(None, error, retry_after=retry_after)
    return None


def _error_from_body(
    body: bytes,
    *,
    retry_after: int | None = None,
) -> NativeError:
    """Map a 2xx non-SSE body (JSON error envelope, HTML or plain text)."""
    text = body.decode("utf-8", "replace")
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError):
        payload = None

    if isinstance(payload, dict):
        error = _error_from_event(payload, retry_after=retry_after)
        if error is not None:
            return error
        snippet = clean_inline_message(text)
        suffix = f": {snippet}" if snippet else ""
        return NativeError(
            502,
            f"DeepSeek returned JSON instead of SSE{suffix}",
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
        f"DeepSeek returned a non-SSE/HTML error{hint}: {snippet}",
        "upstream_error",
        retry_after=retry_after,
    )


def _content_text(content: Any) -> str:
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


def _tool_call_text(tool_call: dict[str, Any]) -> str:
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


def _tool_definitions(tools: list[dict[str, Any]]) -> str:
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
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            continue
        function = tool.get("function")
        if not isinstance(function, dict):
            continue
        name = str(function.get("name") or "")
        description = re.sub(r"\s+", " ", str(function.get("description") or ""))[:500]
        parameters = function.get("parameters") or {}
        text += f"\n## {name}\n{description}\nParameters: {json.dumps(parameters, ensure_ascii=False)}\n"
    text += "\n--- END TOOL REQUEST SYSTEM ---\n"
    return text


def format_prompt(payload: dict[str, Any]) -> str:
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
        text = _content_text(message.get("content"))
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
                        conversation.append(f"Assistant: {_tool_call_text(tool_call)}")
        elif role in {"tool", "function"}:
            name = message.get("name") or tool_names.get(str(message.get("tool_call_id") or ""), "")
            label = f"[Tool Result: {name}]" if name else "[Tool Result]"
            conversation.append(f"{label}\n{text}")

    full = "\n".join(system_parts).strip() + _tool_definitions(tools)
    if conversation:
        full += "\n\n" + "\n\n".join(conversation)
    full = full.strip()
    if len(full) > MAX_PROMPT_CHARS:
        head = full[:4_000]
        tail = full[-(MAX_PROMPT_CHARS - 4_100) :]
        full = head + "\n...[context compacted]...\n" + tail
    return full


def format_delta_prompt(
    messages: list[dict[str, Any]],
    start: int,
    *,
    max_chars: int = MAX_PROMPT_CHARS,
) -> str:
    """Format only the new turn of a continued DeepSeek chat.

    Mirrors :func:`format_prompt`'s tool shim and compaction tail, but without
    the system prompt or the tool-schema block: both already exist in the
    upstream chat. The whole history is scanned for assistant ``tool_calls`` so
    a tool result can be labelled with its function name.
    """
    tool_names: dict[str, str] = {}
    history = [message for message in messages if isinstance(message, dict)]
    for message in history:
        if message.get("role") == "assistant" and isinstance(message.get("tool_calls"), list):
            for tool_call in message["tool_calls"]:
                function = tool_call.get("function") if isinstance(tool_call, dict) else None
                if isinstance(function, dict) and tool_call.get("id"):
                    tool_names[str(tool_call["id"])] = str(function.get("name") or "")

    conversation: list[str] = []
    start = max(0, min(int(start), len(history)))
    for message in history[start:]:
        role = message.get("role")
        text = _content_text(message.get("content"))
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
                        conversation.append(f"Assistant: {_tool_call_text(tool_call)}")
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


class DeepSeekStreamParser:
    def __init__(self, *, retry_after: int | None = None) -> None:
        self.fragments: list[dict[str, Any]] = []
        self.content = ""
        self.reasoning = ""
        self.finish_reason: str | None = None
        self.saw_finish = False
        self.saw_done = False
        self.status = ""
        self.message_id: str | None = None
        self.error: NativeError | None = None
        self.retry_after = retry_after
        self.last_path: str | None = None
        self._emitted_content = ""
        self._emitted_reasoning = ""

    def _set_status(self, value: str) -> None:
        self.status = value
        if value.strip().upper() in TERMINAL_STATUSES:
            self.saw_finish = True

    def _rebuild(self) -> None:
        self.content = "".join(
            str(fragment.get("content") or "")
            for fragment in self.fragments
            if fragment.get("type") in {"RESPONSE", "SEARCH"}
        )
        self.reasoning = "".join(
            str(fragment.get("content") or "")
            for fragment in self.fragments
            if fragment.get("type") in {"THINK", "REASONING"}
        )

    def _append_fragments(self, value: Any) -> None:
        incoming = value if isinstance(value, list) else [value]
        for fragment in incoming:
            if isinstance(fragment, dict):
                self.fragments.append(dict(fragment))
        self._rebuild()

    def handle_line(self, raw_line: str) -> None:
        line = raw_line.rstrip("\r")
        if not line.startswith("data:"):
            return
        payload = line[5:].lstrip()
        if not payload:
            return
        if payload == "[DONE]":
            self.saw_done = True
            return
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return
        if event.get("response_message_id") and not self.message_id:
            self.message_id = str(event["response_message_id"])
        error = _error_from_event(event, retry_after=self.retry_after)
        if error is not None:
            self.error = error
            return
        if event.get("finish_reason"):
            self.finish_reason = str(event["finish_reason"])
            self.saw_finish = True
        if event.get("p") is not None:
            self.last_path = str(event["p"])
        value = event.get("v")

        if isinstance(value, dict) and isinstance(value.get("response"), dict):
            response = value["response"]
            if response.get("message_id") is not None:
                self.message_id = str(response["message_id"])
            if isinstance(response.get("content"), str):
                self.content = response["content"]
            if isinstance(response.get("fragments"), list):
                self.fragments = [
                    dict(fragment)
                    for fragment in response["fragments"]
                    if isinstance(fragment, dict)
                ]
                self._rebuild()
            if response.get("finish_reason") is not None:
                self.finish_reason = str(response["finish_reason"])
                self.saw_finish = True
            if isinstance(response.get("status"), str):
                self._set_status(response["status"])

        if self.last_path == "response" and isinstance(value, list):
            for operation in value:
                if (
                    isinstance(operation, dict)
                    and operation.get("p") == "fragments"
                    and operation.get("o") == "APPEND"
                    and operation.get("v") is not None
                ):
                    self._append_fragments(operation["v"])
        elif self.last_path == "response/fragments" and value is not None:
            self._append_fragments(value)
        elif (
            self.last_path == "response/fragments/-1/content"
            and value is not None
            and not isinstance(value, dict)
        ):
            if self.fragments:
                last = self.fragments[-1]
                last["content"] = str(last.get("content") or "") + str(value)
                self._rebuild()
        elif (
            self.last_path == "response/content"
            and value is not None
            and not isinstance(value, dict)
        ):
            self.content += str(value)
        elif self.last_path == "response/finish_reason" and value is not None:
            self.finish_reason = str(value)
            self.saw_finish = True
        elif self.last_path == "response/status" and isinstance(value, str):
            self._set_status(value)

    def delta(self) -> tuple[str, str]:
        content = self.content
        reasoning = self.reasoning
        if content.startswith(self._emitted_content):
            new_content = content[len(self._emitted_content) :]
        else:
            new_content = content
        if reasoning.startswith(self._emitted_reasoning):
            new_reasoning = reasoning[len(self._emitted_reasoning) :]
        else:
            new_reasoning = reasoning
        self._emitted_content = content
        self._emitted_reasoning = reasoning
        return new_content, new_reasoning

    def finalize(self) -> str:
        if not self.finish_reason:
            if self.status.upper() == "INCOMPLETE":
                self.finish_reason = "length"
            else:
                self.finish_reason = "stop"
        return self.finish_reason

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
            "DeepSeek empty upstream response",
            "upstream_error",
            retry_after=self.retry_after,
        )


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


class DeepSeekCompletion:
    """An already-opened upstream SSE response and its parser.

    Owns the server-side chat created for this completion and deletes it once
    on :meth:`aclose`, after the SSE response is closed and before the HTTP
    client is shut down. ``delete_on_close`` is disabled for sticky chats that
    must outlive the response.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        response: httpx.Response,
        parser: DeepSeekStreamParser,
        session_id: str,
        headers: dict[str, str],
        *,
        prompt: str = "",
        delete_on_close: bool = True,
    ) -> None:
        self.client = client
        self.response = response
        self.parser = parser
        self.session_id = session_id
        self.headers = headers
        self.prompt = prompt
        self.delete_on_close = delete_on_close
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
            self.parser.handle_line(line)
            if self.parser.error is not None:
                raise self.parser.error
            delta = self.parser.delta()
            if delta != ("", ""):
                yield delta
        if self.parser.error is not None:
            raise self.parser.error
        tail = self.parser.delta()
        if tail != ("", ""):
            yield tail
        self.parser.check_empty()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self.close_response()
        finally:
            try:
                if self.delete_on_close:
                    await _delete_session(self.client, self.session_id, self.headers)
            finally:
                await self.client.aclose()


class DeepSeekService:
    def __init__(
        self,
        store_path: Path,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        chat_sessions: ChatSessionRegistry | None = None,
        provider_id: str = "deepseek",
    ) -> None:
        self.store_path = Path(store_path)
        self.transport = transport
        self.chat_sessions = chat_sessions
        self.provider_id = provider_id

    def _auth(self) -> dict[str, Any]:
        try:
            data = TokenStore(self.store_path).provider("deepseek")
        except AuthStoreError as exc:
            raise NativeError(
                503,
                f"DeepSeek auth store is unreadable: {exc}",
                "provider_not_configured",
                verification_reason="auth",
                verification_action="browser_login",
            ) from exc
        if not data or not data.get("token"):
            raise NativeError(
                503,
                "DeepSeek token is not configured. Run `uv run freeproxy-auth login deepseek`.",
                "provider_not_configured",
                verification_reason="auth",
                verification_action="browser_login",
            )
        return data

    def ensure_configured(self) -> None:
        self._auth()

    async def check_configured(self) -> None:
        await asyncio.to_thread(self.ensure_configured)

    def _model(self, payload: dict[str, Any]) -> str:
        model = str(payload.get("model") or "deepseek-chat").lower()
        if model not in MODEL_CONFIGS:
            raise NativeError(400, f"Unknown DeepSeek model: {model}", "invalid_model")
        return model

    async def _prepare_turn(
        self,
        payload: dict[str, Any],
        chat_key: str | None,
    ) -> tuple[str, str, dict[str, Any], _StickyTurn | None]:
        """Resolve auth, the sticky plan and the prompt for one request.

        The token store is read exactly once here; ``open_completion`` receives
        the resolved auth so a sticky plan and the upstream request can never
        disagree about the credentials/epoch.
        """
        model = self._model(payload)
        auth = await asyncio.to_thread(self._auth)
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
                    logger.warning(
                        "DeepSeek chat-session plan failed; starting a new upstream chat"
                    )
                    plan = ChatPlan(reuse=False)
            turn = _StickyTurn(
                plan=plan,
                chat_key=chat_key,
                auth_epoch=auth_epoch,
                payload=payload,
                model=model,
            )
        return self._prompt(payload, plan), model, auth, turn

    @staticmethod
    def _prompt(payload: dict[str, Any], plan: ChatPlan) -> str:
        messages = payload.get("messages")
        if plan.reuse and plan.delta_start is not None and isinstance(messages, list):
            return format_delta_prompt(messages, plan.delta_start)
        return format_prompt(payload)

    async def _commit_turn(
        self,
        completion: DeepSeekCompletion,
        *,
        reply_message: dict[str, Any],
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
                chat_id=completion.session_id,
                parent_message_id=parser.message_id,
                reply_message=reply_message,
            )
        except Exception:  # noqa: BLE001 - persistence must not fail a served turn
            logger.warning(
                "could not persist DeepSeek chat session; the next turn will start a new chat"
            )
            await self._mark_dirty_turn(completion)
            return False
        if not parser.message_id:
            # Without the upstream response id DeepSeek cannot reliably
            # continue the chat; keep the record but force a fresh chat next.
            await self._mark_dirty_turn(completion)
        else:
            # A committed chat must outlive its SSE response.
            completion.delete_on_close = False
        completion.turn_committed = True
        return True

    async def _mark_dirty_turn_key(self, turn: _StickyTurn | None) -> None:
        """Best-effort invalidation by turn key, even without a completion.

        Used when opening the upstream chat fails before a ``DeepSeekCompletion``
        exists; the stale record must not be reused on the next request.
        """
        if turn is None or self.chat_sessions is None:
            return
        try:
            await self.chat_sessions.mark_dirty(self.provider_id, turn.chat_key)
        except Exception:  # noqa: BLE001 - invalidation must not fail the request
            logger.warning(
                "could not mark DeepSeek chat session dirty; the record may stay reusable"
            )

    async def _mark_dirty_turn(self, completion: DeepSeekCompletion) -> None:
        """Invalidate the sticky chat after a failed/aborted turn (best effort)."""
        turn = getattr(completion, "sticky", None)
        if turn is None or self.chat_sessions is None:
            return
        if getattr(completion, "turn_committed", False) or getattr(completion, "turn_dirty", False):
            return
        await self._mark_dirty_turn_key(turn)
        completion.turn_dirty = True

    @staticmethod
    def _headers(auth: dict[str, Any]) -> dict[str, str]:
        return {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"
            ),
            "x-client-platform": "web",
            "x-client-version": "2.0.0",
            "x-client-locale": "ru",
            "x-client-timezone-offset": "14400",
            "x-app-version": "2.0.0",
            "Authorization": f"Bearer {auth.get('token', '')}",
            "x-hif-dliq": str(auth.get("hif_dliq") or ""),
            "x-hif-leim": str(auth.get("hif_leim") or ""),
            "Origin": BASE_URL,
            "Referer": BASE_URL + "/",
            "Cookie": str(auth.get("cookie") or ""),
            "Content-Type": "application/json",
        }

    @staticmethod
    async def _create_session(client: httpx.AsyncClient, headers: dict[str, str]) -> str:
        response = await client.post(
            BASE_URL + "/api/v0/chat_session/create",
            headers=headers,
            json={},
        )
        if response.status_code >= 400:
            status = response.status_code
            raise NativeError(
                502 if status not in {401, 403, 429} else status,
                f"DeepSeek chat session failed (HTTP {status}). "
                "The web token may be expired; run freeproxy-auth login deepseek.",
                "upstream_session_error",
                retry_after=_retry_after(response),
                verification_reason="auth" if status in {401, 403} else None,
                verification_action="browser_login" if status in {401, 403} else None,
            )
        try:
            data = response.json()
        except ValueError:
            raise NativeError(
                502, "DeepSeek returned a non-JSON session response", "upstream_error"
            ) from None
        body = data.get("data") if isinstance(data, dict) else None
        biz_data = body.get("biz_data") if isinstance(body, dict) else None
        if not isinstance(biz_data, dict):
            raise NativeError(
                401,
                "DeepSeek web session is invalid or expired; "
                "run `uv run freeproxy-auth login deepseek`.",
                "upstream_auth_error",
                verification_reason="auth",
                verification_action="browser_login",
            )
        chat_session = biz_data.get("chat_session")
        session_id = (
            chat_session.get("id") if isinstance(chat_session, dict) else None
        ) or biz_data.get("id")
        if not session_id:
            raise NativeError(
                502, "DeepSeek session response has no chat_session.id", "upstream_error"
            )
        return str(session_id)

    async def _pow_header(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        auth: dict[str, Any],
    ) -> str:
        response = await client.post(
            BASE_URL + "/api/v0/chat/create_pow_challenge",
            headers=headers,
            json={"target_path": COMPLETION_PATH},
        )
        if response.status_code >= 400:
            status = response.status_code
            raise NativeError(
                502 if status not in {401, 403, 429} else status,
                f"DeepSeek PoW challenge failed (HTTP {status}). "
                "Auth may be expired; run freeproxy-auth login deepseek.",
                "upstream_pow_error",
                retry_after=_retry_after(response),
                verification_reason="auth" if status in {401, 403} else None,
                verification_action="browser_login" if status in {401, 403} else None,
            )
        try:
            data = response.json()
        except ValueError:
            raise NativeError(
                502, "DeepSeek PoW response is not JSON", "upstream_pow_error"
            ) from None
        body = data.get("data") if isinstance(data, dict) else None
        biz_data = body.get("biz_data") if isinstance(body, dict) else None
        challenge = biz_data.get("challenge") if isinstance(biz_data, dict) else None
        if not isinstance(challenge, dict):
            raise NativeError(
                401,
                "DeepSeek web session is invalid or expired; "
                "run `uv run freeproxy-auth login deepseek`.",
                "upstream_auth_error",
                verification_reason="auth",
                verification_action="browser_login",
            )
        solver = PowSolver(
            client,
            str(auth.get("wasm_url") or POW_DEFAULT_WASM),
        )
        try:
            answer = await solver.solve(challenge)
        except (PowError, httpx.HTTPError) as exc:
            # The WASM module is fetched through the same transport, so an
            # egress allowlist denial can surface here. It is a gateway policy
            # result, not a PoW/upstream failure: keep the dedicated 403 code
            # so the gateway does not punish the provider breaker/metrics.
            denial = egress_destination_error(exc)
            if denial is not None:
                raise denial from exc
            raise NativeError(502, f"DeepSeek PoW failed: {exc}", "upstream_pow_error") from exc
        return PowSolver.build_header(challenge, answer, COMPLETION_PATH)

    def _completion_payload(
        self,
        prompt: str,
        session_id: str,
        model: str,
        parent_message_id: str | None = None,
    ) -> dict[str, Any]:
        config = MODEL_CONFIGS[model]
        payload = {
            "chat_session_id": session_id,
            "parent_message_id": parent_message_id,
            "prompt": prompt,
            "ref_file_ids": [],
            "thinking_enabled": bool(config["thinking"]),
            "search_enabled": bool(config["search"]),
            "action": None,
            "preempt": False,
        }
        if config.get("model_type"):
            payload["model_type"] = config["model_type"]
        return payload

    async def open_completion(
        self,
        prompt: str,
        model: str,
        *,
        session_id: str | None = None,
        parent_message_id: str | None = None,
        auth: dict[str, Any] | None = None,
        delete_on_close: bool = True,
    ) -> DeepSeekCompletion:
        """Open the upstream SSE response, surfacing HTTP errors before streaming.

        Passing ``session_id`` continues an existing upstream chat instead of
        creating and deleting one per request; ``parent_message_id`` is the
        previous ``response_message_id``. An externally supplied session is
        never deleted on an open error, and ``delete_on_close=False`` keeps the
        chat server-side for the sticky-chat store.
        """
        if session_id is not None and not session_id:
            session_id = None
        resolved_auth = auth if isinstance(auth, dict) else await asyncio.to_thread(self._auth)
        headers = self._headers(resolved_auth)
        client = httpx.AsyncClient(
            transport=self.transport,
            timeout=httpx.Timeout(600.0, connect=30.0),
            trust_env=False,
        )
        created_session: str | None = None
        try:
            if session_id is None:
                created_session = await self._create_session(client, headers)
            active_session = session_id or created_session
            assert active_session is not None
            pow_header = await self._pow_header(client, headers, resolved_auth)
            payload = self._completion_payload(
                prompt,
                active_session,
                model,
                parent_message_id,
            )
            upstream_headers = {
                **headers,
                "Accept": "text/event-stream",
                "X-DS-PoW-Response": pow_header,
            }
            request = client.build_request(
                "POST",
                BASE_URL + COMPLETION_PATH,
                headers=upstream_headers,
                json=payload,
            )
            response = await client.send(request, stream=True)
            if response.status_code >= 400:
                body = (await read_bounded_body(response)).decode("utf-8", "replace")[:500]
                status = response.status_code
                await response.aclose()
                raise NativeError(
                    429 if status == 429 else (502 if status < 500 else 503),
                    f"DeepSeek completion failed (HTTP {status}): {body}",
                    "upstream_error",
                    retry_after=_retry_after(response),
                    verification_reason="auth" if status in {401, 403} else None,
                    verification_action="browser_login" if status in {401, 403} else None,
                )
            content_type = response.headers.get("content-type", "").lower()
            if "text/event-stream" not in content_type:
                retry_after = _retry_after(response)
                body = await read_bounded_body(response)
                await response.aclose()
                raise _error_from_body(body, retry_after=retry_after)
            return DeepSeekCompletion(
                client,
                response,
                DeepSeekStreamParser(retry_after=_retry_after(response)),
                active_session,
                headers,
                prompt=prompt,
                delete_on_close=delete_on_close,
            )
        except BaseException:
            try:
                if created_session is not None:
                    await _delete_session(client, created_session, headers)
            finally:
                await client.aclose()
            raise

    async def delete_chat(self, session_id: str) -> None:
        """Best-effort removal of a sticky chat owned by this service."""
        if not session_id:
            return
        auth = await asyncio.to_thread(self._auth)
        client = httpx.AsyncClient(
            transport=self.transport,
            timeout=httpx.Timeout(10.0, connect=10.0),
            trust_env=False,
        )
        try:
            await _delete_session(client, session_id, self._headers(auth))
        finally:
            await client.aclose()

    async def open_stream(
        self,
        payload: dict[str, Any],
        *,
        chat_key: str | None = None,
    ) -> DeepSeekCompletion:
        prompt, model, auth, turn = await self._prepare_turn(payload, chat_key)
        plan = turn.plan if turn is not None else ChatPlan(reuse=False)
        try:
            completion = await self.open_completion(
                prompt,
                model,
                session_id=plan.chat_id,
                parent_message_id=plan.parent_message_id,
                auth=auth,
                delete_on_close=not plan.reuse,
            )
        except Exception:
            # The old record points at a chat we could not even open; force a
            # fresh chat next time instead of retrying the same broken id.
            if turn is not None and turn.plan.reuse:
                await self._mark_dirty_turn_key(turn)
            raise
        if turn is not None:
            completion.sticky = turn
        return completion

    @staticmethod
    def _usage(prompt: str, content: str, reasoning: str) -> dict[str, int]:
        prompt_tokens = max(1, len(prompt) // 4)
        completion_tokens = max(0, (len(content) + len(reasoning)) // 4)
        return {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }

    @staticmethod
    def _response_object(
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
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": finish_reason,
                }
            ],
            "usage": DeepSeekService._usage(prompt, content, reasoning),
        }

    @staticmethod
    def _chunk(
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

    async def _read_completion(
        self,
        prompt: str,
        model: str,
        *,
        session_id: str | None = None,
        parent_message_id: str | None = None,
        auth: dict[str, Any] | None = None,
        delete_on_close: bool = True,
        sticky: _StickyTurn | None = None,
    ) -> DeepSeekCompletion:
        """Open and fully consume a completion; the caller owns ``aclose``.

        The caller parses the final content (including tool calls) before
        committing, so a malformed answer is never recorded as reusable.
        """
        try:
            completion = await self.open_completion(
                prompt,
                model,
                session_id=session_id,
                parent_message_id=parent_message_id,
                auth=auth,
                delete_on_close=delete_on_close,
            )
        except Exception:
            if sticky is not None and sticky.plan.reuse:
                await self._mark_dirty_turn_key(sticky)
            raise
        completion.sticky = sticky
        try:
            async for _delta in completion.deltas():
                pass
        except BaseException:
            await self._mark_dirty_turn(completion)
            await completion.aclose()
            raise
        return completion

    @staticmethod
    def _error_event(message: str, code: str) -> bytes:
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

    @staticmethod
    def _tool_error(message: str) -> bytes:
        return DeepSeekService._error_event(message, "malformed_tool_call")

    async def stream_chat(
        self, payload: dict[str, Any], completion: DeepSeekCompletion
    ) -> AsyncIterator[bytes]:
        """Stream the completion and finalize the sticky turn.

        A successful turn is committed in :meth:`_stream_chat_body` before the
        final ``[DONE]`` so a gateway that closes the native response right
        after the terminator cannot cancel the commit and mark a served turn
        dirty. The upstream response is closed as soon as it is consumed; the
        best-effort chat deletion (and HTTP client shutdown) runs in this
        wrapper's ``finally`` so final OpenAI chunks and ``[DONE]`` are not
        delayed by a slow upstream delete endpoint.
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
        self, payload: dict[str, Any], completion: DeepSeekCompletion
    ) -> AsyncIterator[bytes]:
        try:
            model = self._model(payload)
        except NativeError as exc:
            await completion.close_response()
            yield self._error_event(exc.message, exc.code)
            yield b"data: [DONE]\n\n"
            return
        prompt = getattr(completion, "prompt", "") or format_prompt(payload)
        tools = payload.get("tools") if isinstance(payload.get("tools"), list) else []
        response_id = f"chatcmpl-{uuid.uuid4().hex}"
        created = int(time.time())
        parser = completion.parser

        buffered: list[str] = []
        failure: NativeError | None = None
        try:
            yield self._chunk(response_id, created, model, {"role": "assistant"})
            async for content_delta, reasoning_delta in completion.deltas():
                if reasoning_delta:
                    yield self._chunk(
                        response_id,
                        created,
                        model,
                        {"reasoning_content": reasoning_delta},
                    )
                if content_delta:
                    if tools:
                        buffered.append(content_delta)
                    else:
                        yield self._chunk(
                            response_id,
                            created,
                            model,
                            {"content": content_delta},
                        )
        except NativeError as exc:
            failure = exc
        except httpx.HTTPError as exc:
            failure = native_network_error("DeepSeek", exc)
        finally:
            await completion.close_response()

        if failure is not None:
            yield self._error_event(failure.message, failure.code)
            yield b"data: [DONE]\n\n"
            return

        if not parser.saw_finish and not parser.saw_done:
            # A clean EOF after content but without a terminal frame is a
            # truncated upstream turn. Never present it as a normal stop.
            await self._mark_dirty_turn(completion)
            yield self._error_event(
                "DeepSeek stream ended without a terminal frame",
                "stream_incomplete",
            )
            yield b"data: [DONE]\n\n"
            return

        finish_reason = parser.finalize()
        tool_calls: list[dict[str, Any]] | None = None
        content = parser.content
        if tools:
            parsed = parse_tool_call(content, allow_dsml=True)
            tool_calls = parsed[1] if parsed else None
            if tool_calls:
                content = ""
                finish_reason = "tool_calls"
            else:
                content = "".join(buffered)
                if looks_like_tool_markup(content, allow_dsml=True):
                    yield self._tool_error("DeepSeek returned malformed tool-call markup")
                    yield b"data: [DONE]\n\n"
                    return
            for start in range(0, len(content), 120):
                yield self._chunk(
                    response_id,
                    created,
                    model,
                    {"content": content[start : start + 120]},
                )
        if tool_calls:
            for index, tool_call in enumerate(tool_calls):
                yield self._chunk(
                    response_id,
                    created,
                    model,
                    {"tool_calls": [{"index": index, **tool_call}]},
                )
        usage = self._usage(prompt, content, parser.reasoning)
        yield self._chunk(
            response_id,
            created,
            model,
            {},
            finish_reason=finish_reason,
            usage=usage,
        )
        reply_message: dict[str, Any] = {"role": "assistant", "content": content or None}
        if tool_calls:
            reply_message["tool_calls"] = tool_calls
        # Commit before [DONE]: once the terminator is sent the gateway may
        # close this response and cancel the generator before the tail code.
        if getattr(completion, "sticky", None) is not None:
            await self._commit_turn(completion, reply_message=reply_message)
        yield b"data: [DONE]\n\n"

    async def chat(
        self,
        payload: dict[str, Any],
        *,
        chat_key: str | None = None,
    ) -> dict[str, Any]:
        prompt, model, auth, turn = await self._prepare_turn(payload, chat_key)
        plan = turn.plan if turn is not None else ChatPlan(reuse=False)
        tools = payload.get("tools") if isinstance(payload.get("tools"), list) else []
        completion = await self._read_completion(
            prompt,
            model,
            session_id=plan.chat_id,
            parent_message_id=plan.parent_message_id,
            auth=auth,
            delete_on_close=not plan.reuse,
            sticky=turn,
        )
        try:
            parser = completion.parser
            if not parser.saw_finish and not parser.saw_done:
                # Mirror the streaming path: a clean EOF after content but
                # without a terminal frame is a truncated upstream turn, never
                # a normal completion. Partial content is not committed.
                await self._mark_dirty_turn(completion)
                raise NativeError(
                    502,
                    "DeepSeek stream ended before a terminal frame",
                    "stream_incomplete",
                )
            tool_calls: list[dict[str, Any]] | None = None
            content = parser.content
            finish_reason = parser.finalize()
            if tools:
                parsed = parse_tool_call(content, allow_dsml=True)
                tool_calls = parsed[1] if parsed else None
                if tool_calls:
                    content = ""
                    finish_reason = "tool_calls"
                elif looks_like_tool_markup(content, allow_dsml=True):
                    raise NativeError(
                        502,
                        "DeepSeek returned malformed tool-call markup",
                        "malformed_tool_call",
                    )
            reply_message: dict[str, Any] = {"role": "assistant", "content": content or None}
            if tool_calls:
                reply_message["tool_calls"] = tool_calls
            await self._commit_turn(completion, reply_message=reply_message)
            return self._response_object(
                model,
                content,
                parser.reasoning,
                tool_calls,
                finish_reason,
                prompt,
            )
        except BaseException:
            await self._mark_dirty_turn(completion)
            raise
        finally:
            await completion.aclose()


def create_deepseek_app(
    store_path: Path | str | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    chat_sessions: ChatSessionRegistry | None = None,
    provider_id: str = "deepseek",
) -> FastAPI:
    paths = AuthPaths.from_env()
    service = DeepSeekService(
        Path(store_path or paths.store),
        transport=transport,
        chat_sessions=chat_sessions,
        provider_id=provider_id,
    )
    app = FastAPI()
    app.state.chat_sessions = chat_sessions

    @app.get("/health")
    async def health() -> JSONResponse:
        try:
            await service.check_configured()
        except NativeError:
            return JSONResponse(
                status_code=503,
                content={"healthy": False, "mode": "native-deepseek"},
            )
        return JSONResponse(
            status_code=200,
            content={"healthy": True, "mode": "native-deepseek"},
        )

    @app.get("/v1/models")
    async def models() -> dict[str, Any]:
        return {
            "object": "list",
            "data": [
                {
                    "id": model,
                    "object": "model",
                    "created": 0,
                    "owned_by": "deepseek",
                }
                for model in MODEL_CONFIGS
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
        model = str(payload.get("model") or "deepseek-chat").lower()
        if model not in MODEL_CONFIGS:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "message": f"Unknown DeepSeek model: {model}",
                        "type": "invalid_model",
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
            failure = native_network_error("DeepSeek", exc)
            logger.warning("native DeepSeek network error: %s", type(exc).__name__)
            return JSONResponse(
                status_code=failure.status_code,
                content=native_error_body(failure),
            )
        except Exception as exc:
            logger.exception("native DeepSeek error")
            return JSONResponse(
                status_code=502,
                content={
                    "error": {
                        "message": f"Native DeepSeek error: {exc}",
                        "type": "upstream_error",
                        "code": "native_error",
                        "param": None,
                    }
                },
            )

    return app
