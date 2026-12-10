"""Read-only sticky-chat probe for the native DeepSeek, Qwen and GLM providers.

The probe asks ``ALPHA`` on the first turn, then asks which word it answered on
the second turn in the same upstream chat. It verifies both that the chat was
reused (``reuse_ok``) and that the model really remembers the first turn
(``context_ok``), because some web chats accept a ``chat_id`` without mixing the
previous messages into the model context.

Reuse is checked against what the provider actually did, not against the
arguments the probe passed:

- DeepSeek: both turns must issue exactly one
  ``POST /api/v0/chat_session/create`` and the completion bodies must carry the
  same ``chat_session_id``. A counting transport records the request paths.
- Qwen: the second completion must return the same non-empty ``chat_id``.
- GLM: the extended variant sends the production ``id`` /
  ``current_user_message_id`` fields, uses the previous turn's ``id`` as
  ``current_user_message_parent_id`` and must return the same non-empty
  ``chat_id``; the minimal variant is kept as a differential check.

An empty ``chat_id`` yields ``reuse_ok=false``; an error before the second turn
yields ``reuse_ok=null``. ``notes`` contains facts only (for example
``create_calls=2``), never ids, prompts or response text.

Nothing is sent without ``--confirm``: the run spends real upstream quota and
creates temporary web chats. ``--cleanup`` deletes them afterwards. The JSON
output contains no prompts, tokens, cookies, chat IDs or response text.

Usage:
    uv run python scripts/probe_chat_reuse.py
    uv run python scripts/probe_chat_reuse.py --provider deepseek --confirm --cleanup
    uv run python scripts/probe_chat_reuse.py --provider all --confirm --store secrets/tokens.json
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import sys
import uuid
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import httpx

from freeproxy.auth.paths import AuthPaths
from freeproxy.config import env_flag, parse_env_bool, resolve_auth_store_path
from freeproxy.native import glm as glm_native
from freeproxy.native import qwen as qwen_native
from freeproxy.native.common import NativeError
from freeproxy.native.deepseek import COMPLETION_PATH, DeepSeekService
from freeproxy.native.glm import GlmHttpTransport
from freeproxy.native.glm_captcha.solver import CaptchaError, GlmCaptchaSolver
from freeproxy.native.qwen import QwenBrowserTransport

PROVIDERS: tuple[str, ...] = ("deepseek", "qwen", "glm")
PROMPT_ALPHA = "Ответь одним словом: ALPHA"
PROMPT_RECALL = "Какое слово я просил тебя ответить? Ответь только этим словом"
EXPECTED_WORD = "ALPHA"
DEEPSEEK_MODEL = "deepseek-chat"
DEEPSEEK_CREATE_PATH = "/api/v0/chat_session/create"
FIELDS_REQUIRED: dict[str, list[str]] = {
    "deepseek": ["chat_id", "parent_message_id"],
    "qwen": ["chat_id", "parent_id"],
    "glm": ["chat_id"],
}
WARNING = (
    "This probe sends real requests to the provider web chat: it spends quota "
    "and creates temporary chats. Use --cleanup to remove them afterwards."
)


def _result(
    provider: str,
    *,
    reuse_ok: bool | None = None,
    context_ok: bool | None = None,
    strategy: str = "none",
    fields_required: Iterable[str] | None = None,
    error_code: str | None = None,
    notes: Iterable[str] = (),
) -> dict[str, Any]:
    return {
        "provider": provider,
        "reuse_ok": reuse_ok,
        "context_ok": context_ok,
        "strategy": strategy,
        "fields_required": list(fields_required if fields_required is not None else ()),
        "error_code": error_code,
        "notes": list(notes),
    }


def _emit(result: dict[str, Any]) -> None:
    print(json.dumps(result, ensure_ascii=False))


def _remembers_alpha(content: str) -> bool:
    return EXPECTED_WORD in content.upper()


def _request_json(request: httpx.Request) -> dict[str, Any]:
    """Best-effort JSON body of an outgoing request; never printed or logged."""
    try:
        raw = request.content
    except Exception:  # noqa: BLE001 - streaming bodies are not JSON requests
        return {}
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


class CountingTransport(httpx.AsyncBaseTransport):
    """HTTP transport wrapper that records request paths and completion bodies.

    ``DeepSeekService`` builds one ``httpx.AsyncClient`` per completion and
    closes it with the completion. Closing this wrapper must not shut the shared
    connection pool down between probe turns, so :meth:`aclose` is a no-op and
    :meth:`close` releases the inner transport once, at the end of the probe.
    Only ``chat_session_id`` is retained from completion bodies; prompts and ids
    are never printed.
    """

    def __init__(self) -> None:
        self._inner = httpx.AsyncHTTPTransport()
        self.paths: list[str] = []
        self.completion_session_ids: list[str | None] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        if request.url.path == COMPLETION_PATH:
            session_id = _request_json(request).get("chat_session_id")
            self.completion_session_ids.append(str(session_id) if session_id else None)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        """Per-completion clients close this wrapper; keep the pool shared."""
        return None

    async def close(self) -> None:
        """Release the shared inner transport at the end of the probe."""
        await self._inner.aclose()


async def _delete_chats(transport: Any, chat_ids: Iterable[str]) -> None:
    """Best-effort cleanup: one failed delete must not mask the probe result."""
    for chat_id in chat_ids:
        if not chat_id:
            continue
        with contextlib.suppress(Exception):
            await transport.delete_chat(chat_id)


async def _drain(completion: Any) -> str:
    """Consume one completion and close it without deleting the chat."""
    content: list[str] = []
    try:
        async for delta, _reasoning in completion.deltas():
            content.append(delta)
    finally:
        await completion.aclose()
    return "".join(content)


def _qwen_headless() -> bool:
    raw = os.environ.get("FP_QWEN_HEADLESS")
    if raw is None:
        return True
    try:
        return parse_env_bool(raw, name="FP_QWEN_HEADLESS")
    except ValueError:
        return True


async def probe_deepseek(store: Path, *, cleanup: bool) -> dict[str, Any]:
    counting = CountingTransport()
    service = DeepSeekService(store, transport=counting)
    notes: list[str] = []
    chat_id: str | None = None
    try:
        first = await service.open_completion(
            PROMPT_ALPHA,
            DEEPSEEK_MODEL,
            delete_on_close=False,
        )
        chat_id = first.session_id
        first_content = await _drain(first)
        parent_message_id = first.parser.message_id
        if not _remembers_alpha(first_content):
            notes.append("first turn did not answer ALPHA")
        if parent_message_id is None:
            notes.append("first turn exposed no response_message_id")
        if not chat_id:
            notes.append("first turn exposed no chat_id")
            return _result(
                "deepseek",
                reuse_ok=False,
                strategy="delta",
                fields_required=FIELDS_REQUIRED["deepseek"],
                notes=notes,
            )

        second = await service.open_completion(
            PROMPT_RECALL,
            DEEPSEEK_MODEL,
            session_id=chat_id,
            parent_message_id=parent_message_id,
            delete_on_close=False,
        )
        second_content = await _drain(second)
        create_calls = counting.paths.count(DEEPSEEK_CREATE_PATH)
        session_ids = counting.completion_session_ids
        same_session = (
            len(session_ids) == 2
            and session_ids[0] is not None
            and session_ids[1] == session_ids[0]
        )
        notes.extend(
            [
                f"create_calls={create_calls}",
                f"completion_calls={len(session_ids)}",
                f"session_id_match={str(same_session).lower()}",
            ]
        )
        return _result(
            "deepseek",
            reuse_ok=create_calls == 1 and same_session,
            context_ok=_remembers_alpha(second_content),
            strategy="delta",
            fields_required=FIELDS_REQUIRED["deepseek"],
            notes=notes,
        )
    finally:
        try:
            if cleanup and chat_id is not None:
                await _delete_chats(service, [chat_id])
        finally:
            with contextlib.suppress(Exception):
                await counting.close()


async def probe_qwen(store: Path, *, cleanup: bool) -> dict[str, Any]:
    paths = AuthPaths.from_env()
    transport = QwenBrowserTransport(
        store,
        headless=_qwen_headless(),
        channel=paths.browser_channel,
        timeout_ms=paths.timeout_seconds * 1000,
        profile_dir=paths.browser_profile("qwen"),
    )
    notes: list[str] = []
    chat_id: str | None = None
    model = qwen_native.DEFAULT_MODEL
    try:
        first = await transport.open_completion(
            PROMPT_ALPHA,
            model,
            [],
            delete_on_close=False,
        )
        chat_id = first.chat_id
        parent_id = first.parser.response_id
        first_content = await _drain(first)
        if not _remembers_alpha(first_content):
            notes.append("first turn did not answer ALPHA")
        if parent_id is None:
            notes.append("first turn exposed no response_id")
        if not chat_id:
            notes.append("first turn exposed no chat_id")
            return _result(
                "qwen",
                reuse_ok=False,
                strategy="delta",
                fields_required=FIELDS_REQUIRED["qwen"],
                notes=notes,
            )

        second = await transport.open_completion(
            PROMPT_RECALL,
            model,
            [],
            chat_id=chat_id,
            parent_id=parent_id,
            delete_on_close=False,
        )
        second_content = await _drain(second)
        reuse_ok = second.chat_id == chat_id
        if not reuse_ok:
            notes.append("second turn did not reuse the chat_id")
        context_ok = _remembers_alpha(second_content)
        strategy = "delta"
        next_parent = second.parser.response_id or parent_id
        if not context_ok:
            # A chat_id alone is not enough when upstream does not mix the chat
            # history into the model context; retry with the full history.
            notes.append("delta did not keep context; retried with full history")
            full_prompt = f"User: {PROMPT_ALPHA}\nAssistant: {EXPECTED_WORD}\nUser: {PROMPT_RECALL}"
            third = await transport.open_completion(
                full_prompt,
                model,
                [],
                chat_id=chat_id,
                parent_id=next_parent,
                delete_on_close=False,
            )
            context_ok = _remembers_alpha(await _drain(third))
            strategy = "full" if context_ok else "none"
        return _result(
            "qwen",
            reuse_ok=reuse_ok,
            context_ok=context_ok,
            strategy=strategy,
            fields_required=FIELDS_REQUIRED["qwen"],
            notes=notes,
        )
    finally:
        try:
            if cleanup and chat_id is not None:
                await _delete_chats(transport, [chat_id])
        finally:
            with contextlib.suppress(Exception):
                await transport.aclose()


def _glm_solver() -> GlmCaptchaSolver | None:
    if not env_flag(os.environ, "FP_GLM_CAPTCHA_SOLVER"):
        return None
    return GlmCaptchaSolver()


def _glm_extended_body(parent_turn_id: str | None) -> dict[str, Any]:
    """Continuation fields used by production GLM sticky turns (variant b).

    ``parent_turn_id`` is the previous turn's client-generated ``id``, not the
    upstream ``parser.message_id``: that is what ``GlmService._open_turn``
    records as the parent of the next turn.
    """
    body: dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "current_user_message_id": uuid.uuid4().hex,
        "messages": [{"role": "user", "content": PROMPT_RECALL}],
        "signature_prompt": PROMPT_RECALL,
    }
    if parent_turn_id:
        body["current_user_message_parent_id"] = parent_turn_id
    return body


async def probe_glm(store: Path, *, cleanup: bool) -> dict[str, Any]:
    notes: list[str] = []
    solver = _glm_solver()
    if solver is None:
        notes.append(
            "automatic captcha solver is disabled (FP_GLM_CAPTCHA_SOLVER); "
            "the probe never bypasses captcha"
        )
    transport = GlmHttpTransport(store, captcha_solver=solver)
    model = glm_native.DEFAULT_MODEL
    created: list[str] = []
    try:
        first = await transport.open_completion(
            PROMPT_ALPHA,
            model,
            [],
            delete_on_close=False,
        )
        chat_id = first.chat_id
        created.append(chat_id)
        if not _remembers_alpha(await _drain(first)):
            notes.append("first turn did not answer ALPHA")
        if not chat_id:
            notes.append("first turn exposed no chat_id")
            return _result(
                "glm",
                reuse_ok=False,
                strategy="none",
                fields_required=FIELDS_REQUIRED["glm"],
                notes=notes,
            )

        # Minimal continuation: only chat_id (the body is identical to the
        # production prompt/signature_prompt) as a differential check.
        second = await transport.open_completion(
            PROMPT_RECALL,
            model,
            [],
            chat_id=chat_id,
            delete_on_close=False,
        )
        context_minimal = _remembers_alpha(await _drain(second))
        minimal_reuse = second.chat_id == chat_id
        if not minimal_reuse:
            notes.append("minimal continuation changed chat_id")
        if context_minimal:
            return _result(
                "glm",
                reuse_ok=minimal_reuse,
                context_ok=True,
                strategy="minimal",
                fields_required=FIELDS_REQUIRED["glm"],
                notes=notes,
            )

        # Variant b: a fresh chat continued with the browser client's extended
        # body (completion id + message ids + only the latest message).
        notes.append("minimal body did not keep context; tried extended body")
        extended_turn_id = uuid.uuid4().hex
        first_extended = await transport.open_completion(
            PROMPT_ALPHA,
            model,
            [],
            delete_on_close=False,
            extra_body={
                "id": extended_turn_id,
                "current_user_message_id": uuid.uuid4().hex,
            },
        )
        extended_chat_id = first_extended.chat_id
        created.append(extended_chat_id)
        await _drain(first_extended)
        if not extended_chat_id:
            notes.append("extended variant exposed no chat_id")
            return _result(
                "glm",
                reuse_ok=False,
                strategy="none",
                fields_required=[
                    "chat_id",
                    "id",
                    "current_user_message_id",
                    "current_user_message_parent_id",
                    "messages",
                ],
                notes=notes,
            )

        second_extended = await transport.open_completion(
            PROMPT_RECALL,
            model,
            [],
            chat_id=extended_chat_id,
            delete_on_close=False,
            extra_body=_glm_extended_body(extended_turn_id),
        )
        extended_reuse = second_extended.chat_id == extended_chat_id
        if not extended_reuse:
            notes.append("extended continuation changed chat_id")
        context_extended = _remembers_alpha(await _drain(second_extended))
        return _result(
            "glm",
            reuse_ok=extended_reuse,
            context_ok=context_extended,
            strategy="extended" if context_extended else "none",
            fields_required=[
                "chat_id",
                "id",
                "current_user_message_id",
                "current_user_message_parent_id",
                "messages",
            ],
            notes=notes,
        )
    finally:
        try:
            if cleanup:
                await _delete_chats(transport, created)
        finally:
            with contextlib.suppress(Exception):
                await transport.aclose()


async def _run_one(provider: str, store: Path, *, cleanup: bool) -> dict[str, Any]:
    try:
        if provider == "deepseek":
            return await probe_deepseek(store, cleanup=cleanup)
        if provider == "qwen":
            return await probe_qwen(store, cleanup=cleanup)
        return await probe_glm(store, cleanup=cleanup)
    except NativeError as exc:
        if exc.verification_reason is not None:
            code = "verification_required"
            notes = ["upstream requires human verification; no solver was used"]
        else:
            code = exc.code
            notes = []
        if exc.code == "captcha_failed" and not notes:
            notes = ["captcha required; the probe never bypasses verification"]
        return _result(
            provider,
            fields_required=FIELDS_REQUIRED[provider],
            error_code=code,
            notes=notes,
        )
    except CaptchaError:
        return _result(
            provider,
            fields_required=FIELDS_REQUIRED[provider],
            error_code="captcha_failed",
            notes=["captcha solver failed; the probe never bypasses verification"],
        )
    except Exception as exc:  # noqa: BLE001 - diagnostic script reports the type only
        return _result(
            provider,
            fields_required=FIELDS_REQUIRED[provider],
            error_code=type(exc).__name__,
            notes=["unexpected error"],
        )


async def _run(providers: Sequence[str], store: Path, *, cleanup: bool) -> list[dict[str, Any]]:
    return [await _run_one(provider, store, cleanup=cleanup) for provider in providers]


def _configure_logging() -> None:
    """Keep per-request HTTP debug lines out of the probe's JSON output.

    ``httpx``/``httpcore`` log request URLs at DEBUG, and the probe must only
    emit JSON facts (no prompt, token, chat-id or response text). Explicit
    logger levels win even when the root logger was configured elsewhere.
    """
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    logging.basicConfig(level=logging.WARNING)


def main(argv: Sequence[str] | None = None) -> int:
    _configure_logging()
    parser = argparse.ArgumentParser(description="Probe sticky chat reuse on native providers")
    parser.add_argument(
        "--provider",
        choices=(*PROVIDERS, "all"),
        default="all",
        help="provider to probe (default: all)",
    )
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="actually send the probe turns (spends upstream quota)",
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="delete the temporary web chats created by the probe",
    )
    parser.add_argument(
        "--store",
        type=Path,
        default=None,
        help="token store path (default: FP_AUTH_STORE_PATH or secrets/tokens.json)",
    )
    args = parser.parse_args(argv)

    providers = list(PROVIDERS) if args.provider == "all" else [args.provider]
    store = Path(args.store) if args.store is not None else resolve_auth_store_path()

    if not args.confirm:
        print(WARNING, file=sys.stderr)
        for provider in providers:
            _emit(
                _result(
                    provider,
                    fields_required=FIELDS_REQUIRED[provider],
                    notes=["dry run: nothing was sent; pass --confirm to run"],
                )
            )
        return 0

    print(WARNING, file=sys.stderr)
    for result in asyncio.run(_run(providers, store, cleanup=args.cleanup)):
        _emit(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
