from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from dataclasses import replace
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from ..auth.exporters import export_all
from ..auth.paths import AuthPaths
from ..auth.store import TokenStore
from ..config import RateLimitProfile
from ..errors import (
    InvalidRequest,
    ProviderNotFound,
    ProviderUnavailable,
    VerificationConflict,
    VerificationNotFound,
)
from ..profiles import build_client_policy, build_provider_policy
from ..verification.broker import (
    VerificationNotFound as BrokerSessionNotFound,
)
from ..verification.broker import (
    VerificationStateError,
)
from ..verification.browser import instructions_for, profile_info
from ..verification.models import VerificationAction, VerificationSession, VerificationStatus
from .dependencies import require_admin

router = APIRouter(prefix="/admin", tags=["Admin"], dependencies=[Depends(require_admin)])


def _session_payload(session: VerificationSession) -> dict[str, Any]:
    payload = session.to_dict()
    payload["command"] = session.command()
    payload["instruction"] = instructions_for(session)
    return payload


_PREPARE_PROFILE_KEYS = (
    "store_path",
    "profile_dir",
    "browser_channel",
    "timeout_seconds",
)


def _allowed_profile(profile: dict[str, Any]) -> dict[str, Any]:
    """Keep only the fields the verification CLI is allowed to use.

    An allowlist is safer than a denylist: new secret or executable settings
    added elsewhere are not exposed by accident. Chrome is always resolved
    locally from FP_AUTH_CHROME_PATH/CHROME_PATH.
    """
    return {key: profile[key] for key in _PREPARE_PROFILE_KEYS if key in profile}


def _egress_payload(state: Any) -> dict[str, Any]:
    """Report the egress pool without usernames, passwords or proxy URLs with userinfo."""
    pool = getattr(state, "egress_pool", None)
    return {
        "enabled": bool(pool is not None and pool.enabled),
        "mode": pool.mode.value if pool is not None else state.settings.proxy_mode.value,
        "endpoints": pool.snapshot() if pool is not None else [],
    }


def _prepare_payload(session: VerificationSession, profile: dict[str, Any]) -> dict[str, Any]:
    instruction = instructions_for(session)
    safe_profile = _allowed_profile(profile)
    payload = {
        "session": _session_payload(session),
        "provider": session.provider,
        "reason": session.reason.value,
        "action": session.action.value,
        "status": session.status.value,
        "expires_at": session.to_dict()["expires_at"],
        "browser_channel": safe_profile.get("browser_channel"),
        "timeout_seconds": safe_profile.get("timeout_seconds"),
        "instructions": instruction,
        "instruction": instruction,
        "profile": safe_profile,
    }
    # Flat aliases are convenient for the CLI and keep backward compatibility
    # with scripts that do not read the nested `profile` object.
    payload["profile_dir"] = safe_profile.get("profile_dir")
    payload["store_path"] = safe_profile.get("store_path")
    return payload


@router.get("/status")
async def admin_status(request: Request) -> dict[str, Any]:
    state = request.app.state
    settings = state.settings
    broker = getattr(state, "verification_broker", None)
    return {
        "service": settings.app_name,
        "version": settings.version,
        "environment": settings.environment,
        "uptime_seconds": round(time.time() - state.started_at, 2),
        "default_alias": settings.default_alias,
        "strict_models": settings.strict_models,
        "rate_limit_profile": state.client_policy.profile.value,
        "rate_limit_profile_desired": settings.rate_limit_profile.value,
        "rate_limit_pending": (
            state.client_limiter.pending_concurrency
            or state.proxy.pending_global_concurrency
            or any(runtime.rate_limit_pending for runtime in state.runtimes.values())
        ),
        "rate_limit_source": state.client_policy.source,
        "rate_limit_warning": state.client_policy.warning,
        "aliases": state.proxy_config.aliases,
        "egress_proxy": _egress_payload(state),
        "client_limits": {
            "rpm": state.client_policy.client_rpm,
            "daily_requests": state.client_policy.daily_requests,
            "anonymous_daily_requests": state.client_policy.anonymous_daily_requests,
            "global_rpm": state.client_policy.global_rpm,
            "client_max_concurrency": state.client_limiter.max_concurrency,
            "global_max_concurrency": state.proxy.global_max_concurrency,
        },
        "generation_limits": {
            "max_body_bytes": settings.max_body_bytes,
            "max_output_tokens": settings.max_output_tokens,
            "default_max_tokens": settings.default_max_tokens,
        },
        "verification": {
            "mode": settings.verification_mode,
            "hold_seconds": settings.verification_hold_seconds,
            "ttl_seconds": settings.verification_ttl_seconds,
            "max_attempts": settings.verification_max_attempts,
            "retry_after_seconds": settings.verification_retry_after_seconds,
        },
        "verifications": await broker.stats() if broker is not None else {},
        "providers": [runtime.status() for runtime in state.runtimes.values()],
    }


class RateLimitProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: RateLimitProfile


@router.get("/providers")
async def admin_providers(request: Request) -> dict[str, Any]:
    state = request.app.state
    return {
        "providers": [runtime.status() for runtime in state.runtimes.values()],
        "egress_proxy": _egress_payload(state),
    }


@router.post("/rate-limit-profile")
async def set_rate_limit_profile(
    request: Request, payload: RateLimitProfileRequest
) -> JSONResponse:
    """Apply a profile live for limits/pacing; concurrency may be pending."""
    state = request.app.state
    settings = state.settings.model_copy(update={"rate_limit_profile": payload.profile})
    desired_policy = build_client_policy(settings)

    client_applied = state.client_limiter.apply_policy(
        profile=desired_policy.profile.value,
        client_rpm=desired_policy.client_rpm,
        daily_requests=desired_policy.daily_requests,
        anonymous_daily_requests=desired_policy.anonymous_daily_requests,
        global_rpm=desired_policy.global_rpm,
        max_concurrency=desired_policy.max_concurrency,
    )
    restart_required: list[str] = []
    if not client_applied:
        restart_required.append("client_concurrency")
    if not state.proxy.apply_global_max_concurrency(desired_policy.global_max_concurrency):
        restart_required.append("global_concurrency")
    for runtime in state.runtimes.values():
        policy = build_provider_policy(settings, runtime.config)
        if not runtime.apply_policy(policy):
            restart_required.append(f"provider:{runtime.id}:concurrency")

    state.settings = settings
    state.proxy.settings = settings
    effective_policy = replace(
        desired_policy,
        max_concurrency=state.client_limiter.max_concurrency,
        global_max_concurrency=state.proxy.global_max_concurrency,
    )
    state.client_policy = effective_policy
    partial = bool(restart_required)

    effective_limits = {
        "rpm": effective_policy.client_rpm,
        "daily_requests": effective_policy.daily_requests,
        "anonymous_daily_requests": effective_policy.anonymous_daily_requests,
        "global_rpm": effective_policy.global_rpm,
        "client_max_concurrency": effective_policy.max_concurrency,
        "global_max_concurrency": effective_policy.global_max_concurrency,
    }
    desired_limits = {
        "rpm": desired_policy.client_rpm,
        "daily_requests": desired_policy.daily_requests,
        "anonymous_daily_requests": desired_policy.anonymous_daily_requests,
        "global_rpm": desired_policy.global_rpm,
        "client_max_concurrency": desired_policy.max_concurrency,
        "global_max_concurrency": desired_policy.global_max_concurrency,
    }
    body = {
        "ok": not partial,
        "status": "partial" if partial else "applied",
        "profile": effective_policy.profile.value,
        "profile_desired": desired_policy.profile.value,
        "rate_limit_warning": effective_policy.warning,
        "client_limits": effective_limits,
        "client_limits_desired": desired_limits,
        "restart_required": restart_required,
        "notice": (
            "Applied at runtime. Set FP_RATE_LIMIT_PROFILE (or providers.json) "
            "and restart to make it permanent."
            if not partial
            else "Limits/pacing applied, but concurrency is pending active "
            "requests. It will apply when they drain; restart for an immediate "
            "guarantee."
        ),
    }
    return JSONResponse(status_code=202 if partial else 200, content=body)


@router.get("/stats")
async def admin_stats(request: Request) -> dict[str, Any]:
    state = request.app.state
    return {
        "uptime_seconds": round(time.time() - state.started_at, 2),
        **state.metrics.snapshot(),
    }


@router.get("/limits")
async def admin_limits(request: Request) -> dict[str, Any]:
    return request.app.state.client_limiter.snapshot()


@router.get("/verifications")
async def list_verifications(
    request: Request,
    status: str | None = None,
    provider: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    broker = request.app.state.verification_broker
    if status is not None and status not in {item.value for item in VerificationStatus}:
        raise InvalidRequest(
            f"Unknown verification status '{status}'",
            code="invalid_verification_status",
        )
    sessions = await broker.list_sessions(status=status, provider=provider, limit=limit)
    return {
        "verifications": [_session_payload(session) for session in sessions],
        "count": len(sessions),
    }


@router.get("/verifications/{session_id}")
async def get_verification(request: Request, session_id: str) -> dict[str, Any]:
    broker = request.app.state.verification_broker
    try:
        session = await broker.get(session_id)
    except BrokerSessionNotFound:
        raise VerificationNotFound(session_id) from None
    return _session_payload(session)


@router.post("/verifications/{session_id}/prepare")
async def prepare_verification(request: Request, session_id: str) -> dict[str, Any]:
    state = request.app.state
    broker = state.verification_broker
    try:
        session = await broker.get(session_id)
    except BrokerSessionNotFound:
        raise VerificationNotFound(session_id) from None

    runtime = state.runtimes.get(session.provider)
    profile: dict[str, Any] = {}
    released = False
    needs_browser = session.status in {
        VerificationStatus.PENDING,
        VerificationStatus.AWAITING_HUMAN,
        VerificationStatus.VERIFYING,
    } and session.action in {
        VerificationAction.BROWSER_CAPTCHA,
        VerificationAction.BROWSER_LOGIN,
    }

    # Release the browser profile before changing the session state/audit.
    # A failed release must leave the session pending and unnoticed by audit.
    if needs_browser:
        paths = await asyncio.to_thread(state.auth_paths_loader)
        try:
            profile = profile_info(session.provider, paths)
        except ValueError:
            profile = {}
        if runtime is not None:
            try:
                await runtime.release_profile()
                released = True
            except Exception as exc:  # noqa: BLE001 - report a safe, actionable error
                raise ProviderUnavailable(
                    f"Provider '{session.provider}' browser profile is busy; retry shortly",
                    provider=session.provider,
                    retry_after=5,
                ) from exc

    try:
        session = await broker.prepare(session_id, actor="cli")
    except BrokerSessionNotFound:
        if released and runtime is not None:
            with suppress(Exception):
                await runtime.resume_profile()
        raise VerificationNotFound(session_id) from None
    except VerificationStateError as exc:
        if released and runtime is not None:
            with suppress(Exception):
                await runtime.resume_profile()
        raise VerificationConflict(str(exc)) from None
    except BaseException:
        if released and runtime is not None:
            with suppress(Exception):
                await runtime.resume_profile()
        raise
    if released and session.status is VerificationStatus.COMPLETED and runtime is not None:
        with suppress(Exception):
            await runtime.resume_profile()
    return _prepare_payload(session, profile)


@router.post("/verifications/{session_id}/complete")
async def complete_verification(request: Request, session_id: str) -> dict[str, Any]:
    broker = request.app.state.verification_broker
    try:
        session = await broker.complete(session_id, actor="cli")
    except BrokerSessionNotFound:
        raise VerificationNotFound(session_id) from None
    except VerificationStateError as exc:
        raise VerificationConflict(str(exc)) from None
    return {"ok": True, "session": _session_payload(session)}


@router.post("/verifications/{session_id}/cancel")
async def cancel_verification(request: Request, session_id: str) -> dict[str, Any]:
    broker = request.app.state.verification_broker
    try:
        session = await broker.cancel(session_id, actor="cli")
    except BrokerSessionNotFound:
        raise VerificationNotFound(session_id) from None
    except VerificationStateError as exc:
        raise VerificationConflict(str(exc)) from None
    return {"ok": True, "session": _session_payload(session)}


@router.get("/auth")
async def admin_auth() -> dict[str, Any]:
    paths = await asyncio.to_thread(AuthPaths.from_env)
    store = TokenStore(paths.store)
    providers = await asyncio.to_thread(store.status)
    return {
        "store": str(paths.store),
        "providers": providers,
        "repos": {
            "deepseek": str(paths.deepseek_repo),
            "qwen": str(paths.qwen_repo),
            "glm": str(paths.glm_repo),
        },
    }


@router.post("/auth/export")
async def admin_auth_export() -> dict[str, Any]:
    paths = await asyncio.to_thread(AuthPaths.from_env)
    store = TokenStore(paths.store)
    exported = await asyncio.to_thread(export_all, store, paths)
    return {"exported": exported}


@router.post("/providers/{provider_id}/reset")
async def reset_provider(request: Request, provider_id: str) -> dict[str, Any]:
    runtime = request.app.state.runtimes.get(provider_id)
    if runtime is None:
        raise ProviderNotFound(provider_id)
    runtime.reset()
    return {"ok": True, "provider": provider_id, "reset": ["breaker", "rpm", "daily"]}


@router.post("/limits/reset")
async def reset_limits(request: Request) -> dict[str, Any]:
    request.app.state.client_limiter.reset()
    return {"ok": True, "reset": ["client_rpm", "client_daily", "global_rpm"]}
