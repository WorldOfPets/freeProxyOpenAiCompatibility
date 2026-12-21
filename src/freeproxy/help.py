from __future__ import annotations

import argparse
import importlib
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .cli_io import (
    JsonErrorArgumentParser,
    emit_json_error,
    json_dumps,
    make_output_robust,
)

__all__ = ["COMMANDS", "Command", "build_parser", "main"]


@dataclass(frozen=True, slots=True)
class Command:
    """One console script exposed by the package."""

    name: str
    summary: str
    module: str | None = None
    builder: str = "build_parser"
    usage: str | None = None

    @property
    def resolved_usage(self) -> str:
        return self.usage or f"uv run {self.name}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "summary": self.summary,
            "usage": self.resolved_usage,
        }


# Keep in sync with [project.scripts] in pyproject.toml; tests enforce it.
COMMANDS: tuple[Command, ...] = (
    Command(
        "freeproxy",
        "Запустить OpenAI-совместимый шлюз (uvicorn).",
        module="freeproxy.main",
        usage="uv run freeproxy",
    ),
    Command(
        "freeproxy-auth",
        "Авторизовать провайдеров в браузере и сохранить токены.",
        module="freeproxy.auth.cli",
    ),
    Command(
        "freeproxy-verify",
        "Пройти captcha/WAF/вход вручную по сессии верификации.",
        module="freeproxy.verification.cli",
    ),
    Command(
        "freeproxy-setup",
        "Настроить AI-агентов на запущенный шлюз.",
        module="freeproxy.setup.cli",
    ),
    Command(
        "freeproxy-doctor",
        "Read-only диагностика установки.",
        module="freeproxy.doctor",
    ),
    Command(
        "freeproxy-status",
        "Статус шлюза и локальной конфигурации.",
        module="freeproxy.status",
    ),
    Command(
        "freeproxy-check",
        "Отправить smoke-запросы в запущенный шлюз.",
        module="freeproxy.check",
    ),
    Command(
        "freeproxy-models",
        "Показать модели, alias'ы и ответ /v1/models.",
        module="freeproxy.models",
    ),
    Command(
        "freeproxy-opencode",
        "Запустить OpenCode через шлюз.",
        module="freeproxy.opencode",
    ),
    Command(
        "freeproxy-ca",
        "Установить и проверить CA bundle для GigaChat.",
        module="freeproxy.ca",
    ),
    Command(
        "freeproxy-up",
        "Подготовить .env, диагностировать и запустить шлюз.",
        module="freeproxy.up",
    ),
    Command(
        "freeproxy-down",
        "Остановить шлюз, запущенный freeproxy-up.",
        module="freeproxy.down",
    ),
    Command(
        "freeproxy-logs",
        "Показать или отслеживать лог шлюза.",
        module="freeproxy.logs",
    ),
    Command(
        "freeproxy-demo",
        "Запустить демо-шлюз только на localhost.",
        module="freeproxy.demo",
    ),
    Command(
        "freeproxy-init",
        "Интерактивный мастер установки, настройки и восстановления.",
        module="freeproxy.initializer.cli",
    ),
    Command(
        "freeproxy-help",
        "Офлайн-справка по всем командам.",
        module="freeproxy.help",
    ),
    Command(
        "freeproxy-ctl",
        "Машинный JSON-контракт для desktop-приложения.",
        module="freeproxy.contract.cli",
    ),
)

COMMANDS_BY_NAME: dict[str, Command] = {command.name: command for command in COMMANDS}


def build_parser() -> argparse.ArgumentParser:
    parser = JsonErrorArgumentParser(
        prog="freeproxy-help",
        description=(
            "Offline reference for the FreeProxyAPI console scripts: list every command, "
            "show one command's options, or print the registry as JSON."
        ),
    )
    parser.add_argument(
        "command",
        nargs="?",
        metavar="COMMAND",
        help="show argparse help for one command instead of the full list",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="machine-readable output (registry, or one command with COMMAND)",
    )
    return parser


def _print_list() -> None:
    width = max(len(command.name) for command in COMMANDS)
    print("FreeProxyAPI commands:")
    for command in COMMANDS:
        print(f"  {command.name:<{width}}  {command.summary}")
    print()
    print("Usage: freeproxy-help <command> | freeproxy-help --json")


def _resolve(name: str) -> Command | None:
    command = COMMANDS_BY_NAME.get(name)
    if command is None and not name.startswith("freeproxy-"):
        command = COMMANDS_BY_NAME.get(f"freeproxy-{name}")
    return command


def _unknown(name: str, *, as_json: bool) -> int:
    if as_json:
        return emit_json_error(f"unknown command {name!r}", code=1)
    print(f"freeproxy-help: error: unknown command {name!r}", file=sys.stderr)
    print("Run 'freeproxy-help' to list the available commands.", file=sys.stderr)
    return 1


def _load_parser(command: Command) -> argparse.ArgumentParser | None:
    if command.module is None:
        return None
    try:
        module = importlib.import_module(command.module)
        builder = getattr(module, command.builder)
        parser = builder()
    except Exception as exc:  # report import errors without a traceback
        print(
            f"freeproxy-help: error: cannot load help for {command.name}: {exc}",
            file=sys.stderr,
        )
        return None
    if not isinstance(parser, argparse.ArgumentParser):
        print(
            f"freeproxy-help: error: {command.module}.{command.builder}() "
            "did not return an ArgumentParser",
            file=sys.stderr,
        )
        return None
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    make_output_robust()
    args = build_parser().parse_args(argv)

    if args.json:
        if args.command is None:
            payload = {"commands": [command.as_dict() for command in COMMANDS]}
            print(json_dumps(payload, indent=2))
            return 0
        command = _resolve(args.command)
        if command is None:
            return _unknown(args.command, as_json=True)
        print(json_dumps(command.as_dict(), indent=2))
        return 0

    if args.command is None:
        _print_list()
        return 0

    command = _resolve(args.command)
    if command is None:
        return _unknown(args.command, as_json=False)

    if command.module is None:
        print(f"{command.name}: {command.summary}")
        print(f"usage: {command.resolved_usage}")
        return 0

    parser = _load_parser(command)
    if parser is None:
        return 1
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
