from __future__ import annotations

import asyncio
import logging
import re
import secrets
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from ..auth.paths import AuthPaths
from ..auth_throttle import throttle_peer
from ..config import PROVIDER_ID_PATTERN, RateLimitProfile
from ..errors import ProviderNotFound
from ..services import admin_ops
from . import payloads
from .errors import UIError
from .rendering import render
from .security import (
    LoginThrottle,
    UISession,
    UISessionCapacityError,
    UISessionStore,
    clear_session_cookie,
    request_is_https,
    require_authenticated,
    require_csrf,
    require_session,
    require_ui_access,
    session_from_request,
    set_session_cookie,
    validate_csrf,
)
from .stream import (
    UITestChatResponse,
    UITestChatStream,
    sse_response_headers,
    test_chat_max_tokens,
)

router = APIRouter(
    prefix="/ui",
    include_in_schema=False,
    dependencies=[Depends(require_ui_access)],
)

audit_logger = logging.getLogger("freeproxy.audit")
_provider_id_pattern = re.compile(PROVIDER_ID_PATTERN)
UI_TEST_CHAT_MAX_PROMPT_CHARS = 32_000
UI_TEST_CHAT_MAX_MESSAGE_CHARS = 32_000
UI_TEST_CHAT_MAX_TOTAL_CHARS = 256_000
UI_TEST_CHAT_MAX_MESSAGES = 100
UI_TEST_CHAT_MAX_CONVERSATION_ID = 128
_conversation_id_pattern = re.compile(rf"[A-Za-z0-9._:-]{{1,{UI_TEST_CHAT_MAX_CONVERSATION_ID}}}")


def _safe_provider_id(value: str) -> str:
    """Return a provider id that is safe for an audit field, or ``"invalid"``."""
    return value if _provider_id_pattern.fullmatch(value) else "invalid"


def _audit(
    request: Request,
    event: str,
    *,
    status: str,
    state: str | None = None,
    provider: str | None = None,
    rate_limit_profile: str | None = None,
) -> None:
    """Emit a UI audit event without keys, tokens, prompts or peer IPs."""
    extra: dict[str, Any] = {
        "event": event,
        "status": status,
        "actor": "ui",
    }
    request_id = getattr(request.state, "request_id", None)
    if request_id:
        extra["request_id"] = request_id
    if state:
        extra["state"] = state
    if provider:
        extra["provider"] = _safe_provider_id(provider)
    if rate_limit_profile:
        extra["rate_limit_profile"] = rate_limit_profile
    audit_logger.info(event, extra=extra)


def _store(request: Request) -> UISessionStore:
    store = getattr(request.app.state, "ui_sessions", None)
    if store is None:
        raise UIError("UI-сессии недоступны.", status_code=503, code="ui_unavailable")
    return store


def _capacity_error() -> UIError:
    return UIError(
        "Лимит активных UI-сессий исчерпан. Перезапустите шлюз или дождитесь истечения сессий.",
        status_code=503,
        code="ui_capacity",
    )


def _create_session(store: UISessionStore, *, authenticated: bool = False) -> UISession:
    try:
        return store.create(authenticated=authenticated)
    except UISessionCapacityError:
        raise _capacity_error() from None


def _rotate_session(
    store: UISessionStore,
    session_id: str | None,
    *,
    authenticated: bool,
) -> UISession:
    try:
        return store.rotate(session_id, authenticated=authenticated)
    except UISessionCapacityError:
        raise _capacity_error() from None


def _throttle(request: Request) -> LoginThrottle:
    throttle = getattr(request.app.state, "ui_login_throttle", None)
    if throttle is None:
        throttle = LoginThrottle()
        request.app.state.ui_login_throttle = throttle
    return throttle


def _render_login(
    request: Request,
    *,
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    store = _store(request)
    session = session_from_request(request)
    created = False
    if session is None:
        session = _create_session(store, authenticated=False)
        created = True
    response = render(
        request,
        "login.html",
        {
            "page": "login",
            "csrf_token": session.csrf_token,
            "authenticated": False,
            "admin_key_required": bool(request.app.state.settings.admin_key),
            "error": error,
        },
        status_code=status_code,
    )
    if created:
        set_session_cookie(response, request, session)
    return response


def _require_page_auth(request: Request) -> UISession | RedirectResponse:
    settings = request.app.state.settings
    session = session_from_request(request)
    if session is None:
        # The dashboard bootstraps the pre-auth session and the CSRF cookie.
        target = "/ui/login" if settings.admin_key else "/ui"
        return RedirectResponse(target, status_code=303)
    if settings.admin_key and not session.authenticated:
        return RedirectResponse("/ui/login", status_code=303)
    return session


def _page_context(session: UISession, page: str, **extra: Any) -> dict[str, Any]:
    return {
        "page": page,
        "csrf_token": session.csrf_token,
        "authenticated": True,
        **extra,
    }


@router.get("", response_class=HTMLResponse)
async def dashboard(request: Request) -> HTMLResponse:
    settings = request.app.state.settings
    session = session_from_request(request)
    if session is None:
        if settings.admin_key:
            return _render_login(request)
        # Loopback mode: no key exists, the network boundary is the auth.
        session = _create_session(_store(request), authenticated=False)
        return await _render_dashboard(request, session, created=True)
    if settings.admin_key and not session.authenticated:
        return _render_login(request)
    return await _render_dashboard(request, session)


async def _render_dashboard(
    request: Request,
    session: UISession,
    *,
    created: bool = False,
) -> HTMLResponse:
    overview = await payloads.overview_payload(request.app.state)
    response = render(
        request,
        "dashboard.html",
        _page_context(session, "dashboard", overview=overview),
    )
    if created:
        set_session_cookie(response, request, session)
    return response


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request) -> Any:
    settings = request.app.state.settings
    if not settings.admin_key:
        return RedirectResponse("/ui", status_code=303)
    session = session_from_request(request)
    if session is not None and session.authenticated:
        return RedirectResponse("/ui", status_code=303)
    return _render_login(request)


@router.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request) -> Any:
    settings = request.app.state.settings
    store = _store(request)
    session = session_from_request(request)
    if session is None:
        raise UIError(
            "Сессия истекла. Обновите страницу входа.",
            status_code=403,
            code="csrf_failed",
        )
    form = await _read_form(request)
    validate_csrf(request, session, form.get("csrf_token"))
    if not settings.admin_key:
        return RedirectResponse("/ui", status_code=303)

    throttle = _throttle(request)
    peer = throttle_peer(
        request,
        trust_proxy_headers=settings.trust_proxy_headers,
        admin_key=settings.admin_key,
        trusted_proxies=settings.trusted_proxy_networks,
    )
    if not throttle.consume(peer):
        _audit(request, "ui.login", status="blocked")
        raise UIError(
            "Слишком много попыток входа. Повторите через минуту.",
            status_code=429,
            code="too_many_attempts",
        )
    provided = form.get("admin_key") or ""
    expected = settings.admin_key
    valid = len(provided) <= 4096 and secrets.compare_digest(
        provided.encode("utf-8", "ignore"), expected.encode("utf-8")
    )
    if not valid:
        _audit(request, "ui.login", status="failure")
        return _render_login(
            request,
            error="Неверный ключ администратора.",
            status_code=401,
        )
    throttle.clear(peer)
    rotated = _rotate_session(store, session.id, authenticated=True)
    _audit(request, "ui.login", status="success")
    response = RedirectResponse("/ui", status_code=303)
    set_session_cookie(response, request, rotated)
    return response


@router.post("/logout")
async def logout(request: Request) -> Any:
    form = await _read_form(request)
    session = session_from_request(request)
    if session is None:
        return RedirectResponse("/ui/login", status_code=303)
    validate_csrf(request, session, form.get("csrf_token"))
    _store(request).delete(session.id)
    _audit(request, "ui.logout", status="success")
    response = RedirectResponse("/ui/login", status_code=303)
    clear_session_cookie(response, secure=request_is_https(request))
    return response


@router.get("/providers", response_class=HTMLResponse)
async def providers_page(request: Request) -> Any:
    session = _require_page_auth(request)
    if isinstance(session, RedirectResponse):
        return session
    data = payloads.providers_payload(request.app.state)
    return render(
        request,
        "providers.html",
        _page_context(session, "providers", providers=data["providers"], egress=data["egress"]),
    )


@router.get("/models", response_class=HTMLResponse)
async def models_page(request: Request) -> Any:
    session = _require_page_auth(request)
    if isinstance(session, RedirectResponse):
        return session
    data = payloads.models_payload(request.app.state)
    return render(request, "models.html", _page_context(session, "models", **data))


@router.get("/auth")
async def auth_page() -> RedirectResponse:
    return RedirectResponse("/ui/providers", status_code=303)


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request) -> Any:
    session = _require_page_auth(request)
    if isinstance(session, RedirectResponse):
        return session
    return render(request, "settings.html", _page_context(session, "settings"))


@router.get("/logs", response_class=HTMLResponse)
async def logs_page(request: Request) -> Any:
    session = _require_page_auth(request)
    if isinstance(session, RedirectResponse):
        return session
    buffer = getattr(request.app.state, "log_buffer", None)
    entries = buffer.snapshot()[-50:] if buffer is not None else []
    after = entries[-1]["seq"] if entries else 0
    return render(
        request,
        "logs.html",
        _page_context(
            session,
            "logs",
            entries=entries,
            next_after=after,
            buffer_size=buffer.size if buffer is not None else 0,
        ),
    )


@router.get("/playground", response_class=HTMLResponse)
async def playground_page(request: Request) -> Any:
    session = _require_page_auth(request)
    if isinstance(session, RedirectResponse):
        return session
    data = payloads.models_payload(request.app.state)
    settings = request.app.state.settings
    return render(
        request,
        "playground.html",
        _page_context(
            session,
            "playground",
            models=data["models"],
            default_alias=data["default_alias"],
            max_tokens=test_chat_max_tokens(settings),
            default_max_tokens=min(256, test_chat_max_tokens(settings)),
        ),
    )


@router.get("/opencode", response_class=HTMLResponse)
async def opencode_page(request: Request) -> Any:
    session = _require_page_auth(request)
    if isinstance(session, RedirectResponse):
        return session
    config = payloads.opencode_config_payload(request.app.state)
    return render(request, "opencode.html", _page_context(session, "opencode", config=config))


@router.get("/api/session")
async def api_session(request: Request) -> JSONResponse:
    session = await require_session(request)
    settings = request.app.state.settings
    return JSONResponse(
        {
            "authenticated": session.authenticated or not settings.admin_key,
            "admin_key_required": bool(settings.admin_key),
            "csrf_token": session.csrf_token,
            "expires_at": int(session.expires_at),
        }
    )


@router.get("/api/overview")
async def api_overview(
    request: Request,
    _session: Annotated[UISession, Depends(require_authenticated)],
) -> dict[str, Any]:
    return await payloads.overview_payload(request.app.state)


class GatewayPauseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paused: StrictBool


@router.post("/api/gateway-pause")
async def api_gateway_pause(
    request: Request,
    payload: GatewayPauseRequest,
    _session: Annotated[UISession, Depends(require_csrf)],
) -> dict[str, Any]:
    request.app.state.gateway_paused = bool(payload.paused)
    paused = bool(getattr(request.app.state, "gateway_paused", False))
    _audit(
        request,
        "ui.gateway_pause",
        status="success",
        state="paused" if paused else "resumed",
    )
    return {"paused": paused}


@router.get("/api/providers")
async def api_providers(
    request: Request,
    _session: Annotated[UISession, Depends(require_authenticated)],
) -> dict[str, Any]:
    return payloads.providers_payload(request.app.state)


def _provider_not_found(request: Request, event: str, provider_id: str) -> UIError:
    """Audit the failure and build the shared 404 without echoing the raw id."""
    _audit(request, event, status="failure", provider=provider_id)
    return UIError(
        "Провайдер не найден.",
        status_code=404,
        code="provider_not_found",
    )


def _require_valid_provider_id(request: Request, event: str, provider_id: str) -> None:
    """Reject an attacker-controlled provider id before any lookup/audit field."""
    if _provider_id_pattern.fullmatch(provider_id) is None:
        raise _provider_not_found(request, event, "invalid")


@router.post("/api/providers/{provider_id}/reset")
async def api_reset_provider(
    request: Request,
    provider_id: str,
    _session: Annotated[UISession, Depends(require_csrf)],
) -> dict[str, Any]:
    _require_valid_provider_id(request, "ui.provider_reset", provider_id)
    try:
        result = admin_ops.reset_provider(request.app.state, provider_id)
    except ProviderNotFound:
        raise _provider_not_found(request, "ui.provider_reset", provider_id) from None
    removed = await admin_ops.reset_provider_chat_sessions(request.app.state, provider_id)
    if removed is not None:
        result["reset"] = [*result.get("reset", []), "chat_sessions"]
        result["chat_sessions_removed"] = removed
    _audit(request, "ui.provider_reset", status="success", provider=provider_id)
    return result


@router.post("/api/providers/{provider_id}/check")
async def api_check_provider(
    request: Request,
    provider_id: str,
    _session: Annotated[UISession, Depends(require_csrf)],
) -> dict[str, Any]:
    _require_valid_provider_id(request, "ui.provider_check", provider_id)
    try:
        result = await admin_ops.check_provider_health(request.app.state, provider_id)
    except ProviderNotFound:
        raise _provider_not_found(request, "ui.provider_check", provider_id) from None
    _audit(request, "ui.provider_check", status="success", provider=provider_id)
    return result


@router.get("/api/models")
async def api_models(
    request: Request,
    _session: Annotated[UISession, Depends(require_authenticated)],
) -> dict[str, Any]:
    return payloads.models_payload(request.app.state)


@router.get("/api/auth")
async def api_auth(
    request: Request,
    _session: Annotated[UISession, Depends(require_authenticated)],
) -> dict[str, Any]:
    return await payloads.auth_payload(request.app.state)


@router.post("/api/auth/export")
async def api_auth_export(
    request: Request,
    _session: Annotated[UISession, Depends(require_csrf)],
) -> dict[str, Any]:
    loader = getattr(request.app.state, "auth_paths_loader", None)
    paths = await asyncio.to_thread(loader or AuthPaths.from_env)
    try:
        exported = await asyncio.to_thread(admin_ops.export_auth_payload, paths)
    except Exception:
        _audit(request, "ui.auth_export", status="failure")
        raise
    _audit(request, "ui.auth_export", status="success")
    files: list[dict[str, str]] = []
    raw = exported.get("exported", {})
    if isinstance(raw, dict):
        for provider in sorted(raw):
            for path in raw.get(provider) or []:
                files.append({"provider": provider, "name": Path(str(path)).name})
    return {"ok": True, "exported": files}


@router.get("/api/logs")
async def api_logs(
    request: Request,
    _session: Annotated[UISession, Depends(require_authenticated)],
    after: int = 0,
    limit: int = 100,
    level: str | None = None,
    provider: str | None = None,
) -> dict[str, Any]:
    buffer = getattr(request.app.state, "log_buffer", None)
    return payloads.logs_payload(
        buffer,
        after=max(0, after),
        limit=max(1, min(limit, 200)),
        level=level,
        provider=provider,
    )


class RateLimitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: RateLimitProfile


@router.post("/api/rate-limit")
async def api_rate_limit(
    request: Request,
    payload: RateLimitRequest,
    _session: Annotated[UISession, Depends(require_csrf)],
) -> JSONResponse:
    body, partial = admin_ops.apply_rate_limit_profile(request.app.state, payload.profile)
    _audit(
        request,
        "ui.rate_limit",
        status=str(body["status"]),
        rate_limit_profile=str(body["profile"]),
    )
    return JSONResponse(status_code=202 if partial else 200, content=body)


class TestChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user", "assistant"]
    content: str = Field(max_length=UI_TEST_CHAT_MAX_MESSAGE_CHARS)


class TestChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1, max_length=200)
    # Exactly one of ``prompt`` (one-shot compatibility) / ``messages`` (a full
    # history) is accepted; the route rejects both or neither with a 422.
    prompt: str | None = None
    messages: list[TestChatMessage] | None = Field(
        default=None,
        min_length=1,
        max_length=UI_TEST_CHAT_MAX_MESSAGES,
    )
    conversation_id: str | None = Field(default=None, max_length=UI_TEST_CHAT_MAX_CONVERSATION_ID)
    max_tokens: int | None = None

    @field_validator("max_tokens", mode="before")
    @classmethod
    def _reject_boolean_max_tokens(cls, value: Any) -> Any:
        # Pydantic's lax mode would silently turn ``true`` into 1; the public
        # gateway rejects a boolean max_tokens, so the UI must too. Numeric
        # strings keep coercing as before.
        if isinstance(value, bool):
            raise ValueError("max_tokens must be an integer")
        return value


def _validate_history(messages: list[TestChatMessage]) -> list[dict[str, str]]:
    """Normalise a Playground history; messages never reach a log or audit field."""
    total = 0
    for message in messages:
        if message.role != "assistant" and not message.content.strip():
            raise UIError(
                "Сообщения user и system не должны быть пустыми.",
                status_code=422,
                code="invalid_messages",
            )
        total += len(message.content)
    if total > UI_TEST_CHAT_MAX_TOTAL_CHARS:
        raise UIError(
            "История диалога длиннее 256 000 символов.",
            status_code=422,
            code="messages_too_long",
        )
    if messages[-1].role != "user":
        raise UIError(
            "Последнее сообщение должно быть от пользователя.",
            status_code=422,
            code="invalid_messages",
        )
    return [{"role": message.role, "content": message.content} for message in messages]


@router.post("/api/test-chat")
async def api_test_chat(
    request: Request,
    payload: TestChatRequest,
    _session: Annotated[UISession, Depends(require_csrf)],
) -> StreamingResponse:
    state = request.app.state
    settings = state.settings
    model = payload.model.strip()
    if not model:
        raise UIError(
            "Укажите модель.",
            status_code=422,
            code="invalid_model",
        )
    available = {str(item.get("id")) for item in state.router.available_models()}
    if model not in available:
        raise UIError(
            "Модель недоступна: выберите alias или ID из списка.",
            status_code=400,
            code="invalid_model",
        )
    conversation_id = payload.conversation_id
    if conversation_id is not None and not _conversation_id_pattern.fullmatch(conversation_id):
        # Never sanitise: a client that sends an invalid conversation id has a
        # bug, and one silently repaired id could mix two UI conversations.
        raise UIError(
            "conversation_id: 1–128 символов из [A-Za-z0-9._:-].",
            status_code=422,
            code="invalid_conversation_id",
        )
    prompt: str | None = None
    history: list[dict[str, str]] | None = None
    if payload.messages is not None:
        if payload.prompt is not None:
            raise UIError(
                "Передайте либо prompt, либо messages, но не оба.",
                status_code=422,
                code="invalid_messages",
            )
        history = _validate_history(payload.messages)
    elif payload.prompt is not None:
        prompt = payload.prompt
        if not prompt.strip():
            raise UIError(
                "Промпт не должен быть пустым.",
                status_code=422,
                code="invalid_prompt",
            )
        if len(prompt) > UI_TEST_CHAT_MAX_PROMPT_CHARS:
            raise UIError(
                "Промпт длиннее 32 000 символов.",
                status_code=422,
                code="prompt_too_long",
            )
    else:
        raise UIError(
            "Передайте prompt или messages.",
            status_code=422,
            code="invalid_messages",
        )
    cap = test_chat_max_tokens(settings)
    max_tokens = payload.max_tokens if payload.max_tokens is not None else min(256, cap)
    if max_tokens < 1 or max_tokens > cap:
        raise UIError(
            f"max_tokens должен быть от 1 до {cap}.",
            status_code=422,
            code="invalid_max_tokens",
        )
    keys = settings.api_key_list
    if keys:
        api_key: str | None = keys[0]
    elif settings.allow_anonymous:
        api_key = None
    else:
        raise UIError(
            "Клиентский ключ не настроен, а анонимный доступ выключен.",
            status_code=400,
            code="client_key_missing",
        )
    return UITestChatResponse(
        UITestChatStream(
            request.app,
            model=model,
            max_tokens=max_tokens,
            api_key=api_key,
            prompt=prompt,
            messages=history,
            conversation_id=conversation_id,
        ),
        media_type="text/event-stream",
        headers=sse_response_headers(),
    )


@router.get("/api/opencode-config")
async def api_opencode_config(
    request: Request,
    _session: Annotated[UISession, Depends(require_authenticated)],
) -> dict[str, Any]:
    return payloads.opencode_config_payload(request.app.state)


@router.get("/api/opencode/status")
async def api_opencode_status(
    request: Request,
    _session: Annotated[UISession, Depends(require_authenticated)],
) -> dict[str, Any]:
    return await payloads.opencode_status_payload(request.app.state)


@router.get("/api/verifications")
async def api_verifications(
    request: Request,
    _session: Annotated[UISession, Depends(require_authenticated)],
) -> dict[str, Any]:
    sessions = await admin_ops.list_active_verification_sessions(request.app.state)
    return {"sessions": sessions}


async def _read_form(request: Request) -> dict[str, str]:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    # ``python-multipart`` is deliberately not a dependency. The login/logout
    # forms are plain application/x-www-form-urlencoded and are parsed with the
    # standard library.
    if content_type not in {"application/x-www-form-urlencoded", ""}:
        raise UIError(
            "Ожидалась HTML-форма.",
            status_code=400,
            code="invalid_form",
        )
    limit = 64 * 1024
    declared = request.headers.get("content-length")
    if declared:
        try:
            if int(declared) > limit:
                raise UIError(
                    "Слишком большая форма.",
                    status_code=413,
                    code="payload_too_large",
                )
        except ValueError:
            pass
    settings = request.app.state.settings
    buffer = bytearray()
    try:
        async with asyncio.timeout(settings.body_read_timeout_seconds):
            async for chunk in request.stream():
                if len(buffer) + len(chunk) > limit:
                    raise UIError(
                        "Слишком большая форма.",
                        status_code=413,
                        code="payload_too_large",
                    )
                buffer.extend(chunk)
    except TimeoutError:
        raise UIError(
            "Таймаут чтения формы.",
            status_code=408,
            code="request_timeout",
        ) from None
    try:
        text = bytes(buffer).decode("utf-8")
    except UnicodeDecodeError:
        raise UIError(
            "Форма должна быть в UTF-8.",
            status_code=400,
            code="invalid_form",
        ) from None
    parsed = parse_qs(text, keep_blank_values=True, strict_parsing=False)
    return {key: values[-1] for key, values in parsed.items() if values}


__all__ = ["router"]
