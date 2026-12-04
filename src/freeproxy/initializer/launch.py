"""Stage 5: первый запуск шлюза.

Reuses the background lifecycle from :mod:`freeproxy.up`:
:func:`freeproxy.up.start_gateway` writes the PID file and redirects logs,
:func:`freeproxy.up.log_path` / :func:`freeproxy.up.pid_path` return the shared
state paths so ``freeproxy-down`` / ``freeproxy-logs`` stay in sync.

The wizard never starts a second instance: if ``/health`` already answers it is
reused; if the port is taken by something that is not a healthy gateway it is an
error rather than a silent second process.
"""

from __future__ import annotations

import os
import socket
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import httpx

from .. import up
from .errors import InitializerError

POLL_INTERVAL_SECONDS = 0.5
_CONNECT_TIMEOUT_SECONDS = 3.0


@dataclass
class LaunchResult:
    origin: str
    started: bool
    already_running: bool
    log_path: Path | None

    @property
    def state(self) -> str:
        if self.already_running:
            return "переиспользован уже запущенный шлюз"
        return "шлюз запущен в фоне"


def gateway_origin(raw: Mapping[str, str]) -> str:
    host = (raw.get("FP_HOST") or up.DEFAULT_HOST).strip() or up.DEFAULT_HOST
    try:
        port = int((raw.get("FP_PORT") or str(up.DEFAULT_PORT)).strip())
    except ValueError:
        port = up.DEFAULT_PORT
    if not 1 <= port <= 65535:
        port = up.DEFAULT_PORT
    return up._gateway_origin(host, port)


def _new_client() -> httpx.Client:
    return httpx.Client(
        timeout=_CONNECT_TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
    )


def _health_ok(client: httpx.Client, origin: str) -> bool:
    try:
        response = client.get(f"{origin}/health")
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, UnicodeError):
        return False
    return 200 <= response.status_code < 300


def _wait_for_health(client: httpx.Client, origin: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if _health_ok(client, origin):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_INTERVAL_SECONDS)


def _port_free(host: str, port: int) -> bool:
    raw_host = host.strip().strip("[]")
    if raw_host in up._WILDCARD_HOSTS:
        raw_host = ""
    family = socket.AF_INET6 if ":" in raw_host else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((raw_host, port))
    except (OSError, OverflowError, ValueError, UnicodeError):
        return False
    return True


def start_or_reuse_gateway(
    *,
    cwd: Path,
    raw: Mapping[str, str],
    timeout: float = 30.0,
) -> LaunchResult:
    """Ensure exactly one healthy gateway answers at the configured origin."""
    origin = gateway_origin(raw)
    host = (raw.get("FP_HOST") or up.DEFAULT_HOST).strip() or up.DEFAULT_HOST
    try:
        port = int((raw.get("FP_PORT") or str(up.DEFAULT_PORT)).strip())
    except ValueError:
        port = up.DEFAULT_PORT

    client = _new_client()
    try:
        if _health_ok(client, origin):
            return LaunchResult(origin, started=False, already_running=True, log_path=None)

        if not _port_free(host, port):
            raise InitializerError(
                f"порт {port} на {host} занят, но /health не отвечает на {origin}.",
                "Остановите занявший порт процесс (`uv run freeproxy-down`) или "
                "выберите другой порт (FP_PORT / --port).",
            )

        log_file = up.log_path()
        try:
            # Spawn with the process env only: the child must read `.env` itself
            # so pydantic-settings source precedence matches direct/`freeproxy-up`
            # startup. Flattening `.env` into the child env would let a dotenv
            # value override a same-name process variable in the gateway.
            process = up.start_gateway(
                cwd=cwd,
                env=dict(os.environ),
                log_file=log_file,
                pid_file=up.pid_path(),
            )
        except up.UpError as exc:
            raise InitializerError(exc.message, exc.hint) from None

        if not _wait_for_health(client, origin, timeout):
            up._stop_spawned(process, up.pid_path())
            raise InitializerError(
                f"шлюз не стал доступен на {origin} за {timeout:g} с.",
                f"Проверьте журнал `uv run freeproxy-logs` и .env; лог: {log_file}.",
            )
        return LaunchResult(origin, started=True, already_running=False, log_path=log_file)
    finally:
        client.close()
