"""Stage 2: подготовка конфигурации (`.env`).

Never reinvents key handling: ``ensure_env`` from :mod:`freeproxy.up` already
creates ``.env`` from ``.env.example`` (or a safe fallback), generates strong
random client/admin keys with :mod:`secrets`, writes the file atomically with
mode ``0600`` and backs up any existing ``.env`` before overwriting.

This module only adds the wizard-friendly inspection helpers: whether ``.env``
exists, whether it holds a real (non-placeholder) client key, and a redacted
summary that never contains a secret value.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..config import env_flag, env_value, is_placeholder_key, resolve_giga_env
from ..up import EnvPlan, ensure_env, parse_port


@dataclass(frozen=True)
class EnvState:
    """Redacted snapshot of ``.env`` for the wizard UI."""

    path: Path
    exists: bool
    has_client_key: bool
    client_key_length: int
    has_admin_key: bool
    host: str
    port: int
    giga_configured: bool
    allow_anonymous: bool = False
    admin_key_placeholder: bool = False

    def summary(self) -> str:
        if self.has_client_key:
            key_state = f"клиентский ключ задан ({self.client_key_length} символов)"
        elif self.allow_anonymous:
            key_state = "анонимный режим (FP_ALLOW_ANONYMOUS=true, ключ не требуется)"
        else:
            key_state = "клиентский ключ НЕ задан"
        if self.admin_key_placeholder:
            admin_state = "admin-ключ — публичная заглушка"
        else:
            admin_state = "admin-ключ задан" if self.has_admin_key else "admin-ключ не задан"
        giga_state = "GigaChat настроен" if self.giga_configured else "GigaChat не настроен"
        return (
            f"{self.path.name}: {key_state}, {admin_state}; "
            f"шлюз {self.host}:{self.port}; {giga_state}."
        )


def _first_key(values: dict[str, str]) -> str:
    for item in (env_value(values, "FP_API_KEYS") or "").split(","):
        key = item.strip()
        if key and not is_placeholder_key(key):
            return key
    return ""


def giga_configured(values: dict[str, str], env_file: dict[str, str] | None = None) -> bool:
    """True when canonical GIGA_* or an FP_GIGA_* alias configures GigaChat."""
    auth_key = resolve_giga_env(values, "GIGA_AUTH_KEY", env_file) or ""
    client_id = resolve_giga_env(values, "GIGA_CLIENT_ID", env_file) or ""
    client_secret = resolve_giga_env(values, "GIGA_CLIENT_SECRET", env_file) or ""
    return bool(auth_key) or bool(client_id and client_secret)


def _host_port(values: dict[str, str]) -> tuple[str, int]:
    host = (env_value(values, "FP_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    try:
        port = parse_port(env_value(values, "FP_PORT"))
    except ValueError:
        # Inspection is display-only; stage 5 rejects the invalid value before
        # probing or spawning, so do not crash the recovery menu here.
        port = 8080
    return host, port


def inspect_env(
    cwd: Path,
    values: dict[str, str],
    env_file: dict[str, str] | None = None,
) -> EnvState:
    """Build a redacted :class:`EnvState`.

    With *env_file*, *values* is the process environment and the two sources
    are merged for ordinary settings; GigaChat values keep their source
    priority instead of being read from the merged dict. Without it, *values*
    is already merged, matching the original one-argument API.
    """
    path = cwd / ".env"
    merged = {**env_file, **values} if env_file is not None else values
    key = _first_key(merged)
    host, port = _host_port(merged)
    admin = (env_value(merged, "FP_ADMIN_API_KEY") or "").strip()
    admin_placeholder = bool(admin) and is_placeholder_key(admin)
    return EnvState(
        path=path,
        exists=path.is_file(),
        has_client_key=bool(key),
        client_key_length=len(key),
        has_admin_key=bool(admin) and not admin_placeholder,
        host=host,
        port=port,
        giga_configured=giga_configured(values, env_file),
        allow_anonymous=env_flag(merged, "FP_ALLOW_ANONYMOUS"),
        admin_key_placeholder=admin_placeholder,
    )


def ensure_environment(
    cwd: Path,
    *,
    port: int | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> EnvPlan:
    """Create or keep ``.env`` via the shared, secret-safe ``up.ensure_env``."""
    return ensure_env(cwd, port=port, force_env=force, dry_run=dry_run)
