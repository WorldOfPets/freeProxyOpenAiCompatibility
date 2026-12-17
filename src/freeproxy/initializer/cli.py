"""Command-line entry point for ``freeproxy-init`` (Smart Setup).

Modes:
* ``freeproxy-init``            - интерактивный мастер (первый запуск или меню);
* ``freeproxy-init --check``    - только проверка, без изменений;
* ``freeproxy-init --dry-run``  - показать план и ничего не менять;
* ``freeproxy-init --help``     - справка.

The command never prints secret values and never starts a second gateway.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence

import httpx

from .. import __version__
from ..cli_io import make_output_robust
from .errors import InitializerError, WizardCancelled
from .ui import Console
from .wizard import run_check, run_setup


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="freeproxy-init",
        description=(
            "FreeProxy Smart Setup — интерактивный мастер установки, настройки и "
            "восстановления FreeProxyAPI. Секреты не печатаются."
        ),
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="только проверить установку (ничего не менять, без запроса в чат)",
    )
    parser.add_argument(
        "--chat",
        action="store_true",
        help="с --check: дополнительно отправить реальный запрос в чат",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="показать план установки и ничего не менять (без записи файлов и процессов)",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="без интерактивных вопросов: используются безопасные значения по "
        "умолчанию; вход в браузере, настройка AI-клиентов и автоматический "
        "chat-запрос в мастере пропускаются; явный --check --chat важнее --yes",
    )
    parser.add_argument(
        "--allow-insecure-http",
        action="store_true",
        help="разрешить отправку API-ключа по plaintext HTTP на не-loopback хост",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="отключить цветной вывод",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"freeproxy-init {__version__}",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
) -> int:
    make_output_robust()
    parser = build_parser()
    args = parser.parse_args(argv)

    console = Console(color=False if args.no_color else None)

    try:
        if args.check:
            return run_check(
                console=console,
                transport=transport,
                include_chat=args.chat,
                allow_insecure_http=args.allow_insecure_http,
            )
        if args.chat:
            parser.error("--chat можно использовать только вместе с --check")
        return run_setup(
            console=console,
            assume_yes=args.yes,
            dry_run=args.dry_run,
            transport=transport,
            allow_insecure_http=args.allow_insecure_http,
        )
    except KeyboardInterrupt:
        console.line()
        console.warn("Прервано пользователем (Ctrl+C).")
        return 130
    except WizardCancelled as exc:
        console.warn(str(exc))
        return 130
    except InitializerError as exc:
        console.error(exc.message, exc.hint)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
