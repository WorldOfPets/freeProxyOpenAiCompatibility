"""Stage 3: выбор и авторизация провайдеров.

Browser-assisted providers (DeepSeek, Qwen, GLM) are authorized through the
existing :mod:`freeproxy.auth` CLI - the wizard never drives the browser or the
captcha itself. GigaChat (Sber) has no browser login; it is configured through
``GIGA_*`` environment variables, so here it is only reported as configured /
not configured with a short hint.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..auth import cli as auth_cli
from ..auth.store import AuthStoreError, TokenStore
from ..config import (
    AUTH_STORE_ENV_NAMES,
    resolve_auth_store_path,
    resolve_auth_store_path_layers,
)
from ..up import _read_dotenv
from .envfile import giga_configured

PROVIDER_LABELS = {
    "deepseek": "DeepSeek",
    "qwen": "Qwen",
    "glm": "GLM (Zhipu)",
    "giga": "GigaChat (Sber)",
}
# Providers that support browser-assisted `freeproxy-auth login`.
AUTH_PROVIDERS = ("deepseek", "qwen", "glm")
# All providers the gateway can serve, in display order.
ALL_PROVIDERS = ("deepseek", "qwen", "glm", "giga")

GIGA_HINT = (
    "GigaChat не входит через браузер: задайте GIGA_AUTH_KEY или "
    "GIGA_CLIENT_ID + GIGA_CLIENT_SECRET в .env (и GIGA_CA_BUNDLE для TLS)."
)


@dataclass
class ProviderStatus:
    """Redacted provider status (never contains a token value)."""

    name: str
    label: str
    configured: bool
    detail: str


def _has_auth_store_key(env: Mapping[str, str]) -> bool:
    wanted = {name.upper() for name in AUTH_STORE_ENV_NAMES}
    return any(str(key).upper() in wanted for key in env)


def store_path(cwd: Path, raw: Mapping[str, str]) -> Path:
    """Resolve the token store with the same source precedence as Settings.

    Process environment wins over ``.env``; a present-but-blank value means
    "default". Only when neither layer mentions an auth-store key do we fall
    back to the pre-merged *raw* mapping used by legacy callers and tests.
    """
    dotenv = _read_dotenv(cwd / ".env")
    if _has_auth_store_key(dotenv) or _has_auth_store_key(os.environ):
        resolved = resolve_auth_store_path_layers(dotenv, os.environ)
    else:
        resolved = resolve_auth_store_path(raw)
    return resolved if resolved.is_absolute() else cwd / resolved


def _load_store_status(store: TokenStore) -> dict[str, dict[str, object]]:
    try:
        return store.status()
    except (AuthStoreError, OSError):
        return {}


def provider_statuses(
    cwd: Path,
    raw: dict[str, str],
    env_file: dict[str, str] | None = None,
) -> list[ProviderStatus]:
    """Return per-provider status for the four supported upstreams.

    With *env_file*, *raw* is the process environment and the two sources are
    merged for the token store; GigaChat credentials keep their source
    priority. Without it, *raw* is already merged.
    """
    merged = {**env_file, **raw} if env_file is not None else raw
    store = TokenStore(store_path(cwd, merged))
    status = _load_store_status(store)
    result: list[ProviderStatus] = []
    for name in ALL_PROVIDERS:
        label = PROVIDER_LABELS[name]
        if name == "giga":
            configured = giga_configured(raw, env_file)
            detail = (
                "учётные данные GigaChat заданы в .env"
                if configured
                else "нет креденшелов GigaChat (настраивается вручную в .env)"
            )
            result.append(ProviderStatus(name, label, configured, detail))
            continue
        state = status.get(name, {})
        configured = bool(state.get("configured")) and not bool(state.get("expired"))
        if state.get("configured") and state.get("expired"):
            detail = "токен истёк — нужен повторный вход"
        elif configured:
            length = state.get("token_length", 0)
            detail = f"токен есть ({length} символов)"
        else:
            detail = "токена нет — нужен вход в браузере"
        result.append(ProviderStatus(name, label, configured, detail))
    return result


def configured_providers(
    cwd: Path,
    raw: dict[str, str],
    env_file: dict[str, str] | None = None,
) -> list[str]:
    return [item.name for item in provider_statuses(cwd, raw, env_file) if item.configured]


def run_auth_login(provider: str, *, store: Path | None = None) -> int:
    """Delegate a browser login to ``freeproxy-auth`` and return its exit code.

    The auth CLI opens a normal browser and waits for the user to confirm; the
    wizard never bypasses captcha or automation checks. Any ``SystemExit`` the
    CLI raises is normalised into an integer status code.
    """
    if provider not in AUTH_PROVIDERS:
        raise ValueError(f"provider {provider!r} does not support browser login")
    # ``--store`` is a global option, so it must precede the ``login`` subcommand.
    argv: list[str] = []
    if store is not None:
        argv.extend(["--store", str(store)])
    argv.extend(["login", provider])
    try:
        auth_cli.main(argv)
    except SystemExit as exc:  # the CLI ends via SystemExit
        code = exc.code
        if isinstance(code, int):
            return code
        return 0 if code is None else 1
    return 0


def giga_hint() -> str:
    return GIGA_HINT
