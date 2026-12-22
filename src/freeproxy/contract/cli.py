"""``freeproxy-ctl``: one JSON object on stdout for desktop clients."""

from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Sequence
from typing import Any, NoReturn

from .. import check, opencode, up
from ..auth.paths import AuthPaths
from ..cli_io import make_output_robust
from ..status import base_url_argument as _origin_argument
from ..verification.browser import VERIFICATION_PROVIDERS
from . import commands, lifecycle
from .envelope import (
    EXIT_ERROR,
    EXIT_INTERRUPTED,
    EXIT_OK,
    EXIT_USAGE,
    ContractError,
    error,
    render,
    secret_values,
    success,
)

_NESTED = {"auth", "verify", "opencode"}


class UsageError(Exception):
    """Argument parsing failed; rendered as a usage error envelope."""


class HelpRequested(Exception):
    """``--help`` was requested; rendered as a JSON success envelope."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


class ContractArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that raises instead of writing argparse errors/help."""

    def __init__(self, *args: Any, json_help: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.json_help = json_help

    def error(self, message: str) -> NoReturn:
        raise UsageError(message)

    def print_help(self, file: Any = None) -> None:
        if self.json_help:
            raise HelpRequested(self.format_help())
        super().print_help(file)


def _timeout_argument(value: str) -> float:
    try:
        timeout = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("timeout must be a number of seconds") from None
    if not math.isfinite(timeout):
        raise argparse.ArgumentTypeError("timeout must be a finite number")
    if timeout <= 0:
        raise argparse.ArgumentTypeError("timeout must be greater than zero")
    return timeout


def _lines_argument(value: str) -> int:
    try:
        lines = int(value, 10)
    except ValueError:
        raise argparse.ArgumentTypeError("lines must be an integer") from None
    if not 1 <= lines <= commands.MAX_LOG_LINES:
        raise argparse.ArgumentTypeError(f"lines must be between 1 and {commands.MAX_LOG_LINES}")
    return lines


def _opencode_url_argument(value: str) -> str:
    try:
        return opencode.normalise_base_url(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def build_parser(json_help: bool = False) -> argparse.ArgumentParser:
    if json_help:

        class _JsonHelpParser(ContractArgumentParser):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                kwargs["json_help"] = True
                super().__init__(*args, **kwargs)

        parser_class: type[argparse.ArgumentParser] = _JsonHelpParser
    else:
        parser_class = ContractArgumentParser
    parser = parser_class(
        prog="freeproxy-ctl",
        description="Machine-readable JSON contract for FreeProxyAPI desktop clients.",
    )
    sub = parser.add_subparsers(dest="command", required=True, parser_class=parser_class)

    status_parser = sub.add_parser("status", help="gateway and local configuration status")
    status_parser.add_argument("--no-network", action="store_true")
    status_parser.add_argument("--allow-insecure-http", action="store_true")

    for name in ("start", "restart"):
        lifecycle_parser = sub.add_parser(name, help=f"{name} the background gateway")
        lifecycle_parser.add_argument(
            "--timeout",
            type=_timeout_argument,
            default=up.DEFAULT_TIMEOUT,
            help="seconds to wait for /health after starting",
        )
        lifecycle_parser.add_argument("--allow-insecure-http", action="store_true")
        lifecycle_parser.add_argument(
            "--lock-timeout",
            type=_timeout_argument,
            help="seconds to wait for the gateway lifecycle lock",
        )

    stop_parser = sub.add_parser("stop", help="stop the background gateway")
    stop_parser.add_argument(
        "--lock-timeout",
        type=_timeout_argument,
        help="seconds to wait for the gateway lifecycle lock",
    )

    doctor_parser = sub.add_parser("doctor", help="read-only diagnostics")
    doctor_parser.add_argument("--no-network", action="store_true")
    doctor_parser.add_argument("--allow-insecure-http", action="store_true")

    check_parser = sub.add_parser("check", help="smoke-check a running gateway")
    check_parser.add_argument("--base-url", type=_origin_argument)
    check_parser.add_argument("--model", default=check.DEFAULT_MODEL)
    check_parser.add_argument(
        "--timeout",
        type=_timeout_argument,
        default=check.PROBE_TIMEOUT_SECONDS,
    )
    check_parser.add_argument("--no-chat", action="store_true")
    check_parser.add_argument("--allow-insecure-http", action="store_true")

    models_parser = sub.add_parser("models", help="configured and advertised models")
    models_parser.add_argument("--no-network", action="store_true")
    models_parser.add_argument("--provider", metavar="ID")
    models_parser.add_argument("--allow-insecure-http", action="store_true")

    logs_parser = sub.add_parser("logs", help="redacted, bounded log tail")
    logs_parser.add_argument(
        "-n",
        "--lines",
        type=_lines_argument,
        default=commands.DEFAULT_LOG_LINES,
    )

    auth_parser = sub.add_parser("auth", help="provider authorization")
    auth_sub = auth_parser.add_subparsers(
        dest="auth_command", required=True, parser_class=parser_class
    )
    auth_sub.add_parser("status", help="show auth store status")
    auth_login = auth_sub.add_parser("login", help="authorize a browser provider")
    auth_login.add_argument("provider", choices=(*AuthPaths.providers(), "all"))

    verify_parser = sub.add_parser("verify", help="human verification sessions")
    verify_sub = verify_parser.add_subparsers(
        dest="verify_command", required=True, parser_class=parser_class
    )
    verify_list = verify_sub.add_parser("list", help="list verification sessions")
    verify_list.add_argument("--provider", choices=VERIFICATION_PROVIDERS)
    verify_list.add_argument("--base-url", type=_origin_argument)
    verify_list.add_argument("--allow-insecure-http", action="store_true")

    opencode_parser = sub.add_parser("opencode", help="OpenCode integration")
    opencode_sub = opencode_parser.add_subparsers(
        dest="opencode_command", required=True, parser_class=parser_class
    )
    opencode_sub.add_parser("status", help="show OpenCode config/plugin status")
    opencode_configure = opencode_sub.add_parser(
        "configure", help="write opencode.jsonc and the sticky-chat plugin"
    )
    opencode_configure.add_argument("--force", action="store_true")
    opencode_plan = opencode_sub.add_parser(
        "launch-plan", help="print the launch command and env var names"
    )
    opencode_plan.add_argument("--base-url", type=_opencode_url_argument)
    opencode_plan.add_argument("--model")
    opencode_plan.add_argument("--allow-insecure-http", action="store_true")
    opencode_plan.add_argument(
        "--no-standalone",
        action="store_true",
        help="do not pass --standalone to OpenCode",
    )

    sub.add_parser("init", help="non-interactive first-run .env/config bootstrap")
    return parser


def _command_label(argv: Sequence[str]) -> str:
    if not argv:
        return "freeproxy-ctl"
    first = argv[0]
    if first.startswith("-"):
        return "freeproxy-ctl"
    if first in _NESTED and len(argv) > 1 and not argv[1].startswith("-"):
        following = argv[1]
        if first == "verify" and following == "list":
            return "verify list"
        return f"{first} {following}"
    return first[:80]


def _canonical_command(args: argparse.Namespace) -> str:
    command = str(args.command)
    if command == "auth":
        return f"auth {args.auth_command}"
    if command == "verify":
        return f"verify {args.verify_command}"
    if command == "opencode":
        return f"opencode {args.opencode_command}"
    return command


def _dispatch(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    command = str(args.command)
    if command == "status":
        return commands.status_command(args)
    if command == "doctor":
        return commands.doctor_command(args)
    if command == "check":
        return commands.check_command(args)
    if command == "models":
        return commands.models_command(args)
    if command == "logs":
        return commands.logs_command(args)
    if command == "auth":
        if args.auth_command == "status":
            return commands.auth_status_command(args)
        return commands.auth_login_command(args)
    if command == "verify":
        return commands.verify_list_command(args)
    if command == "opencode":
        if args.opencode_command == "status":
            return commands.opencode_status_command(args)
        if args.opencode_command == "configure":
            return commands.opencode_configure_command(args)
        return commands.opencode_launch_plan_command(args)
    if command == "start":
        return lifecycle.start_command(args)
    if command == "stop":
        return lifecycle.stop_command(args)
    if command == "restart":
        return lifecycle.restart_command(args)
    if command == "init":
        return lifecycle.init_command(args)
    raise ContractError("usage_error", f"unknown command: {command}", exit_code=EXIT_USAGE)


def main(argv: Sequence[str] | None = None) -> int:
    make_output_robust()
    args_list = list(sys.argv[1:] if argv is None else argv)
    command = _command_label(args_list)
    secrets = secret_values()
    try:
        parser = build_parser(json_help=True)
        try:
            args = parser.parse_args(args_list)
        except HelpRequested as exc:
            envelope = success("help", {"usage": exc.text.rstrip("\n")}, [])
            try:
                output = render(envelope, secrets=secrets)
            except Exception:  # noqa: BLE001 - help must still serialize safely
                output = (
                    '{"schema_version":1,"ok":true,"command":"help",'
                    '"data":{"usage":"freeproxy-ctl"},"warnings":[]}\n'
                )
            sys.stdout.write(output)
            sys.stdout.flush()
            return EXIT_OK
        except UsageError as exc:
            raise ContractError("usage_error", str(exc), exit_code=EXIT_USAGE) from None
        command = _canonical_command(args)
        data, warnings = _dispatch(args)
        envelope = success(command, data, warnings)
        exit_code = EXIT_OK
    except SystemExit:
        raise
    except ContractError as exc:
        envelope = error(
            command,
            code=exc.code,
            message=exc.message,
            hint=exc.hint,
            details=exc.details,
        )
        exit_code = exc.exit_code
    except KeyboardInterrupt:
        envelope = error(command, code="interrupted", message="interrupted")
        exit_code = EXIT_INTERRUPTED
    except Exception as exc:  # noqa: BLE001 - no traceback or secret leak in the contract
        envelope = error(
            command,
            code="internal_error",
            message=f"{type(exc).__name__}: {exc}"[:500],
        )
        exit_code = EXIT_ERROR
    try:
        output = render(envelope, secrets=secrets)
    except Exception as exc:  # noqa: BLE001 - serialization failure still yields JSON
        exit_code = EXIT_ERROR
        fallback = error(
            command,
            code="internal_error",
            message=f"cannot serialize response ({type(exc).__name__})",
        )
        try:
            output = render(fallback, secrets=secrets)
        except Exception:  # noqa: BLE001 - last line of defense
            output = (
                '{"schema_version":1,"ok":false,"command":"freeproxy-ctl",'
                '"error":{"code":"internal_error","message":"cannot serialize response",'
                '"hint":null,"details":{}}}\n'
            )
    sys.stdout.write(output)
    sys.stdout.flush()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
