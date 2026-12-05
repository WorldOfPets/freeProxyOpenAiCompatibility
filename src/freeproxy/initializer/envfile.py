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

from ..config import is_placeholder_key, resolve_giga_env
from ..up import EnvPlan, ensure_env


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

    def summary(self) -> str:
        if self.has_client_key:
            key_state = f"клиентский ключ задан ({self.client_key_length} символов)"
        elif self.allow_anonymous:
            key_state = "анонимный режим (FP_ALLOW_ANONYMOUS=true, ключ не требуется)"
        else:
            key_state = "клиентский ключ НЕ задан"
        admin_state = "admin-ключ задан" if self.has_admin_key else "admin-ключ не задан"
        giga_state = "GigaChat настроен" if self.giga_configured else "GigaChat не настроен"
        return (
            f"{self.path.name}: {key_state}, {admin_state}; "
            f"шлюз {self.host}:{self.port}; {giga_state}."
        )


def _first_key(values: dict[str, str]) -> str:
    for item in (values.get("FP_API_KEYS") or "").split(","):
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


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "t", "yes", "y", "on"}


def _host_port(values: dict[str, str]) -> tuple[str, int]:
    host = (values.get("FP_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    try:
        port = int((values.get("FP_PORT") or "8080").strip())
    except ValueError:
        port = 8080
    if not 1 <= port <= 65535:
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
    return EnvState(
        path=path,
        exists=path.is_file(),
        has_client_key=bool(key),
        client_key_length=len(key),
        has_admin_key=bool((merged.get("FP_ADMIN_API_KEY") or "").strip()),
        host=host,
        port=port,
        giga_configured=giga_configured(values, env_file),
        allow_anonymous=_flag(merged.get("FP_ALLOW_ANONYMOUS")),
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
