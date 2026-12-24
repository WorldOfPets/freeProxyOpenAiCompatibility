from __future__ import annotations

import json
import os
import shutil
import stat
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from freeproxy import status, up
from freeproxy.contract import cli as contract_cli
from freeproxy.contract import desktop, lifecycle
from freeproxy.doctor import ERROR, Finding

KEY = "client-key-0123456789abcdef"
DEFAULTS = {
    "schema_version": 1,
    "wizard_completed": False,
    "wizard_step": 1,
    "default_provider": None,
    "opencode_path": None,
}


@pytest.fixture(autouse=True)
def clean_desktop_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in list(os.environ):
        if name.upper().startswith(("FP_", "GIGA_", "YANDEX_")) or name.upper() in {
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
        }:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(up, "state_dir", lambda: tmp_path / "state")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        desktop.doctor,
        "browser_readiness",
        lambda env=None: {"available": False, "channel": None},
    )
    monkeypatch.setattr(shutil, "which", lambda name: None)


def _run_ctl(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any], str]:
    code = contract_cli.main(list(argv))
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.endswith("\n")
    assert captured.out.count("\n") == 1
    payload = json.loads(captured.out)
    return code, payload, captured.out


def _settings_file(tmp_path: Path) -> Path:
    return tmp_path / "state" / "desktop.json"


def _write_settings(tmp_path: Path, data: object) -> Path:
    path = _settings_file(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _write_env(tmp_path: Path) -> Path:
    path = tmp_path / ".env"
    path.write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_API_KEYS={KEY}\n"
        "FP_ALLOW_ANONYMOUS=false\nFP_ADMIN_API_KEY=\nFP_LOCAL_UI=1\n",
        encoding="utf-8",
    )
    return path


def test_settings_get_missing_returns_defaults_read_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload, _out = _run_ctl(capsys, "settings", "get")

    assert code == 0
    assert payload["command"] == "settings get"
    assert payload["data"] == {
        "path": "state/desktop.json",
        "settings": DEFAULTS,
    }
    assert not _settings_file(tmp_path).exists()
    assert not (tmp_path / "state").exists()


def test_settings_get_and_wizard_state_do_not_create_settings_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    lock_path = state_dir / desktop.SETTINGS_LOCK_FILENAME

    code, payload, _out = _run_ctl(capsys, "settings", "get")
    assert code == 0
    assert payload["data"]["settings"] == DEFAULTS
    assert not lock_path.exists()

    _write_settings(tmp_path, {**DEFAULTS, "default_provider": "qwen"})
    code, payload, _out = _run_ctl(capsys, "settings", "get")
    assert code == 0
    assert payload["data"]["settings"]["default_provider"] == "qwen"
    assert not lock_path.exists()

    code, payload, _out = _run_ctl(capsys, "wizard", "state")
    assert code == 0
    assert payload["data"]["provider"] == "qwen"
    assert not lock_path.exists()


def test_settings_set_roundtrip_partial_atomic_and_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "env-secret-0123456789abcdef"
    monkeypatch.setenv("FP_API_KEYS", secret)

    code, payload, out = _run_ctl(
        capsys,
        "settings",
        "set",
        "--wizard-completed",
        "true",
        "--wizard-step",
        "3",
        "--default-provider",
        "deepseek",
        "--opencode-path",
        "C:/Tools/opencode.exe",
    )

    assert code == 0
    assert payload["command"] == "settings set"
    expected = {
        "schema_version": 1,
        "wizard_completed": True,
        "wizard_step": 3,
        "default_provider": "deepseek",
        "opencode_path": "C:/Tools/opencode.exe",
    }
    assert payload["data"] == {"path": "state/desktop.json", "settings": expected}
    path = _settings_file(tmp_path)
    assert json.loads(path.read_text(encoding="utf-8")) == expected
    raw_file = path.read_text(encoding="utf-8")
    assert secret not in out
    assert secret not in raw_file
    assert sorted(item.name for item in path.parent.iterdir()) == ["desktop.json", "desktop.lock"]
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    code, payload, _out = _run_ctl(capsys, "settings", "set", "--wizard-step", "4")
    assert code == 0
    assert payload["data"]["settings"] == {**expected, "wizard_step": 4}

    code, payload, _out = _run_ctl(
        capsys,
        "settings",
        "set",
        "--default-provider",
        "null",
        "--opencode-path",
        "null",
    )
    assert code == 0
    assert payload["data"]["settings"] == {
        **expected,
        "wizard_step": 4,
        "default_provider": None,
        "opencode_path": None,
    }
    assert json.loads(path.read_text(encoding="utf-8")) == payload["data"]["settings"]


@pytest.mark.parametrize(
    "extra",
    [
        ("--wizard-step", "0"),
        ("--wizard-step", "6"),
        ("--wizard-step", "-1"),
        ("--default-provider", ""),
        ("--default-provider", "   "),
        ("--default-provider", "bad/provider"),
        ("--default-provider", "x" * 65),
        ("--opencode-path", ""),
        ("--opencode-path", "relative/opencode"),
    ],
)
def test_settings_set_invalid_values_are_settings_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: tuple[str, str],
) -> None:
    code, payload, out = _run_ctl(capsys, "settings", "set", *extra)

    assert code == 1
    assert payload["command"] == "settings set"
    assert payload["ok"] is False
    assert payload["error"]["code"] == "settings_error"
    assert payload["error"]["message"]
    assert not _settings_file(tmp_path).exists()
    out.encode("ascii")


def test_settings_set_invalid_value_leafs_existing_file_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_settings(tmp_path, {**DEFAULTS, "wizard_step": 2})
    before = path.read_bytes()

    code, payload, _out = _run_ctl(capsys, "settings", "set", "--wizard-step", "9")

    assert code == 1
    assert payload["error"]["code"] == "settings_error"
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "argv",
    [
        ("settings", "set", "--wizard-step", "abc"),
        ("settings", "set", "--wizard-completed", "maybe"),
        ("settings", "set", "--wizard-step"),
        ("settings", "set", "--bogus"),
        ("settings", "get", "--bogus"),
        ("wizard",),
    ],
)
def test_settings_bad_cli_arguments_are_usage_error(
    capsys: pytest.CaptureFixture[str], argv: tuple[str, ...]
) -> None:
    code, payload, _out = _run_ctl(capsys, *argv)

    assert code == 2
    assert payload["ok"] is False
    assert payload["error"]["code"] == "usage_error"


@pytest.mark.parametrize(
    ("content", "needle"),
    [
        (b"{broken", "not valid JSON"),
        (b"\xff\xfe", "not valid UTF-8"),
        (b"[]", "JSON object"),
        (json.dumps({"schema_version": 2}).encode(), "schema_version"),
        (json.dumps({"schema_version": 1, "wizard_step": 9}).encode(), "wizard_step"),
        (json.dumps({"schema_version": 1, "wizard_completed": "yes"}).encode(), "wizard_completed"),
    ],
)
def test_settings_malformed_file_is_settings_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    content: bytes,
    needle: str,
) -> None:
    path = _settings_file(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    before = path.read_bytes()

    code, payload, out = _run_ctl(capsys, "settings", "get")

    assert code == 1
    assert payload["command"] == "settings get"
    assert payload["error"]["code"] == "settings_error"
    assert needle in payload["error"]["message"]
    assert path.read_bytes() == before
    out.encode("ascii")

    code, payload, _out = _run_ctl(capsys, "settings", "set", "--wizard-step", "2")
    assert code == 1
    assert payload["error"]["code"] == "settings_error"
    assert path.read_bytes() == before


def test_settings_unknown_keys_ignored_on_read_and_dropped_on_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_settings(
        tmp_path,
        {
            **DEFAULTS,
            "wizard_step": 2,
            "extra_key": "do-not-return",
            "extra_object": {"secret": "do-not-return"},
        },
    )

    code, payload, out = _run_ctl(capsys, "settings", "get")

    assert code == 0
    assert payload["data"]["settings"] == {**DEFAULTS, "wizard_step": 2}
    assert "do-not-return" not in out

    code, payload, _out = _run_ctl(capsys, "settings", "set", "--wizard-completed", "true")
    assert code == 0
    assert json.loads(path.read_text(encoding="utf-8")) == {
        **DEFAULTS,
        "wizard_completed": True,
        "wizard_step": 2,
    }


def test_settings_rejects_link_like_parent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(desktop, "is_link_like", lambda path: path.name == "state")

    code, payload, _out = _run_ctl(capsys, "settings", "get")
    assert code == 1
    assert payload["error"]["code"] == "settings_error"

    code, payload, _out = _run_ctl(capsys, "settings", "set", "--wizard-step", "2")
    assert code == 1
    assert payload["error"]["code"] == "settings_error"


def test_settings_rejects_link_like_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_settings(tmp_path, DEFAULTS)
    monkeypatch.setattr(desktop, "is_link_like", lambda candidate: candidate == path)

    code, payload, _out = _run_ctl(capsys, "settings", "get")
    assert code == 1
    assert payload["error"]["code"] == "settings_error"

    code, payload, _out = _run_ctl(capsys, "settings", "set", "--wizard-step", "2")
    assert code == 1
    assert payload["error"]["code"] == "settings_error"


def test_settings_rejects_symlink_without_reading_target(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    target = tmp_path / "outside.json"
    target.write_text(json.dumps({**DEFAULTS, "wizard_step": 5}), encoding="utf-8")
    link = state / "desktop.json"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create a symlink in this environment")
    before = target.read_bytes()

    code, payload, _out = _run_ctl(capsys, "settings", "get")

    assert code == 1
    assert payload["error"]["code"] == "settings_error"
    assert target.read_bytes() == before

    code, payload, _out = _run_ctl(capsys, "settings", "set", "--wizard-step", "2")
    assert code == 1
    assert payload["error"]["code"] == "settings_error"
    assert target.read_bytes() == before


def test_settings_rejects_non_regular_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _settings_file(tmp_path)
    path.mkdir(parents=True)

    code, payload, _out = _run_ctl(capsys, "settings", "get")

    assert code == 1
    assert payload["error"]["code"] == "settings_error"


def _write_auth_store(tmp_path: Path, providers: tuple[str, ...]) -> None:
    path = tmp_path / "secrets" / "tokens.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    entries = {
        name: {"token": ("t" * 48), "updated_at": "2026-01-01T00:00:00Z"} for name in providers
    }
    path.write_text(
        json.dumps({"version": 1, "providers": entries}),
        encoding="utf-8",
    )


def test_wizard_state_fresh_is_read_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload, _out = _run_ctl(capsys, "wizard", "state")

    assert code == 0
    assert payload["command"] == "wizard state"
    assert payload["data"] == {
        "completed": False,
        "step": 1,
        "provider": None,
        "env_exists": False,
        "client_key_configured": False,
        "auth_configured": [],
        "browser_ready": False,
        "opencode_found": False,
    }
    assert not _settings_file(tmp_path).exists()
    assert not (tmp_path / "state").exists()


def test_wizard_state_uses_env_file_for_browser_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env_path = _write_env(tmp_path)
    env_path.write_text(
        env_path.read_text(encoding="utf-8")
        + "PLAYWRIGHT_BROWSERS_PATH=/from-env-browsers\n"
        + "FP_AUTH_BROWSER_CHANNEL=chromium\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    seen: list[dict[str, str]] = []

    def readiness(env: Any = None) -> dict[str, Any]:
        values = dict(env or {})
        seen.append(values)
        return {
            "available": values.get("PLAYWRIGHT_BROWSERS_PATH") == "/from-env-browsers"
            and values.get("FP_AUTH_BROWSER_CHANNEL") == "chromium",
            "channel": "chromium",
        }

    monkeypatch.setattr(desktop.doctor, "browser_readiness", readiness)

    code, payload, _out = _run_ctl(capsys, "wizard", "state")
    assert code == 0
    assert payload["data"]["browser_ready"] is True
    assert seen[-1]["PLAYWRIGHT_BROWSERS_PATH"] == "/from-env-browsers"
    assert seen[-1]["FP_AUTH_BROWSER_CHANNEL"] == "chromium"

    code, payload, _out = _run_ctl(capsys, "browser", "status")
    assert code == 0
    assert payload["data"]["available"] is True
    assert payload["data"]["channel"] == "chromium"
    assert seen[-1]["PLAYWRIGHT_BROWSERS_PATH"] == "/from-env-browsers"
    assert seen[-1]["FP_AUTH_BROWSER_CHANNEL"] == "chromium"


def test_wizard_state_uses_configured_helpers_and_stored_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_env(tmp_path)
    _write_auth_store(tmp_path, ("qwen", "deepseek"))
    _write_settings(
        tmp_path,
        {
            **DEFAULTS,
            "wizard_step": 3,
            "default_provider": "deepseek",
        },
    )
    monkeypatch.setattr(
        desktop.doctor,
        "browser_readiness",
        lambda env=None: {"available": True, "channel": "chrome"},
    )
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: "C:/Tools/opencode.exe" if name == "opencode" else None,
    )

    code, payload, out = _run_ctl(capsys, "wizard", "state")

    assert code == 0
    assert payload["data"] == {
        "completed": False,
        "step": 3,
        "provider": "deepseek",
        "env_exists": True,
        "client_key_configured": True,
        "auth_configured": ["deepseek", "qwen"],
        "browser_ready": True,
        "opencode_found": True,
    }
    assert KEY not in out


def test_wizard_state_completed_forces_step_five(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_settings(
        tmp_path,
        {**DEFAULTS, "wizard_completed": True, "wizard_step": 2, "default_provider": "qwen"},
    )

    code, payload, _out = _run_ctl(capsys, "wizard", "state")

    assert code == 0
    assert payload["data"]["completed"] is True
    assert payload["data"]["step"] == 5
    assert payload["data"]["provider"] == "qwen"


def test_wizard_step_heuristics_when_stored_step_invalid() -> None:
    base = {
        "wizard_completed": False,
        "wizard_step": 99,
    }
    kwargs = {
        "env_exists": True,
        "client_key_configured": True,
        "auth_configured": ["deepseek"],
        "browser_ready": True,
        "opencode_found": True,
    }
    assert desktop.resolve_wizard_step(base, **{**kwargs, "env_exists": False}) == 1
    assert desktop.resolve_wizard_step(base, **{**kwargs, "client_key_configured": False}) == 1
    assert desktop.resolve_wizard_step(base, **{**kwargs, "auth_configured": []}) == 2
    assert desktop.resolve_wizard_step(base, **{**kwargs, "browser_ready": False}) == 3
    assert desktop.resolve_wizard_step(base, **{**kwargs, "opencode_found": False}) == 4
    assert desktop.resolve_wizard_step(base, **kwargs) == 5
    assert desktop.resolve_wizard_step({**base, "wizard_completed": True}, **kwargs) == 5


def test_wizard_state_malformed_settings_is_settings_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _settings_file(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken", encoding="utf-8")

    code, payload, _out = _run_ctl(capsys, "wizard", "state")

    assert code == 1
    assert payload["command"] == "wizard state"
    assert payload["error"]["code"] == "settings_error"


def _serve_status(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> None:
    monkeypatch.setattr(
        status,
        "_new_client",
        lambda: httpx.Client(
            transport=httpx.MockTransport(handler),
            timeout=3.0,
            follow_redirects=False,
            trust_env=False,
        ),
    )


def test_status_gateway_reports_live_pid_and_paused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".env").write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_ALLOW_ANONYMOUS=true\n",
        encoding="utf-8",
    )
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "gateway.pid").write_text("12345\n", encoding="utf-8")
    from freeproxy import status

    monkeypatch.setattr(status.state, "pid_alive", lambda pid: pid == 12345)
    monkeypatch.setattr(status, "_is_gateway_process", lambda pid: pid == 12345)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "paused": True})
        if request.url.path == "/readyz":
            return httpx.Response(503, json={"status": "paused", "paused": True})
        raise AssertionError(f"unexpected path {request.url.path}")

    _serve_status(monkeypatch, handler)

    code, payload, _out = _run_ctl(capsys, "status")

    assert code == 0
    gateway = payload["data"]["gateway"]
    assert gateway["pid"] == 12345
    assert gateway["stale_pid"] is None
    assert gateway["paused"] is True


def test_status_gateway_paused_false_and_null_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".env").write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_ALLOW_ANONYMOUS=true\n",
        encoding="utf-8",
    )

    def healthy(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready", "providers": {}})
        raise AssertionError(f"unexpected path {request.url.path}")

    _serve_status(monkeypatch, healthy)
    code, payload, _out = _run_ctl(capsys, "status")
    assert code == 0
    assert payload["data"]["gateway"]["paused"] is False
    assert payload["data"]["gateway"]["pid"] is None
    assert payload["data"]["gateway"]["stale_pid"] is None

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    _serve_status(monkeypatch, down)
    code, payload, _out = _run_ctl(capsys, "status")
    assert code == 0
    assert payload["data"]["gateway"]["up"] is False
    assert payload["data"]["gateway"]["paused"] is None


def test_status_gateway_stale_pid_and_no_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".env").write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_ALLOW_ANONYMOUS=true\n",
        encoding="utf-8",
    )
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "gateway.pid").write_text("22222\n", encoding="utf-8")
    from freeproxy import status

    monkeypatch.setattr(status.state, "pid_alive", lambda pid: False)
    monkeypatch.setattr(
        status,
        "_new_client",
        lambda: pytest.fail("--no-network must not create an HTTP client"),
    )

    code, payload, _out = _run_ctl(capsys, "status", "--no-network")

    assert code == 0
    gateway = payload["data"]["gateway"]
    assert gateway["checked"] is False
    assert gateway["pid"] is None
    assert gateway["stale_pid"] == 22222
    assert gateway["paused"] is None


def test_start_without_force_reports_start_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_env(tmp_path)
    monkeypatch.setattr(
        up,
        "run_checks",
        lambda **kwargs: [Finding(ERROR, "env", "broken test finding", "fix it")],
    )
    monkeypatch.setattr(
        up.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("blocked start must not spawn"),
    )

    code, payload, _out = _run_ctl(capsys, "start")

    assert code == 1
    assert payload["command"] == "start"
    assert payload["error"]["code"] == "start_blocked"


def test_start_with_force_continues_past_doctor_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_env(tmp_path)
    monkeypatch.setattr(
        up,
        "run_checks",
        lambda **kwargs: [Finding(ERROR, "env", "broken test finding", "fix it")],
    )
    monkeypatch.setattr(up, "_port_is_free", lambda host, port: True)
    monkeypatch.setattr(
        up.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("healthy gateway must be reused"),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": []})
        raise AssertionError(f"unexpected path {request.url.path}")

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

    code, payload, _out = _run_ctl(capsys, "start", "--force")

    assert code == 0
    assert payload["command"] == "start"
    assert payload["data"]["action"] == "reused"
    assert KEY not in json.dumps(payload)


def test_start_and_restart_force_flags_thread_to_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: list[dict[str, Any]] = []

    def fake_run(**kwargs: Any) -> up.UpResult:
        captured.append(dict(kwargs))
        return up.UpResult(
            origin="http://127.0.0.1:8080",
            log_path=None,
            provider_count=0,
            opencode="skipped",
            pid=None,
            action="reused",
            ready=True,
            providers=[],
        )

    monkeypatch.setattr(lifecycle.up, "run_noninteractive", fake_run)
    monkeypatch.setattr(
        lifecycle.down,
        "stop_gateway",
        lambda *, force=False, dry_run=False: (
            lifecycle.down.DownResult(
                running=False, pid=None, action="none", stopped=False, detail=""
            ),
            0,
        ),
    )

    code, _payload, _out = _run_ctl(capsys, "start")
    assert code == 0
    code, _payload, _out = _run_ctl(capsys, "start", "--force")
    assert code == 0
    code, _payload, _out = _run_ctl(capsys, "restart", "--force")
    assert code == 0

    assert [item["force"] for item in captured] == [False, True, True]
    assert all("timeout" in item and "allow_insecure_http" in item for item in captured)


@pytest.mark.parametrize(
    "path",
    [
        r"C:\Tools\opencode.exe",
        "/opt/opencode/bin/opencode",
    ],
)
def test_settings_preserve_opencode_path_verbatim(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], path: str
) -> None:
    code, payload, out = _run_ctl(capsys, "settings", "set", "--opencode-path", path)

    assert code == 0
    assert payload["data"]["settings"]["opencode_path"] == path
    assert payload["data"]["settings"]["opencode_path"] != "[path]"
    assert "[path]" not in out

    code, payload, out = _run_ctl(capsys, "settings", "get")
    assert code == 0
    assert payload["data"]["settings"]["opencode_path"] == path
    assert "[path]" not in out


def test_settings_accepts_utf8_bom(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _settings_file(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps({**DEFAULTS, "wizard_step": 2}).encode("utf-8")
    path.write_bytes(b"\xef\xbb\xbf" + content)

    code, payload, _out = _run_ctl(capsys, "settings", "get")

    assert code == 0
    assert payload["data"]["settings"]["wizard_step"] == 2


def test_settings_rejects_oversized_serialized_write_without_replacing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = _write_settings(tmp_path, {**DEFAULTS, "wizard_step": 2})
    before = path.read_bytes()
    monkeypatch.setattr(desktop, "MAX_SETTINGS_BYTES", 120)
    long_path = "/opt/" + "x" * 150

    code, payload, _out = _run_ctl(capsys, "settings", "set", "--opencode-path", long_path)

    assert code == 1
    assert payload["error"]["code"] == "settings_error"
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("opencode_path", "bad\x00path"),
        ("opencode_path", "relative/path"),
        ("opencode_path", "/opt/" + "x" * 4096),
        ("default_provider", "bad id"),
        ("default_provider", "x" * 65),
    ],
)
def test_settings_update_validates_values_directly(key: str, value: Any) -> None:
    with pytest.raises(desktop.SettingsError):
        desktop.update_settings({key: value})


def test_wizard_state_heuristics_ignore_default_step_without_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_env(tmp_path)
    _write_auth_store(tmp_path, ("qwen",))
    monkeypatch.setattr(
        desktop.doctor,
        "browser_readiness",
        lambda env=None: {"available": True, "channel": "chrome"},
    )
    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/opencode" if name == "opencode" else None
    )

    code, payload, _out = _run_ctl(capsys, "wizard", "state")
    assert code == 0
    assert payload["data"]["step"] == 5

    # A valid file without wizard_step still uses heuristics, not default 1.
    _write_settings(
        tmp_path,
        {
            key: value
            for key, value in {**DEFAULTS, "default_provider": "deepseek"}.items()
            if key != "wizard_step"
        },
    )

    code, payload, _out = _run_ctl(capsys, "wizard", "state")
    assert code == 0
    assert payload["data"]["step"] == 5


def test_wizard_step_not_persisted_by_unrelated_settings_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_env(tmp_path)
    _write_auth_store(tmp_path, ("qwen",))
    monkeypatch.setattr(
        desktop.doctor,
        "browser_readiness",
        lambda env=None: {"available": True, "channel": "chrome"},
    )
    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/opencode" if name == "opencode" else None
    )

    code, payload, _out = _run_ctl(capsys, "settings", "set", "--default-provider", "deepseek")
    assert code == 0
    assert payload["data"]["settings"]["default_provider"] == "deepseek"
    written = json.loads(_settings_file(tmp_path).read_text(encoding="utf-8"))
    assert "wizard_step" not in written

    code, payload, _out = _run_ctl(capsys, "wizard", "state")
    assert code == 0
    assert payload["data"]["step"] == 5

    code, payload, _out = _run_ctl(capsys, "settings", "set", "--wizard-step", "3")
    assert code == 0
    assert payload["data"]["settings"]["wizard_step"] == 3
    assert json.loads(_settings_file(tmp_path).read_text(encoding="utf-8"))["wizard_step"] == 3

    # An explicitly stored step is preserved by later unrelated writes.
    code, _payload, _out = _run_ctl(capsys, "settings", "set", "--default-provider", "qwen")
    assert code == 0
    assert json.loads(_settings_file(tmp_path).read_text(encoding="utf-8"))["wizard_step"] == 3


def test_settings_replace_permission_error_retries_then_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_settings(tmp_path, {**DEFAULTS, "wizard_step": 1})
    real_replace = os.replace
    attempts = 0
    sleeps: list[float] = []

    def flaky_replace(source: Any, destination: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PermissionError(13, "busy")
        real_replace(source, destination)

    monkeypatch.setattr(desktop.os, "replace", flaky_replace)
    monkeypatch.setattr(desktop.time, "sleep", sleeps.append)

    code, payload, _out = _run_ctl(capsys, "settings", "set", "--wizard-step", "2")

    assert code == 0
    assert payload["data"]["settings"]["wizard_step"] == 2
    assert json.loads(path.read_text(encoding="utf-8"))["wizard_step"] == 2
    assert attempts == 2
    assert sleeps == [desktop.SETTINGS_REPLACE_RETRY_DELAYS[0]]


def test_settings_replace_permission_error_exhausted_is_busy_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_settings(tmp_path, {**DEFAULTS, "wizard_step": 1})
    before = path.read_bytes()
    sleeps: list[float] = []

    def always_busy(source: Any, destination: Any) -> None:
        raise PermissionError(13, "busy")

    monkeypatch.setattr(desktop.os, "replace", always_busy)
    monkeypatch.setattr(desktop.time, "sleep", sleeps.append)

    code, payload, _out = _run_ctl(capsys, "settings", "set", "--wizard-step", "2")

    assert code == 1
    assert payload["error"]["code"] == "settings_error"
    assert "busy" in payload["error"]["message"]
    assert "try again" in payload["error"]["message"]
    assert path.read_bytes() == before
    assert len(sleeps) == len(desktop.SETTINGS_REPLACE_RETRY_DELAYS)
    assert not list(path.parent.glob(".*.tmp"))
    # The lock was released on failure.
    with desktop._acquire_settings_lock(path.parent / desktop.SETTINGS_LOCK_FILENAME):  # noqa: SLF001
        pass


def test_settings_reader_does_not_wait_for_settings_lock(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    path = state_dir / "desktop.json"
    path.write_text(json.dumps({**DEFAULTS, "default_provider": "qwen"}), encoding="utf-8")
    holder = desktop._acquire_settings_lock(state_dir / desktop.SETTINGS_LOCK_FILENAME)  # noqa: SLF001
    result: list[dict[str, Any]] = []
    reader = threading.Thread(target=lambda: result.append(desktop.load_settings()))
    try:
        reader.start()
        reader.join(timeout=2.0)
        assert not reader.is_alive()
    finally:
        holder.release()
    assert result and result[0]["default_provider"] == "qwen"


def test_settings_reader_retries_transient_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_settings(tmp_path, {**DEFAULTS, "default_provider": "qwen"})
    real_open = desktop.os.open
    attempts = 0
    sleeps: list[float] = []

    def flaky_open(*args: Any, **kwargs: Any) -> int:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PermissionError(13, "busy")
        return real_open(*args, **kwargs)

    monkeypatch.setattr(desktop.os, "open", flaky_open)
    monkeypatch.setattr(desktop.time, "sleep", sleeps.append)

    assert desktop.load_settings()["default_provider"] == "qwen"
    assert attempts == 2
    assert sleeps == [desktop.SETTINGS_READ_RETRY_DELAYS[0]]


def test_settings_reader_permission_error_exhausted_is_settings_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_settings(tmp_path, {**DEFAULTS, "default_provider": "qwen"})
    sleeps: list[float] = []

    def always_denied(*args: Any, **kwargs: Any) -> int:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(desktop.os, "open", always_denied)
    monkeypatch.setattr(desktop.time, "sleep", sleeps.append)

    with pytest.raises(desktop.SettingsError) as excinfo:
        desktop.load_settings()

    assert "cannot read the desktop settings file" in excinfo.value.message
    assert len(sleeps) == len(desktop.SETTINGS_READ_RETRY_DELAYS)


def test_settings_concurrent_reader_and_writer_do_not_fail(tmp_path: Path) -> None:
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            for index in range(20):
                provider = "qwen" if index % 2 else "deepseek"
                desktop.update_settings({"default_provider": provider})
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def reader() -> None:
        try:
            for _ in range(80):
                settings = desktop.load_settings()
                assert settings["schema_version"] == 1
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer), threading.Thread(target=reader)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert all(not thread.is_alive() for thread in threads)
    assert not errors
    assert desktop.load_settings()["default_provider"] in {"deepseek", "qwen"}


def test_settings_update_serializes_read_modify_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    lock_path = state_dir / desktop.SETTINGS_LOCK_FILENAME
    holder = desktop._acquire_settings_lock(lock_path)  # noqa: SLF001
    done = threading.Event()
    result: list[dict[str, Any]] = []

    def worker() -> None:
        result.append(desktop.update_settings({"default_provider": "qwen"}))
        done.set()

    thread = threading.Thread(target=worker)
    try:
        thread.start()
        time.sleep(0.15)
        assert not done.is_set()
    finally:
        holder.release()
    thread.join(timeout=5)
    assert done.is_set()
    assert result and result[0]["default_provider"] == "qwen"
    assert desktop.load_settings()["default_provider"] == "qwen"

    code, payload, _out = _run_ctl(capsys, "settings", "get")
    assert code == 0
    assert payload["data"]["settings"]["default_provider"] == "qwen"


def test_status_pid_fields_only_for_local_default_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "gateway.pid").write_text("12345\n", encoding="utf-8")
    monkeypatch.setattr(status.state, "pid_alive", lambda pid: True)
    monkeypatch.setattr(status, "_is_gateway_process", lambda pid: pid == 12345)

    remote = status.collect(
        cwd=tmp_path,
        include_network=False,
        base_url="http://remote.example:8080",
    )
    assert remote["gateway"]["pid"] is None
    assert remote["gateway"]["stale_pid"] is None

    local = status.collect(
        cwd=tmp_path,
        include_network=False,
        base_url="http://127.0.0.1:8080",
    )
    assert local["gateway"]["pid"] == 12345


def test_status_current_python_pid_is_not_reported_as_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "gateway.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    monkeypatch.setattr(status.state, "pid_alive", lambda pid: pid == os.getpid())

    data = status.collect(
        cwd=tmp_path,
        include_network=False,
        base_url="http://127.0.0.1:8080",
    )

    assert data["gateway"]["pid"] is None
    assert data["gateway"]["stale_pid"] == os.getpid()


def test_status_live_foreign_pid_is_reported_as_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "gateway.pid").write_text("12345\n", encoding="utf-8")
    monkeypatch.setattr(status.state, "pid_alive", lambda pid: True)
    monkeypatch.setattr(status, "_is_gateway_process", lambda pid: False)

    data = status.collect(
        cwd=tmp_path,
        include_network=False,
        base_url="http://127.0.0.1:8080",
    )

    assert data["gateway"]["pid"] is None
    assert data["gateway"]["stale_pid"] == 12345


def test_status_paused_false_for_reachable_json_without_bool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".env").write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_ALLOW_ANONYMOUS=true\n",
        encoding="utf-8",
    )

    def list_json(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json=[])
        raise httpx.ConnectError("down", request=request)

    _serve_status(monkeypatch, list_json)
    code, payload, _out = _run_ctl(capsys, "status")
    assert code == 0
    assert payload["data"]["gateway"]["paused"] is False
