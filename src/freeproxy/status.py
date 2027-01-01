"""Read-only status view for a running FreeProxyAPI installation.

The status command answers "what is running right now?" without changing
anything. It combines local configuration (providers, aliases, auth store,
limits) with short, read-only gateway probes. It never prints secret values:
only paths, presence flags, lengths, counts and HTTP status codes.
"""

from __future__ import annotations

import argparse
import os
import ssl
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values
from pydantic import ValidationError

from . import down, state
from .auth.store import AuthStoreError, TokenStore
from .auth.yandex_state import yandex_auth_state
from .cli_io import JsonErrorArgumentParser, json_dumps, make_output_robust
from .config import (
    ConfigurationError,
    ProxyConfig,
    Settings,
    env_flag,
    env_value,
    is_placeholder_key,
    load_proxy_config,
    resolve_auth_store_path_layers,
    resolve_giga_env,
    validation_errors,
)
from .egress import (
    EgressProxyMode,
    ProxyEndpoint,
    parse_proxy_regions,
    parse_proxy_urls,
)
from .http_safety import InsecureHTTPError, check_http_key_safety, httpx_rejects_url
from .ports import parse_port

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
TOKEN_PROVIDERS = ("glm", "qwen", "deepseek", "arena", "yandex")
_NETWORK_TIMEOUT_SECONDS = 3.0
_WILDCARD_HOSTS = {"0.0.0.0", "::", "*"}

_GREEN = "\033[32m"
_RED = "\033[31m"
_YELLOW = "\033[33m"
_RESET = "\033[0m"


def _read_error(exc: BaseException) -> str:
    if isinstance(exc, UnicodeError):
        return "not valid UTF-8"
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    return type(exc).__name__


def _dotenv(path: Path) -> tuple[dict[str, str], str | None]:
    if not path.is_file():
        return {}, None
    try:
        values = dotenv_values(path)
    except (OSError, UnicodeError) as exc:
        return {}, f"cannot read {path}: {_read_error(exc)}"
    return {str(key): str(value) for key, value in values.items() if value is not None}, None


def _read_sources(cwd: Path) -> tuple[dict[str, str], dict[str, str], str | None]:
    """Return ``(process env, .env values, error)`` without merging them."""
    file_values, error = _dotenv(cwd / ".env")
    return dict(os.environ), file_values, error


def _read_env(cwd: Path) -> tuple[dict[str, str], str | None]:
    process_env, file_values, error = _read_sources(cwd)
    # Process environment wins, matching pydantic-settings and load_proxy_config.
    values = dict(file_values)
    values.update(process_env)
    return values, error


def _load_settings(env_file: Path | None) -> tuple[Settings | None, str | None]:
    try:
        settings = Settings(_env_file=str(env_file) if env_file is not None else None)
    except ValidationError as exc:
        errors = validation_errors(exc)
        first = errors[0] if errors else {}
        location = ".".join(str(part) for part in first.get("loc", ())) or "settings"
        message = str(first.get("msg", "invalid value"))
        return None, f"{location}: {message}"
    except (OSError, UnicodeError) as exc:
        source = env_file if env_file is not None else "environment"
        return None, f"cannot load settings from {source}: {_read_error(exc)}"
    return settings, None


def _resolve_path(cwd: Path, value: Path | str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else cwd / path


def _default(name: str) -> Any:
    field = Settings.model_fields.get(name)
    return field.default if field is not None else None


def _limit(raw: dict[str, str], name: str) -> Any:
    default = _default(name)
    value = env_value(raw, f"FP_{name.upper()}")
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def _host_port(settings: Settings | None, raw: dict[str, str]) -> tuple[str, int]:
    host = settings.host if settings is not None else (env_value(raw, "FP_HOST") or DEFAULT_HOST)
    if settings is not None:
        port = settings.port
    else:
        try:
            port = parse_port(env_value(raw, "FP_PORT"))
        except ValueError:
            # Status is read-only; an invalid port is reported by the settings
            # error and the default is only used to keep the display useful.
            port = DEFAULT_PORT
    return host.strip() or DEFAULT_HOST, port


def _gateway_base(host: str, port: int) -> str:
    if host in _WILDCARD_HOSTS:
        host = DEFAULT_HOST
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}"


def _normalise_base_url(value: str) -> str:
    value = value.strip()
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError("base URL must be an absolute http(s) URL")
    # Never echo userinfo: credentials in --base-url would leak into the report.
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("base URL must not contain credentials (user:pass@host)")
    if parts.query or parts.fragment:
        raise ValueError("base URL must not contain a query or fragment")
    if parts.path not in {"", "/"}:
        raise ValueError("base URL must contain only a host and optional port, no path")
    try:
        _port = parts.port
    except ValueError:
        raise ValueError("base URL has an invalid port") from None
    host = parts.hostname
    if not host or any(ch.isspace() for ch in host):
        raise ValueError("base URL must contain a valid host")
    return f"{parts.scheme}://{parts.netloc}"


def _base_url_argument(value: str) -> str:
    try:
        return _normalise_base_url(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def base_url_argument(value: str) -> str:
    """Public argparse type for a gateway origin URL."""
    return _base_url_argument(value)


def _json_body(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _readyz_reason(response: httpx.Response) -> str | None:
    payload = _json_body(response)
    if not isinstance(payload, dict):
        return f"HTTP {response.status_code}"
    parts: list[str] = []
    state = payload.get("status")
    if isinstance(state, str) and state:
        parts.append(f"status={state[:40]}")
    providers = payload.get("providers")
    if isinstance(providers, dict):
        failed = sorted(
            str(name)
            for name, value in providers.items()
            if isinstance(value, dict) and value.get("ok") is False
        )
        if failed:
            parts.append("not ready: " + ", ".join(failed[:5]))
    return "; ".join(parts) or f"HTTP {response.status_code}"


def _model_count(response: httpx.Response) -> int | None:
    payload = _json_body(response)
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    return len(data) if isinstance(data, list) else None


def _admin_provider_status(
    response: httpx.Response,
) -> tuple[dict[str, dict[str, Any]], str | None]:
    payload = _json_body(response)
    if not isinstance(payload, dict):
        return {}, "invalid payload"
    items = payload.get("providers")
    if not isinstance(items, list):
        return {}, "invalid payload"
    result: dict[str, dict[str, Any]] = {}
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            result[item["id"]] = item
    return result, None


def _new_client() -> httpx.Client:
    return httpx.Client(
        timeout=_NETWORK_TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
    )


def _admin_key(settings: Settings | None, raw: dict[str, str]) -> str:
    if settings is not None:
        return settings.admin_key
    return (env_value(raw, "FP_ADMIN_API_KEY") or "").strip()


def _client_key(settings: Settings | None, raw: dict[str, str]) -> str:
    if settings is not None and settings.api_key_list:
        for key in settings.api_key_list:
            if not is_placeholder_key(key):
                return key
    for item in (env_value(raw, "FP_API_KEYS") or "").split(","):
        key = item.strip()
        if key and not is_placeholder_key(key):
            return key
    return ""


def read_sources(cwd: Path) -> tuple[dict[str, str], dict[str, str], str | None]:
    """Public wrapper for the read-only environment source helper."""
    return _read_sources(cwd)


def read_env(cwd: Path) -> tuple[dict[str, str], str | None]:
    """Public wrapper for the merged environment helper."""
    return _read_env(cwd)


def load_settings(env_file: Path | None) -> tuple[Settings | None, str | None]:
    """Public wrapper for settings loading."""
    return _load_settings(env_file)


def host_port(settings: Settings | None, raw: dict[str, str]) -> tuple[str, int]:
    """Public wrapper for effective gateway host/port resolution."""
    return _host_port(settings, raw)


def gateway_base(host: str, port: int) -> str:
    """Public wrapper for building the local gateway base URL."""
    return _gateway_base(host, port)


def admin_key(settings: Settings | None, raw: dict[str, str]) -> str:
    """Public wrapper for the effective admin key (value never printed)."""
    return _admin_key(settings, raw)


def client_key(settings: Settings | None, raw: dict[str, str]) -> str:
    """Public wrapper for the effective client key (value never printed)."""
    return _client_key(settings, raw)


def _empty_gateway(base_url: str) -> dict[str, Any]:
    return {
        "url": base_url,
        "checked": False,
        "up": None,
        "status": None,
        "version": None,
        "uptime_seconds": None,
        "provider_count": None,
        "ready": None,
        "ready_reason": None,
        "source": "none",
        "model_count": None,
        "paused": None,
        "pid": None,
        "stale_pid": None,
        "admin": {
            "configured": False,
            "status": None,
            "accepted": False,
            "error": None,
            "provider_count": None,
        },
    }


def _url_origin(url: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").strip().lower().rstrip(".")
        port = parts.port
        scheme = parts.scheme.lower()
    except ValueError:
        return None
    if scheme not in {"http", "https"} or not host:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host, port


def _is_gateway_process(pid: int) -> bool:
    """Reuse ``freeproxy-down`` PID verification for status reporting."""
    return down._is_gateway_process(pid)  # noqa: SLF001


def _gateway_process_fields() -> dict[str, int | None]:
    """Return ``pid`` only for a live verified gateway; else ``stale_pid``."""
    try:
        pid = state.read_pid(state.pid_path())
    except (OSError, RuntimeError, TypeError, ValueError):
        return {"pid": None, "stale_pid": None}
    if pid is None:
        return {"pid": None, "stale_pid": None}
    try:
        alive = state.pid_alive(pid)
    except (OSError, OverflowError, TypeError, ValueError):
        alive = False
    if alive:
        try:
            if _is_gateway_process(pid):
                return {"pid": pid, "stale_pid": None}
        except (OSError, RuntimeError, TypeError, ValueError):
            pass
    return {"pid": None, "stale_pid": pid}


def _probe_gateway(
    base_url: str,
    *,
    settings: Settings | None,
    raw: dict[str, str],
    public_only: bool = False,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Probe the gateway; return (gateway payload, admin provider status)."""
    gateway = _empty_gateway(base_url)
    gateway["checked"] = True
    admin_providers: dict[str, dict[str, Any]] = {}

    try:
        with _new_client() as client:
            try:
                health = client.get(f"{base_url}/health")
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, UnicodeError):
                gateway["up"] = False
                gateway["ready"] = False
                return gateway, admin_providers

            gateway["up"] = 200 <= health.status_code < 300
            body = _json_body(health)
            if body is not None:
                gateway["paused"] = False
            if isinstance(body, dict):
                status = body.get("status")
                if isinstance(status, str) and status:
                    gateway["status"] = status
                version = body.get("version")
                if isinstance(version, str) and version:
                    gateway["version"] = version
                uptime = body.get("uptime_seconds")
                if isinstance(uptime, (int, float)) and not isinstance(uptime, bool):
                    gateway["uptime_seconds"] = uptime
                paused = body.get("paused")
                gateway["paused"] = paused if isinstance(paused, bool) else False
                providers = body.get("providers")
                if isinstance(providers, int) and not isinstance(providers, bool):
                    gateway["provider_count"] = providers
            if gateway["status"] is None:
                gateway["status"] = "ok" if gateway["up"] else f"HTTP {health.status_code}"

            try:
                ready = client.get(f"{base_url}/readyz")
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, UnicodeError):
                gateway["ready"] = False
                gateway["ready_reason"] = "readyz unreachable"
            else:
                gateway["ready"] = ready.status_code == 200
                if not gateway["ready"]:
                    gateway["ready_reason"] = _readyz_reason(ready)

            admin_key = _admin_key(settings, raw)
            admin = gateway["admin"]
            admin["configured"] = bool(admin_key)
            if public_only:
                return gateway, admin_providers
            if admin_key:
                try:
                    response = client.get(
                        f"{base_url}/admin/providers",
                        headers={"X-Admin-Key": admin_key},
                    )
                except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, UnicodeError):
                    admin["error"] = "unreachable"
                    response = None
                else:
                    admin["status"] = response.status_code
                    if 200 <= response.status_code < 300:
                        admin["accepted"] = True
                        providers_payload, parse_error = _admin_provider_status(response)
                        if parse_error is not None:
                            admin["error"] = parse_error
                        else:
                            admin_providers = providers_payload
                            admin["provider_count"] = len(providers_payload)
                            gateway["source"] = "admin"
                    else:
                        admin["error"] = f"HTTP {response.status_code}"

            if gateway["source"] != "admin":
                client_key = _client_key(settings, raw)
                if client_key:
                    try:
                        response = client.get(
                            f"{base_url}/v1/models",
                            headers={"Authorization": f"Bearer {client_key}"},
                        )
                    except (
                        httpx.HTTPError,
                        httpx.InvalidURL,
                        ValueError,
                        OSError,
                        UnicodeError,
                    ):
                        pass
                    else:
                        if 200 <= response.status_code < 300:
                            gateway["source"] = "models"
                            gateway["model_count"] = _model_count(response)
    except (OSError, OverflowError, ValueError, UnicodeError, httpx.HTTPError, httpx.InvalidURL):
        gateway["up"] = False
        gateway["ready"] = False

    return gateway, admin_providers


def _local_config(
    cwd: Path,
    settings: Settings | None,
    raw: dict[str, str],
) -> tuple[ProxyConfig | None, Path, str, str | None]:
    if settings is not None:
        providers_file = _resolve_path(cwd, settings.providers_file)
        default_alias = settings.default_alias
    else:
        providers_file = _resolve_path(
            cwd, env_value(raw, "FP_PROVIDERS_FILE") or "config/providers.json"
        )
        default_alias = env_value(raw, "FP_DEFAULT_ALIAS") or "auto"
    try:
        return (
            load_proxy_config(
                providers_file,
                env=raw,
                auth_store=settings.auth_store_path if settings is not None else None,
            ),
            providers_file,
            default_alias,
            None,
        )
    except ConfigurationError as exc:
        return None, providers_file, default_alias, str(exc)
    except (OSError, UnicodeError) as exc:
        return (
            None,
            providers_file,
            default_alias,
            f"cannot read providers config {providers_file}: {_read_error(exc)}",
        )


def _egress_payload(
    config: ProxyConfig | None,
    settings: Settings | None,
    raw: dict[str, str],
) -> dict[str, Any]:
    """Summarise the egress pool without echoing proxy URLs or credentials."""
    error: str | None = None
    if settings is not None:
        mode = settings.proxy_mode
        urls = settings.proxy_urls.get_secret_value()
        allow_private = settings.proxy_allow_private
        regions_raw: str | dict[str, str] = settings.proxy_regions
    else:
        # Raw fallback when Settings failed: pydantic-settings matches these
        # names case-insensitively, so the raw view must too.
        mode_text = (env_value(raw, "FP_PROXY_MODE") or "").strip()
        try:
            mode = EgressProxyMode(mode_text) if mode_text else EgressProxyMode.OFF
        except ValueError:
            mode = EgressProxyMode.OFF
            error = "FP_PROXY_MODE must be one of: off, egress, all"
        urls = env_value(raw, "FP_PROXY_URLS") or ""
        allow_private = env_flag(raw, "FP_PROXY_ALLOW_PRIVATE")
        regions_raw = env_value(raw, "FP_PROXY_REGIONS") or ""

    endpoints: list[ProxyEndpoint] = []
    endpoints_ok = False
    try:
        endpoints = parse_proxy_urls(urls, allow_private=True)
    except ValueError as exc:
        # parse_proxy_urls never includes the URL or its userinfo in errors.
        error = str(exc) if error is None else f"{error}; {exc}"
    else:
        endpoints_ok = True
        if mode is not EgressProxyMode.OFF and not allow_private:
            # The pool enforces this policy at startup; status must not claim a
            # configured pool without surfacing the pending failure.
            try:
                parse_proxy_urls(urls, allow_private=False)
            except ValueError as exc:
                error = str(exc) if error is None else f"{error}; {exc}"

    regions: dict[str, str] = {}
    if endpoints_ok:
        try:
            regions = parse_proxy_regions(regions_raw, endpoints)
        except ValueError as exc:
            # The helper names only the entry index or canonical safe_url.
            error = str(exc) if error is None else f"{error}; {exc}"

    providers = (
        [provider.id for provider in config.providers if provider.egress_proxy]
        if config is not None
        else []
    )
    provider_policies = (
        [
            {
                "id": provider.id,
                "allow_hosts": (
                    list(provider.egress_allow_hosts)
                    if provider.egress_allow_hosts is not None
                    else None
                ),
                "region": provider.egress_region,
                "browser": provider.egress_browser,
                # These CLIs use ``--no-proxy-server`` when they start their own
                # browser; ``--cdp-url`` attaches to an external Chrome instead.
                "auth": "direct",
            }
            for provider in config.providers
            if provider.egress_proxy
        ]
        if config is not None
        else []
    )
    return {
        "mode": mode.value,
        "configured": len(endpoints),
        "providers": providers,
        "provider_policies": provider_policies,
        "regions": regions,
        "error": error,
    }


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _clean_health(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    result: dict[str, Any] = {"ok": bool(value.get("ok"))}
    status_code = _safe_int(value.get("status_code"))
    if status_code is not None:
        result["status_code"] = status_code
    latency = _safe_int(value.get("latency_ms"))
    if latency is not None:
        result["latency_ms"] = latency
    return result


def _clean_breaker(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {
        "open": bool(value.get("open")),
        "last_status": _safe_int(value.get("last_status")),
    }


def _clean_counter(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    cleaned = {
        key: _safe_int(value.get(key))
        for key in ("limit", "used", "remaining", "active")
        if key in value
    }
    return cleaned or None


def _providers_payload(
    config: ProxyConfig | None,
    admin_providers: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    providers: list[dict[str, Any]] = []
    seen: set[str] = set()

    if config is not None:
        for provider in config.providers:
            admin = admin_providers.get(provider.id, {})
            models = admin.get("models")
            if not isinstance(models, list):
                models = provider.models
            models = [str(model) for model in models]
            providers.append(
                {
                    "id": provider.id,
                    "prefix": provider.route_prefix,
                    "enabled": provider.enabled,
                    "native": provider.native,
                    "models": models,
                    "model_count": len(models),
                    "health": _clean_health(admin.get("health")),
                    "breaker": _clean_breaker(admin.get("breaker")),
                    "rpm": _clean_counter(admin.get("rpm")),
                    "daily": _clean_counter(admin.get("daily")),
                    "concurrency": _clean_counter(admin.get("concurrency")),
                }
            )
            seen.add(provider.id)

    for provider_id, admin in admin_providers.items():
        if provider_id in seen:
            continue
        models = admin.get("models")
        models = [str(model) for model in models] if isinstance(models, list) else []
        providers.append(
            {
                "id": provider_id,
                "prefix": admin.get("prefix"),
                "enabled": bool(admin.get("enabled", True)),
                "native": None,
                "models": models,
                "model_count": len(models),
                "health": _clean_health(admin.get("health")),
                "breaker": _clean_breaker(admin.get("breaker")),
                "rpm": _clean_counter(admin.get("rpm")),
                "daily": _clean_counter(admin.get("daily")),
                "concurrency": _clean_counter(admin.get("concurrency")),
            }
        )
    return providers


def _aliases_payload(config: ProxyConfig | None) -> list[dict[str, Any]]:
    if config is None:
        return []
    return [
        {"name": name, "targets": list(targets)} for name, targets in sorted(config.aliases.items())
    ]


def _auth_payload(
    cwd: Path,
    settings: Settings | None,
    config: ProxyConfig | None,
    process_env: dict[str, str],
    file_values: dict[str, str],
) -> dict[str, Any]:
    if settings is not None:
        store_path = settings.auth_store_path
    else:
        # Settings validation failed, but the store path still needs the same
        # layer precedence: process env over .env, canonical alias first.
        store_path = resolve_auth_store_path_layers(file_values, process_env)
    store = TokenStore(_resolve_path(cwd, store_path))
    providers: dict[str, dict[str, Any]] = {}
    error: str | None = None
    raw_providers: dict[str, Any] = {}

    if store.path.is_file():
        try:
            status = store.status()
            raw_providers = store.load()["providers"]
        except (AuthStoreError, OSError, OverflowError) as exc:
            error = str(exc)[:200]
            status = {}
            raw_providers = {}
        # GLM natively accepts either `token` or `zai_token`; mirror the fallback
        # already used by the gateway and freeproxy-doctor.
        if not status.get("glm", {}).get("configured"):
            glm_value = raw_providers.get("glm")
            if isinstance(glm_value, dict):
                zai_token = str(glm_value.get("zai_token") or "")
                if zai_token:
                    status["glm"] = {
                        **status.get("glm", {}),
                        "configured": True,
                        "token_length": len(zai_token),
                    }
        for provider in TOKEN_PROVIDERS:
            if provider == "yandex":
                continue
            state = status.get(provider) or {}
            providers[provider] = {
                "configured": bool(state.get("configured")),
                "token_length": int(state.get("token_length") or 0),
                "expired": bool(state.get("expired")),
                "has_cookies": bool(state.get("has_cookies")),
            }
    else:
        for provider in TOKEN_PROVIDERS:
            if provider == "yandex":
                continue
            providers[provider] = {
                "configured": False,
                "token_length": 0,
                "expired": False,
                "has_cookies": False,
            }

    yandex_config = config.provider_map.get("yandex") if config is not None else None
    store_yandex = raw_providers.get("yandex")
    store_yandex = store_yandex if isinstance(store_yandex, dict) else {}
    merged = {**file_values, **process_env}
    providers["yandex"] = yandex_auth_state(
        env_api_key=env_value(merged, "YANDEX_API_KEY"),
        env_folder_id=env_value(merged, "YANDEX_FOLDER_ID"),
        config_api_key=(
            yandex_config.api_key.get_secret_value() if yandex_config is not None else ""
        ),
        config_folder_id=yandex_config.folder_id if yandex_config is not None else "",
        store_api_key=store_yandex.get("api_key"),
        store_folder_id=store_yandex.get("folder_id"),
    )

    return {
        "store": str(store.path),
        "providers": providers,
        "gigachat": _gigachat_state(process_env, file_values),
        "error": error,
    }


def _gigachat_state(raw: dict[str, str], env_file: dict[str, str] | None = None) -> dict[str, Any]:
    """Presence of GigaChat credentials and CA, without exposing values.

    Process environment wins over *env_file*; inside each source the canonical
    ``GIGA_*`` name wins over its ``FP_GIGA_*`` alias, matching ``Settings``.
    """
    auth_key = resolve_giga_env(raw, "GIGA_AUTH_KEY", env_file) or ""
    client_id = resolve_giga_env(raw, "GIGA_CLIENT_ID", env_file) or ""
    client_secret = resolve_giga_env(raw, "GIGA_CLIENT_SECRET", env_file) or ""
    if (client_id and client_secret) or auth_key:
        credentials = "SET"
    elif client_id or client_secret:
        credentials = "INCOMPLETE"
    else:
        credentials = "MISSING"

    ca_value = resolve_giga_env(raw, "GIGA_CA_BUNDLE", env_file)
    ca_path: Path | None = Path(ca_value).expanduser() if ca_value else None
    ca_ok = False
    if ca_path is not None and ca_path.is_file():
        try:
            ssl.create_default_context(cafile=str(ca_path))
        except (OSError, ssl.SSLError, ValueError):
            ca_ok = False
        else:
            ca_ok = True
    return {
        "credentials": credentials,
        "ca_bundle": "OK" if ca_ok else "MISSING",
        "ca_bundle_path": str(ca_path) if ca_path is not None else None,
    }


def _safety_target(base_url: str | None) -> tuple[str, bool]:
    """Resolve the effective gateway URL and whether a key would be sent."""
    root = Path.cwd().resolve()
    process_env, file_values, _ = _read_sources(root)
    raw = {**file_values, **process_env}
    env_file = root / ".env"
    settings, _ = _load_settings(env_file if env_file.is_file() else None)
    host, port = _host_port(settings, raw)
    url = _normalise_base_url(base_url) if base_url else _gateway_base(host, port)
    has_secret = bool(_admin_key(settings, raw) or _client_key(settings, raw))
    return url, has_secret


def collect(
    *,
    include_network: bool = True,
    cwd: Path | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    """Collect the full status payload without printing or mutating anything."""
    root = (cwd if cwd is not None else Path.cwd()).resolve()
    process_env, file_values, env_error = _read_sources(root)
    raw = {**file_values, **process_env}
    env_file = root / ".env"
    settings, settings_error = _load_settings(env_file if env_file.is_file() else None)
    if settings_error is None and env_error is not None:
        settings_error = env_error

    host, port = _host_port(settings, raw)
    url = _normalise_base_url(base_url) if base_url else _gateway_base(host, port)

    config, providers_file, default_alias, config_error = _local_config(root, settings, raw)

    if include_network:
        if os.environ.get("FREEPROXY_DESKTOP") == "1":
            gateway, admin_providers = _probe_gateway(
                url, settings=settings, raw=raw, public_only=True
            )
        else:
            gateway, admin_providers = _probe_gateway(url, settings=settings, raw=raw)
    else:
        gateway = _empty_gateway(url)
        admin_providers = {}
    local_origin = _url_origin(_gateway_base(host, port))
    if local_origin is not None and _url_origin(url) == local_origin:
        gateway.update(_gateway_process_fields())
    if (
        os.environ.get("FREEPROXY_DESKTOP") == "1"
        and gateway.get("up") is True
        and gateway.get("pid") is None
    ):
        # A responding listener of unknown ownership is not proof of stop.
        # Tauri must not clean up a runtime that may still be in use.
        gateway.update(
            up=None,
            ready=None,
            status="unverified",
            ready_reason="Gateway process is not tracked by the desktop app.",
        )

    if settings is not None:
        limits = {
            "client_rpm": settings.client_rpm,
            "client_daily_requests": settings.client_daily_requests,
            "anonymous_daily_requests": settings.anonymous_daily_requests,
            "client_max_concurrency": settings.client_max_concurrency,
            "global_rpm": settings.global_rpm,
            "global_max_concurrency": settings.global_max_concurrency,
        }
    else:
        limits = {
            "client_rpm": _limit(raw, "client_rpm"),
            "client_daily_requests": _limit(raw, "client_daily_requests"),
            "anonymous_daily_requests": _limit(raw, "anonymous_daily_requests"),
            "client_max_concurrency": _limit(raw, "client_max_concurrency"),
            "global_rpm": _limit(raw, "global_rpm"),
            "global_max_concurrency": _limit(raw, "global_max_concurrency"),
        }

    return {
        "gateway": gateway,
        "providers": _providers_payload(config, admin_providers),
        "aliases": _aliases_payload(config),
        "default_alias": default_alias,
        "limits": limits,
        "auth": _auth_payload(root, settings, config, process_env, file_values),
        "config": {
            "providers_file": str(providers_file),
            "error": config_error,
        },
        "egress_proxy": _egress_payload(config, settings, raw),
        "settings": {
            "error": settings_error,
        },
    }


def _duration(seconds: float) -> str:
    total = max(int(seconds), 0)
    days, remainder = divmod(total, 86_400)
    hours, remainder = divmod(remainder, 3_600)
    minutes = remainder // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _supports_color(stream: Any) -> bool:
    return bool(getattr(stream, "isatty", lambda: False)()) and "NO_COLOR" not in os.environ


def _paint(text: str, color: str, *, enabled: bool) -> str:
    return f"{color}{text}{_RESET}" if enabled else text


def _gateway_line(gateway: dict[str, Any], *, color: bool) -> str:
    if not gateway["checked"]:
        return "not checked (--no-network)"
    if not gateway["up"]:
        return _paint("DOWN", _RED, enabled=color)
    details: list[str] = []
    if gateway["status"]:
        details.append(f"status={gateway['status']}")
    if gateway["version"]:
        details.append(f"version {gateway['version']}")
    if gateway["uptime_seconds"] is not None:
        details.append(f"uptime {_duration(gateway['uptime_seconds'])}")
    if gateway["provider_count"] is not None:
        details.append(f"{gateway['provider_count']} provider(s)")
    label = _paint("UP", _GREEN, enabled=color)
    return f"{label} ({', '.join(details)})" if details else label


def _ready_line(gateway: dict[str, Any], *, color: bool) -> str:
    if not gateway["checked"] or gateway["ready"] is None:
        return "unknown"
    if gateway["ready"]:
        return _paint("yes", _GREEN, enabled=color)
    reason = gateway["ready_reason"] or "not ready"
    return f"{_paint('no', _RED, enabled=color)} ({reason})"


def _health_cell(health: Any) -> str:
    if not isinstance(health, dict):
        return "-"
    if health.get("ok"):
        return "ok"
    status_code = health.get("status_code")
    return f"down ({status_code})" if status_code else "down"


def _breaker_cell(breaker: Any) -> str:
    if not isinstance(breaker, dict):
        return "-"
    state = "open" if breaker.get("open") else "closed"
    last = breaker.get("last_status")
    return f"{state}/last {last}" if last is not None else state


def _rpm_cell(rpm: Any) -> str:
    if not isinstance(rpm, dict):
        return "-"
    return f"{rpm.get('used', 0)}/{rpm.get('limit', 0)}"


def _admin_reason(admin: dict[str, Any]) -> str | None:
    if not admin.get("configured"):
        return "no admin key configured"
    error = admin.get("error")
    return str(error) if error else None


def _source_line(gateway: dict[str, Any]) -> str:
    source = gateway["source"]
    admin = gateway.get("admin") or {}
    if source == "admin":
        count = admin.get("provider_count")
        detail = "admin key accepted"
        if count == 0:
            detail += ", no providers reported"
        elif isinstance(count, int):
            detail += f", {count} provider(s)"
        return f"  Source   {source} ({detail})"
    if source == "models":
        count = gateway.get("model_count")
        detail = "fallback /v1/models" + (f", {count} model(s)" if count is not None else "")
        reason = _admin_reason(admin)
        if reason:
            detail += f"; admin: {reason}"
        return f"  Source   {source} ({detail})"
    reason = _admin_reason(admin) or "no provider data available"
    return f"  Source   {source} ({reason}; /v1/models fallback unavailable)"


def render(data: dict[str, Any], *, color: bool = False) -> str:
    gateway = data["gateway"]
    lines = ["FreeProxyAPI status", ""]
    settings_error = data.get("settings", {}).get("error")
    if settings_error:
        lines.extend(["Settings", f"  ERROR  {settings_error}", ""])
    lines.append("Gateway")
    lines.append(f"  URL      {gateway['url']}")
    lines.append(f"  State    {_gateway_line(gateway, color=color)}")
    lines.append(f"  Ready    {_ready_line(gateway, color=color)}")
    if gateway["checked"]:
        lines.append(_source_line(gateway))

    lines.extend(["", "Providers"])
    config_error = data["config"]["error"]
    if config_error:
        lines.append(f"  ERROR  config: {config_error}")
    providers = data["providers"]
    if not providers:
        if not config_error:
            lines.append("  none configured")
    else:
        lines.append(
            f"  {'ID':<12} {'PREFIX':<12} {'ENABLED':<8} {'MODELS':<7} "
            f"{'HEALTH':<10} {'BREAKER':<14} RPM"
        )
        for provider in providers:
            lines.append(
                f"  {provider['id']:<12} {str(provider['prefix'] or '-'):<12} "
                f"{('yes' if provider['enabled'] else 'no'):<8} "
                f"{provider['model_count']:<7} {_health_cell(provider['health']):<10} "
                f"{_breaker_cell(provider['breaker']):<14} {_rpm_cell(provider['rpm'])}"
            )

    egress = data["egress_proxy"]
    lines.extend(["", "Egress proxy"])
    lines.append(f"  Mode       {egress['mode']}")
    lines.append(f"  Configured {egress['configured']}")
    lines.append(f"  Providers  {', '.join(egress['providers']) or 'none'}")
    for safe_url, region in egress.get("regions", {}).items():
        lines.append(f"  Region     {safe_url} -> {region}")
    for policy in egress.get("provider_policies", []):
        allow = (
            ", ".join(policy["allow_hosts"])
            if policy["allow_hosts"] is not None
            else "all destinations"
        )
        browser = "browser" if policy["browser"] else "no browser"
        region = f"; region {policy['region']}" if policy.get("region") else ""
        lines.append(f"  Policy     {policy['id']}: {allow}; {browser}; auth direct{region}")
    if egress["error"]:
        lines.append(f"  ERROR      {egress['error']}")

    lines.extend(["", "Aliases"])
    if not data["aliases"]:
        lines.append("  none")
    else:
        for alias in data["aliases"]:
            lines.append(f"  {alias['name']} -> {', '.join(alias['targets'])}")
    lines.append(f"  default: {data['default_alias']}")

    limits = data["limits"]
    lines.extend(["", "Client limits"])
    lines.append(f"  requests/min       {limits['client_rpm']}")
    lines.append(f"  daily requests     {limits['client_daily_requests']}")
    lines.append(f"  anonymous/day      {limits['anonymous_daily_requests']}")
    lines.append(f"  max concurrency    {limits['client_max_concurrency']}")
    lines.append(f"  global rpm         {limits['global_rpm']}")
    lines.append(f"  global concurrency {limits['global_max_concurrency']}")

    auth = data["auth"]
    lines.extend(["", f"Auth store  {auth['store']}"])
    if auth["error"]:
        lines.append(f"  unreadable: {auth['error']}")
    for provider in TOKEN_PROVIDERS:
        state = auth["providers"][provider]
        if provider == "yandex":
            if state["configured"]:
                lines.append(
                    f"  {provider:<9} api_key=yes, folder=yes, "
                    f"source={state.get('source') or 'unknown'}"
                )
            else:
                lines.append(
                    f"  {provider:<9} api_key={'yes' if state.get('has_api_key') else 'no'}, "
                    f"folder={'yes' if state.get('has_folder_id') else 'no'}, "
                    f"source={state.get('source') or 'none'}"
                )
            continue
        if not state["configured"]:
            lines.append(f"  {provider:<9} not configured")
            continue
        lines.append(
            f"  {provider:<9} token length {state['token_length']}, "
            f"expired={'yes' if state['expired'] else 'no'}, "
            f"cookies={'yes' if state['has_cookies'] else 'no'}"
        )

    giga = auth["gigachat"]
    lines.extend(["", "GigaChat"])
    lines.append(f"  credentials  {giga['credentials']}")
    ca = giga["ca_bundle"]
    if giga["ca_bundle_path"]:
        lines.append(f"  CA bundle    {ca} ({giga['ca_bundle_path']})")
    else:
        lines.append(f"  CA bundle    {ca}")

    return "\n".join(lines)


def _strict_failure(data: dict[str, Any]) -> bool:
    if data["settings"].get("error"):
        return True
    gateway = data["gateway"]
    if not gateway["checked"]:
        # --no-network leaves the gateway state unknown; strict mode cannot
        # claim a healthy gateway without probing it.
        return True
    if not gateway["up"] or gateway["ready"] is not True:
        return True
    return not any(provider["enabled"] for provider in data["providers"])


def build_parser() -> argparse.ArgumentParser:
    parser = JsonErrorArgumentParser(
        prog="freeproxy-status",
        description="Read-only status of a FreeProxyAPI installation.",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--no-network",
        action="store_true",
        help="show local data only; skip gateway probes",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help=(
            "exit 1 when settings fail, the gateway is down/not ready or unknown, "
            "or no provider is enabled"
        ),
    )
    parser.add_argument(
        "--base-url",
        type=_base_url_argument,
        help="gateway base URL override (default: settings host/port)",
    )
    parser.add_argument(
        "--allow-insecure-http",
        action="store_true",
        help="allow sending the API key over plaintext HTTP to a non-loopback host",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    make_output_robust()
    parser = build_parser()
    args = parser.parse_args(argv)

    # With --no-network there is no key in flight, so a non-loopback plaintext
    # origin is a local-config display concern rather than a usage error.
    if not args.no_network:
        warning: str | None = None
        target_url, has_secret = _safety_target(args.base_url)
        try:
            warning = check_http_key_safety(
                target_url,
                has_secret=has_secret,
                allow_insecure_http=args.allow_insecure_http,
            )
        except InsecureHTTPError as exc:
            # A URL httpx cannot parse can never send a request; keep the existing
            # report/settings-error path for such malformed FP_HOST values.
            if not httpx_rejects_url(target_url):
                parser.error(str(exc))
        if warning:
            print(warning, file=sys.stderr)

    data = collect(
        include_network=not args.no_network,
        base_url=args.base_url,
    )

    if args.json:
        print(json_dumps(data, indent=2))
    else:
        print(render(data, color=_supports_color(sys.stdout)))

    if args.strict and _strict_failure(data):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
