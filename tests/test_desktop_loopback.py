"""Desktop-only gateway checks must not contact nonlocal hosts or send secrets."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from freeproxy import opencode, status
from freeproxy.contract import cli, desktop_bind


@pytest.mark.parametrize("host", ["0.0.0.0", "192.0.2.1", "example.org", ""])
def test_desktop_rejects_nonlocal_file_host_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], host: str
) -> None:
    monkeypatch.setenv("FP_HOME", str(tmp_path))
    monkeypatch.setenv("FREEPROXY_DESKTOP", "1")
    monkeypatch.setenv("FP_HOST", "127.0.0.1")
    (tmp_path / ".env").write_text(f"FP_HOST={host}\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_dispatch", lambda args: pytest.fail("must not dispatch"))
    assert cli._main(["start"]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "desktop_loopback_required"


def test_recovery_commands_remain_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FP_HOME", str(tmp_path))
    monkeypatch.setenv("FP_HOST", "0.0.0.0")
    monkeypatch.setenv("FREEPROXY_DESKTOP", "1")
    assert "stop" not in desktop_bind.GATEWAY_COMMANDS


def test_desktop_public_probes_never_send_gateway_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"status": "ok"})

    def client() -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(respond), trust_env=False)

    monkeypatch.setattr(status, "_new_client", client)
    monkeypatch.setattr(opencode, "_new_client", client)
    status._probe_gateway(
        "http://127.0.0.1:8080",
        settings=None,
        raw={"FP_ADMIN_API_KEY": "private-admin-key"},
        public_only=True,
    )
    assert opencode._gateway_problem("http://127.0.0.1:8080/v1", None) is None
    assert [request.url.path for request in requests] == ["/health", "/readyz", "/health"]
    assert all("authorization" not in request.headers for request in requests)
    assert all("x-admin-key" not in request.headers for request in requests)


def test_desktop_probe_ignores_case_variant_in_merged_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from argparse import Namespace

    from freeproxy import up

    monkeypatch.setenv("FREEPROXY_DESKTOP", "1")
    origin, host, port = up._resolve_target(
        Namespace(base_url=None), {"FP_HOST": "127.0.0.1", "fp_host": "0.0.0.0"}, 8080
    )
    assert (origin, host, port) == ("http://127.0.0.1:8080", "127.0.0.1", 8080)


@pytest.mark.parametrize("url", ["http://localhost:8080/v1", "http://192.0.2.1:8080/v1"])
def test_desktop_rejects_non_numeric_or_nonlocal_override(url: str) -> None:
    from freeproxy.contract.envelope import ContractError

    with pytest.raises(ContractError):
        desktop_bind.check_url(url)


def test_desktop_status_does_not_open_an_untracked_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FREEPROXY_DESKTOP", "1")
    monkeypatch.setenv("FP_HOME", str(tmp_path))
    monkeypatch.setenv("FP_HOST", "127.0.0.1")
    monkeypatch.setattr(status, "_gateway_process_fields", lambda: {"pid": None, "stale_pid": None})
    monkeypatch.setattr(
        status,
        "_probe_gateway",
        lambda *args, **kwargs: ({"up": True, "ready": True, "pid": None}, {}),
    )
    gateway = status.collect(cwd=tmp_path)["gateway"]
    assert gateway["up"] is None
    assert gateway["ready"] is None
    assert gateway["status"] == "unverified"


def test_desktop_opencode_preflight_rejects_nonlocal_url_before_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FP_HOME", str(tmp_path))
    monkeypatch.setenv("FP_API_KEYS", "test-client-key-0123456789")
    monkeypatch.setattr(opencode, "_gateway_problem", lambda *args: pytest.fail("unexpected probe"))
    with pytest.raises(opencode.OpenCodeError, match="numeric loopback"):
        opencode.prepare(base_url="http://192.0.2.1:8080/v1", desktop_loopback=True, cwd=tmp_path)
