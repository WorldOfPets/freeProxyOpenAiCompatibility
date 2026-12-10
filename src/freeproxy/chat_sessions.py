"""Sticky upstream chat sessions shared by the native providers.

This module is the Phase-1 core of the sticky-chat design (#148/#149):

* derive a stable conversation key from the client identity + explicit session
  header or the first user message (never the requested alias/model);
* canonicalise the chat history so a deterministic salted hash can tell
  "same history" from "diverged history";
* require the next request to echo the committed assistant answer (its salted
  ``reply_hash``) before a delta can continue the chat;
* persist one upstream chat record per ``(provider, conversation_key)``;
* serialise one conversation with ref-counted leases so two requests never
  drive the same upstream chat concurrently.

Native providers call :meth:`ChatSessionRegistry.plan` before a request and
:meth:`ChatSessionRegistry.commit` after it. The gateway only uses
:meth:`ChatSessionRegistry.acquire` to hold a conversation lease for the whole
upstream turn (including streaming). All disk I/O runs in a worker thread; the
file is written atomically with ``0600`` permissions under an advisory
cross-process lock shared with the token store.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .auth.store import AuthStoreError, cross_process_lock, secure_write

logger = logging.getLogger("freeproxy.chat_sessions")

STORE_VERSION = 1
MAX_STORE_BYTES = 8 * 1024 * 1024
MAX_EXPLICIT_SESSION_CHARS = 128
MIN_CONVERSATION_ANCHOR_CHARS = 8
EXPLICIT_SESSION_HEADERS: tuple[str, ...] = ("x-freeproxy-session", "x-agent-session")
IMAGE_PART_TYPES = frozenset({"image_url", "input_image", "image"})
CONTENT_TEXT_LIMIT = 4_000
# A delta may only continue a conversation with new user/tool turns. A new
# system/developer prompt or an extra assistant turn means the client started a
# different conversation (or injected context), so the whole prompt is sent.
FULL_PROMPT_ROLES = frozenset({"system", "developer", "assistant"})


class ChatSessionError(RuntimeError):
    """A chat session record or the session store is invalid."""


@dataclass(slots=True)
class ChatSessionRecord:
    """One upstream chat bound to a conversation key."""

    provider_id: str
    conversation_key: str
    chat_id: str
    parent_message_id: str | None
    auth_epoch: str
    covered_count: int
    covered_hash: str
    tools_fingerprint: str
    model: str
    dirty: bool
    created_at: float
    last_used_at: float
    # Salted hash of the upstream assistant answer that the next client
    # request must echo back before a delta can be sent. Empty means the
    # record was written by an older version or without a reply: never reuse.
    reply_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "conversation_key": self.conversation_key,
            "chat_id": self.chat_id,
            "parent_message_id": self.parent_message_id,
            "auth_epoch": self.auth_epoch,
            "covered_count": self.covered_count,
            "covered_hash": self.covered_hash,
            "tools_fingerprint": self.tools_fingerprint,
            "model": self.model,
            "dirty": self.dirty,
            "created_at": self.created_at,
            "last_used_at": self.last_used_at,
            "reply_hash": self.reply_hash,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ChatSessionRecord:
        """Validate one persisted record; never trust the file blindly."""
        if not isinstance(data, Mapping):
            raise ChatSessionError("chat session record must be an object")
        provider_id = _required_str(data, "provider_id")
        conversation_key = _required_str(data, "conversation_key")
        chat_id = _required_str(data, "chat_id")
        auth_epoch = _required_str(data, "auth_epoch")
        model = _required_str(data, "model")
        tools_fp = _required_str(data, "tools_fingerprint")
        covered_hash = _required_str(data, "covered_hash")
        parent = data.get("parent_message_id")
        if parent is not None and not isinstance(parent, str):
            raise ChatSessionError("parent_message_id must be a string or null")
        covered_count = data.get("covered_count")
        if isinstance(covered_count, bool) or not isinstance(covered_count, int):
            raise ChatSessionError("covered_count must be an integer")
        if covered_count < 0:
            raise ChatSessionError("covered_count must not be negative")
        dirty = data.get("dirty", False)
        if not isinstance(dirty, bool):
            raise ChatSessionError("dirty must be a boolean")
        created_at = _timestamp(data, "created_at")
        last_used_at = _timestamp(data, "last_used_at")
        # Stores written before the assistant echo was required have no
        # reply_hash; load them with "" so they always fall back to a full
        # prompt instead of being rejected.
        reply_hash = data.get("reply_hash", "")
        if not isinstance(reply_hash, str):
            raise ChatSessionError("reply_hash must be a string")
        return cls(
            provider_id=provider_id,
            conversation_key=conversation_key,
            chat_id=chat_id,
            parent_message_id=parent,
            auth_epoch=auth_epoch,
            covered_count=covered_count,
            covered_hash=covered_hash,
            tools_fingerprint=tools_fp,
            model=model,
            dirty=dirty,
            created_at=created_at,
            last_used_at=last_used_at,
            reply_hash=reply_hash,
        )


@dataclass(slots=True)
class ChatPlan:
    """What a provider should send upstream for this request.

    ``reuse=False`` means a full prompt is required. ``delta_start`` is the
    absolute index into ``payload["messages"]`` where the new turn begins;
    ``None`` means "format the whole prompt".
    """

    reuse: bool
    chat_id: str | None = None
    parent_message_id: str | None = None
    delta_start: int | None = None
    record: ChatSessionRecord | None = None


class ChatSessionLease:
    """A held conversation lease; releasing it twice is safe."""

    __slots__ = ("_key", "_registry", "_released")

    def __init__(
        self,
        registry: ChatSessionRegistry,
        key: tuple[str, str],
    ) -> None:
        self._registry = registry
        self._key = key
        self._released = False

    @property
    def provider_id(self) -> str:
        return self._key[0]

    @property
    def conversation_key(self) -> str:
        return self._key[1]

    @property
    def released(self) -> bool:
        return self._released

    async def release(self) -> None:
        if self._released:
            return
        self._released = True
        await self._registry._release_lease(self._key)  # noqa: SLF001 - lease protocol


def _required_str(data: Mapping[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ChatSessionError(f"{key} must be a non-empty string")
    return value


def _timestamp(data: Mapping[str, Any], key: str) -> float:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ChatSessionError(f"{key} must be a number")
    return float(value)


def _header_value(headers: Mapping[str, str], name: str) -> str:
    """Case-insensitive header lookup for Starlette/httpx headers and dicts."""
    getter = getattr(headers, "get", None)
    if callable(getter):
        value = getter(name)
        if value:
            return str(value)
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == name:
            return "" if value is None else str(value)
    return ""


def _content_text(content: Any, limit: int = CONTENT_TEXT_LIMIT) -> str:
    if isinstance(content, str):
        return content[:limit]
    if isinstance(content, list):
        parts: list[str] = []
        total = 0
        for index, part in enumerate(content):
            if index >= 1_000 or total >= limit:
                break
            text = part if isinstance(part, str) else None
            if isinstance(part, dict):
                candidate = part.get("text")
                text = candidate if isinstance(candidate, str) else None
            if not text:
                continue
            taken = text[: limit - total]
            parts.append(taken)
            total += len(taken)
        return "".join(parts)[:limit]
    return ""


def derive_conversation_key(
    client_id: str,
    payload: Mapping[str, Any],
    headers: Mapping[str, str],
) -> str:
    """Return a stable conversation key for one client conversation.

    An explicit ``X-FreeProxy-Session``/``x-agent-session`` header wins; it is
    sanitised and hashed together with the client identity so two clients that
    send the same agent session id never share a chat.

    The fallback hashes the client identity with the first user message only:
    the requested model/alias is deliberately excluded so switching an alias
    inside one provider keeps the conversation. Short greetings such as
    ``"hi"`` are not a stable anchor and would collide across unrelated
    conversations, so a missing or shorter-than-
    ``MIN_CONVERSATION_ANCHOR_CHARS`` first user message returns an empty key
    (sticky chat is disabled for that request).
    """
    for name in EXPLICIT_SESSION_HEADERS:
        explicit = _header_value(headers, name)
        if not explicit:
            continue
        safe = "".join(ch for ch in explicit if ch.isascii() and (ch.isalnum() or ch in "._:-"))[
            :MAX_EXPLICIT_SESSION_CHARS
        ]
        if safe:
            digest = hashlib.sha256(f"{client_id}|explicit|{safe}".encode()).hexdigest()
            return "fp-" + digest[:32]

    messages = payload.get("messages")
    first_user = ""
    if isinstance(messages, list):
        for message in messages:
            if isinstance(message, dict) and message.get("role") == "user":
                first_user = _content_text(message.get("content"))
                break
    if len(first_user.strip()) < MIN_CONVERSATION_ANCHOR_CHARS:
        return ""
    basis = f"{client_id}|{first_user}".encode()
    return "fp-" + hashlib.sha256(basis).hexdigest()[:32]


def _canonical_content(content: Any) -> Any:
    """Keep only semantic content; images collapse to a stable marker."""
    if content is None or isinstance(content, str):
        return content
    if isinstance(content, dict):
        return _canonical_part(content)
    if isinstance(content, list):
        parts = [_canonical_part(part) for part in content]
        return [part for part in parts if part is not None]
    if isinstance(content, (int, float, bool)):
        return str(content)
    return None


def _canonical_part(part: Any) -> dict[str, Any] | None:
    if isinstance(part, str):
        return {"type": "text", "text": part}
    if not isinstance(part, dict):
        return None
    part_type = part.get("type")
    type_name = part_type if isinstance(part_type, str) and part_type else "text"
    if type_name in IMAGE_PART_TYPES or "image_url" in part or "image" in part:
        return {"type": "image"}
    text = part.get("text")
    if isinstance(text, str):
        return {"type": type_name, "text": text}
    return {"type": type_name}


def _canonical_arguments(arguments: Any) -> str:
    """Canonicalise tool-call arguments independently of their encoding.

    Clients may echo the arguments as a JSON string exactly as the upstream
    sent it, as a parsed object, or re-serialised with another key order. All
    of those describe the same call, so valid JSON objects/arrays are parsed
    and re-serialised deterministically. Non-JSON strings and other types keep
    their previous representation.
    """
    if isinstance(arguments, str):
        try:
            decoded = json.loads(arguments)
        except (json.JSONDecodeError, TypeError, ValueError, RecursionError):
            return arguments
        if isinstance(decoded, (dict, list)):
            return json.dumps(
                decoded,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        return arguments
    if arguments is None:
        return ""
    try:
        return json.dumps(
            arguments,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError):
        return str(arguments)


def _canonical_tool_calls(tool_calls: Any) -> list[dict[str, Any]]:
    if not isinstance(tool_calls, list):
        return []
    calls: list[dict[str, Any]] = []
    for tool_call in tool_calls:
        if not isinstance(tool_call, dict):
            continue
        function = tool_call.get("function")
        if not isinstance(function, dict):
            function = {}
        call_type = tool_call.get("type")
        calls.append(
            {
                "id": str(tool_call.get("id") or ""),
                "type": call_type if isinstance(call_type, str) and call_type else "function",
                "function": {
                    "name": str(function.get("name") or ""),
                    "arguments": _canonical_arguments(function.get("arguments")),
                },
            }
        )
    return calls


def canonical_messages(messages: Any) -> list[dict[str, Any]]:
    """Return a deterministic, volatile-field-free view of a chat history.

    ``reasoning_content``, ``refusal`` and any other provider-specific fields
    are dropped: they change between runs without changing the conversation.
    """
    if not isinstance(messages, list):
        return []
    canonical: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        entry: dict[str, Any] = {
            "role": str(message.get("role") or ""),
            "content": _canonical_content(message.get("content")),
        }
        name = message.get("name")
        if isinstance(name, str) and name:
            entry["name"] = name
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            entry["tool_calls"] = _canonical_tool_calls(tool_calls)
        tool_call_id = message.get("tool_call_id")
        if isinstance(tool_call_id, str) and tool_call_id:
            entry["tool_call_id"] = tool_call_id
        canonical.append(entry)
    return canonical


def canonical_assistant_reply(message: Mapping[str, Any] | None) -> dict[str, Any]:
    """Canonicalise one assistant answer for the echo check.

    The client echoes the upstream answer back on the next turn, but fields
    such as ``reasoning_content``/``refusal`` are dropped by most clients and
    ``None``/missing content is commonly re-sent as ``""``. Only ``content``
    and ``tool_calls`` (id/name/arguments) are semantic; everything else is
    ignored so the same answer always produces the same hash.
    """
    if not isinstance(message, Mapping):
        return {"role": "assistant", "content": ""}
    content = _canonical_content(message.get("content"))
    entry: dict[str, Any] = {
        "role": "assistant",
        "content": "" if content is None else content,
    }
    tool_calls = _canonical_tool_calls(message.get("tool_calls"))
    if tool_calls:
        entry["tool_calls"] = tool_calls
    name = message.get("name")
    if isinstance(name, str) and name:
        entry["name"] = name
    return entry


def history_hash(canonical: list[dict[str, Any]], salt: str) -> str:
    """Salted SHA-256 of a canonical history slice."""
    serialized = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{salt}|{serialized}".encode()).hexdigest()


def _canonical_tools(tools: Any) -> list[dict[str, Any]]:
    if not isinstance(tools, list):
        return []
    canonical: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function")
        if not isinstance(function, dict):
            function = {}
        entry: dict[str, Any] = {
            "type": str(tool.get("type") or ""),
            "function": {
                "name": str(function.get("name") or ""),
                "description": str(function.get("description") or ""),
                "parameters": function.get("parameters") or {},
            },
        }
        strict = function.get("strict")
        if isinstance(strict, bool):
            entry["function"]["strict"] = strict
        canonical.append(entry)
    return canonical


def tools_fingerprint(tools: Any) -> str:
    """Deterministic fingerprint; missing, ``None`` and ``[]`` are identical."""
    serialized = json.dumps(
        _canonical_tools(tools),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode()).hexdigest()


def _payload_messages(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return []
    return [message for message in messages if isinstance(message, dict)]


@dataclass(slots=True)
class _ConversationLock:
    """One per-conversation lock plus the number of its users.

    ``users`` counts both the holder and every waiting/cancelled acquirer so
    the registry can drop an idle entry without ever deleting a lock that a
    waiter is about to use.
    """

    lock: asyncio.Lock
    users: int = 0


class ChatSessionRegistry:
    """JSON-backed sticky chat records with per-conversation leases."""

    def __init__(
        self,
        path: Path | str,
        *,
        max_entries: int = 256,
        lock_timeout_seconds: float = 60.0,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        if lock_timeout_seconds <= 0:
            raise ValueError("lock_timeout_seconds must be positive")
        self.path = Path(path)
        self.max_entries = max_entries
        self.lock_timeout_seconds = lock_timeout_seconds
        self._salt = ""
        self._sessions: dict[tuple[str, str], ChatSessionRecord] = {}
        self._active: dict[tuple[str, str], int] = {}
        self._locks: dict[tuple[str, str], _ConversationLock] = {}
        self._io_lock = asyncio.Lock()
        self._loaded = False
        # Nothing is written until a commit/invalidation actually changes
        # state: a gateway without chat_reuse must not create the store.
        self._dirty = False

    # -- lifecycle ---------------------------------------------------------

    async def load(self) -> None:
        """(Re)load the store from disk. Never writes the file."""
        async with self._io_lock:
            data = await asyncio.to_thread(self._read_store)
            self._apply_store(data)
            self._loaded = True

    async def flush(self) -> None:
        await self._ensure_loaded()
        async with self._io_lock:
            if not self._dirty:
                return
            await asyncio.to_thread(self._write_store)
            self._dirty = False

    async def aclose(self) -> None:
        await self.flush()

    async def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        async with self._io_lock:
            if self._loaded:
                return
            data = await asyncio.to_thread(self._read_store)
            self._apply_store(data)
            self._loaded = True

    def _apply_store(self, data: Mapping[str, Any]) -> None:
        self._dirty = False
        salt = data.get("salt")
        self._salt = salt if isinstance(salt, str) and salt else uuid.uuid4().hex
        sessions: dict[tuple[str, str], ChatSessionRecord] = {}
        raw_sessions = data.get("sessions")
        if isinstance(raw_sessions, dict):
            for provider_id, entries in raw_sessions.items():
                if not isinstance(provider_id, str) or not isinstance(entries, dict):
                    continue
                for key, value in entries.items():
                    if not isinstance(key, str) or not isinstance(value, dict):
                        continue
                    try:
                        record = ChatSessionRecord.from_dict(value)
                    except ChatSessionError:
                        logger.warning(
                            "dropping invalid chat session record for provider '%s'", provider_id
                        )
                        continue
                    if record.provider_id != provider_id or record.conversation_key != key:
                        logger.warning(
                            "dropping mismatched chat session record for provider '%s'",
                            provider_id,
                        )
                        continue
                    sessions[(provider_id, key)] = record
        if len(sessions) > self.max_entries:
            overflow = len(sessions) - self.max_entries
            candidates = sorted(
                (record.last_used_at, key)
                for key, record in sessions.items()
                if not self._active.get(key)
            )
            for _last_used_at, key in candidates[:overflow]:
                sessions.pop(key, None)
                logger.info("dropped stale chat session for provider '%s' during load", key[0])
        self._sessions = sessions
        self._prune_locks()

    def _read_store(self) -> dict[str, Any]:
        path = self.path
        try:
            if not path.is_file():
                return {}
            with cross_process_lock(path):
                if path.stat().st_size > MAX_STORE_BYTES:
                    logger.warning(
                        "chat session store exceeds %d bytes; starting empty",
                        MAX_STORE_BYTES,
                    )
                    return {}
                raw = path.read_text(encoding="utf-8")
        except (AuthStoreError, OSError, UnicodeError) as exc:
            logger.warning(
                "chat session store is unreadable (%s); starting empty",
                type(exc).__name__,
            )
            return {}
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            logger.warning("chat session store contains invalid JSON; starting empty")
            return {}
        if not isinstance(data, dict):
            logger.warning("chat session store is not a JSON object; starting empty")
            return {}
        version = data.get("version")
        if version is not None and version != STORE_VERSION:
            logger.warning("unsupported chat session store version; starting empty")
            return {}
        return data

    def _write_store(self) -> None:
        sessions: dict[str, dict[str, Any]] = {}
        for (provider_id, key), record in self._sessions.items():
            sessions.setdefault(provider_id, {})[key] = record.to_dict()
        payload = {
            "version": STORE_VERSION,
            "salt": self._salt,
            "sessions": sessions,
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        try:
            with cross_process_lock(self.path):
                secure_write(self.path, text)
        except (AuthStoreError, OSError) as exc:
            raise ChatSessionError(f"cannot persist chat sessions ({type(exc).__name__})") from exc

    # -- leases ------------------------------------------------------------

    async def acquire(
        self,
        provider_id: str,
        conversation_key: str,
        timeout: float | None = None,  # noqa: ASYNC109 - lease API, not a request deadline
    ) -> ChatSessionLease:
        """Take the conversation lease or raise ``TimeoutError``."""
        key = (provider_id, conversation_key)
        entry = self._locks.get(key)
        if entry is None:
            entry = _ConversationLock(asyncio.Lock())
            self._locks[key] = entry
        # Count this user before waiting so a concurrent release can never
        # drop the entry while a waiter is still queued on its lock.
        entry.users += 1
        limit = self.lock_timeout_seconds if timeout is None else timeout
        try:
            await asyncio.wait_for(entry.lock.acquire(), timeout=limit)
        except TimeoutError:
            self._release_lock_user(key, entry)
            raise TimeoutError(
                f"chat session for provider '{provider_id}' is busy with another request"
            ) from None
        except BaseException:
            self._release_lock_user(key, entry)
            raise
        self._active[key] = self._active.get(key, 0) + 1
        return ChatSessionLease(self, key)

    async def _release_lease(self, key: tuple[str, str]) -> None:
        remaining = self._active.get(key, 0) - 1
        if remaining > 0:
            self._active[key] = remaining
        else:
            self._active.pop(key, None)
        entry = self._locks.get(key)
        if entry is None:
            return
        if entry.lock.locked():
            entry.lock.release()
        self._release_lock_user(key, entry)

    def _release_lock_user(self, key: tuple[str, str], entry: _ConversationLock) -> None:
        """Drop one user and remove the entry only when it is truly idle."""
        if entry.users > 0:
            entry.users -= 1
        if (
            entry.users == 0
            and not entry.lock.locked()
            and not self._active.get(key)
            and self._locks.get(key) is entry
        ):
            self._locks.pop(key, None)

    def _prune_locks(self) -> None:
        """Remove idle lock entries left behind by eviction/reset/load."""
        for key, entry in list(self._locks.items()):
            if entry.users == 0 and not entry.lock.locked() and not self._active.get(key):
                del self._locks[key]

    # -- plans -------------------------------------------------------------

    async def plan(
        self,
        *,
        provider_id: str,
        conversation_key: str,
        payload: Mapping[str, Any],
        model: str,
        auth_epoch: str,
    ) -> ChatPlan:
        """Decide between a full prompt and a delta for this conversation."""
        await self._ensure_loaded()
        record = self._sessions.get((provider_id, conversation_key))
        if record is None:
            return ChatPlan(reuse=False)
        if (
            record.auth_epoch != auth_epoch
            or record.dirty
            or record.model != model
            or record.tools_fingerprint != tools_fingerprint(payload.get("tools"))
        ):
            return ChatPlan(reuse=False)
        messages = _payload_messages(payload)
        covered = record.covered_count
        # Re-sending the same or a shorter history is a retry/duplicate: a
        # delta would point at a different upstream turn.
        if len(messages) <= covered:
            return ChatPlan(reuse=False)
        if history_hash(canonical_messages(messages[:covered]), self._salt) != record.covered_hash:
            return ChatPlan(reuse=False)
        # The client must echo the exact upstream answer the committed turn
        # produced. Without that proof the conversation may belong to another
        # client that happened to send the same first message, so any reuse
        # would splice a foreign answer into this chat.
        echo = messages[covered]
        if echo.get("role") != "assistant" or not record.reply_hash:
            return ChatPlan(reuse=False)
        echo_hash = history_hash([canonical_assistant_reply(echo)], self._salt)
        if echo_hash != record.reply_hash:
            return ChatPlan(reuse=False)

        start = covered + 1
        if start >= len(messages):
            return ChatPlan(reuse=False)
        for message in messages[start:]:
            if message.get("role") in FULL_PROMPT_ROLES:
                return ChatPlan(reuse=False)
        return ChatPlan(
            reuse=True,
            chat_id=record.chat_id,
            parent_message_id=record.parent_message_id,
            delta_start=start,
            record=replace(record),
        )

    async def commit(
        self,
        *,
        provider_id: str,
        conversation_key: str,
        payload: Mapping[str, Any],
        model: str,
        auth_epoch: str,
        chat_id: str,
        parent_message_id: str | None,
        reply_message: Mapping[str, Any] | None = None,
    ) -> ChatSessionRecord:
        """Record the upstream chat after a completed turn.

        ``reply_message`` is the assistant answer produced for this turn. Its
        canonical hash is persisted so the next request can prove it echoes
        the same answer. When omitted the record is persisted with an empty
        ``reply_hash`` and will never be reused.
        """
        if not isinstance(chat_id, str) or not chat_id.strip():
            raise ChatSessionError("chat_id must be a non-empty string")
        if not isinstance(auth_epoch, str) or not auth_epoch:
            raise ChatSessionError("auth_epoch must be a non-empty string")
        if reply_message is not None and not isinstance(reply_message, Mapping):
            raise ChatSessionError("reply_message must be an object or null")
        await self._ensure_loaded()
        messages = _payload_messages(payload)
        key = (provider_id, conversation_key)
        now = time.time()
        async with self._io_lock:
            existing = self._sessions.get(key)
            reply_hash = (
                history_hash([canonical_assistant_reply(reply_message)], self._salt)
                if reply_message is not None
                else ""
            )
            record = ChatSessionRecord(
                provider_id=provider_id,
                conversation_key=conversation_key,
                chat_id=chat_id,
                parent_message_id=parent_message_id,
                auth_epoch=auth_epoch,
                covered_count=len(messages),
                covered_hash=history_hash(canonical_messages(messages), self._salt),
                tools_fingerprint=tools_fingerprint(payload.get("tools")),
                model=model,
                dirty=False,
                created_at=existing.created_at if existing is not None else now,
                last_used_at=now,
                reply_hash=reply_hash,
            )
            self._sessions[key] = record
            self._evict(key)
            self._dirty = True
            await asyncio.to_thread(self._write_store)
            self._dirty = False
        return replace(record)

    def _evict(self, protected: tuple[str, str]) -> None:
        """Drop the least recently used records without active leases."""
        while len(self._sessions) > self.max_entries:
            candidates = [
                (record.last_used_at, key)
                for key, record in self._sessions.items()
                if key != protected and not self._active.get(key)
            ]
            if not candidates:
                break
            _, evicted = min(candidates)
            self._sessions.pop(evicted, None)
            logger.info("evicted a stale chat session for provider '%s'", evicted[0])
        self._prune_locks()

    # -- invalidation ------------------------------------------------------

    async def mark_dirty(self, provider_id: str, conversation_key: str) -> bool:
        """Force the next plan for this conversation to use the full prompt."""
        await self._ensure_loaded()
        key = (provider_id, conversation_key)
        if key not in self._sessions:
            return False
        async with self._io_lock:
            record = self._sessions.get(key)
            if record is None:
                return False
            record.dirty = True
            record.last_used_at = time.time()
            self._sessions[key] = record
            self._dirty = True
            try:
                await asyncio.to_thread(self._write_store)
                self._dirty = False
            except ChatSessionError:
                # Invalidation already happened in memory; persistence failure
                # must not turn a provider error path into a gateway 500.
                logger.warning(
                    "could not persist dirty chat session for provider '%s'", provider_id
                )
                return False
        return True

    async def reset_provider(self, provider_id: str) -> int:
        """Drop every record of one provider (login epoch changes, admin reset)."""
        await self._ensure_loaded()
        async with self._io_lock:
            keys = [key for key in self._sessions if key[0] == provider_id]
            for key in keys:
                self._sessions.pop(key, None)
            if keys:
                self._dirty = True
                await asyncio.to_thread(self._write_store)
                self._dirty = False
            self._prune_locks()
        return len(keys)

    # -- diagnostics -------------------------------------------------------

    async def snapshot(self) -> dict[str, Any]:
        """Redacted view for UI/tests; never exposes upstream chat IDs."""
        await self._ensure_loaded()
        entries = [
            {
                "provider_id": provider_id,
                "conversation_key": key,
                "model": record.model,
                "covered_count": record.covered_count,
                "dirty": record.dirty,
                "created_at": record.created_at,
                "last_used_at": record.last_used_at,
                "active": bool(self._active.get((provider_id, key))),
            }
            for (provider_id, key), record in sorted(self._sessions.items())
        ]
        stats = await self.stats()
        stats["entries_detail"] = entries
        return stats

    async def stats(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "entries": len(self._sessions),
            "active_leases": sum(self._active.values()),
            "locks": len(self._locks),
            "max_entries": self.max_entries,
            "loaded": self._loaded,
        }
