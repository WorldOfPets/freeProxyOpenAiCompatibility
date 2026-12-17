"""Shared admin operations used by both ``/admin/*`` and the local UI.

The JSON admin API is the long-lived public contract; the UI layers a safer,
sanitized view on top of the same operations so the two cannot drift apart.
"""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

from ..auth.exporters import export_all
from ..auth.paths import AuthPaths
from ..auth.store import TokenStore
from ..auth.yandex_state import yandex_auth_state
from ..config import RateLimitProfile, env_value
from ..errors import ProviderNotFound
from ..profiles import build_client_policy, build_provider_policy
from ..sanitize import safe_path


def egress_payload(state: Any) -> dict[str, Any]:
    """Report the egress pool without usernames, passwords or proxy URLs with userinfo."""
    pool = getattr(state, "egress_pool", None)
    return {
        "enabled": bool(pool is not None and pool.enabled),
        "mode": pool.mode.value if pool is not None else state.settings.proxy_mode.value,
        "endpoints": pool.snapshot() if pool is not None else [],
    }


async def status_payload(state: Any) -> dict[str, Any]:
    """The payload served by ``GET /admin/status``."""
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
        "egress_proxy": egress_payload(state),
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


def providers_payload(state: Any) -> dict[str, Any]:
    return {
        "providers": [runtime.status() for runtime in state.runtimes.values()],
        "egress_proxy": egress_payload(state),
    }


def apply_rate_limit_profile(state: Any, profile: RateLimitProfile) -> tuple[dict[str, Any], bool]:
    """Apply *profile* live and return ``(payload, partial)``.

    Concurrency changes may be pending while requests are in flight; that is a
    normal ``202 partial`` result, not an error.
    """
    settings = state.settings.model_copy(update={"rate_limit_profile": profile})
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
    return body, partial


def reset_provider(state: Any, provider_id: str) -> dict[str, Any]:
    runtime = state.runtimes.get(provider_id)
    if runtime is None:
        raise ProviderNotFound(provider_id)
    runtime.reset()
    return {"ok": True, "provider": provider_id, "reset": ["breaker", "rpm", "daily"]}


async def reset_provider_chat_sessions(state: Any, provider_id: str) -> int | None:
    """Drop local sticky-chat records for one provider.

    Returns the number of removed records, or ``None`` when this app has no
    chat session registry (or the configured stand-in cannot reset records).
    """
    registry = getattr(state, "chat_sessions", None)
    reset = getattr(registry, "reset_provider", None)
    if registry is None or not callable(reset):
        return None
    return await reset(provider_id)


def store_status(
    paths: AuthPaths,
    *,
    store_cls: Any | None = None,
) -> dict[str, Any]:
    factory = store_cls or TokenStore
    return factory(paths.store).status()


def auth_status_payload(
    paths: AuthPaths,
    *,
    store_cls: Any | None = None,
    config: Any | None = None,
    env_values: dict[str, str] | None = None,
) -> dict[str, Any]:
    factory = store_cls or TokenStore
    store = factory(paths.store)
    providers = store_status(paths, store_cls=store_cls)
    try:
        store_entry = store.provider("yandex") or {}
    except Exception:  # noqa: BLE001 - status must stay redacted and usable
        store_entry = {}
    provider = None
    if config is not None:
        provider = getattr(config, "provider_map", {}).get("yandex")
    values = env_values or {}
    providers["yandex"] = yandex_auth_state(
        env_api_key=env_value(values, "YANDEX_API_KEY"),
        env_folder_id=env_value(values, "YANDEX_FOLDER_ID"),
        config_api_key=provider.api_key.get_secret_value() if provider is not None else "",
        config_folder_id=provider.folder_id if provider is not None else "",
        store_api_key=store_entry.get("api_key"),
        store_folder_id=store_entry.get("folder_id"),
    )
    return {
        "store": safe_path(paths.store),
        "providers": providers,
        "repos": {
            "deepseek": safe_path(paths.deepseek_repo),
            "qwen": safe_path(paths.qwen_repo),
            "glm": safe_path(paths.glm_repo),
        },
    }


def export_auth_payload(
    paths: AuthPaths,
    *,
    store_cls: Any | None = None,
    export_fn: Any | None = None,
) -> dict[str, Any]:
    factory = store_cls or TokenStore
    exporter = export_fn or export_all
    store = factory(paths.store)
    return {"exported": exporter(store, paths)}


__all__ = [
    "apply_rate_limit_profile",
    "auth_status_payload",
    "egress_payload",
    "export_auth_payload",
    "providers_payload",
    "reset_provider",
    "reset_provider_chat_sessions",
    "status_payload",
    "store_status",
]
