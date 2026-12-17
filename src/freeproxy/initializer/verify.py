"""Stage 6: проверка реальной работоспособности.

Thin wrapper around :func:`freeproxy.check.run_checks`, which probes
``/health``, ``/readyz``, ``/v1/models`` and may send one real chat request.
Chat is skipped when it is an explicit ``--yes`` run or when ``/readyz`` is
not ready; the skipped check is not a failure. The wizard reuses the
:class:`freeproxy.check.CheckReport` shape, but automatic checks can report an
explicit ``SKIP`` for chat, so the verdict may differ from a default
``freeproxy-check`` run. Keys are never echoed: the report only carries HTTP
status codes and short messages.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import httpx

from ..check import CheckReport, run_checks
from ..http_safety import InsecureHTTPError, check_http_key_safety
from ..status import _client_key, _load_settings
from .errors import InitializerError


@dataclass
class VerifyOutcome:
    report: CheckReport
    warning: str | None = None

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
    chat_skip_reason: str | None = None,
    skip_chat_when_unready: bool = False,
    allow_insecure_http: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> VerifyOutcome:
    """Run the end-to-end smoke check against *origin*."""
    api_key = _resolve_key(cwd, raw)
    # Gate before any transport/request: never send the client key over
    # plaintext HTTP to a non-loopback host without an explicit opt-in.
    try:
        warning = check_http_key_safety(
            origin,
            has_secret=bool(api_key.strip()),
            allow_insecure_http=allow_insecure_http,
        )
    except InsecureHTTPError as exc:
        raise InitializerError(
            str(exc),
            "Используйте https:// адрес шлюза или передайте --allow-insecure-http, "
            "чтобы явно разрешить отправку ключа по plaintext HTTP.",
        ) from None
    report = run_checks(
        origin,
        api_key,
        model=model,
        include_chat=include_chat,
        chat_skip_reason=chat_skip_reason,
        skip_chat_when_unready=skip_chat_when_unready,
        transport=transport,
    )
    return VerifyOutcome(report, warning=warning)
