from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from ..auth.exporters import export_all
from ..auth.paths import AuthPaths
from ..auth.store import TokenStore
from ..config import RateLimitProfile
from ..errors import ProviderNotFound
from ..profiles import build_client_policy, build_provider_policy
from .dependencies import require_admin

router = APIRouter(prefix="/admin", tags=["Admin"], dependencies=[Depends(require_admin)])


@router.get("/status")
async def admin_status(request: Request) -> dict[str, Any]:
    state = request.app.state
    settings = state.settings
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
        "providers": [runtime.status() for runtime in state.runtimes.values()],
    }


class RateLimitProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: RateLimitProfile


@router.get("/providers")
async def admin_providers(request: Request) -> dict[str, Any]:
    return {"providers": [runtime.status() for runtime in request.app.state.runtimes.values()]}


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
