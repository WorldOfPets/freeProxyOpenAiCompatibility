from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

from .. import opencode
from ..api.health import health_payload, readyz_payload
from ..auth.paths import AuthPaths
from ..auth.store import AuthStoreError, TokenStore
from ..auth.yandex_state import yandex_auth_state
from ..config import ProviderConfig, env_value
from ..doctor import browser_readiness
from ..model_preference import preferred_provider_id, preferred_route, select_opencode_default
from ..sanitize import safe_path, safe_url
from ..services import admin_ops

_STORE_PROVIDERS = ("deepseek", "qwen", "glm", "arena", "yandex")
_GIGA_FIELDS = ("giga_auth_key", "giga_client_id", "giga_client_secret")
_WILDCARD_HOSTS = {"0.0.0.0", "::", "*"}


def _provider_status(runtime: Any) -> dict[str, Any]:
    return runtime.status()


def _chat_reuse(runtime: Any | None) -> bool:
    if runtime is None:
        return False
    return bool(getattr(getattr(runtime, "config", None), "chat_reuse", False))


def _alias_chat_reuse(state: Any, alias: str) -> bool:
    """True when the alias' primary (first enabled) target supports sticky chat."""
    for raw_target in state.proxy_config.aliases.get(alias, []):
        provider_id = raw_target.partition("/")[0]
        runtime = state.runtimes.get(provider_id)
        if runtime is None or not getattr(runtime.config, "enabled", True):
            continue
        return _chat_reuse(runtime)
    return False


def _egress_summary(state: Any) -> dict[str, Any]:
    pool = getattr(state, "egress_pool", None)
    endpoints = pool.snapshot() if pool is not None else []
    return {
        "enabled": bool(pool is not None and pool.enabled),
        "mode": pool.mode.value if pool is not None else state.settings.proxy_mode.value,
        "endpoints_count": len(endpoints),
        "healthy_count": sum(1 for endpoint in endpoints if endpoint.get("healthy") is True),
        "cooldown_count": sum(
            1
            for endpoint in endpoints
            if endpoint.get("healthy") is False
            and float(endpoint.get("cooldown_remaining") or 0) > 0
        ),
        "unchecked_count": sum(1 for endpoint in endpoints if endpoint.get("healthy") is None),
        # Canonical safe_url -> region; never contains proxy credentials.
        "regions": pool.regions if pool is not None else {},
        # Snapshot entries are already sanitized by ProxyPool: no userinfo and a
        # redacted last_error.
        "endpoints": endpoints,
    }


def _auth_kind(provider_id: str) -> str:
    """Auth flow kind so the UI never offers auth CLI for unsupported providers."""
    if provider_id == "giga":
        return "giga"
    if provider_id in _STORE_PROVIDERS:
        return "store"
    return "none"


def _provider_view(runtime: Any, *, verification_enabled: bool) -> dict[str, Any]:
    status = _provider_status(runtime)
    config = runtime.config
    health = status.get("health", {})
    breaker = status.get("breaker", {})
    return {
        "id": status["id"],
        "name": status["name"],
        "prefix": status["prefix"],
        "enabled": status["enabled"],
        "native": config.native,
        "auth_kind": _auth_kind(str(status["id"])),
        "chat_reuse": bool(getattr(config, "chat_reuse", False)),
        "default_model": status["default_model"],
        "models_count": len(status.get("models", [])),
        "base_url": "native" if config.native is not None else safe_url(status.get("base_url", "")),
        "health": {
            "ok": bool(health.get("ok")),
            "status_code": health.get("status_code"),
            "latency_ms": health.get("latency_ms"),
            "checked": (
                bool(health.get("checked"))
                if "checked" in health
                else health.get("detail") not in (None, "not checked")
            ),
        },
        "breaker": {
            "open": bool(breaker.get("open")),
            "open_for": breaker.get("open_for_seconds"),
            "consecutive_failures": breaker.get("consecutive_failures"),
            "last_status": breaker.get("last_status"),
        },
        "rpm": status.get("rpm", {}),
        "daily": status.get("daily", {}),
        "concurrency": status.get("concurrency", {}),
        "rate_limit_profile": status.get("rate_limit_profile"),
        "rate_limit_desired": status.get("rate_limit_profile_desired"),
        "rate_limit_source": status.get("rate_limit_source"),
        "rate_limit_warning": status.get("rate_limit_warning"),
        "rate_limit_pending": bool(status.get("rate_limit_pending")),
        "egress_proxy": bool(config.egress_proxy),
        "egress_browser": bool(config.egress_browser),
        # Auth/verification are separate CLI processes and never use the pool.
        "egress_auth": "direct",
        "egress_allow_hosts": status.get("egress_allow_hosts"),
        "egress_region": status.get("egress_region"),
        "verification": {
            "enabled": verification_enabled or bool(config.verification),
            "pending": bool(status.get("verification", {}).get("pending")),
        },
    }


def providers_payload(state: Any) -> dict[str, Any]:
    verification_enabled = state.settings.verification_mode != "off"
    return {
        "providers": [
            _provider_view(runtime, verification_enabled=verification_enabled)
            for runtime in state.runtimes.values()
        ],
        "egress": _egress_summary(state),
    }


async def _preferred_runtime_model(state: Any) -> tuple[ProviderConfig, str] | None:
    # Reading desktop.json may retry with sleeps on Windows sharing violations.
    # Only the file read belongs on a worker; access gateway state on its event loop.
    provider_id = await asyncio.to_thread(preferred_provider_id)
    runtime = state.runtimes.get(provider_id)
    if runtime is None:
        return None
    route = preferred_route(runtime.config, runtime.advertised_models)
    return (runtime.config, route) if route is not None else None


async def models_payload(state: Any) -> dict[str, Any]:
    preference = await _preferred_runtime_model(state)
    aliases = state.proxy_config.aliases
    alias_chat_reuse = {alias: _alias_chat_reuse(state, alias) for alias in aliases}
    models: list[dict[str, Any]] = []
    for item in state.router.available_models():
        entry = dict(item)
        provider_id = entry.get("provider")
        if provider_id == "auto":
            entry["chat_reuse"] = alias_chat_reuse.get(str(entry.get("id")), False)
        else:
            entry["chat_reuse"] = _chat_reuse(state.runtimes.get(str(provider_id)))
        models.append(entry)
    return {
        "aliases": [
            {
                "name": alias,
                "targets": list(aliases[alias]),
                "chat_reuse": alias_chat_reuse.get(alias, False),
            }
            for alias in sorted(aliases)
        ],
        "models": models,
        "preferred_model": preference[1] if preference is not None else None,
        "default_alias": state.settings.default_alias,
        "strict_models": state.settings.strict_models,
    }


def _giga_summary(settings: Any) -> dict[str, Any]:
    values = {
        field: bool(getattr(settings, field).get_secret_value().strip()) for field in _GIGA_FIELDS
    }
    if values["giga_auth_key"] or (values["giga_client_id"] and values["giga_client_secret"]):
        status = "SET"
    elif any(values.values()):
        status = "INCOMPLETE"
    else:
        status = "MISSING"
    ca_bundle = bool(settings.giga_ca_bundle)
    ca_present = False
    if ca_bundle:
        try:
            ca_present = Path(settings.giga_ca_bundle).is_file()
        except (OSError, TypeError, ValueError):
            ca_present = False
    return {
        "credentials": status,
        "ca_bundle": ca_bundle,
        "ca_bundle_present": ca_present,
        "verify_ssl": bool(settings.giga_verify_ssl),
    }


def _yandex_auth_sync(
    paths: AuthPaths,
    config: Any,
    env_values: dict[str, str],
) -> dict[str, Any]:
    """Yandex presence flags from env/config/store, with env priority."""
    try:
        store_entry = TokenStore(paths.store).provider("yandex") or {}
    except (AuthStoreError, OSError):
        store_entry = {}
    provider = None
    if config is not None:
        provider = getattr(config, "provider_map", {}).get("yandex")
    return yandex_auth_state(
        env_api_key=env_value(env_values, "YANDEX_API_KEY"),
        env_folder_id=env_value(env_values, "YANDEX_FOLDER_ID"),
        config_api_key=(provider.api_key.get_secret_value() if provider is not None else ""),
        config_folder_id=provider.folder_id if provider is not None else "",
        store_api_key=store_entry.get("api_key"),
        store_folder_id=store_entry.get("folder_id"),
    )


def _auth_payload_sync(
    paths: AuthPaths,
    settings: Any,
    config: Any,
    env_values: dict[str, str],
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "store": safe_path(paths.store),
        "providers": [],
        "giga": _giga_summary(settings),
        "error": None,
    }
    try:
        status = admin_ops.store_status(paths)
    except AuthStoreError:
        result["error"] = "Не удалось прочитать файл авторизации."
        status = {}
    for provider in _STORE_PROVIDERS:
        if provider == "yandex":
            continue
        item = status.get(provider, {}) if isinstance(status, dict) else {}
        profile_present = False
        try:
            profile_present = paths.browser_profile(provider).exists()
        except (OSError, ValueError):
            profile_present = False
        result["providers"].append(
            {
                "provider": provider,
                "configured": bool(item.get("configured")),
                "expired": bool(item.get("expired")),
                "has_cookies": bool(item.get("has_cookies")),
                "token_length": int(item.get("token_length") or 0),
                "profile_present": profile_present,
                "has_api_key": bool(item.get("has_api_key")),
                "has_folder_id": bool(item.get("has_folder_id")),
                "manual": False,
            }
        )
    yandex = _yandex_auth_sync(paths, config, env_values)
    result["providers"].append(
        {
            "provider": "yandex",
            "configured": bool(yandex["configured"]),
            "expired": False,
            "has_cookies": False,
            "token_length": 0,
            "profile_present": False,
            "has_api_key": bool(yandex["has_api_key"]),
            "has_folder_id": bool(yandex["has_folder_id"]),
            "manual": True,
            "source": yandex["source"],
        }
    )
    return result


async def auth_payload(state: Any) -> dict[str, Any]:
    loader = getattr(state, "auth_paths_loader", None) or AuthPaths.from_env
    paths = await asyncio.to_thread(loader)
    return await asyncio.to_thread(
        _auth_payload_sync,
        paths,
        state.settings,
        getattr(state, "proxy_config", None),
        dict(getattr(state, "yandex_env", {})),
    )


def _configured_counts(
    status: dict[str, Any] | None,
    settings: Any,
    yandex: dict[str, Any] | None = None,
) -> dict[str, Any]:
    configured = 0
    expired = 0
    if isinstance(status, dict):
        for provider in _STORE_PROVIDERS:
            if provider == "yandex":
                continue
            item = status.get(provider, {})
            if item.get("configured"):
                configured += 1
            if item.get("expired"):
                expired += 1
    if yandex is not None and yandex.get("configured"):
        configured += 1
    giga = _giga_summary(settings)
    return {
        "configured": configured,
        "expired": expired,
        "giga": giga["credentials"],
        "store_error": status is None,
    }


def _auth_summary_sync(
    paths: AuthPaths,
    settings: Any,
    config: Any,
    env_values: dict[str, str],
) -> dict[str, Any]:
    try:
        status = admin_ops.store_status(paths)
    except AuthStoreError:
        return _configured_counts(
            None,
            settings,
            _yandex_auth_sync(paths, config, env_values),
        )
    return _configured_counts(
        status,
        settings,
        _yandex_auth_sync(paths, config, env_values),
    )


async def auth_summary(state: Any) -> dict[str, Any]:
    loader = getattr(state, "auth_paths_loader", None) or AuthPaths.from_env
    paths = await asyncio.to_thread(loader)
    return await asyncio.to_thread(
        _auth_summary_sync,
        paths,
        state.settings,
        getattr(state, "proxy_config", None),
        dict(getattr(state, "yandex_env", {})),
    )


def _limit_summary(state: Any) -> dict[str, Any]:
    policy = state.client_policy
    return {
        "rpm": policy.client_rpm,
        "daily_requests": policy.daily_requests,
        "anonymous_daily_requests": policy.anonymous_daily_requests,
        "global_rpm": policy.global_rpm,
        "client_max_concurrency": policy.max_concurrency,
        "global_max_concurrency": state.proxy.global_max_concurrency,
    }


async def _chat_sessions_summary(state: Any) -> dict[str, Any]:
    """Counts only: upstream chat IDs, conversation keys and the store path stay private."""
    enabled_providers = sorted(
        runtime.config.id
        for runtime in getattr(state, "runtimes", {}).values()
        if bool(getattr(runtime.config, "chat_reuse", False))
    )
    registry = getattr(state, "chat_sessions", None)
    stats = await registry.stats() if registry is not None else {}
    return {
        "enabled_providers": enabled_providers,
        "entries": int(stats.get("entries") or 0),
        "active_leases": int(stats.get("active_leases") or 0),
        "max_entries": int(stats.get("max_entries") or 0),
        "loaded": bool(stats.get("loaded", False)),
    }


def _browser_env(state: Any) -> dict[str, str]:
    """Merged .env snapshot plus live process environment (process wins)."""
    env = dict(getattr(state, "yandex_env", {}) or {})
    env.update(os.environ)
    return env


_UI_READINESS_FORCE_COOLDOWN_SECONDS = 2.0


def _readiness_force_state(state: Any) -> dict[str, Any]:
    holder = getattr(state, "ui_readiness_force", None)
    if not isinstance(holder, dict):
        holder = {"lock": None, "at": 0.0, "result": None}
        state.ui_readiness_force = holder
    return holder


async def _forced_readyz(state: Any) -> tuple[int, dict[str, Any]]:
    if bool(getattr(state, "gateway_paused", False)):
        return await readyz_payload(state, force=False)
    holder = _readiness_force_state(state)
    raw_lock = holder.get("lock")
    if isinstance(raw_lock, asyncio.Lock):
        lock = raw_lock
    else:
        lock = asyncio.Lock()
        holder["lock"] = lock
    async with lock:
        if bool(getattr(state, "gateway_paused", False)):
            return await readyz_payload(state, force=False)
        now = time.monotonic()
        last = float(holder.get("at") or 0.0)
        cached = holder.get("result")
        if cached is not None and now - last < _UI_READINESS_FORCE_COOLDOWN_SECONDS:
            return cached
        result = await readyz_payload(state, force=True)
        holder["at"] = time.monotonic()
        holder["result"] = result
        return result


async def readiness_payload(state: Any, *, force: bool = False) -> dict[str, Any]:
    """Readiness snapshot for the /ui Home line; same probes as /readyz."""
    if force:
        status_code, readyz = await _forced_readyz(state)
    else:
        status_code, readyz = await readyz_payload(state, force=False)
    return {
        "health": health_payload(state),
        "readyz": {**readyz, "status_code": status_code},
        "ready": status_code == 200,
    }


async def overview_payload(state: Any) -> dict[str, Any]:
    """Overview snapshot for the Home screen.

    ``providers.auth_required`` counts enabled providers whose ``auth_kind`` is
    not ``none`` (auth-store providers and GigaChat); disabled and no-auth
    providers such as Pollinations/custom demos are excluded.
    """
    settings = state.settings
    broker = getattr(state, "verification_broker", None)
    runtime_statuses = [runtime.status() for runtime in state.runtimes.values()]
    pending = (
        state.client_limiter.pending_concurrency
        or state.proxy.pending_global_concurrency
        or any(runtime.rate_limit_pending for runtime in state.runtimes.values())
    )
    enabled_statuses = [item for item in runtime_statuses if item.get("enabled")]
    checked = sum(1 for item in enabled_statuses if bool(item.get("health", {}).get("checked")))
    auth_required = sum(
        1 for item in enabled_statuses if _auth_kind(str(item.get("id", ""))) != "none"
    )
    return {
        "service": settings.app_name,
        "version": settings.version,
        "environment": settings.environment,
        "uptime_seconds": round(time.time() - state.started_at, 2),
        "default_alias": settings.default_alias,
        "gateway_paused": bool(getattr(state, "gateway_paused", False)),
        "browser": await asyncio.to_thread(browser_readiness, _browser_env(state)),
        "rate_limit": {
            "profile": state.client_policy.profile.value,
            "desired": settings.rate_limit_profile.value,
            "pending": bool(pending),
            "source": state.client_policy.source,
            "warning": state.client_policy.warning,
            "limits": _limit_summary(state),
        },
        "providers": {
            "total": len(runtime_statuses),
            "enabled": len(enabled_statuses),
            "healthy": sum(1 for item in enabled_statuses if item.get("health", {}).get("ok")),
            "checked": checked,
            "unchecked": max(0, len(enabled_statuses) - checked),
            "auth_required": auth_required,
            "breaker_open": sum(
                1 for item in runtime_statuses if item.get("breaker", {}).get("open")
            ),
        },
        "auth": await auth_summary(state),
        "verifications": await broker.stats() if broker is not None else {},
        "chat_sessions": await _chat_sessions_summary(state),
        "metrics": state.metrics.snapshot(),
    }


def logs_payload(
    buffer: Any,
    *,
    after: int = 0,
    limit: int = 100,
    level: str | None = None,
    provider: str | None = None,
    tail: bool = False,
) -> dict[str, Any]:
    if buffer is None:
        return {
            "entries": [],
            "next_after": after,
            "buffer_size": 0,
        }
    entries, next_after, size = buffer.page(
        after=after,
        limit=limit,
        level=level,
        provider=provider,
        tail=tail,
    )
    return {
        "entries": entries,
        "next_after": next_after,
        "buffer_size": size,
    }


OPENCODE_SETTINGS_ERROR = "Не удалось прочитать настройки шлюза."


def _opencode_status_sync(state: Any) -> dict[str, Any]:
    resolution = opencode.resolve_binary()
    binary = resolution.path
    snapshot = opencode.status_snapshot(
        binary=binary,
        settings=state.settings,
        source=resolution.source,
    )
    return {
        "found": binary is not None,
        "binary": Path(binary).name if binary is not None else None,
        "version": snapshot["version"],
        "config": snapshot["config"],
        "plugin": snapshot["plugin"],
        "base_url": snapshot["base_url"],
        "client_key_configured": snapshot["client_key_configured"],
        "anonymous": snapshot["anonymous"],
        "settings_error": (
            OPENCODE_SETTINGS_ERROR if snapshot["settings_error"] is not None else None
        ),
    }


async def opencode_status_payload(state: Any) -> dict[str, Any]:
    """Read-only OpenCode status; never spawns ``opencode`` or returns key values."""
    return await asyncio.to_thread(_opencode_status_sync, state)


def _gateway_base_url(settings: Any) -> str:
    host = settings.host.strip() or "127.0.0.1"
    if host in _WILDCARD_HOSTS:
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{settings.port}"


def _opencode_models(aliases: dict[str, list[str]], default_alias: str) -> dict[str, Any]:
    names = sorted(aliases) or [default_alias]
    models: dict[str, Any] = {}
    for alias in names:
        targets = aliases.get(alias, [])
        label = f"{alias} ({', '.join(targets)})" if targets else alias
        models[alias] = {
            "name": label,
            "modelID": alias,
            "capabilities": {
                "tools": True,
                "input": ["text"],
                "output": ["text"],
                "freeform": [],
            },
            "limit": {"context": 128000, "output": 8192},
        }
    return models


async def opencode_config_payload(state: Any) -> dict[str, Any]:
    preference = await _preferred_runtime_model(state)
    settings = state.settings
    aliases = dict(state.proxy_config.aliases)
    default_alias = settings.default_alias
    base_url = _gateway_base_url(settings)
    models = _opencode_models(aliases, default_alias)
    config = {
        "$schema": "https://opencode.ai/config.json",
        "model": f"freeproxy/{default_alias}",
        "providers": {
            "freeproxy": {
                "name": "FreeProxyAPI",
                "env": ["FREEPROXY_API_KEY"],
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {
                    "baseURL": f"{base_url}/v1",
                    "headerTimeout": 660000,
                    "chunkTimeout": 660000,
                },
                "compatibility": {
                    "maxTokensField": "max_tokens",
                    "streamUsage": False,
                },
                "models": models,
            }
        },
    }
    if preference is not None:
        select_opencode_default(config, *preference)
    header = [
        "// Конфиг OpenCode для FreeProxyAPI, сгенерирован локальным UI.",
        "// Ключ клиента здесь НЕ хранится: задайте FREEPROXY_API_KEY перед запуском OpenCode.",
    ]
    if not settings.api_key_list and settings.allow_anonymous:
        header.append(
            "// Анонимный режим: подойдёт любое непустое значение, "
            "например FREEPROXY_API_KEY=local."
        )
    content = "\n".join(header) + "\n" + json.dumps(config, ensure_ascii=False, indent=2) + "\n"
    return {
        "filename": "opencode.jsonc",
        "content": content,
        "base_url": f"{base_url}/v1",
        "models": sorted(models),
        "anonymous_mode": not settings.api_key_list and settings.allow_anonymous,
    }


__all__ = [
    "auth_payload",
    "auth_summary",
    "logs_payload",
    "models_payload",
    "opencode_config_payload",
    "opencode_status_payload",
    "overview_payload",
    "providers_payload",
    "readiness_payload",
]
