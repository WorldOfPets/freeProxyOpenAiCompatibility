from __future__ import annotations

import asyncio
import time
from contextlib import suppress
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
    ProviderUnavailable,
    VerificationConflict,
    VerificationNotFound,
)
from ..services import admin_ops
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
    return await admin_ops.status_payload(request.app.state)


class RateLimitProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: RateLimitProfile


@router.get("/providers")
async def admin_providers(request: Request) -> dict[str, Any]:
    return admin_ops.providers_payload(request.app.state)


@router.post("/rate-limit-profile")
async def set_rate_limit_profile(
    request: Request, payload: RateLimitProfileRequest
) -> JSONResponse:
    """Apply a profile live for limits/pacing; concurrency may be pending."""
    body, partial = admin_ops.apply_rate_limit_profile(request.app.state, payload.profile)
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
async def admin_auth(request: Request) -> dict[str, Any]:
    paths = await asyncio.to_thread(AuthPaths.from_env)
    state = request.app.state
    return await asyncio.to_thread(
        admin_ops.auth_status_payload,
        paths,
        store_cls=TokenStore,
        config=getattr(state, "proxy_config", None),
        env_values=dict(getattr(state, "yandex_env", {})),
    )


@router.post("/auth/export")
async def admin_auth_export() -> dict[str, Any]:
    paths = await asyncio.to_thread(AuthPaths.from_env)
    return await asyncio.to_thread(
        admin_ops.export_auth_payload,
        paths,
        store_cls=TokenStore,
        export_fn=export_all,
    )


@router.post("/providers/{provider_id}/reset")
async def reset_provider(request: Request, provider_id: str) -> dict[str, Any]:
    result = admin_ops.reset_provider(request.app.state, provider_id)
    removed = await admin_ops.reset_provider_chat_sessions(request.app.state, provider_id)
    if removed is not None:
        result["reset"] = [*result.get("reset", []), "chat_sessions"]
        result["chat_sessions_removed"] = removed
    return result


@router.post("/limits/reset")
async def reset_limits(request: Request) -> dict[str, Any]:
    request.app.state.client_limiter.reset()
    return {"ok": True, "reset": ["client_rpm", "client_daily", "global_rpm"]}
