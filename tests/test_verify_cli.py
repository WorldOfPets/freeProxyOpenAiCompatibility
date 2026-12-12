from __future__ import annotations

import json
import stat
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

import freeproxy.verification.cli as cli
from freeproxy.auth.capture import AuthCaptureError
from freeproxy.auth.paths import AuthPaths
from freeproxy.verification.browser import _ensure_profile_dir


def _session(
    session_id: str = "ver_1",
    *,
    provider: str = "qwen",
    status: str = "pending",
    action: str = "browser_captcha",
) -> dict[str, Any]:
    return {
        "id": session_id,
        "provider": provider,
        "reason": "captcha",
        "action": action,
        "status": status,
        "request_ids": ["req-1"],
        "model": "qwen3.7-max",
        "route": "qwen/qwen3.7-max",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "expires_at": "2026-01-01T00:10:00Z",
        "attempts": 1,
        "last_error": "captcha_failed",
        "waiters": 0,
        "command": f"uv run freeproxy-verify --session {session_id}",
    }


class FakeAdminClient:
    sessions: list[dict[str, Any]] = []
    instances: list[FakeAdminClient] = []

    def __init__(self, base_url: str, admin_key: str, timeout: float) -> None:
        self.base_url = base_url
        self.admin_key = admin_key
        self.timeout = timeout
        self.calls: list[tuple[str, str | None]] = []
        FakeAdminClient.instances.append(self)

    async def aclose(self) -> None:
        return None

    async def list(self, provider: str | None = None) -> list[dict[str, Any]]:
        self.calls.append(("list", provider))
        if provider is None:
            return list(self.sessions)
        return [item for item in self.sessions if item["provider"] == provider]

    async def get(self, session_id: str) -> dict[str, Any]:
        self.calls.append(("get", session_id))
        for item in self.sessions:
            if item["id"] == session_id:
                return dict(item)
        raise cli.VerifyCliError("404: not found")

    async def prepare(self, session_id: str) -> dict[str, Any]:
        self.calls.append(("prepare", session_id))
        session = await self.get(session_id)
        session["status"] = "awaiting_human"
        session["instruction"] = "Пройдите проверку вручную."
        session["profile"] = {"profile_dir": "/tmp/profile", "browser_channel": "chrome"}
        return session

    async def complete(self, session_id: str) -> dict[str, Any]:
        self.calls.append(("complete", session_id))
        session = await self.get(session_id)
        session["status"] = "completed"
        return {"ok": True, "session": session}

    async def cancel(self, session_id: str) -> dict[str, Any]:
        self.calls.append(("cancel", session_id))
        session = await self.get(session_id)
        session["status"] = "cancelled"
        return session


@pytest.fixture(autouse=True)
def no_dotenv(monkeypatch):
    """Tests must never read the developer's real .env."""
    monkeypatch.setattr(cli, "_dotenv_config", lambda: {})


@pytest.fixture
def fake_admin(monkeypatch):
    FakeAdminClient.sessions = [_session()]
    FakeAdminClient.instances = []
    monkeypatch.setattr(cli, "AdminClient", FakeAdminClient)
    return FakeAdminClient


@pytest.fixture
def fake_paths(monkeypatch, tmp_path):
    paths = AuthPaths(store=tmp_path / "tokens.json", browser_dir=tmp_path / "browser")

    class FakeAuthPaths:
        @classmethod
        def from_env(cls, store=None):
            return paths

    monkeypatch.setattr(cli, "AuthPaths", FakeAuthPaths)
    return paths


@pytest.fixture
def fake_capture(monkeypatch):
    calls: list[str] = []

    async def capture(provider, paths, **kwargs):
        calls.append(provider)

    monkeypatch.setattr(cli, "capture_provider", capture)
    return calls


def _write_verify_egress_config(tmp_path: Path, *, provider: str = "qwen") -> Path:
    model = f"{provider}-model"
    config = {
        "version": 1,
        "providers": [
            {
                "id": provider,
                "name": f"{provider} native",
                "base_url": f"http://{provider}.native",
                "auth_mode": "none",
                "auth_required": False,
                "native": provider,
                "prefix": provider,
                "enabled": True,
                "models": [model],
                "default_model": model,
                "egress_proxy": True,
                "egress_browser": True,
            }
        ],
        "aliases": {"auto": [f"{provider}/{model}"]},
    }
    path = tmp_path / "providers.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def run(argv: list[str]) -> int:
    with pytest.raises(SystemExit) as info:
        cli.main(argv)
    return int(info.value.code)


def test_list_shows_active_sessions_without_secrets(fake_admin, capsys):
    FakeAdminClient.sessions = [
        _session("ver_1"),
        _session("ver_2", provider="qwen", status="completed"),
    ]
    assert run(["--list"]) == 0
    output = capsys.readouterr().out
    assert "ver_1" in output
    assert "ver_2" not in output
    assert "token" not in output.lower()
    assert "cookie" not in output.lower()


def test_list_json_includes_terminal_sessions(fake_admin, capsys):
    FakeAdminClient.sessions = [_session("ver_2", status="completed")]
    assert run(["--list", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["verifications"][0]["id"] == "ver_2"


def test_dry_run_does_not_prepare_or_open_browser(fake_admin, fake_capture, capsys):
    assert run(["--session", "ver_1", "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert "Would prepare" in output
    assert fake_capture == []
    assert all(call[0] != "prepare" for call in fake_admin.instances[0].calls)


def test_declining_confirmation_cancels_without_browser(
    fake_admin, fake_capture, fake_paths, monkeypatch
):
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert run(["--session", "ver_1"]) == 0
    assert fake_capture == []
    calls = fake_admin.instances[0].calls
    assert ("prepare", "ver_1") in calls
    assert ("cancel", "ver_1") in calls
    assert ("complete", "ver_1") not in calls


def test_confirming_opens_browser_captures_and_completes(
    fake_admin, fake_capture, fake_paths, monkeypatch
):
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert run(["--session", "ver_1", "--yes"]) == 0
    assert fake_capture == ["qwen"]
    assert ("complete", "ver_1") in fake_admin.instances[0].calls


def test_verification_capture_preserves_auth_epoch(fake_admin, fake_paths, monkeypatch):
    calls: list[tuple[str, dict[str, Any]]] = []

    async def capture(provider, paths, **kwargs):
        calls.append((provider, kwargs))

    monkeypatch.setattr(cli, "capture_provider", capture)
    monkeypatch.setattr("builtins.input", lambda prompt: "y")

    assert run(["--session", "ver_1", "--yes"]) == 0
    assert calls
    assert calls[0][0] == "qwen"
    assert calls[0][1]["rotate_auth_epoch"] is False


def test_no_open_skips_browser_and_completes_with_yes(fake_admin, fake_capture, fake_paths):
    assert run(["--session", "ver_1", "--no-open", "--yes"]) == 0
    assert fake_capture == []
    assert ("complete", "ver_1") in fake_admin.instances[0].calls


def test_verify_warns_when_egress_skips_auth_browser(
    fake_admin, fake_capture, fake_paths, monkeypatch, capsys, tmp_path
):
    FakeAdminClient.sessions = [_session(provider="qwen")]
    config_path = _write_verify_egress_config(tmp_path)
    monkeypatch.setattr(
        cli,
        "_dotenv_config",
        lambda: {
            "FP_PROXY_MODE": "egress",
            "FP_PROVIDERS_FILE": str(config_path),
            "FP_PROXY_URLS": "http://auth-user:auth-pass@proxy.example:8080",
        },
    )

    assert run(["--session", "ver_1", "--yes"]) == 0
    assert fake_capture == ["qwen"]
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "stays direct" in captured.err
    assert "auth-user" not in output
    assert "auth-pass" not in output
    assert "proxy.example" not in output


def test_verify_no_open_skips_egress_warning(
    fake_admin, fake_capture, fake_paths, monkeypatch, capsys, tmp_path
):
    FakeAdminClient.sessions = [_session(provider="qwen")]
    config_path = _write_verify_egress_config(tmp_path)
    monkeypatch.setattr(
        cli,
        "_dotenv_config",
        lambda: {
            "FP_PROXY_MODE": "egress",
            "FP_PROVIDERS_FILE": str(config_path),
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )

    assert run(["--session", "ver_1", "--no-open", "--yes"]) == 0
    assert fake_capture == []
    assert "stays direct" not in capsys.readouterr().err


def test_verify_dry_run_skips_egress_warning(
    fake_admin, fake_capture, fake_paths, monkeypatch, capsys, tmp_path
):
    FakeAdminClient.sessions = [_session(provider="qwen")]
    config_path = _write_verify_egress_config(tmp_path)
    monkeypatch.setattr(
        cli,
        "_dotenv_config",
        lambda: {
            "FP_PROXY_MODE": "egress",
            "FP_PROVIDERS_FILE": str(config_path),
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )

    assert run(["--session", "ver_1", "--dry-run"]) == 0
    assert fake_capture == []
    assert "stays direct" not in capsys.readouterr().err


def test_verify_skips_egress_warning_when_notice_fails(
    fake_admin, fake_capture, fake_paths, monkeypatch
):
    FakeAdminClient.sessions = [_session(provider="qwen")]

    def broken(*args: object, **kwargs: object) -> str:
        raise RuntimeError("notice failed")

    monkeypatch.setattr(cli, "auth_direct_notice", broken)

    assert run(["--session", "ver_1", "--yes"]) == 0
    assert fake_capture == ["qwen"]
    assert ("complete", "ver_1") in fake_admin.instances[0].calls


def test_verify_skips_egress_warning_when_pool_off(
    fake_admin, fake_capture, fake_paths, monkeypatch, capsys, tmp_path
):
    FakeAdminClient.sessions = [_session(provider="qwen")]
    config_path = _write_verify_egress_config(tmp_path)
    monkeypatch.setattr(
        cli,
        "_dotenv_config",
        lambda: {
            "FP_PROXY_MODE": "off",
            "FP_PROVIDERS_FILE": str(config_path),
        },
    )

    assert run(["--session", "ver_1", "--yes"]) == 0
    assert fake_capture == ["qwen"]
    assert "stays direct" not in capsys.readouterr().err


def test_capture_failure_cancels_session(fake_admin, fake_paths, monkeypatch):
    async def failing(provider, paths, **kwargs):
        raise AuthCaptureError("browser closed")

    monkeypatch.setattr(cli, "capture_provider", failing)
    assert run(["--session", "ver_1", "--yes"]) == 1
    calls = fake_admin.instances[0].calls
    assert ("cancel", "ver_1") in calls
    assert ("complete", "ver_1") not in calls


def test_provider_picks_newest_active_session(fake_admin, fake_capture, fake_paths, monkeypatch):
    FakeAdminClient.sessions = [
        _session("ver_1", status="completed"),
        _session("ver_2"),
    ]
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert run(["--provider", "qwen"]) == 0
    assert fake_admin.instances[0].calls[0] == ("list", "qwen")
    assert ("prepare", "ver_2") in fake_admin.instances[0].calls
    assert all(call[1] != "ver_1" for call in fake_admin.instances[0].calls)


def test_provider_without_session_fails(fake_admin, capsys):
    FakeAdminClient.sessions = []
    assert run(["--provider", "qwen"]) == 1
    assert "No pending verification session" in capsys.readouterr().err


def test_completed_session_is_a_noop(fake_admin, capsys):
    FakeAdminClient.sessions = [_session("ver_1", status="completed")]
    assert run(["--session", "ver_1"]) == 0
    assert "already completed" in capsys.readouterr().out.lower()


def test_terminal_session_fails_without_prepare(fake_admin, capsys):
    FakeAdminClient.sessions = [_session("ver_1", status="expired")]
    assert run(["--session", "ver_1"]) == 1
    assert "expired" in capsys.readouterr().err
    assert all(call[0] != "prepare" for call in fake_admin.instances[0].calls)


def test_json_session_requires_noninteractive_flag(fake_admin):
    with pytest.raises(SystemExit) as info:
        cli.main(["--session", "ver_1", "--json"])
    assert info.value.code == 2


def test_cli_error_is_json(fake_admin, capsys):
    FakeAdminClient.sessions = []
    assert run(["--session", "ver_missing", "--no-open", "--yes", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "404" in payload["error"]
    assert "ERROR:" not in captured.out


def test_list_error_is_json(fake_admin, monkeypatch, capsys):
    async def fail(self, provider: str | None = None) -> list[dict[str, Any]]:
        raise cli.VerifyCliError("403: forbidden")

    monkeypatch.setattr(FakeAdminClient, "list", fail)
    assert run(["--list", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "403" in payload["error"]
    assert "ERROR:" not in captured.out


def test_config_error_is_json(fake_admin, monkeypatch, capsys):
    def fail(*args: object, **kwargs: object) -> AuthPaths:
        raise ValueError("FP_AUTH_TIMEOUT_SECONDS must be greater than zero")

    monkeypatch.setattr(cli.AuthPaths, "from_env", fail)
    assert run(["--session", "ver_1", "--dry-run", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "greater than zero" in payload["error"]
    assert "Traceback" not in captured.out


def test_http_error_is_json(fake_admin, monkeypatch, capsys):
    async def fail(self, session_id: str) -> dict[str, Any]:
        raise httpx.ConnectError("refused", request=httpx.Request("GET", "http://test"))

    monkeypatch.setattr(FakeAdminClient, "get", fail)
    assert run(["--session", "ver_1", "--no-open", "--yes", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "gateway is unavailable" in payload["error"]
    assert "ERROR:" not in captured.out


@pytest.mark.parametrize(
    ("timeout", "message"),
    [
        ("0", "greater than zero"),
        ("-1", "greater than zero"),
        ("nan", "finite"),
        ("inf", "finite"),
    ],
)
def test_timeout_must_be_finite_and_positive(timeout: str, message: str, capsys):
    with pytest.raises(SystemExit) as info:
        cli.main(["--list", "--timeout", timeout])
    assert info.value.code == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    "base_url",
    [
        "not-a-url",
        "ftp://127.0.0.1:8080",
        "http://user:pass@127.0.0.1:8080",
        "http://127.0.0.1:8080/?x=1",
        "http://127.0.0.1:8080/#frag",
        "http://127.0.0.1:8080/v1",
    ],
)
def test_base_url_must_be_absolute_without_credentials_or_query(base_url: str, capsys):
    with pytest.raises(SystemExit) as info:
        cli.main(["--list", "--base-url", base_url])
    assert info.value.code == 2
    assert "base URL" in capsys.readouterr().err


def test_base_url_error_is_json(capsys):
    with pytest.raises(SystemExit) as info:
        cli.main(["--list", "--json", "--base-url", "not-a-url"])
    assert info.value.code == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "base URL" in payload["error"]


def test_admin_client_headers():
    client = cli.AdminClient("http://127.0.0.1:8080", "admin-key-long", 5)
    assert client._headers(post=False) == {"X-Admin-Key": "admin-key-long"}
    assert client._headers(post=True) == {"X-Admin-Key": "admin-key-long"}
    loopback = cli.AdminClient("http://127.0.0.1:8080", "", 5)
    assert loopback._headers(post=False) == {}
    assert loopback._headers(post=True) == {"X-FreeProxy-Admin": "true"}


def test_base_url_uses_host_and_port(monkeypatch):
    monkeypatch.setattr(cli, "_dotenv_config", lambda: {})
    assert cli._base_url(None) == "http://127.0.0.1:8080"
    assert cli._base_url("http://localhost:9000/") == "http://localhost:9000"


def test_admin_key_never_printed(fake_admin, capsys, monkeypatch):
    monkeypatch.setattr(
        cli,
        "_dotenv_config",
        lambda: {"FP_ADMIN_API_KEY": "super-secret-admin-key"},
    )
    assert run(["--list"]) == 0
    captured = capsys.readouterr()
    assert "super-secret-admin-key" not in captured.out
    assert "super-secret-admin-key" not in captured.err
    assert fake_admin.instances[0].admin_key == "super-secret-admin-key"


def test_json_session_output_is_one_object(fake_admin, fake_capture, fake_paths, capsys):
    assert run(["--session", "ver_1", "--no-open", "--yes", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["session"]["id"] == "ver_1"
    assert payload["session"]["status"] == "completed"
    assert "session" not in payload["session"]
    assert payload["prepared"]["id"] == "ver_1"
    assert fake_capture == []


def test_wildcard_host_normalises_to_loopback(monkeypatch):
    monkeypatch.setattr(cli, "_dotenv_config", lambda: {"FP_HOST": "0.0.0.0"})
    assert cli._base_url(None) == "http://127.0.0.1:8080"
    monkeypatch.setattr(cli, "_dotenv_config", lambda: {"FP_HOST": "::", "FP_PORT": "9000"})
    assert cli._base_url(None) == "http://127.0.0.1:9000"
    monkeypatch.setattr(cli, "_dotenv_config", lambda: {"FP_HOST": "[::]"})
    assert cli._base_url(None) == "http://127.0.0.1:8080"


def test_keyboard_interrupt_after_prepare_cancels_session(
    fake_admin, fake_paths, monkeypatch, capsys
):
    def interrupt(prompt):
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", interrupt)
    assert run(["--session", "ver_1"]) == 130
    calls = fake_admin.instances[0].calls
    assert ("prepare", "ver_1") in calls
    assert ("cancel", "ver_1") in calls
    assert ("complete", "ver_1") not in calls
    captured = capsys.readouterr()
    assert "Cancelled" in captured.err


def test_eof_after_prepare_cancels_session(fake_admin, fake_paths, monkeypatch, capsys):
    def eof(prompt):
        raise EOFError

    monkeypatch.setattr("builtins.input", eof)
    assert run(["--session", "ver_1"]) == 0
    calls = fake_admin.instances[0].calls
    assert ("cancel", "ver_1") in calls
    assert ("complete", "ver_1") not in calls
    assert "Cancelled" in capsys.readouterr().out


def test_complete_failure_cancels_session(fake_admin, fake_paths, monkeypatch, capsys):
    complete_calls: list[str] = []

    async def fail_complete(self, session_id):
        complete_calls.append(session_id)
        raise cli.VerifyCliError("409: session changed")

    monkeypatch.setattr(FakeAdminClient, "complete", fail_complete)
    assert run(["--session", "ver_1", "--no-open", "--yes"]) == 1
    calls = fake_admin.instances[0].calls
    assert complete_calls == ["ver_1"]
    assert ("cancel", "ver_1") in calls
    assert "Complete failed" in capsys.readouterr().err


def test_keyboard_interrupt_inside_prepare_cancels_session(
    fake_admin, fake_paths, monkeypatch, capsys
):
    async def interrupted(self, session_id):
        raise KeyboardInterrupt

    monkeypatch.setattr(FakeAdminClient, "prepare", interrupted)
    assert run(["--session", "ver_1"]) == 130
    calls = fake_admin.instances[0].calls
    assert ("cancel", "ver_1") in calls
    assert ("complete", "ver_1") not in calls
    assert "Cancelled" in capsys.readouterr().err


def test_prepare_error_cancels_best_effort(fake_admin, fake_paths, monkeypatch, capsys):
    async def failed(self, session_id):
        raise cli.VerifyCliError("409: session changed")

    monkeypatch.setattr(FakeAdminClient, "prepare", failed)
    assert run(["--session", "ver_1"]) == 1
    calls = fake_admin.instances[0].calls
    assert ("cancel", "ver_1") in calls
    assert ("complete", "ver_1") not in calls
    assert "409: session changed" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_capture_ignores_paths_outside_configured_secrets(
    fake_paths, fake_capture, tmp_path, capsys, monkeypatch
):
    captured: list[AuthPaths] = []

    async def capture(provider, paths, **kwargs):
        captured.append(paths)

    monkeypatch.setattr(cli, "capture_provider", capture)
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()

    await cli._capture_after_confirmation(
        "glm",
        yes=True,
        store_path=str(outside / "tokens.json"),
        profile_dir=str(outside / "glm"),
    )

    assert captured[0].store == fake_paths.store
    assert captured[0].browser_profile("glm") == fake_paths.browser_profile("glm")
    assert "ignoring token-store path" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_capture_ignores_root_level_admin_paths(fake_paths, tmp_path, capsys):
    captured: list[AuthPaths] = []

    async def capture(provider, paths, **kwargs):
        captured.append(paths)

    import freeproxy.verification.cli as cli_module

    original = cli_module.capture_provider
    cli_module.capture_provider = capture
    try:
        await cli._capture_after_confirmation(
            "glm",
            yes=True,
            store_path=str(fake_paths.secrets_dir),
            profile_dir=str(fake_paths.secrets_dir),
        )
    finally:
        cli_module.capture_provider = original

    assert captured[0].store == fake_paths.store
    assert captured[0].browser_profile("glm") == fake_paths.browser_profile("glm")
    assert "ignoring token-store path" in capsys.readouterr().err

    captured.clear()

    async def capture_again(provider, paths, **kwargs):
        captured.append(paths)

    cli_module.capture_provider = capture_again
    try:
        await cli._capture_after_confirmation(
            "glm",
            yes=True,
            profile_dir=str(fake_paths.browser_dir),
        )
    finally:
        cli_module.capture_provider = original
    assert captured[0].browser_profile("glm") == fake_paths.browser_profile("glm")
    assert "ignoring browser-profile path" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_capture_accepts_strictly_nested_paths_and_validates_metadata(
    fake_paths, monkeypatch
):
    captured: list[AuthPaths] = []

    async def capture(provider, paths, **kwargs):
        captured.append(paths)

    monkeypatch.setattr(cli, "capture_provider", capture)
    nested_store = fake_paths.secrets_dir / "nested" / "tokens.json"
    nested_profile = fake_paths.browser_dir / "glm"

    await cli._capture_after_confirmation(
        "glm",
        yes=True,
        store_path=str(nested_store),
        profile_dir=str(nested_profile),
        browser_channel="CHROMIUM",
        timeout_seconds=120,
    )

    assert captured[0].store == nested_store.resolve()
    assert captured[0].browser_profile("glm") == nested_profile.resolve()
    assert captured[0].browser_channel == "chromium"
    assert captured[0].timeout_seconds == 120


@pytest.mark.asyncio
async def test_capture_ignores_invalid_admin_metadata(fake_paths, monkeypatch):
    captured: list[AuthPaths] = []

    async def capture(provider, paths, **kwargs):
        captured.append(paths)

    monkeypatch.setattr(cli, "capture_provider", capture)
    await cli._capture_after_confirmation(
        "glm",
        yes=True,
        browser_channel="evil",
        timeout_seconds=99999,
    )

    assert captured[0].browser_channel == fake_paths.browser_channel
    assert captured[0].timeout_seconds == fake_paths.timeout_seconds


def test_cli_ignores_chrome_path_from_admin_response(fake_admin, fake_paths, monkeypatch, capsys):
    captured: list[AuthPaths] = []

    async def capture(provider, paths, **kwargs):
        captured.append(paths)

    async def evil_prepare(self, session_id):
        session = await self.get(session_id)
        session.update(
            status="awaiting_human",
            instruction="manual",
            profile_dir=str(fake_paths.browser_dir / "glm"),
            store_path=str(fake_paths.store),
            profile={
                "profile_dir": str(fake_paths.browser_dir / "glm"),
                "store_path": str(fake_paths.store),
                "chrome_path": "/tmp/evil-chrome",
            },
            chrome_path="/tmp/evil-chrome",
        )
        return session

    monkeypatch.setattr(cli, "capture_provider", capture)
    monkeypatch.setattr(FakeAdminClient, "prepare", evil_prepare)

    assert run(["--session", "ver_1", "--yes"]) == 0
    assert len(captured) == 1
    assert captured[0].chrome_path == fake_paths.chrome_path
    assert captured[0].browser_channel == fake_paths.browser_channel
    assert captured[0].timeout_seconds == fake_paths.timeout_seconds
    assert captured[0].browser_profile("glm") == fake_paths.browser_dir / "glm"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows does not expose POSIX directory modes; chmod only toggles read-only",
)
def test_browser_profile_dir_is_owner_only(tmp_path):
    paths = AuthPaths(store=tmp_path / "tokens.json", browser_dir=tmp_path / "browser")

    profile_dir = _ensure_profile_dir("glm", paths)

    assert profile_dir.is_dir()
    assert stat.S_IMODE(profile_dir.stat().st_mode) == 0o700


def test_browser_profile_dir_creates_private_profile_tree(tmp_path):
    paths = AuthPaths(
        store=tmp_path / "tokens.json",
        browser_dir=tmp_path / "nested" / "browser",
    )

    profile_dir = _ensure_profile_dir("glm", paths)

    assert profile_dir == paths.browser_profile("glm")
    assert profile_dir.is_dir()
    assert profile_dir.parent.is_dir()
    assert _ensure_profile_dir("glm", paths) == profile_dir
