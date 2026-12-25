from __future__ import annotations

import getpass
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from dotenv import dotenv_values

from freeproxy import down, opencode, state, up
from freeproxy.auth.capture import AuthCaptureError
from freeproxy.check import CheckReport, CheckResult
from freeproxy.contract import cli as contract_cli
from freeproxy.contract import commands, envelope, lifecycle
from freeproxy.doctor import ERROR, Finding
from freeproxy.sanitize import safe_path
from freeproxy.verification.browser import CaptureOutcome
from freeproxy.verification.cli import VerifyCliError

ROOT = Path(__file__).resolve().parents[1]
REAL_WHICH = shutil.which
KEY = "client-key-0123456789abcdef"


@pytest.fixture(autouse=True)
def clean_contract_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in list(os.environ):
        if name.upper().startswith(("FP_", "GIGA_", "YANDEX_")) or name.upper() in {
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
        }:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setattr(up, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(up, "webbrowser", _NoBrowser())
    monkeypatch.setattr("builtins.input", _no_input)
    monkeypatch.setattr(getpass, "getpass", _no_input)
    monkeypatch.setattr(opencode, "_SYSTEM_CONFIG_PATHS", ())
    monkeypatch.setattr(shutil, "which", lambda name: None)


class _NoBrowser:
    def open(self, url: str) -> bool:
        raise AssertionError(f"must not open a browser: {url}")


def _no_input(*_args: object, **_kwargs: object) -> str:
    raise AssertionError("freeproxy-ctl must not prompt")


def _write_env(root: Path) -> Path:
    path = root / ".env"
    path.write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_API_KEYS={KEY}\n"
        "FP_ALLOW_ANONYMOUS=false\nFP_ADMIN_API_KEY=\nFP_LOCAL_UI=1\n",
        encoding="utf-8",
    )
    return path


def _run_ctl(
    capsys: pytest.CaptureFixture[str], *argv: str
) -> tuple[int, dict[str, Any], str, str]:
    code = contract_cli.main(list(argv))
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.endswith("\n")
    assert captured.out.count("\n") == 1
    payload = json.loads(captured.out)
    return code, payload, captured.out, captured.err


def _fake_probe_popen(
    monkeypatch: pytest.MonkeyPatch,
    *,
    output: bytes = b"",
    returncode: int | None = 0,
    calls: list[tuple[list[str], dict[str, Any]]] | None = None,
) -> list[Any]:
    created: list[Any] = []

    class FakePopen:
        def __init__(self, command: list[str], **kwargs: Any) -> None:
            self.command = list(command)
            self.kwargs = dict(kwargs)
            self.stdout = io.BytesIO(output)
            self.returncode = returncode
            self.killed = 0
            if calls is not None:
                calls.append((self.command, self.kwargs))
            created.append(self)

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            if self.returncode is None:
                raise subprocess.TimeoutExpired(self.command, timeout or 0)
            return self.returncode

        def kill(self) -> None:
            self.killed += 1
            self.returncode = -9

    monkeypatch.setattr(commands.subprocess, "Popen", FakePopen)
    return created


def _serve_up(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> None:
    monkeypatch.setattr(
        up,
        "_new_client",
        lambda: httpx.Client(
            transport=httpx.MockTransport(handler),
            timeout=3.0,
            follow_redirects=False,
            trust_env=False,
        ),
    )


class _FakeProcess:
    def __init__(self, pid: int = 4242) -> None:
        self.pid = pid
        self.terminated = False

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        pass


def test_status_envelope_schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    code, payload, out, _ = _run_ctl(capsys, "status", "--no-network")

    assert code == 0
    assert list(payload) == ["schema_version", "ok", "command", "data", "warnings"]
    assert payload["schema_version"] == 1
    assert payload["ok"] is True
    assert payload["command"] == "status"
    assert isinstance(payload["data"], dict)
    assert payload["warnings"] == []
    out.encode("ascii")


@pytest.mark.parametrize(
    "argv",
    [["nope"], ["logs", "--lines", "0"], ["auth"], ["logs", "--bogus"]],
)
def test_usage_error_is_json_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, argv: list[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    code, payload, out, _ = _run_ctl(capsys, *argv)

    assert code == 2
    assert payload["schema_version"] == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "usage_error"
    assert payload["error"]["hint"] is None
    assert isinstance(payload["error"]["details"], dict)
    out.encode("ascii")


def test_json_is_ascii_safe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        commands.status,
        "collect",
        lambda **kwargs: {"text": "Привет", "nested": {"mark": "✓"}},
    )

    code, payload, out, _ = _run_ctl(capsys, "status", "--no-network")

    assert code == 0
    assert payload["data"] == {"text": "Привет", "nested": {"mark": "✓"}}
    out.encode("ascii")


def test_status_redacts_seeded_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    secret = "client-secret-0123456789abcdef"
    monkeypatch.setenv("FP_API_KEYS", secret)
    monkeypatch.setattr(
        commands.status,
        "collect",
        lambda **kwargs: {"auth": {"error": f"token={secret}"}, "note": secret},
    )

    code, _payload, out, _ = _run_ctl(capsys, "status", "--no-network")

    assert code == 0
    assert secret not in out
    assert "<redacted>" in out


def test_status_sanitizes_generic_patterns_and_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    session_id = "ver_" + "a" * 32
    store = tmp_path / "secrets" / "tokens.json"
    providers = tmp_path / "config" / "providers.json"
    ca_bundle = tmp_path / "secrets" / "certs" / "ca.pem"
    proxy_url = "http://proxyuser:proxy_pass@proxy.test:8080/path"
    monkeypatch.setattr(
        commands.status,
        "collect",
        lambda **kwargs: {
            "auth": {
                "store": str(store),
                "error": f"Bearer abcdefghijkl sk-live-0123456789abcdef {proxy_url}",
                "gigachat": {"ca_bundle_path": str(ca_bundle)},
            },
            "config": {"providers_file": str(providers)},
            "session_id": session_id,
        },
    )

    code, payload, out, _ = _run_ctl(capsys, "status", "--no-network")

    assert code == 0
    assert "sk-live-0123456789abcdef" not in out
    assert "Bearer abcdefghijkl" not in out
    assert "proxyuser:proxy_pass" not in out
    assert "http://proxy.test:8080/path" in out
    assert payload["data"]["auth"]["store"] == safe_path(store)
    assert payload["data"]["auth"]["gigachat"]["ca_bundle_path"] == safe_path(ca_bundle)
    assert payload["data"]["config"]["providers_file"] == safe_path(providers)
    assert not Path(payload["data"]["auth"]["store"]).is_absolute()
    assert payload["data"]["session_id"] == session_id


def test_check_data_redacts_generic_patterns_and_keeps_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    session_id = "req_" + "b" * 32
    report = CheckReport(
        "http://127.0.0.1:8080",
        [
            CheckResult(
                name="health",
                ok=False,
                detail=f"sk-live-abcdefghijkl Bearer abcdefghijklmnop {session_id}",
                hint="Authorization: Bearer zzzzzzzzzzzz",
            )
        ],
    )
    monkeypatch.setattr(commands.check, "run_checks", lambda *args, **kwargs: report)

    code, payload, out, _ = _run_ctl(capsys, "check", "--no-chat")

    assert code == 0
    assert "sk-live-abcdefghijkl" not in out
    assert "Bearer abcdefghijklmnop" not in out
    assert "zzzzzzzzzzzz" not in out
    assert payload["data"]["checks"][0]["detail"].endswith(session_id)


def test_secret_values_collects_proxy_multiline_config_and_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HTTP_PROXY", "http://proxyuser:proxy_pass@proxy.test:8080")
    monkeypatch.setenv("HTTPS_PROXY", "https://short:pw12@proxy2.test:8443")
    monkeypatch.setenv("FP_API_KEYS", "aaa1,bbb2\nccc3")
    monkeypatch.setenv("CUSTOM_ENV_NAME", "referenced-secret-12345")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "providers.json").write_text(
        json.dumps(
            {
                "providers": [
                    {"id": "ref", "api_key": "${CUSTOM_ENV_NAME}"},
                    {"id": "literal", "api_key": "literal-secret-value"},
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "config" / "providers.local.json").write_text(
        json.dumps({"providers": [{"id": "local", "client_secret": "local-secret-value"}]}),
        encoding="utf-8",
    )

    secrets = envelope.secret_values()

    assert "proxy_pass" in secrets
    assert "pw12" in secrets
    for value in ("aaa1", "bbb2", "ccc3"):
        assert value in secrets
    assert "referenced-secret-12345" in secrets
    assert "literal-secret-value" in secrets
    assert "local-secret-value" in secrets


def test_short_url_userinfo_never_appears_in_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HTTPS_PROXY", "http://u:pw@proxy.test:8080")
    monkeypatch.setattr(
        commands.status,
        "collect",
        lambda **kwargs: {"proxy": "http://u:pw@proxy.test:8080/path", "note": "pw"},
    )

    code, _payload, out, _ = _run_ctl(capsys, "status", "--no-network")

    assert code == 0
    assert "u:pw@" not in out
    assert "http://proxy.test:8080/path" in out


def test_logs_redacts_and_bounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    secret = "tp-secret-0123456789abcdef"
    bearer = "abcdefghijklmnopqrstuvwxyz0123456789"
    monkeypatch.setenv("GIGA_CLIENT_SECRET", secret)
    state = tmp_path / "state"
    state.mkdir()
    lines = [f"line {index} token={secret} Authorization: Bearer {bearer}" for index in range(6)]
    (state / "gateway.log").write_text("\n".join(lines) + "\n", encoding="utf-8")

    code, payload, out, _ = _run_ctl(capsys, "logs", "--lines", "2")

    assert code == 0
    assert payload["data"]["line_count"] == 2
    assert payload["data"]["truncated"] is True
    assert len(payload["data"]["lines"]) == 2
    assert payload["data"]["path"] == safe_path(state / "gateway.log")
    assert secret not in out
    assert bearer not in out


def test_logs_refuses_non_regular_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "state"
    (state / "gateway.log").mkdir(parents=True)

    code, payload, _out, _ = _run_ctl(capsys, "logs")

    assert code == 1
    assert payload["error"]["code"] == "logs_unavailable"
    assert "not a regular file" in payload["error"]["message"]


def test_logs_refuses_link_like_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    (state / "gateway.log").write_text("line\n", encoding="utf-8")
    monkeypatch.setattr(commands, "is_link_like", lambda path: True)

    code, payload, _out, _ = _run_ctl(capsys, "logs")

    assert code == 1
    assert payload["error"]["code"] == "logs_unavailable"
    assert "link or junction" in payload["error"]["message"]


def test_logs_refuses_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    target = tmp_path / "real.log"
    target.write_text("line\n", encoding="utf-8")
    link = state / "gateway.log"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create a symlink in this environment")

    code, payload, _out, _ = _run_ctl(capsys, "logs")

    assert code == 1
    assert payload["error"]["code"] == "logs_unavailable"
    assert "link or junction" in payload["error"]["message"]


def test_logs_truncates_long_lines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    (state / "gateway.log").write_text("word " * 400 + "\n", encoding="utf-8")

    code, payload, _out, _ = _run_ctl(capsys, "logs", "--lines", "5")

    assert code == 0
    assert payload["data"]["truncated"] is True
    assert len(payload["data"]["lines"][0]) == commands.MAX_LOG_LINE_CHARS


def test_logs_redact_bare_request_ids_but_structured_ids_stay_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    request_id = "a" * 40
    session_id = "ver_" + "b" * 32
    state = tmp_path / "state"
    state.mkdir()
    (state / "gateway.log").write_text(f"request {request_id} done\n", encoding="utf-8")

    code, payload, out, _ = _run_ctl(capsys, "logs", "--lines", "5")

    assert code == 0
    assert request_id not in out
    assert payload["data"]["lines"] == ["request [redacted] done"]

    monkeypatch.setattr(
        commands.status,
        "collect",
        lambda **kwargs: {"session_id": session_id},
    )
    code, status_payload, status_out, _ = _run_ctl(capsys, "status", "--no-network")

    assert code == 0
    assert status_payload["data"]["session_id"] == session_id
    assert session_id in status_out


def test_logs_missing_is_success_with_empty_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)

    code, payload, _out, _ = _run_ctl(capsys, "logs")

    assert code == 0
    assert payload["data"]["exists"] is False
    assert payload["data"]["lines"] == []
    assert payload["data"]["truncated"] is False
    assert payload["warnings"]


def test_doctor_redacts_and_exits_zero_on_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    secret = "doctor-secret-0123456789abcdef"
    monkeypatch.setenv("FP_ADMIN_API_KEY", secret)
    monkeypatch.setattr(
        commands.doctor,
        "run_checks",
        lambda **kwargs: [
            Finding(ERROR, "env", f"bad value {secret}", f"hint token={secret}"),
        ],
    )

    code, payload, out, _ = _run_ctl(capsys, "doctor", "--no-network")

    assert code == 0
    assert payload["ok"] is True
    assert payload["data"]["summary"]["error"] == 1
    assert secret not in out
    assert "<redacted>" in out


def test_auth_status_never_prints_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    token = "eyJ" + "a" * 60
    store = tmp_path / "secrets" / "tokens.json"
    store.parent.mkdir()
    store.write_text(
        json.dumps({"version": 1, "providers": {"deepseek": {"token": token}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("FP_API_KEYS", "another-secret-0123456789")

    code, payload, out, _ = _run_ctl(capsys, "auth", "status")

    assert code == 0
    assert payload["command"] == "auth status"
    assert token not in out
    assert "another-secret-0123456789" not in out
    assert payload["data"]["providers"]["deepseek"]["token_length"] == len(token)


def test_error_envelope_redacts_secret_and_bearer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    secret = "super-secret-0123456789abcdef"
    monkeypatch.setenv("FP_ADMIN_API_KEY", secret)

    def boom(**_kwargs: object) -> object:
        raise up.UpError(
            f"failed with {secret} at Authorization: Bearer abcdefghijklmnop",
            f"hint {secret}",
        )

    monkeypatch.setattr(lifecycle.up, "run_noninteractive", boom)

    code, payload, out, _ = _run_ctl(capsys, "start")

    assert code == 1
    assert payload["ok"] is False
    assert payload["command"] == "start"
    assert payload["error"]["code"] == "start_failed"
    assert secret not in out
    assert "abcdefghijklmnop" not in out


def test_auth_login_manual_provider_returns_interactive_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)

    code, payload, _out, _ = _run_ctl(capsys, "auth", "login", "yandex")

    assert code == 1
    assert payload["command"] == "auth login"
    assert payload["error"]["code"] == "interactive_required"
    assert payload["error"]["details"] == {"provider": "yandex"}


def test_auth_login_browser_is_non_interactive_mocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    store_path = tmp_path / "secrets" / "tokens.json"
    seen: dict[str, Any] = {}

    async def fake_capture(
        provider: str,
        auth_paths: object,
        *,
        confirm: object = None,
        headless: bool = False,
        store: object = None,
        export_files: bool = True,
        capture_func: object = None,
    ) -> CaptureOutcome:
        seen.update(
            provider=provider,
            confirm=confirm,
            headless=headless,
            export_files=export_files,
            capture_func=capture_func,
        )
        return CaptureOutcome(
            provider=provider,
            store_path=store_path,
            opened=True,
            token_length=12,
            cookie_count=2,
            expires_at=None,
            exported=(str(tmp_path / "secrets" / "exports" / "deepseek.json"),),
        )

    monkeypatch.setattr(commands, "capture_provider", fake_capture)

    code, payload, out, _ = _run_ctl(capsys, "auth", "login", "deepseek")

    assert code == 0
    assert payload["command"] == "auth login"
    assert payload["data"]["providers"][0]["provider"] == "deepseek"
    assert payload["data"]["providers"][0]["token_length"] == 12
    assert payload["data"]["providers"][0]["store"] == safe_path(store_path)
    assert payload["data"]["providers"][0]["exported"] == [
        safe_path(tmp_path / "secrets" / "exports" / "deepseek.json")
    ]
    assert seen["provider"] == "deepseek"
    assert seen["confirm"] is None
    assert seen["headless"] is False
    assert KEY not in out


def test_auth_login_all_failure_reports_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    store_path = tmp_path / "secrets" / "tokens.json"
    calls: list[str] = []

    async def fake_capture(
        provider: str,
        auth_paths: object,
        *,
        confirm: object = None,
        headless: bool = False,
        store: object = None,
        export_files: bool = True,
        capture_func: object = None,
    ) -> CaptureOutcome:
        calls.append(provider)
        if provider == "qwen":
            raise AuthCaptureError("qwen login failed")
        return CaptureOutcome(
            provider=provider,
            store_path=store_path,
            opened=True,
            token_length=12,
            cookie_count=0,
            expires_at=None,
            exported=(),
        )

    monkeypatch.setattr(commands, "capture_provider", fake_capture)

    code, payload, out, _ = _run_ctl(capsys, "auth", "login", "all")

    assert code == 1
    assert calls == ["deepseek", "qwen"]
    assert payload["error"]["code"] == "auth_failed"
    assert payload["error"]["details"]["provider"] == "qwen"
    assert payload["error"]["details"]["completed"][0]["provider"] == "deepseek"
    assert KEY not in out


def test_auth_login_refreshes_secrets_before_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    store_path = tmp_path / "secrets" / "tokens.json"
    fresh_secret = "fresh-admin-secret-0123456789"

    async def fake_capture(
        provider: str,
        auth_paths: object,
        *,
        confirm: object = None,
        headless: bool = False,
        store: object = None,
        export_files: bool = True,
        capture_func: object = None,
    ) -> CaptureOutcome:
        monkeypatch.setenv("FP_ADMIN_API_KEY", fresh_secret)
        print(f"warning captured {fresh_secret}", file=sys.stderr)
        return CaptureOutcome(
            provider=provider,
            store_path=store_path,
            opened=True,
            token_length=12,
            cookie_count=0,
            expires_at=None,
            exported=(),
        )

    monkeypatch.setattr(commands, "capture_provider", fake_capture)

    code, payload, out, _ = _run_ctl(capsys, "auth", "login", "deepseek")

    assert code == 0
    assert payload["warnings"]
    assert fresh_secret not in out


def test_start_reuses_healthy_gateway_without_browser_or_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    monkeypatch.setattr(up, "run_checks", lambda **kwargs: [])
    monkeypatch.setattr(up, "_port_is_free", lambda host, port: True)
    monkeypatch.setattr(
        up.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("must not spawn")
    )
    _serve_up(
        monkeypatch,
        lambda request: httpx.Response(
            200, json={"status": "ok"} if request.url.path == "/health" else {"data": []}
        ),
    )
    state = tmp_path / "state"
    state.mkdir()
    (state / "gateway.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")

    code, payload, out, _ = _run_ctl(capsys, "start")

    assert code == 0
    data = payload["data"]
    assert payload["command"] == "start"
    assert data["action"] == "reused"
    assert data["origin"] == "http://127.0.0.1:8080"
    assert data["pid"] == os.getpid()
    assert data["readiness"]["ready"] is True
    assert KEY not in out


def test_start_spawns_and_reports_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    monkeypatch.setattr(up, "run_checks", lambda **kwargs: [])
    monkeypatch.setattr(up, "_port_is_free", lambda host, port: True)
    monkeypatch.setattr(up, "_wait_for_health", lambda client, origin, timeout: True)
    monkeypatch.setattr(up.subprocess, "Popen", lambda *args, **kwargs: _FakeProcess(4242))
    _serve_up(
        monkeypatch,
        lambda request: (
            httpx.Response(200, json={"data": []})
            if request.url.path == "/v1/models"
            else (_ for _ in ()).throw(httpx.ConnectError("down"))
        ),
    )

    code, payload, _out, _ = _run_ctl(capsys, "start")

    assert code == 0
    assert payload["data"]["action"] == "started"
    assert payload["data"]["pid"] == 4242
    assert (tmp_path / "state" / "gateway.pid").read_text(encoding="utf-8") == "4242\n"


def test_start_timeout_maps_to_typed_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    monkeypatch.setattr(up, "run_checks", lambda **kwargs: [])
    monkeypatch.setattr(up, "_port_is_free", lambda host, port: True)
    monkeypatch.setattr(up.subprocess, "Popen", lambda *args, **kwargs: _FakeProcess(4242))
    monkeypatch.setattr(up, "_wait_for_health", lambda client, origin, timeout: False)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            raise httpx.ConnectError("down")
        return httpx.Response(200, json={"data": []})

    _serve_up(monkeypatch, handler)

    code, payload, out, _ = _run_ctl(capsys, "start", "--timeout", "0.05")

    assert code == 1
    assert payload["command"] == "start"
    assert payload["error"]["code"] == "start_timeout"
    assert payload["error"]["details"]["timeout_seconds"] == 0.05
    assert "did not become healthy" in payload["error"]["message"]
    assert not (tmp_path / "state" / "gateway.pid").exists()
    assert KEY not in out


@pytest.mark.parametrize(
    ("message", "expected_code"),
    [
        (
            "doctor found 2 blocking ERROR finding(s).",
            "start_blocked",
        ),
        (
            "port 8080 on 127.0.0.1 is already in use, but nothing answered /health.",
            "port_in_use",
        ),
        (
            "PID 123 from /tmp/gateway.pid is still running, but no gateway answered "
            "/health; refusing to overwrite its PID file.",
            "start_conflict",
        ),
    ],
)
def test_start_error_mapping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    message: str,
    expected_code: str,
) -> None:
    monkeypatch.chdir(tmp_path)

    def boom(**_kwargs: object) -> object:
        raise up.UpError(message, "fix it", code=expected_code)

    monkeypatch.setattr(lifecycle.up, "run_noninteractive", boom)

    code, payload, _out, _ = _run_ctl(capsys, "start")

    assert code == 1
    assert payload["error"]["code"] == expected_code
    assert payload["error"]["hint"] == "fix it"


def test_start_error_ignores_message_without_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)

    def boom(**_kwargs: object) -> object:
        raise up.UpError(
            "the gateway did not become healthy and doctor found blocking error "
            "finding(s); port 8080 already in use; PID is still running",
            "fix it",
        )

    monkeypatch.setattr(lifecycle.up, "run_noninteractive", boom)

    code, payload, _out, _ = _run_ctl(capsys, "start")

    assert code == 1
    assert payload["error"]["code"] == "start_failed"


def test_start_insecure_http_is_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    env_path = tmp_path / ".env"
    env_path.write_text(
        f"FP_HOST=192.0.2.10\nFP_PORT=8080\nFP_API_KEYS={KEY}\nFP_ALLOW_ANONYMOUS=false\n",
        encoding="utf-8",
    )
    before = env_path.read_bytes()
    monkeypatch.setattr(up, "run_checks", lambda **kwargs: pytest.fail("must not run doctor"))

    code, payload, _out, _ = _run_ctl(capsys, "start")

    assert code == 2
    assert payload["command"] == "start"
    assert payload["error"]["code"] == "insecure_http"
    assert env_path.read_bytes() == before


def test_restart_success_stops_then_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        lifecycle.down,
        "stop_gateway",
        lambda *, force=False, dry_run=False: (
            down.DownResult(running=True, pid=111, action="stop", stopped=True, detail="SIGTERM"),
            0,
        ),
    )
    monkeypatch.setattr(
        lifecycle.up,
        "run_noninteractive",
        lambda **kwargs: up.UpResult(
            origin="http://127.0.0.1:8080",
            log_path=None,
            provider_count=1,
            opencode="skipped",
            pid=222,
            action="started",
            ready=True,
            providers=["deepseek"],
        ),
    )

    code, payload, _out, _ = _run_ctl(capsys, "restart")

    assert code == 0
    assert payload["command"] == "restart"
    assert payload["data"]["action"] == "started"
    assert payload["data"]["pid"] == 222
    assert payload["data"]["stop"]["stopped"] is True
    assert payload["data"]["stop"]["running"] is False


def test_stop_not_running_is_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)

    code, payload, _out, _ = _run_ctl(capsys, "stop")

    assert code == 0
    assert payload["command"] == "stop"
    assert payload["data"] == {
        "running": False,
        "pid": None,
        "action": "none",
        "stopped": False,
    }


def test_stop_stale_pid_is_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    (state / "gateway.pid").write_text("12345\n", encoding="utf-8")
    monkeypatch.setattr(down.state, "pid_alive", lambda pid: False)
    monkeypatch.setattr(down, "_send_signal", lambda *args: pytest.fail("must not signal"))

    code, payload, _out, _ = _run_ctl(capsys, "stop")

    assert code == 0
    assert payload["data"]["action"] == "removed-stale"
    assert payload["data"]["stopped"] is False


def test_stop_success_reports_current_running_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        lifecycle.down,
        "stop_gateway",
        lambda *, force=False, dry_run=False: (
            down.DownResult(running=True, pid=12345, action="stop", stopped=True, detail="SIGTERM"),
            0,
        ),
    )

    code, payload, _out, _ = _run_ctl(capsys, "stop")

    assert code == 0
    assert payload["data"] == {
        "running": False,
        "was_running": True,
        "pid": 12345,
        "action": "stop",
        "stopped": True,
    }


def test_lifecycle_lock_uses_gateway_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    seen: list[tuple[float, Path]] = []

    @contextmanager
    def fake_lock(*, timeout_seconds: float, directory: Path):
        seen.append((timeout_seconds, directory))
        yield

    monkeypatch.setattr(state, "gateway_lock", fake_lock)

    code, _payload, _out, _ = _run_ctl(capsys, "stop")

    assert code == 0
    assert seen == [(state.DEFAULT_GATEWAY_LOCK_TIMEOUT, tmp_path / "state")]


def test_lifecycle_lock_oserror_is_state_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)

    def deny(**kwargs: object) -> None:
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(state, "gateway_lock", deny)

    code, payload, _out, _ = _run_ctl(capsys, "stop")

    assert code == 1
    assert payload["error"]["code"] == "state_error"


def test_lifecycle_lock_timeout_is_state_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)

    def timeout(**kwargs: object) -> None:
        raise state.GatewayLockTimeoutError(tmp_path / "state" / "gateway.lock", 0.2)

    monkeypatch.setattr(state, "gateway_lock", timeout)

    code, payload, _out, _ = _run_ctl(capsys, "stop", "--lock-timeout", "0.2")

    assert code == 1
    assert payload["error"]["code"] == "state_busy"
    assert "--lock-timeout" in payload["error"]["hint"]


def test_gateway_lock_waits_and_times_out(tmp_path: Path) -> None:
    lock_dir = tmp_path / "state"
    lock_dir.mkdir()
    locked = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with state.gateway_lock(timeout_seconds=2.0, poll_seconds=0.02, directory=lock_dir):
            locked.set()
            release.wait(timeout=2.0)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert locked.wait(timeout=1.0)
    try:
        with (
            pytest.raises(state.GatewayLockTimeoutError),
            state.gateway_lock(timeout_seconds=0.15, poll_seconds=0.02, directory=lock_dir),
        ):
            pass
        timer = threading.Timer(0.2, release.set)
        timer.start()
        try:
            with state.gateway_lock(timeout_seconds=2.0, poll_seconds=0.02, directory=lock_dir):
                acquired = True
        finally:
            timer.cancel()
        assert acquired is True
    finally:
        release.set()
        thread.join(timeout=2.0)
    assert not thread.is_alive()


def test_contract_lock_busy_returns_state_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    lock_dir = tmp_path / "state"
    lock_dir.mkdir()
    locked = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with state.gateway_lock(timeout_seconds=2.0, poll_seconds=0.02, directory=lock_dir):
            locked.set()
            release.wait(timeout=2.0)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert locked.wait(timeout=1.0)
    try:
        code, payload, _out, _ = _run_ctl(capsys, "stop", "--lock-timeout", "0.1")
    finally:
        release.set()
        thread.join(timeout=2.0)
    assert code == 1
    assert payload["error"]["code"] == "state_busy"


def test_stop_refused_pid_is_typed_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    (state / "gateway.pid").write_text("12345\n", encoding="utf-8")
    monkeypatch.setattr(down.state, "pid_alive", lambda pid: True)
    monkeypatch.setattr(down, "_is_gateway_process", lambda pid: False)
    monkeypatch.setattr(down, "_send_signal", lambda *args: pytest.fail("must not signal"))

    code, payload, _out, _ = _run_ctl(capsys, "stop")

    assert code == 1
    assert payload["command"] == "stop"
    assert payload["error"]["code"] == "stop_refused"
    assert payload["error"]["details"]["pid"] == 12345


def test_restart_does_not_start_when_stop_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    (state / "gateway.pid").write_text("12345\n", encoding="utf-8")
    monkeypatch.setattr(down.state, "pid_alive", lambda pid: True)
    monkeypatch.setattr(down, "_is_gateway_process", lambda pid: False)
    monkeypatch.setattr(down, "_send_signal", lambda *args: pytest.fail("must not signal"))
    monkeypatch.setattr(
        lifecycle.up,
        "run_noninteractive",
        lambda **kwargs: pytest.fail("must not start after stop failure"),
    )

    code, payload, _out, _ = _run_ctl(capsys, "restart")

    assert code == 1
    assert payload["command"] == "restart"
    assert payload["error"]["code"] == "restart_stop_failed"
    assert payload["error"]["details"]["stop_code"] == "stop_refused"


def test_init_is_non_interactive_and_never_returns_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)

    code, payload, out, _ = _run_ctl(capsys, "init")

    assert code == 0
    assert payload["command"] == "init"
    data = payload["data"]
    assert data["env"]["action"] == "create"
    assert data["env"]["client_key_configured"] is True
    assert data["env"]["client_key_length"] >= 16
    values = dotenv_values(tmp_path / ".env")
    for name in ("FP_API_KEYS", "FP_ADMIN_API_KEY"):
        value = values.get(name)
        if value:
            assert value not in out
    assert values.get("FP_ADMIN_API_KEY") in (None, "")
    assert values.get("FP_LOCAL_UI") == "1"
    assert data["config"]["action"] == "created"
    assert data["cwd"] == safe_path(tmp_path)
    assert data["env"]["path"] == safe_path(tmp_path / ".env")
    assert data["config"]["providers_file"] == safe_path(tmp_path / "config" / "providers.json")
    assert (tmp_path / "config" / "providers.json").is_file()


def test_init_preserves_existing_admin_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    admin_key = "admin-existing-0123456789abcdef"
    env_path = tmp_path / ".env"
    env_path.write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_API_KEYS={KEY}\nFP_ADMIN_API_KEY={admin_key}\n",
        encoding="utf-8",
    )
    before = env_path.read_bytes()

    code, payload, out, _ = _run_ctl(capsys, "init")

    assert code == 0
    assert payload["data"]["env"]["action"] == "existing"
    assert env_path.read_bytes() == before
    assert dotenv_values(env_path).get("FP_ADMIN_API_KEY") == admin_key
    assert dotenv_values(env_path).get("FP_LOCAL_UI") != "1"
    assert admin_key not in out


def test_init_keeps_generated_admin_key_for_non_loopback_process_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_HOST", "0.0.0.0")

    code, payload, out, _ = _run_ctl(capsys, "init")

    assert code == 0
    values = dotenv_values(tmp_path / ".env")
    admin_key = values.get("FP_ADMIN_API_KEY")
    assert admin_key
    assert admin_key not in out
    assert values.get("FP_LOCAL_UI") != "1"
    assert payload["command"] == "init"


def test_init_keeps_generated_admin_key_for_false_process_local_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_LOCAL_UI", "0")

    code, payload, out, _ = _run_ctl(capsys, "init")

    assert code == 0
    values = dotenv_values(tmp_path / ".env")
    admin_key = values.get("FP_ADMIN_API_KEY")
    assert admin_key
    assert admin_key not in out
    assert values.get("FP_LOCAL_UI") != "1"
    assert payload["command"] == "init"


def test_init_keeps_generated_admin_key_for_process_admin_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_ADMIN_API_KEY", "  process-admin-key-0123456789abcdef  ")

    code, payload, out, _ = _run_ctl(capsys, "init")

    assert code == 0
    values = dotenv_values(tmp_path / ".env")
    admin_key = values.get("FP_ADMIN_API_KEY")
    assert admin_key
    assert admin_key != "process-admin-key-0123456789abcdef"
    assert admin_key not in out
    assert values.get("FP_LOCAL_UI") != "1"
    assert payload["command"] == "init"


def test_init_clear_admin_failure_rolls_back_new_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)

    def deny(_path: Path) -> None:
        raise up.UpError("clear denied", "fix permissions", code="start_failed")

    monkeypatch.setattr(up, "clear_fresh_admin_key", deny)

    code, payload, out, _ = _run_ctl(capsys, "init")

    assert code == 1
    assert payload["command"] == "init"
    assert payload["error"]["code"] == "init_failed"
    assert payload["error"]["details"]["env_created"] is True
    assert payload["error"]["details"]["env_removed"] is True
    assert payload["error"]["details"]["config_exists"] is False
    assert not (tmp_path / ".env").exists()
    assert not (tmp_path / "config").exists()
    assert out.count("\n") == 1


def test_init_refuses_link_like_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(lifecycle, "is_link_like", lambda path: path.name == "config")

    code, payload, _out, _ = _run_ctl(capsys, "init")

    assert code == 1
    assert payload["error"]["code"] == "init_failed"
    assert "link or junction" in payload["error"]["message"]


def test_init_missing_providers_template_is_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(lifecycle, "_providers_template", lambda cwd, target: None)

    code, payload, out, _ = _run_ctl(capsys, "init")

    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "init_failed"
    assert "template not found" in payload["error"]["message"]
    assert "portable" in payload["error"]["hint"]
    assert not (tmp_path / ".env").exists()
    assert not (tmp_path / "config" / "providers.json").exists()


def test_opencode_status_and_configure_write_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    example = tmp_path / "example-opencode.jsonc"
    example.write_text('{\n  "provider": {}\n}\n', encoding="utf-8")
    monkeypatch.setattr(opencode, "_example_path", lambda: example)

    code, payload, _out, _ = _run_ctl(capsys, "opencode", "status")
    assert code == 0
    assert payload["command"] == "opencode status"
    assert payload["data"]["config"]["exists"] is False
    assert payload["data"]["plugin"]["exists"] is False
    assert payload["data"]["binary"] is None
    assert payload["data"]["version"] is None
    assert payload["data"]["cwd"] == safe_path(tmp_path)
    assert payload["data"]["config"]["path"] == safe_path(tmp_path / "opencode.jsonc")

    code, payload, _out, _ = _run_ctl(capsys, "opencode", "configure")
    assert code == 0
    assert payload["command"] == "opencode configure"
    assert (tmp_path / "opencode.jsonc").is_file()
    plugin = tmp_path / ".opencode" / "plugins" / "freeproxy-sticky" / "index.ts"
    assert plugin.is_file()
    assert isinstance(payload["data"]["notes"], list)
    assert payload["data"]["cwd"] == safe_path(tmp_path)
    assert payload["data"]["config"] == safe_path(tmp_path / "opencode.jsonc")
    assert payload["data"]["plugin"] == safe_path(plugin)

    code, payload, _out, _ = _run_ctl(capsys, "opencode", "status")
    assert code == 0
    assert payload["data"]["config"]["exists"] is True
    assert payload["data"]["plugin"]["exists"] is True


def test_opencode_configure_refuses_link_like_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(opencode, "is_link_like", lambda path: True)

    code, payload, out, _ = _run_ctl(capsys, "opencode", "configure", "--force")

    assert code == 1
    assert payload["error"]["code"] == "opencode_error"
    assert payload["error"]["message"]
    assert str(tmp_path) not in out
    assert not (tmp_path / "opencode.jsonc").exists()


def test_opencode_configure_partial_failure_reports_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    example = tmp_path / "example-opencode.jsonc"
    example.write_text('{"provider": {}}\n', encoding="utf-8")
    monkeypatch.setattr(opencode, "_example_path", lambda: example)
    monkeypatch.setattr(
        opencode,
        "ensure_plugin",
        lambda **kwargs: (_ for _ in ()).throw(opencode.OpenCodeError("plugin failed", "fix")),
    )

    code, payload, _out, _ = _run_ctl(capsys, "opencode", "configure")

    assert code == 1
    assert payload["error"]["code"] == "opencode_error"
    assert payload["error"]["details"]["written"] == ["config"]
    assert payload["error"]["details"]["config_exists"] is True
    assert (tmp_path / "opencode.jsonc").is_file()


def test_opencode_status_reports_version_from_mocked_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    secret = "client-secret-0123456789abcdef"
    monkeypatch.setenv("FP_API_KEYS", secret)
    calls: list[tuple[list[str], dict[str, Any]]] = []
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/opencode")
    _fake_probe_popen(monkeypatch, output=b"opencode 1.2.3\n", calls=calls)

    code, payload, out, _ = _run_ctl(capsys, "opencode", "status")

    assert code == 0
    data = payload["data"]
    assert data["binary"] == safe_path("/usr/bin/opencode")
    assert data["binary"] == "opencode"
    assert data["version"] == "1.2.3"
    assert "/usr/bin/opencode" not in out
    assert payload["warnings"] == []
    assert len(calls) == 1
    assert calls[0][0] == ["/usr/bin/opencode", "--version"]
    kwargs = calls[0][1]
    assert "FP_API_KEYS" not in kwargs["env"]
    assert secret not in out
    assert "debug secret?" not in out


def test_opencode_status_version_timeout_is_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    secret = "client-secret-0123456789abcdef"
    monkeypatch.setenv("FP_API_KEYS", secret)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/opencode")
    monkeypatch.setattr(commands, "OPENCODE_VERSION_TIMEOUT_SECONDS", 0.05)
    created = _fake_probe_popen(monkeypatch, returncode=None)

    code, payload, out, _ = _run_ctl(capsys, "opencode", "status")

    assert code == 0
    assert payload["data"]["binary"] == "opencode"
    assert payload["data"]["version"] is None
    assert payload["warnings"] == ["opencode --version timed out"]
    assert created and created[0].killed >= 1
    assert secret not in out


def test_opencode_status_version_failure_is_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    secret = "client-secret-0123456789abcdef"
    monkeypatch.setenv("FP_API_KEYS", secret)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/opencode")
    _fake_probe_popen(
        monkeypatch,
        output=f"token={secret} 1.2.3".encode(),
        returncode=1,
    )

    code, payload, out, _ = _run_ctl(capsys, "opencode", "status")

    assert code == 0
    assert payload["data"]["version"] is None
    assert payload["warnings"] == ["opencode --version exited with code 1"]
    assert secret not in out
    assert "1.2.3" not in out


def test_opencode_status_version_overflow_kills_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/opencode")
    created = _fake_probe_popen(
        monkeypatch,
        output=b"1.2.3\n" + b"x" * (commands.OPENCODE_VERSION_OUTPUT_LIMIT + 100),
        returncode=None,
    )

    code, payload, _out, _ = _run_ctl(capsys, "opencode", "status")

    assert code == 0
    assert payload["data"]["version"] is None
    assert payload["warnings"] == ["opencode --version output exceeded limit"]
    assert created and created[0].killed >= 1


def test_opencode_launch_plan_reports_env_names_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", KEY)
    (tmp_path / ".env").write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_API_KEYS={KEY}\nFP_ALLOW_ANONYMOUS=false\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        opencode,
        "_opencode_config_base_urls",
        lambda root, *, force_config, dry_run: [],
    )
    monkeypatch.setattr(opencode, "_gateway_problem", lambda base_url, api_key: None)
    binary = tmp_path / "bin" / "opencode.CMD"
    monkeypatch.setattr(shutil, "which", lambda name: str(binary))

    code, payload, out, _ = _run_ctl(capsys, "opencode", "launch-plan")

    assert code == 0
    assert payload["command"] == "opencode launch-plan"
    data = payload["data"]
    workspace = str(tmp_path.resolve())
    assert data["command"] == "opencode.CMD"
    assert data["command"] != "[path]"
    assert data["binary"] == safe_path(binary)
    assert data["cwd"] == workspace
    assert data["workspace"] == workspace
    assert data["module"] == "freeproxy.opencode"
    assert data["launcher_module"] == "freeproxy.opencode"
    assert data["python"] == sys.executable
    assert Path(data["python"]).is_absolute()
    assert data["tty_required"] is True
    assert data["non_tty_flag"] == "--allow-non-tty"
    assert "--standalone" in data["args"]
    assert data["env_vars"] == ["FREEPROXY_API_KEY"]
    assert data["launcher"] == "freeproxy-opencode"
    assert data["launcher_args"] == []
    assert KEY not in out
    assert not (tmp_path / "opencode.jsonc").exists()


def test_opencode_launch_plan_launcher_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", KEY)
    (tmp_path / ".env").write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_API_KEYS={KEY}\nFP_ALLOW_ANONYMOUS=false\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        opencode,
        "_opencode_config_base_urls",
        lambda root, *, force_config, dry_run: [],
    )
    monkeypatch.setattr(opencode, "_gateway_problem", lambda base_url, api_key: None)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/opencode")

    code, payload, out, _ = _run_ctl(
        capsys,
        "opencode",
        "launch-plan",
        "--model",
        "freeproxy/test",
        "--base-url",
        "http://127.0.0.1:9090",
        "--no-standalone",
        "--allow-insecure-http",
    )

    assert code == 0
    data = payload["data"]
    assert data["args"] == ["--model", "freeproxy/test"]
    assert data["launcher_args"] == [
        "--model",
        "freeproxy/test",
        "--base-url",
        "http://127.0.0.1:9090/v1",
        "--no-standalone",
        "--allow-insecure-http",
    ]
    assert data["launcher"] == "freeproxy-opencode"
    assert data["module"] == "freeproxy.opencode"
    assert data["launcher_module"] == "freeproxy.opencode"
    workspace = str(tmp_path.resolve())
    assert data["cwd"] == workspace
    assert data["workspace"] == workspace
    assert data["non_tty_flag"] == "--allow-non-tty"
    assert KEY not in out


def test_opencode_launch_plan_insecure_http_is_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        f"FP_HOST=192.0.2.10\nFP_PORT=8080\nFP_API_KEYS={KEY}\nFP_ALLOW_ANONYMOUS=false\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        opencode,
        "_opencode_config_base_urls",
        lambda root, *, force_config, dry_run: [],
    )
    monkeypatch.setattr(
        opencode,
        "_gateway_problem",
        lambda *args, **kwargs: pytest.fail("must not probe gateway"),
    )

    code, payload, _out, _ = _run_ctl(capsys, "opencode", "launch-plan")

    assert code == 2
    assert payload["command"] == "opencode launch-plan"
    assert payload["error"]["code"] == "insecure_http"


def test_opencode_launch_plan_maps_generic_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        opencode,
        "prepare",
        lambda **kwargs: (_ for _ in ()).throw(opencode.OpenCodeError("boom", "do fix")),
    )

    code, payload, _out, _ = _run_ctl(capsys, "opencode", "launch-plan")

    assert code == 1
    assert payload["error"]["code"] == "opencode_error"
    assert payload["error"]["message"] == "boom"
    assert payload["error"]["hint"] == "do fix"


def test_opencode_launch_plan_reads_fp_home_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    cwd = tmp_path / "cwd"
    home = tmp_path / "home"
    cwd.mkdir()
    home.mkdir()
    (cwd / ".env").write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=1111\nFP_API_KEYS=cwd-key-0123456789abcdef\n",
        encoding="utf-8",
    )
    (home / ".env").write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=4444\nFP_API_KEYS=home-key-0123456789abcdef\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("FP_HOME", str(home))
    monkeypatch.setattr(
        opencode,
        "_opencode_config_base_urls",
        lambda root, *, force_config, dry_run: [],
    )
    seen: dict[str, str] = {}

    def fake_problem(base_url: str, api_key: str) -> None:
        seen["base_url"] = base_url
        seen["api_key"] = api_key
        return None

    monkeypatch.setattr(opencode, "_gateway_problem", fake_problem)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/opencode")

    code, payload, out, _ = _run_ctl(capsys, "opencode", "launch-plan")

    assert code == 0
    assert payload["data"]["base_url"] == "http://127.0.0.1:4444/v1"
    assert seen == {
        "base_url": "http://127.0.0.1:4444/v1",
        "api_key": "home-key-0123456789abcdef",
    }
    assert "home-key-0123456789abcdef" not in out


def test_opencode_status_reads_fp_home_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    cwd = tmp_path / "cwd"
    home = tmp_path / "home"
    cwd.mkdir()
    home.mkdir()
    (cwd / ".env").write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=1111\nFP_API_KEYS=cwd-key-0123456789abcdef\n",
        encoding="utf-8",
    )
    (home / ".env").write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=3333\nFP_API_KEYS=home-key-0123456789abcdef\n",
        encoding="utf-8",
    )
    (home / "opencode.jsonc").write_text("{}\n", encoding="utf-8")
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("FP_HOME", str(home))

    code, payload, _out, _ = _run_ctl(capsys, "opencode", "status")

    assert code == 0
    assert payload["data"]["base_url"] == "http://127.0.0.1:3333/v1"
    assert payload["data"]["config"]["exists"] is True
    assert payload["data"]["config"]["path"] == safe_path(home / "opencode.jsonc")
    assert not Path(payload["data"]["config"]["path"]).is_absolute()


def test_verify_list_is_mocked_and_secret_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    admin_key = "admin-secret-0123456789abcdef"
    (tmp_path / ".env").write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_ADMIN_API_KEY={admin_key}\n",
        encoding="utf-8",
    )
    closed: list[bool] = []

    class FakeAdminClient:
        def __init__(self, base_url: str, key: str, timeout: float) -> None:
            self.base_url = base_url

        async def list(self, provider: str | None = None) -> list[dict[str, Any]]:
            return [{"id": "ver_1", "provider": "qwen", "status": "pending"}]

        async def aclose(self) -> None:
            closed.append(True)

    monkeypatch.setattr(commands, "AdminClient", FakeAdminClient)

    code, payload, out, _ = _run_ctl(capsys, "verify", "list")

    assert code == 0
    assert payload["command"] == "verify list"
    assert payload["data"]["available"] is True
    assert payload["data"]["sessions"][0]["id"] == "ver_1"
    assert closed == [True]
    assert admin_key not in out
    assert payload["warnings"]


def test_verify_list_gateway_unavailable_is_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_ADMIN_API_KEY=admin-secret-0123456789abcdef\n",
        encoding="utf-8",
    )

    class FailingAdminClient:
        def __init__(self, base_url: str, key: str, timeout: float) -> None:
            pass

        async def list(self, provider: str | None = None) -> list[dict[str, Any]]:
            raise VerifyCliError("503: gateway request failed")

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(commands, "AdminClient", FailingAdminClient)

    code, payload, _out, _ = _run_ctl(capsys, "verify", "list")

    assert code == 0
    assert payload["data"]["available"] is False
    assert payload["data"]["sessions"] == []
    assert "503" in payload["data"]["error"]


def test_verify_list_redacts_generic_patterns_and_keeps_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_ADMIN_API_KEY=admin-secret-0123456789abcdef\n",
        encoding="utf-8",
    )
    session_id = "ver_" + "c" * 32

    class FakeAdminClient:
        def __init__(self, base_url: str, key: str, timeout: float) -> None:
            pass

        async def list(self, provider: str | None = None) -> list[dict[str, Any]]:
            return [
                {
                    "id": session_id,
                    "provider": "qwen",
                    "status": "pending",
                    "instruction": (
                        "Bearer abcdefghijklmnop sk-live-0123456789abcdef "
                        "Authorization: Bearer zzzzzzzzzzzz"
                    ),
                }
            ]

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(commands, "AdminClient", FakeAdminClient)

    code, payload, out, _ = _run_ctl(capsys, "verify", "list")

    assert code == 0
    assert payload["data"]["sessions"][0]["id"] == session_id
    assert "sk-live-0123456789abcdef" not in out
    assert "Bearer abcdefghijklmnop" not in out
    assert "zzzzzzzzzzzz" not in out


def test_verify_list_reads_fp_home_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    cwd = tmp_path / "cwd"
    home = tmp_path / "home"
    cwd.mkdir()
    home.mkdir()
    (cwd / ".env").write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=1111\nFP_ADMIN_API_KEY=cwd-admin-key-0123456789\n",
        encoding="utf-8",
    )
    (home / ".env").write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=2222\nFP_ADMIN_API_KEY=home-admin-key-0123456789\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("FP_HOME", str(home))
    seen: dict[str, str] = {}

    class FakeAdminClient:
        def __init__(self, base_url: str, key: str, timeout: float) -> None:
            seen["base_url"] = base_url
            seen["key"] = key

        async def list(self, provider: str | None = None) -> list[dict[str, Any]]:
            return []

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(commands, "AdminClient", FakeAdminClient)

    code, payload, out, _ = _run_ctl(capsys, "verify", "list")

    assert code == 0
    assert payload["data"]["available"] is True
    assert seen == {
        "base_url": "http://127.0.0.1:2222",
        "key": "home-admin-key-0123456789",
    }
    assert "home-admin-key-0123456789" not in out


def test_verify_list_malformed_url_with_key_is_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    admin_key = "admin-secret-0123456789abcdef"
    (tmp_path / ".env").write_text(
        f"FP_HOST=127.0.0.1:8080\nFP_PORT=8080\nFP_ADMIN_API_KEY={admin_key}\n",
        encoding="utf-8",
    )

    class FailingAdminClient:
        def __init__(self, base_url: str, key: str, timeout: float) -> None:
            raise httpx.InvalidURL("bad url")

        async def list(self, provider: str | None = None) -> list[dict[str, Any]]:
            return []

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(commands, "AdminClient", FailingAdminClient)

    code, payload, out, _ = _run_ctl(capsys, "verify", "list")

    assert code == 0
    assert payload["data"]["available"] is False
    assert payload["data"]["error"] == "InvalidURL"
    assert admin_key not in out


def test_help_returns_json_usage_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    code, payload, out, _ = _run_ctl(capsys, "--help")

    assert code == 0
    assert payload["command"] == "help"
    assert payload["ok"] is True
    assert "usage: freeproxy-ctl" in payload["data"]["usage"]
    assert payload["warnings"] == []
    out.encode("ascii")

    code, payload, _out, _ = _run_ctl(capsys, "status", "--help")
    assert code == 0
    assert payload["command"] == "help"
    assert "--no-network" in payload["data"]["usage"]


def test_usage_error_label_uses_first_argument(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    code, payload, _out, _ = _run_ctl(capsys, "nope", "status")

    assert code == 2
    assert payload["command"] == "nope"
    assert payload["error"]["code"] == "usage_error"


def test_models_no_network_returns_local_data_without_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    (tmp_path / "config").mkdir()
    shutil.copy2(ROOT / "config" / "providers.json", tmp_path / "config" / "providers.json")

    code, payload, out, _ = _run_ctl(capsys, "models", "--no-network")

    assert code == 0
    assert payload["command"] == "models"
    assert "providers" in payload["data"]
    assert "aliases" in payload["data"]
    assert KEY not in out


def test_logs_refuses_link_like_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "gateway.log").write_text("line\n", encoding="utf-8")
    monkeypatch.setattr(commands, "is_link_like", lambda path: path == state_dir)

    code, payload, _out, _ = _run_ctl(capsys, "logs")

    assert code == 1
    assert payload["error"]["code"] == "logs_unavailable"
    assert "link or junction" in payload["error"]["message"]


def test_strip_url_userinfo_long_letters_is_fast() -> None:
    text = "a" * 20000
    start = time.monotonic()
    assert envelope.strip_url_userinfo(text) == text
    assert len(envelope.redact_message(text, (), limit=1000)) <= 1000
    assert time.monotonic() - start < 1.0
    with_scheme = "http://" + "a" * 20000
    start = time.monotonic()
    assert envelope.strip_url_userinfo(with_scheme) == with_scheme
    assert time.monotonic() - start < 1.0


def test_logs_handles_huge_line_fast_and_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    log_path = state_dir / "gateway.log"
    log_path.write_bytes(b"a" * (5 * 1024 * 1024) + b"\nlast\n")
    start = time.monotonic()
    code, payload, _out, _ = _run_ctl(capsys, "logs", "--lines", "5")
    assert code == 0
    assert time.monotonic() - start < 5.0
    assert payload["data"]["truncated"] is True
    assert payload["data"]["line_count"] <= 5
    assert payload["data"]["lines"] == ["last"]
    assert all(len(line) <= 1000 for line in payload["data"]["lines"])


def test_logs_long_url_line_redacts_userinfo_and_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    line = "see http://user:pass@proxy.test:8080/path " + "a" * 20000
    (state_dir / "gateway.log").write_text(line + "\n", encoding="utf-8")
    start = time.monotonic()
    code, payload, out, _ = _run_ctl(capsys, "logs", "--lines", "5")
    assert code == 0
    assert time.monotonic() - start < 5.0
    assert "user:pass" not in out
    assert payload["data"]["lines"][0].startswith("see http://proxy.test:8080/path")
    assert len(payload["data"]["lines"][0]) <= 1000
    assert payload["data"]["truncated"] is True


def test_config_default_secret_redacted_in_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("UNSET_PROVIDER_KEY", raising=False)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "providers.json").write_text(
        json.dumps(
            {
                "providers": [
                    {
                        "id": "x",
                        "api_key": "${UNSET_PROVIDER_KEY:-defaultsecret253abc}",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "gateway.log").write_text("using defaultsecret253abc\n", encoding="utf-8")

    code, payload, out, _ = _run_ctl(capsys, "logs", "--lines", "5")

    assert code == 0
    assert "defaultsecret253abc" not in out
    assert "<redacted>" in payload["data"]["lines"][0]


def test_short_placeholder_does_not_redact_localhost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FREEPROXY_API_KEY", "local")
    monkeypatch.setenv("FP_API_KEYS", "replace-with-me")
    assert "replace-with-me" not in envelope.secret_values()
    monkeypatch.setattr(
        commands.status,
        "collect",
        lambda **kwargs: {
            "gateway": {"url": "http://localhost:8080"},
            "note": "replace-with-me",
        },
    )

    code, payload, out, _ = _run_ctl(capsys, "status", "--no-network")

    assert code == 0
    assert payload["data"]["gateway"]["url"] == "http://localhost:8080"
    assert "http://localhost:8080" in out
    assert "replace-with-me" in out


def test_short_secret_redacted_in_logs_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    short = "s3cr3t"
    monkeypatch.setenv("FP_ADMIN_API_KEY", short)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "gateway.log").write_text(f"auth failed for {short}\n", encoding="utf-8")

    code, payload, out, _ = _run_ctl(capsys, "logs", "--lines", "5")

    assert code == 0
    assert payload["data"]["lines"] == ["auth failed for <redacted>"]
    assert short not in out

    def boom(**kwargs: object) -> object:
        raise up.UpError(f"bad {short}", f"hint {short}")

    monkeypatch.setattr(lifecycle.up, "run_noninteractive", boom)
    code, payload, out, _ = _run_ctl(capsys, "start")
    assert code == 1
    assert short not in out
    assert "<redacted>" in payload["error"]["message"]
    assert "<redacted>" in payload["error"]["hint"]


def test_nonfinite_floats_become_null_with_strict_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        commands.status,
        "collect",
        lambda **kwargs: {
            "nan": float("nan"),
            "pos": float("inf"),
            "neg": float("-inf"),
            "nested": {"value": float("nan")},
        },
    )

    code, payload, out, _ = _run_ctl(capsys, "status", "--no-network")

    assert code == 0
    assert payload["data"] == {
        "nan": None,
        "pos": None,
        "neg": None,
        "nested": {"value": None},
    }
    assert "NaN" not in out
    assert "Infinity" not in out
    json.loads(
        out,
        parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)),
    )


def test_deeply_nested_gateway_data_serializes_one_json_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    nested: Any = "leaf"
    for _ in range(1100):
        nested = {"next": nested}
    monkeypatch.setattr(commands.status, "collect", lambda **kwargs: {"gateway": {"deep": nested}})

    code, payload, out, _ = _run_ctl(capsys, "status", "--no-network")

    assert code == 0
    assert payload["ok"] is True
    assert payload["data"]["gateway"]["deep"] is not None
    assert "RecursionError" not in out
    assert out.count("\n") == 1


def test_render_failure_returns_valid_error_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        contract_cli,
        "render",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    code, payload, out, _ = _run_ctl(capsys, "status", "--no-network")

    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "internal_error"
    assert "Traceback" not in out


def test_status_captures_stderr_into_redacted_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    secret = "secret-0123456789abcdef"

    def noisy_collect(**kwargs: object) -> dict[str, Any]:
        print(f"warning: demo provider enabled {secret}", file=sys.stderr)
        return {"ok": True}

    monkeypatch.setattr(commands.status, "collect", noisy_collect)
    monkeypatch.setenv("FP_API_KEYS", secret)

    code, payload, out, _ = _run_ctl(capsys, "status", "--no-network")

    assert code == 0
    assert payload["warnings"] == ["warning: demo provider enabled <redacted>"]
    assert secret not in out


def test_corrupted_tokens_and_demo_logging_keep_stderr_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir()
    shutil.copy2(ROOT / "config" / "providers.json", tmp_path / "config" / "providers.json")
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "tokens.json").write_text("not json", encoding="utf-8")
    monkeypatch.setenv("FP_DEMO_PROVIDER", "true")
    monkeypatch.setattr(commands.doctor, "_browser_findings", lambda raw: [])

    for argv in (["status", "--no-network"], ["doctor", "--no-network"], ["auth", "status"]):
        code, payload, out, _ = _run_ctl(capsys, *argv)
        assert code == 0
        assert payload["ok"] is True
        assert out.count("\n") == 1


def test_start_error_uses_structured_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)

    def boom(**kwargs: object) -> object:
        raise up.UpError("unrelated wording", "hint", code="port_in_use")

    monkeypatch.setattr(lifecycle.up, "run_noninteractive", boom)

    code, payload, _out, _ = _run_ctl(capsys, "start")

    assert code == 1
    assert payload["error"]["code"] == "port_in_use"


@pytest.mark.parametrize("userinfo", ["ab." * 200, "a" * 512])
def test_strip_url_userinfo_removes_long_userinfo(userinfo: str) -> None:
    url = f"http://{userinfo}@host/x"
    cleaned = envelope.strip_url_userinfo(f"prefix {url} suffix")
    assert cleaned == "prefix http://host/x suffix"
    message = envelope.redact_message(
        f"prefix {url} suffix", (), limit=5000, redact_bare_tokens=False
    )
    assert userinfo not in message
    assert "prefix http://host/x suffix" in message


def test_long_scheme_and_long_userinfo_in_logs_and_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    long_userinfo = "ab." * 200
    long_scheme = "x-very-long-scheme-name://user:pass@host/x"
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    lines = [f"long-userinfo http://{long_userinfo}@host/x", long_scheme]
    (state_dir / "gateway.log").write_text("\n".join(lines) + "\n", encoding="utf-8")

    code, payload, out, _ = _run_ctl(capsys, "logs", "--lines", "5")

    assert code == 0
    assert payload["data"]["lines"] == [
        "long-userinfo http://host/x",
        "x-very-long-scheme-name://host/x",
    ]
    assert "user:pass" not in out
    assert long_userinfo not in out
    message = envelope.redact_message(
        f"data {long_scheme}", (), limit=5000, redact_bare_tokens=False
    )
    assert message == "data x-very-long-scheme-name://host/x"


def test_redact_message_long_userinfo_beyond_limit_is_removed() -> None:
    userinfo = "ab." * 700
    text = f"see http://{userinfo}@host/x end"
    result = envelope.redact_message(text, (), limit=1000)
    assert len(result) <= 1000
    assert "ab." not in result
    assert "http://host/x end" in result


def test_logs_long_userinfo_beyond_line_limit_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    userinfo = "ab." * 700
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    line = f"see http://{userinfo}@host/x end"
    (state_dir / "gateway.log").write_text(line + "\n", encoding="utf-8")

    code, payload, out, _ = _run_ctl(capsys, "logs", "--lines", "5")

    assert code == 0
    assert payload["data"]["truncated"] is True
    assert payload["data"]["lines"] == ["see http://host/x end"]
    assert len(payload["data"]["lines"][0]) <= 1000
    assert "ab." not in out


def test_redact_message_secret_at_limit_boundary() -> None:
    secret = "boundary-secret-0123456789"
    result = envelope.redact_message(" " * 995 + secret + " tail", (secret,), limit=1000)
    assert len(result) <= 1000
    assert secret not in result
    assert secret[:8] not in result


def test_logs_secret_crossing_limit_boundary_not_leaked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    secret = "boundary-secret-0123456789"
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "gateway.log").write_text(" " * 995 + secret + " tail\n", encoding="utf-8")

    code, payload, out, _ = _run_ctl(capsys, "logs", "--lines", "5")

    assert code == 0
    assert payload["data"]["truncated"] is True
    assert len(payload["data"]["lines"][0]) <= 1000
    assert secret not in out
    assert secret[:8] not in out


def test_models_source_local_not_redacted_with_anonymous_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    (tmp_path / "config").mkdir()
    shutil.copy2(ROOT / "config" / "providers.json", tmp_path / "config" / "providers.json")
    monkeypatch.setenv("FREEPROXY_API_KEY", "local")

    code, payload, out, _ = _run_ctl(capsys, "models", "--no-network")

    assert code == 0
    assert payload["data"]["source"] == "local"
    assert "local" in out


def test_logs_partial_tail_without_newline_is_returned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "gateway.log").write_bytes(b"x" * 300_000)

    code, payload, _out, _ = _run_ctl(capsys, "logs", "--lines", "5")

    assert code == 0
    assert payload["data"]["truncated"] is True
    assert payload["data"]["line_count"] == 1
    assert payload["data"]["lines"][0]
    assert len(payload["data"]["lines"][0]) <= 1000


def test_logs_does_not_reject_link_like_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "gateway.log").write_text("line\n", encoding="utf-8")
    monkeypatch.setattr(commands, "is_link_like", lambda path: path == tmp_path)

    code, payload, _out, _ = _run_ctl(capsys, "logs", "--lines", "5")

    assert code == 0
    assert payload["data"]["lines"] == ["line"]


def test_opencode_launch_plan_is_executable_with_fake_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/health":
                payload: dict[str, object] = {"status": "ok"}
            elif self.path == "/v1/models":
                payload = {"object": "list", "data": [{"id": "freeproxy/test"}]}
            else:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / ".env").write_text(
            f"FP_HOST=127.0.0.1\nFP_PORT={port}\nFP_API_KEYS={KEY}\nFP_ALLOW_ANONYMOUS=false\n",
            encoding="utf-8",
        )
        (workspace / "opencode.jsonc").write_text(
            json.dumps(
                {
                    "providers": {
                        "freeproxy": {
                            "env": ["FREEPROXY_API_KEY"],
                            "settings": {
                                "baseURL": f"http://127.0.0.1:{port}/v1",
                            },
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        other = tmp_path / "other"
        other.mkdir()
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        marker = tmp_path / "marker.txt"
        if os.name == "nt":
            fake = bin_dir / "opencode.cmd"
            fake.write_text(
                f'@echo off\r\necho %FREEPROXY_API_KEY% > "{marker}"\r\nexit /b 0\r\n',
                encoding="utf-8",
            )
        else:
            fake = bin_dir / "opencode"
            quoted_marker = "'" + str(marker).replace("'", "'\"'\"'") + "'"
            fake.write_text(
                f'#!/bin/sh\nprintf "%s" "$FREEPROXY_API_KEY" > {quoted_marker}\nexit 0\n',
                encoding="utf-8",
            )
            fake.chmod(0o755)
        monkeypatch.setenv("FP_HOME", str(workspace))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
        monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
        monkeypatch.chdir(other)
        monkeypatch.setattr(shutil, "which", REAL_WHICH)

        code, payload, out, _ = _run_ctl(
            capsys, "opencode", "launch-plan", "--model", "freeproxy/test"
        )

        assert code == 0
        data = payload["data"]
        workspace_text = str(workspace.resolve())
        assert data["workspace"] == workspace_text
        assert data["cwd"] == workspace_text
        assert Path(data["workspace"]).is_absolute()
        assert data["python"] == sys.executable
        assert Path(data["python"]).is_absolute()
        assert data["module"] == "freeproxy.opencode"
        assert data["launcher"] == "freeproxy-opencode"
        assert data["tty_required"] is True
        assert data["non_tty_flag"] == "--allow-non-tty"
        assert data["portable"] is True
        assert data["launcher_args"] == ["--model", "freeproxy/test"]
        assert data["command"].lower().startswith("opencode")
        assert json.dumps(workspace_text)[1:-1] in out
        assert KEY not in out

        env = dict(os.environ)
        env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg-subprocess")
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
        src = str(ROOT / "src")
        env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        command = [
            data["python"],
            "-m",
            data["module"],
            data["non_tty_flag"],
            *data["launcher_args"],
        ]
        env_workspace = {key: value for key, value in env.items() if key != "FP_HOME"}
        completed = subprocess.run(
            command,
            cwd=str(workspace),
            env=env_workspace,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert marker.read_text(encoding="utf-8").strip() == KEY
        assert KEY not in completed.stdout + completed.stderr

        marker.unlink()
        env["FP_HOME"] = str(workspace)
        completed = subprocess.run(
            command,
            cwd=str(other),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert marker.read_text(encoding="utf-8").strip() == KEY
        assert KEY not in completed.stdout + completed.stderr
        assert (workspace / "opencode.jsonc").is_file()
        assert (workspace / ".opencode" / "plugins" / "freeproxy-sticky" / "index.ts").is_file()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://user:pa'ss@host:8080/x", "http://host:8080/x"),
        ("http://u:p@ss@host/x", "http://host/x"),
        ("http://host/x?email=a@b", "http://host/x?email=a@b"),
        ("http://host?x=a@b", "http://host?x=a@b"),
        ("http://host/x#@frag", "http://host/x#@frag"),
        ("http://user:pass@host/x?email=a@b#@frag", "http://host/x?email=a@b#@frag"),
        ("http://[2001:db8::1]:8080/x", "http://[2001:db8::1]:8080/x"),
        ("http://user:pass@[2001:db8::1]:8080/x", "http://[2001:db8::1]:8080/x"),
        ("<http://user:pa'ss@host:8080/x>", "<http://host:8080/x>"),
        ('http://user:pass@host"tail', 'http://host"tail'),
        ("http://user:pass@host tail", "http://host tail"),
    ],
)
def test_strip_url_userinfo_authority_rules(raw: str, expected: str) -> None:
    assert envelope.strip_url_userinfo(raw) == expected


def test_strip_url_userinfo_one_million_userinfo_is_linear() -> None:
    userinfo = "a" * 1_000_000
    start = time.monotonic()
    cleaned = envelope.strip_url_userinfo(f"see http://{userinfo}@host/x end")
    assert cleaned == "see http://host/x end"
    assert time.monotonic() - start < 2.0


def test_url_userinfo_apostrophe_redacted_in_logs_data_and_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    line = "see http://user:pa'ss@host:8080/x?email=a@b"
    (state_dir / "gateway.log").write_text(line + "\n", encoding="utf-8")

    code, payload, out, _ = _run_ctl(capsys, "logs", "--lines", "5")

    assert code == 0
    assert payload["data"]["lines"] == ["see http://host:8080/x?email=a@b"]
    assert "pa'ss" not in out

    monkeypatch.setattr(
        commands.status,
        "collect",
        lambda **kwargs: {
            "url": "http://user:pa'ss@host:8080/x",
            "query": "http://host/x?email=a@b",
        },
    )
    code, payload, out, _ = _run_ctl(capsys, "status", "--no-network")
    assert code == 0
    assert payload["data"]["url"] == "http://host:8080/x"
    assert payload["data"]["query"] == "http://host/x?email=a@b"
    assert "pa'ss" not in out

    rendered = envelope.render(
        {
            "schema_version": 1,
            "ok": True,
            "command": "status",
            "data": {},
            "warnings": ["warn http://user:pa'ss@host:8080/x"],
        },
        secrets=(),
    )
    warning_payload = json.loads(rendered)
    assert warning_payload["warnings"] == ["warn http://host:8080/x"]


def test_short_secret_minimum_and_local_placeholder_are_contextual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        commands.status,
        "collect",
        lambda **kwargs: {"note": "abc", "word": "abcdef"},
    )
    monkeypatch.setenv("FP_ADMIN_API_KEY", "abc")
    assert "abc" not in envelope.secret_values()

    code, payload, _out, _ = _run_ctl(capsys, "status", "--no-network")
    assert code == 0
    assert payload["data"] == {"note": "abc", "word": "abcdef"}

    monkeypatch.delenv("FP_ADMIN_API_KEY")
    monkeypatch.setenv("FREEPROXY_API_KEY", "local")
    monkeypatch.setattr(
        commands.status,
        "collect",
        lambda **kwargs: {"source": "local", "note": "localhost"},
    )
    assert "local" not in envelope.secret_values()
    code, payload, _out, _ = _run_ctl(capsys, "status", "--no-network")
    assert code == 0
    assert payload["data"] == {"source": "local", "note": "localhost"}

    monkeypatch.delenv("FREEPROXY_API_KEY")
    monkeypatch.setenv("FP_ADMIN_API_KEY", "local")
    assert "local" in envelope.secret_values()
    monkeypatch.setattr(
        commands.status,
        "collect",
        lambda **kwargs: {"source": "local", "note": "localhost", "other": "localized"},
    )
    code, payload, _out, _ = _run_ctl(capsys, "status", "--no-network")
    assert code == 0
    assert payload["data"] == {
        "source": "<redacted>",
        "note": "localhost",
        "other": "localized",
    }


def test_logs_tail_keeps_first_line_when_seek_lands_on_line_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    max_bytes = commands.MAX_LOG_TAIL_BYTES
    prefix = b"old\n"
    tail = b"kept\n" + b"c" * (max_bytes - 6) + b"\n"
    assert len(tail) == max_bytes
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "gateway.log").write_bytes(prefix + tail)

    code, payload, _out, _ = _run_ctl(capsys, "logs", "--lines", "5")

    assert code == 0
    assert payload["data"]["truncated"] is True
    assert payload["data"]["lines"][0] == "kept"


def test_logs_tail_drops_partial_first_line_when_seek_lands_mid_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    max_bytes = commands.MAX_LOG_TAIL_BYTES
    content = b"a" * 10 + b"b" * (max_bytes - 10) + b"\nkept\n"
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "gateway.log").write_bytes(content)

    code, payload, _out, _ = _run_ctl(capsys, "logs", "--lines", "5")

    assert code == 0
    assert payload["data"]["truncated"] is True
    assert payload["data"]["lines"] == ["kept"]


def test_logs_tail_exact_limit_is_not_treated_as_truncated_chunk(tmp_path: Path) -> None:
    max_bytes = commands.MAX_LOG_TAIL_BYTES
    path = tmp_path / "gateway.log"
    content = b"line\n" * (max_bytes // 5) + b"x" * (max_bytes % 5)
    assert len(content) == max_bytes
    path.write_bytes(content)

    result = commands._read_log_tail(path, 60000)

    assert result is not None
    lines, truncated = result
    assert truncated is False
    assert len(lines) == max_bytes // 5 + 1
    assert lines[-1] == "x" * (max_bytes % 5)


def test_logs_tail_mid_line_without_newline_returns_partial_line(tmp_path: Path) -> None:
    max_bytes = commands.MAX_LOG_TAIL_BYTES
    path = tmp_path / "gateway.log"
    path.write_bytes(b"x" * (max_bytes + 1))

    result = commands._read_log_tail(path, 5)

    assert result is not None
    lines, truncated = result
    assert truncated is True
    assert len(lines) == 1
    assert lines[0] == "x" * max_bytes


def test_deep_data_reports_truncation_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    nested: Any = "leaf"
    for _ in range(80):
        nested = {"next": nested}
    monkeypatch.setattr(commands.status, "collect", lambda **kwargs: {"deep": nested})

    code, payload, _out, _ = _run_ctl(capsys, "status", "--no-network")

    assert code == 0
    assert payload["warnings"] == ["response truncated at depth limit"]


def test_cyclic_data_warns_truncated_and_serializes_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    cyclic: dict[str, Any] = {}
    cyclic["self"] = cyclic
    monkeypatch.setattr(commands.status, "collect", lambda **kwargs: {"cycle": cyclic})

    code, payload, out, _ = _run_ctl(capsys, "status", "--no-network")

    assert code == 0
    assert payload["data"]["cycle"]["self"] is None
    assert payload["warnings"] == ["response truncated at depth limit"]
    assert out.count("\n") == 1


def test_error_details_depth_truncation_sets_flag() -> None:
    nested: Any = "leaf"
    for _ in range(80):
        nested = {"next": nested}
    text = envelope.render(
        {
            "schema_version": 1,
            "ok": False,
            "command": "status",
            "error": {
                "code": "internal_error",
                "message": "boom",
                "hint": None,
                "details": {"deep": nested},
            },
        },
        secrets=(),
    )

    payload = json.loads(text)
    assert payload["error"]["details"]["truncated"] is True


def test_executable_path_preserved_while_other_paths_and_secrets_redacted(tmp_path: Path) -> None:
    path = str(tmp_path / "workspace")
    secret = "path-secret-0123456789"
    text = envelope.render(
        {
            "schema_version": 1,
            "ok": True,
            "command": "opencode launch-plan",
            "data": {
                "workspace": envelope.ExecutablePath(path),
                "cwd": envelope.ExecutablePath(path + "/" + secret),
                "other": path,
                "url": envelope.ExecutablePath("http://user:pass@host/x"),
            },
            "warnings": [],
        },
        secrets=(secret,),
    )

    data = json.loads(text)["data"]
    assert data["workspace"] == path
    assert data["cwd"] == path + "/<redacted>"
    assert data["other"] == "[path]"
    assert data["url"] == "http://host/x"
    assert secret not in text


@pytest.mark.parametrize("error_type", [PermissionError, OSError])
def test_init_config_write_failure_rolls_back_new_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    error_type: type[Exception],
) -> None:
    monkeypatch.chdir(tmp_path)

    def deny(*args: object, **kwargs: object) -> None:
        raise error_type(13, "denied")

    monkeypatch.setattr(lifecycle, "atomic_write_bytes", deny)

    code, payload, _out, _ = _run_ctl(capsys, "init")

    assert code == 1
    assert payload["error"]["code"] == "init_failed"
    details = payload["error"]["details"]
    assert details["env_created"] is True
    assert details["env_removed"] is True
    assert details["config_exists"] is False
    assert not (tmp_path / ".env").exists()
    assert not (tmp_path / "config").exists()
    assert not list(tmp_path.glob(".*.tmp"))


def test_init_config_write_failure_preserves_existing_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    env_path = tmp_path / ".env"
    env_path.write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_API_KEYS={KEY}\nFP_ALLOW_ANONYMOUS=false\n",
        encoding="utf-8",
    )
    before = env_path.read_bytes()

    def deny(*args: object, **kwargs: object) -> None:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(lifecycle, "atomic_write_bytes", deny)

    code, payload, _out, _ = _run_ctl(capsys, "init")

    assert code == 1
    assert payload["error"]["code"] == "init_failed"
    details = payload["error"]["details"]
    assert details["env_created"] is False
    assert details["env_removed"] is False
    assert details["config_exists"] is False
    assert env_path.read_bytes() == before
    assert not (tmp_path / "config").exists()


def test_logs_refuses_link_like_ancestor_below_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    state_dir = tmp_path / "one" / "two" / "state"
    state_dir.mkdir(parents=True)
    (state_dir / "gateway.log").write_text("line\n", encoding="utf-8")
    monkeypatch.setenv("FP_STATE_DIR", str(state_dir))
    monkeypatch.setattr(commands, "is_link_like", lambda path: path == tmp_path / "one")

    code, payload, _out, _ = _run_ctl(capsys, "logs", "--lines", "5")

    assert code == 1
    assert payload["error"]["code"] == "logs_unavailable"
    assert "link or junction" in payload["error"]["message"]


def test_gateway_lock_refuses_link_like_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    state_dir = tmp_path / "one" / "two" / "state"
    state_dir.mkdir(parents=True)
    monkeypatch.setattr(state, "is_link_like", lambda path: path == tmp_path / "one")

    with (
        pytest.raises(state.GatewayLockError, match="link or junction"),
        state.gateway_lock(timeout_seconds=0.1, directory=state_dir),
    ):
        pass
    assert not (state_dir / "gateway.lock").exists()


def test_gateway_lock_allows_link_like_workspace_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    state_dir = tmp_path / "state"
    monkeypatch.setattr(state, "is_link_like", lambda path: path == tmp_path)

    with state.gateway_lock(timeout_seconds=0.1, directory=state_dir):
        assert (state_dir / "gateway.lock").is_file()


def test_launch_plan_preserves_long_workspace_segment_and_redacts_seeded_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    long_segment = "w" * 40
    secret = "path-secret-0123456789abcdef"
    workspace = tmp_path / long_segment / secret
    workspace.mkdir(parents=True)
    (workspace / ".env").write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_API_KEYS={KEY}\nFP_ALLOW_ANONYMOUS=false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FP_HOME", str(workspace))
    monkeypatch.setenv("FP_ADMIN_API_KEY", secret)
    monkeypatch.setattr(
        opencode,
        "_opencode_config_base_urls",
        lambda root, *, force_config, dry_run: [],
    )
    monkeypatch.setattr(opencode, "_gateway_problem", lambda base_url, api_key: None)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/opencode")

    code, payload, out, _ = _run_ctl(capsys, "opencode", "launch-plan")

    assert code == 0
    data = payload["data"]
    expected = str(workspace.resolve()).replace(secret, "<redacted>")
    assert long_segment in expected
    assert data["workspace"] == expected
    assert data["cwd"] == expected
    assert long_segment in data["workspace"]
    assert "[redacted]" not in data["workspace"]
    assert secret not in out
    assert "<redacted>" in out
