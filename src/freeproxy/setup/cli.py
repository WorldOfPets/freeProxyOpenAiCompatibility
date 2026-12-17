from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from pathlib import Path

import httpx

from ..cli_io import make_output_robust
from ..http_safety import InsecureHTTPError, check_http_key_safety
from ..opencode import normalise_base_url
from .agents import AGENTS, AGENTS_BY_NAME, AgentSpec
from .agents.base import ApplyResult, SetupContext
from .verify import VerifyResult, verify_gateway

DEFAULT_BASE_URL = "http://127.0.0.1:8080/v1"
DEFAULT_API_KEY_ENV = "FREEPROXY_API_KEY"
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _base_url_argument(value: str) -> str:
    """Reuse the launcher's normaliser so both commands accept the same URLs."""
    try:
        return normalise_base_url(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _api_key_env_argument(value: str) -> str:
    if _ENV_NAME_RE.fullmatch(value) is None:
        raise argparse.ArgumentTypeError(
            "invalid environment variable name; "
            "use letters, digits and underscores, not starting with a digit"
        )
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="freeproxy-setup",
        description=(
            "Configure AI agents to use a running FreeProxyAPI gateway. API keys are "
            "referenced through environment variables and are never written to disk."
        ),
    )
    parser.add_argument(
        "--agent",
        action="append",
        choices=[*AGENTS_BY_NAME, "all"],
        help="Agent to configure; repeatable, or use 'all'.",
    )
    parser.add_argument(
        "--base-url",
        type=_base_url_argument,
        default=DEFAULT_BASE_URL,
        help=(
            "OpenAI-compatible base URL; /v1 is appended when the path is empty or / "
            f"(default: {DEFAULT_BASE_URL})."
        ),
    )
    parser.add_argument(
        "--api-key-env",
        type=_api_key_env_argument,
        default=DEFAULT_API_KEY_ENV,
        help=(
            "Environment variable holding the client API key; letters, digits and "
            f"underscores (default: {DEFAULT_API_KEY_ENV})."
        ),
    )
    parser.add_argument(
        "--path",
        type=Path,
        help="Override the target path (only with a single file-writing agent).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would change without writing files.",
    )
    parser.add_argument(
        "--print",
        dest="print_only",
        action="store_true",
        help="Print the generated configuration without writing files.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Back up and replace existing configuration instead of refusing.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Apply changes without an interactive confirmation.",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip gateway verification.",
    )
    parser.add_argument(
        "--allow-insecure-http",
        action="store_true",
        help=(
            "allow configuring an agent to send the API key over plaintext HTTP "
            "to a non-loopback host"
        ),
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List supported agents and their support level.",
    )
    return parser


def _select(names: Sequence[str]) -> list[AgentSpec]:
    selected: list[str] = []
    for name in names:
        if name == "all":
            selected.extend(agent.name for agent in AGENTS)
        else:
            selected.append(name)
    return [AGENTS_BY_NAME[name] for name in dict.fromkeys(selected)]


def _print_list() -> None:
    width = max(len(agent.name) for agent in AGENTS)
    print("Supported agents:")
    for agent in AGENTS:
        print(f"  {agent.name:<{width}}  {agent.support:<12}  {agent.display_name}")


def _print_verification(result: VerifyResult, base_url: str) -> None:
    if result.skipped:
        print(f"warning: {result.message}")
    elif result.ok:
        print(f"Gateway OK: {base_url} ({result.message})")
    else:
        print(f"warning: gateway verification failed: {result.message}")


def _print_result(agent: AgentSpec, result: ApplyResult) -> None:
    print(f"\n[{agent.name}] {agent.display_name} ({agent.support})")
    if result.path is not None:
        print(f"  path: {result.path}")
    print(f"  action: {result.action}")
    if result.backup is not None:
        print(f"  backup: {result.backup}")
    if result.error:
        print(f"  error: {result.error}")
    if result.message:
        print(f"  note: {result.message}")
    for warning in result.warnings:
        print(f"  warning: {warning}")
    if result.content:
        print()
        print(result.content)
    for step in result.next_steps:
        print(f"  next: {step}")


def _confirm(selected: Sequence[AgentSpec]) -> bool:
    names = ", ".join(agent.name for agent in selected)
    print(f"About to configure: {names}")
    try:
        answer = input("Proceed? [y/N] ").strip().lower()
    except EOFError:
        return False
    return answer in {"y", "yes"}


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
) -> int:
    make_output_robust()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list:
        _print_list()
        return 0
    if not args.agent:
        parser.error("--agent is required (or use --list)")

    selected = _select(args.agent)
    if args.path is not None:
        if len(selected) != 1:
            parser.error("--path requires exactly one --agent")
        if selected[0].support != "auto":
            parser.error(f"--path is not supported for the '{selected[0].name}' agent")

    base_url = args.base_url
    warning: str | None = None
    try:
        # The generated agent config makes the agent send its key later, so an
        # HTTP base URL is gated even when verification is skipped or the env
        # var is not set in this process yet.
        warning = check_http_key_safety(
            base_url,
            has_secret=True,
            allow_insecure_http=args.allow_insecure_http,
        )
    except InsecureHTTPError as exc:
        parser.error(str(exc))
    if warning:
        print(warning, file=sys.stderr)
    ctx = SetupContext(
        base_url=base_url,
        api_key_env=args.api_key_env,
        path_override=args.path,
        force=args.force,
        dry_run=args.dry_run,
        print_only=args.print_only,
    )

    if not args.no_verify:
        _print_verification(
            verify_gateway(base_url, args.api_key_env, transport=transport), base_url
        )

    if (
        not ctx.dry_run
        and not ctx.print_only
        and not args.yes
        and sys.stdin.isatty()
        and not _confirm(selected)
    ):
        print("Cancelled.")
        return 0

    results: list[ApplyResult] = []
    for agent in selected:
        try:
            result = agent.apply(ctx)
        except OSError as exc:
            result = ApplyResult(agent=agent.name, action="error", error=str(exc))
        results.append(result)
        _print_result(agent, result)

    failed = any(result.action in {"refused", "error"} for result in results)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
