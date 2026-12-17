"""Stage 1: первичная проверка окружения.

The wizard reuses :func:`freeproxy.doctor.run_checks` for the bulk of the
diagnostics (env, settings, auth store, providers, gateway) and adds the few
installation-level checks a first-time user needs before anything else runs:
Python version, importable dependencies, writable directories and which AI
clients are already present.

Results use the same :class:`freeproxy.doctor.Finding` shape as the doctor so
the two commands can never disagree about a check. No secret is ever echoed.
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from ..doctor import ERROR, OK, WARN, Finding, run_checks, summarize
from ..setup.agents import AGENTS
from ..setup.agents.base import SetupContext

MIN_PYTHON = (3, 12)
REQUIRED_MODULES = (
    "fastapi",
    "httpx",
    "pydantic",
    "pydantic_settings",
    "dotenv",
    "uvicorn",
)
SUGGESTED_MODULES = ("playwright",)

# Directories a healthy project needs to be able to write to.
WRITABLE_DIRS = ("secrets", "config")


@dataclass
class PreflightReport:
    """Ordered findings from the preflight pass."""

    findings: list[Finding] = field(default_factory=list)

    @property
    def errors(self) -> list[Finding]:
        return [item for item in self.findings if item.level == ERROR]

    @property
    def warnings(self) -> list[Finding]:
        return [item for item in self.findings if item.level == WARN]

    @property
    def ok(self) -> bool:
        return not self.errors

    def counts(self) -> dict[str, int]:
        return summarize(self.findings)


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def check_python() -> Finding:
    current = sys.version_info[:2]
    text = f"{current[0]}.{current[1]}"
    if current >= MIN_PYTHON:
        return Finding(OK, "python", f"Python {text} — версия подходит.")
    return Finding(
        ERROR,
        "python",
        f"Python {text} слишком старый; требуется {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+.",
        "Установите Python 3.12+ и перезапустите мастер.",
    )


def check_dependencies() -> list[Finding]:
    findings: list[Finding] = []
    missing = [name for name in REQUIRED_MODULES if not _module_available(name)]
    if missing:
        findings.append(
            Finding(
                ERROR,
                "dependencies",
                "Не хватает обязательных пакетов: " + ", ".join(missing) + ".",
                "Выполните `uv sync` и перезапустите мастер.",
            )
        )
    else:
        findings.append(Finding(OK, "dependencies", "Обязательные зависимости установлены."))
    optional_missing = [name for name in SUGGESTED_MODULES if not _module_available(name)]
    if optional_missing:
        findings.append(
            Finding(
                WARN,
                "dependencies",
                "Не установлен пакет playwright (нужен для Qwen и входа в браузере).",
                "Выполните `uv sync` и `uv run playwright install chromium`.",
            )
        )
    return findings


def _writable(directory: Path) -> bool:
    """Return True when *directory* exists and a temp file can be created."""
    if not directory.is_dir():
        return False
    try:
        fd, name = tempfile.mkstemp(prefix=".fp-write-", dir=directory)
    except OSError:
        return False
    try:
        os.close(fd)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(name)
    return True


def check_write_access(cwd: Path, *, probe_writes: bool = True) -> list[Finding]:
    findings: list[Finding] = []
    targets = [cwd, *(cwd / name for name in WRITABLE_DIRS)]
    for target in targets:
        if not target.is_dir():
            # A missing secrets/ or config/ is created on demand later; only a
            # missing project root is an error.
            if target == cwd:
                findings.append(
                    Finding(
                        ERROR,
                        "write",
                        f"Рабочий каталог не найден: {target}.",
                        "Запустите мастер из корня проекта FreeProxyAPI.",
                    )
                )
            else:
                findings.append(
                    Finding(
                        OK,
                        "write",
                        f"Каталог {target.name}/ будет создан при необходимости.",
                    )
                )
            continue
        if probe_writes:
            writable = _writable(target)
            ok_message = f"Запись в {target} разрешена."
        elif os.name == "nt":
            # Windows os.access only checks the read-only attribute and
            # ignores ACLs, so it can report a directory writable when writes
            # are denied. `--check`/`--dry-run` promise not to create files, so
            # report the check as unverified instead of a false OK.
            findings.append(
                Finding(
                    WARN,
                    "write",
                    f"Права на запись в {target} не проверены: "
                    "режим --check/--dry-run не создаёт файлов.",
                    "Запустите `uv run freeproxy-init` без --check и --dry-run "
                    "или проверьте доступ к каталогу вручную.",
                )
            )
            continue
        else:
            # `--check` promises not to touch the project: ask the OS instead
            # of creating and removing a probe file.
            writable = os.access(target, os.W_OK)
            ok_message = f"Запись в {target} разрешена (без создания файлов)."
        if writable:
            findings.append(Finding(OK, "write", ok_message))
        else:
            findings.append(
                Finding(
                    ERROR,
                    "write",
                    f"Нет прав на запись в {target}.",
                    "Проверьте права каталога (запустите от владельца проекта).",
                )
            )
    return findings


def check_ai_clients(cwd: Path) -> list[Finding]:
    """Гuess which supported AI clients are already configured.

    Uses each agent's own ``target_path`` so this stays in sync with
    ``freeproxy-setup``. Reports presence only, never file contents.
    """
    ctx = SetupContext(base_url="http://127.0.0.1:8080/v1", api_key_env="FREEPROXY_API_KEY")
    detected: list[str] = []
    for agent in AGENTS:
        try:
            path = agent.target_path(ctx)
        except (OSError, ValueError):
            path = None
        if path is not None and Path(path).exists():
            detected.append(agent.name)
    if detected:
        return [
            Finding(
                OK,
                "ai-clients",
                "Найдены настроенные AI-клиенты: " + ", ".join(sorted(detected)) + ".",
            )
        ]
    return [
        Finding(
            OK,
            "ai-clients",
            "Настроенных AI-клиентов не найдено (это нормально для первой установки).",
        )
    ]


def run_preflight(
    cwd: Path | None = None,
    *,
    include_network: bool = True,
    probe_writes: bool = True,
) -> PreflightReport:
    """Run the full stage-1 check set and return ordered findings."""
    base = (cwd if cwd is not None else Path.cwd()).resolve()

    findings: list[Finding] = []
    findings.append(check_python())
    findings.extend(check_dependencies())
    findings.extend(check_write_access(base, probe_writes=probe_writes))
    findings.extend(run_checks(include_network=include_network, cwd=base))
    findings.extend(check_ai_clients(base))
    return PreflightReport(findings)
