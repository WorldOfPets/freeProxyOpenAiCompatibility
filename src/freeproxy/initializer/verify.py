"""Stage 6: проверка реальной работоспособности.

Thin wrapper around :func:`freeproxy.check.run_checks`, which already probes
``/health``, ``/readyz``, ``/v1/models`` and sends one real chat request. The
wizard reuses its :class:`freeproxy.check.CheckReport` untouched so the final
verdict matches what ``freeproxy-check`` would print. Keys are never echoed:
the report only carries HTTP status codes and short messages.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import httpx

from ..check import CheckReport, run_checks
from ..status import _client_key, _load_settings


@dataclass
class VerifyOutcome:
    report: CheckReport

    @property
    def ok(self) -> bool:
        return self.report.ok

    def failed_checks(self) -> list[str]:
        return [check.name for check in self.report.checks if not check.ok]


def _resolve_key(cwd: Path, raw: dict[str, str]) -> str:
    env_file = cwd / ".env"
    settings, _ = _load_settings(env_file if env_file.is_file() else None)
    return _client_key(settings, raw)


def verify_gateway(
    cwd: Path,
    raw: dict[str, str],
    origin: str,
    *,
    model: str = "auto",
    include_chat: bool = True,
    transport: httpx.BaseTransport | None = None,
) -> VerifyOutcome:
    """Run the end-to-end smoke check against *origin*."""
    api_key = _resolve_key(cwd, raw)
    report = run_checks(
        origin,
        api_key,
        model=model,
        include_chat=include_chat,
        transport=transport,
    )
    return VerifyOutcome(report)
