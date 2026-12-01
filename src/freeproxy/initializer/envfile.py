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

from ..doctor import PLACEHOLDER_PREFIXES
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

    def summary(self) -> str:
        key_state = (
            f"клиентский ключ задан ({self.client_key_length} символов)"
            if self.has_client_key
            else "клиентский ключ НЕ задан"
        )
        admin_state = "admin-ключ задан" if self.has_admin_key else "admin-ключ не задан"
        giga_state = "GigaChat настроен" if self.giga_configured else "GigaChat не настроен"
        return (
            f"{self.path.name}: {key_state}, {admin_state}; "
            f"шлюз {self.host}:{self.port}; {giga_state}."
        )


def _is_placeholder(value: str) -> bool:
    lowered = value.strip().lower()
    return any(lowered.startswith(prefix) for prefix in PLACEHOLDER_PREFIXES)


def _first_key(values: dict[str, str]) -> str:
    for item in (values.get("FP_API_KEYS") or "").split(","):
        key = item.strip()
        if key and not _is_placeholder(key):
            return key
    return ""


def _giga_configured(values: dict[str, str]) -> bool:
    auth_key = (values.get("GIGA_AUTH_KEY") or "").strip()
    client_id = (values.get("GIGA_CLIENT_ID") or "").strip()
    client_secret = (values.get("GIGA_CLIENT_SECRET") or "").strip()
    return bool(auth_key) or bool(client_id and client_secret)


def _host_port(values: dict[str, str]) -> tuple[str, int]:
    host = (values.get("FP_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    try:
        port = int((values.get("FP_PORT") or "8080").strip())
    except ValueError:
        port = 8080
    if not 1 <= port <= 65535:
        port = 8080
    return host, port


def inspect_env(cwd: Path, values: dict[str, str]) -> EnvState:
    """Build a redacted :class:`EnvState` from parsed ``.env`` values."""
    path = cwd / ".env"
    key = _first_key(values)
    host, port = _host_port(values)
    return EnvState(
        path=path,
        exists=path.is_file(),
        has_client_key=bool(key),
        client_key_length=len(key),
        has_admin_key=bool((values.get("FP_ADMIN_API_KEY") or "").strip()),
        host=host,
        port=port,
        giga_configured=_giga_configured(values),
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
