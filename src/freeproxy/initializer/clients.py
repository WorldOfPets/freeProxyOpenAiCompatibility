"""Stage 4: настройка AI-клиента.

Delegates to the existing :mod:`freeproxy.setup` CLI so there is a single
implementation of agent configuration. The wizard never writes agent files
itself and never changes the chosen wire protocol: Codex 0.81+ keeps
``wire_api = "responses"`` (the reason the Responses API exists), older builds
keep ``wire_api = "chat"`` - exactly what ``freeproxy-setup`` decides.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import httpx

from ..setup import cli as setup_cli
from ..setup.agents import AGENTS, AGENTS_BY_NAME
from ..setup.agents.base import SetupContext

DEFAULT_API_KEY_ENV = "FREEPROXY_API_KEY"


@dataclass
class ClientInfo:
    """One supported AI client and whether its config already exists."""

    name: str
    display_name: str
    support: str
    config_path: Path | None

    @property
    def configured(self) -> bool:
        return self.config_path is not None and self.config_path.exists()


def client_choices() -> list[ClientInfo]:
    """Return every supported client with its resolved target path (read-only)."""
    ctx = SetupContext(base_url="http://127.0.0.1:8080/v1", api_key_env=DEFAULT_API_KEY_ENV)
    result: list[ClientInfo] = []
    for agent in AGENTS:
        try:
            path = agent.target_path(ctx)
        except (OSError, ValueError):
            path = None
        result.append(
            ClientInfo(
                name=agent.name,
                display_name=agent.display_name,
                support=agent.support,
                config_path=Path(path) if path is not None else None,
            )
        )
    return result


def is_known_client(name: str) -> bool:
    return name in AGENTS_BY_NAME


def configure_client(
    name: str,
    *,
    base_url: str,
    api_key_env: str = DEFAULT_API_KEY_ENV,
    dry_run: bool = False,
    yes: bool = True,
    force: bool = False,
    no_verify: bool = True,
    transport: httpx.BaseTransport | None = None,
) -> int:
    """Run ``freeproxy-setup --agent <name>`` and return its exit code.

    ``yes=True`` skips the CLI's own confirmation because the wizard already
    confirmed with the user. ``force=True`` backs up and updates an existing
    config (``freeproxy-setup`` refuses it otherwise). ``no_verify=True`` avoids
    a duplicate gateway probe (the wizard verifies the gateway in its own final
    stage).
    """
    if not is_known_client(name):
        raise ValueError(f"unknown AI client: {name!r}")
    argv = ["--agent", name, "--base-url", base_url, "--api-key-env", api_key_env]
    if dry_run:
        argv.append("--dry-run")
    if yes:
        argv.append("--yes")
    if force:
        argv.append("--force")
    if no_verify:
        argv.append("--no-verify")
    try:
        return setup_cli.main(argv, transport=transport)
    except SystemExit as exc:
        code = exc.code
        if isinstance(code, int):
            return code
        return 0 if code is None else 1
