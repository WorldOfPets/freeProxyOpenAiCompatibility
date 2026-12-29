from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()


@router.get("/", include_in_schema=False)
async def root(request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    return {
        "service": settings.app_name,
        "version": settings.version,
        "docs": "/docs",
        "openapi": "/openapi.json",
        "health": "/health",
        "ready": "/readyz",
        "models": "/v1/models",
        "chat": "/v1/chat/completions",
        "ui": "/ui",
    }


def health_payload(state: Any) -> dict[str, Any]:
    return {
        "status": "ok",
        "service": state.settings.app_name,
        "version": state.settings.version,
        "environment": state.settings.environment,
        "uptime_seconds": round(time.time() - state.started_at, 2),
        "providers": len(state.runtimes),
        "paused": bool(getattr(state, "gateway_paused", False)),
    }


async def _probe_readyz(state: Any, *, force: bool) -> tuple[int, dict[str, Any]]:
    runtimes = [runtime for runtime in state.runtimes.values() if runtime.config.enabled]
    results = await asyncio.gather(
        *(runtime.check_health(force=force) for runtime in runtimes),
        return_exceptions=True,
    )
    providers: dict[str, Any] = {}
    ready = False
    for runtime, result in zip(runtimes, results, strict=True):
        if isinstance(result, BaseException):
            providers[runtime.id] = {"ok": False}
            continue
        # Keep the public probe aggregate-only: upstream status/mode details
        # for account-backed bridges belong behind /admin.
        providers[runtime.id] = {"ok": result.ok}
        ready = ready or result.ok
    status_code = 200 if ready else 503
    return status_code, {
        "status": "ready" if ready else "not_ready",
        "rate_limit_profile": state.client_policy.profile.value,
        "providers": providers,
    }


async def readyz_payload(state: Any, *, force: bool = False) -> tuple[int, dict[str, Any]]:
    if bool(getattr(state, "gateway_paused", False)):
        # Do not probe upstreams while the operator paused client traffic.
        # No providers map: there is nothing to report until resumed.
        return 503, {
            "status": "paused",
            "paused": True,
            "rate_limit_profile": state.client_policy.profile.value,
        }
    return await _probe_readyz(state, force=force)


@router.get("/health", tags=["Operations"], summary="Liveness probe")
async def health(request: Request) -> dict[str, Any]:
    return health_payload(request.app.state)


@router.get("/readyz", tags=["Operations"], summary="Readiness probe for upstreams")
async def readyz(request: Request) -> JSONResponse:
    status_code, content = await readyz_payload(request.app.state)
    headers = {"Cache-Control": "no-store"} if content.get("status") == "paused" else None
    return JSONResponse(status_code=status_code, content=content, headers=headers)
