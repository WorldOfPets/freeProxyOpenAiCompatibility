"""Режим восстановления: распознать установку и предложить меню.

When the wizard is run again on an existing installation it does not start from
scratch. :func:`detect_installation` summarises the current state (read-only) and
:func:`safe_repairs` applies only non-destructive fixes automatically. Anything
that could delete or rewrite tokens, certificates or user configuration is left
to an explicit menu action with confirmation - never auto-applied here.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from ..config import env_value, is_placeholder_key
from ..ports import parse_port
from .clients import client_choices
from .envfile import EnvState, inspect_env
from .launch import gateway_origin
from .providers import configured_providers, provider_statuses, store_path

# Menu entries shown in recovery mode: (key, label, description).
MENU_ITEMS: tuple[tuple[str, str, str], ...] = (
    ("check", "Проверить всё", "прогнать проверки окружения и сквозной smoke-тест"),
    ("fix", "Исправить безопасное", "права .env и прочие безопасные авто-починки"),
    ("provider", "Добавить провайдера", "войти в браузере для DeepSeek / Qwen / GLM"),
    ("client", "Настроить AI-клиент", "freeproxy-setup для Codex / OpenCode / и др."),
    ("models", "Показать модели", "список моделей и alias'ов"),
    ("api", "Проверить API", "health / readyz / models / chat (если провайдер готов)"),
    ("diagnostics", "Расширенная диагностика", "полный freeproxy-doctor"),
    ("quit", "Выход", "ничего не менять"),
)


@dataclass
class InstallationState:
    """Read-only summary of an existing installation."""

    env: EnvState
    providers: list[str]
    clients: list[str]
    gateway_healthy: bool
    auth_store_present: bool
    issues: list[str] = field(default_factory=list)

    @property
    def is_first_run(self) -> bool:
        return not self.env.exists or not self.env.has_client_key

    def summary_lines(self) -> list[str]:
        lines = [self.env.summary()]
        lines.append(
            "Авторизованные провайдеры: " + (", ".join(self.providers) if self.providers else "нет")
        )
        lines.append(
            "Настроенные AI-клиенты: " + (", ".join(self.clients) if self.clients else "нет")
        )
        lines.append(
            "Шлюз: " + ("отвечает /health" if self.gateway_healthy else "не запущен / не отвечает")
        )
        return lines


def _gateway_healthy(origin: str, *, include_network: bool) -> bool:
    if not include_network:
        return False
    client = httpx.Client(timeout=3.0, follow_redirects=False, trust_env=False)
    try:
        response = client.get(f"{origin}/health")
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, UnicodeError):
        return False
    finally:
        client.close()
    return 200 <= response.status_code < 300


def detect_installation(
    cwd: Path,
    raw: Mapping[str, str],
    *,
    include_network: bool = True,
    env_file: Mapping[str, str] | None = None,
) -> InstallationState:
    """Summarise the current installation without changing anything.

    With *env_file*, *raw* is the process environment and the two sources stay
    separate for GigaChat credentials; ordinary settings use the merge.
    """
    values = {**env_file, **raw} if env_file is not None else dict(raw)
    env_state = inspect_env(cwd, dict(raw), dict(env_file) if env_file is not None else None)
    providers = configured_providers(
        cwd, dict(raw), dict(env_file) if env_file is not None else None
    )
    clients = [client.name for client in client_choices() if client.configured]

    resolved_store = store_path(cwd, values)

    issues: list[str] = []
    if not env_state.has_client_key:
        issues.append("в .env нет клиентского ключа (FP_API_KEYS)")
    admin_value = (env_value(values, "FP_ADMIN_API_KEY") or "").strip()
    if admin_value and is_placeholder_key(admin_value):
        issues.append(
            "FP_ADMIN_API_KEY содержит публичную заглушку; `freeproxy-up --force-env` "
            "сгенерирует новый ключ и сохранит бэкап `.env`"
        )
    try:
        parse_port(env_value(values, "FP_PORT"))
    except ValueError:
        issues.append("FP_PORT должен быть целым числом 1..65535; исправьте .env до запуска шлюза")
    if not providers:
        issues.append("нет авторизованного провайдера")
    gateway_healthy = _gateway_healthy(gateway_origin(values), include_network=include_network)

    return InstallationState(
        env=env_state,
        providers=providers,
        clients=clients,
        gateway_healthy=gateway_healthy,
        auth_store_present=resolved_store.is_file(),
        issues=issues,
    )


def _loose_permissions(path: Path) -> bool:
    try:
        mode = os.stat(path).st_mode & 0o777
    except OSError:
        return False
    return bool(mode & 0o077)


def _tighten(path: Path) -> bool:
    try:
        os.chmod(path, 0o600)
    except OSError:
        return False
    return True


def safe_repairs(cwd: Path, raw: Mapping[str, str]) -> list[str]:
    """Apply non-destructive fixes and return human-readable descriptions.

    Only file permissions are touched. Tokens, certificates and configuration
    files are intentionally left alone: changing them requires an explicit,
    confirmed menu action.
    """
    done: list[str] = []
    env_path = cwd / ".env"
    if env_path.is_file() and _loose_permissions(env_path):
        if _tighten(env_path):
            done.append("права .env ужаты до 0600 (файл содержит ключи)")
        else:
            done.append("не удалось изменить права .env — проверьте вручную")
    if not done:
        done.append("безопасных автоматических исправлений не требуется")
    return done


def provider_overview(
    cwd: Path,
    raw: Mapping[str, str],
    env_file: Mapping[str, str] | None = None,
) -> list[tuple[str, str, bool, str]]:
    """Return (name, label, configured, detail) tuples for the UI."""
    return [
        (item.name, item.label, item.configured, item.detail)
        for item in provider_statuses(
            cwd, dict(raw), dict(env_file) if env_file is not None else None
        )
    ]
