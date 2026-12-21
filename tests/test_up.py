from __future__ import annotations

import json
import os
import socket
import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from dotenv import dotenv_values
from pydantic import ValidationError

from freeproxy import opencode, ports, up
from freeproxy.config import Settings
from freeproxy.doctor import ERROR, WARN, Finding
from freeproxy.http_safety import check_http_key_safety
from freeproxy.initializer import providers as initializer_providers
from tests.test_doctor import TEST_CA_PEM

from ._platform import (
    assert_mode,
    assert_private_mode,
    assert_symlink_target,
    requires_posix,
)

KEY = "client-key-0123456789abcdef"
ADMIN_KEY = "admin-key-0123456789abcdef"
REPO_PROVIDERS = Path(__file__).resolve().parents[1] / "config" / "providers.json"

# Captured before the autouse fixture replaces the module attribute.
_REAL_PORT_IS_FREE = up._port_is_free


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in list(os.environ):
        if name.startswith(("FP_", "GIGA_")):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setattr(opencode, "_SYSTEM_CONFIG_PATHS", ())
    # Never write logs/PIDs into the real home directory.
    monkeypatch.setattr(up, "state_dir", lambda: tmp_path / "state")
    # Never bind a real socket: tests stub the pre-flight port probe.
    monkeypatch.setattr(up, "_port_is_free", lambda host, port: True)
    # Keep the doctor offline by default; individual tests override it.
    monkeypatch.setattr(up, "run_checks", lambda **kwargs: [])
    # Default to a non-interactive terminal for the CA prompt and OpenCode.
    monkeypatch.setattr(up, "_is_interactive", lambda: False)
    monkeypatch.setattr(up, "_can_launch_opencode", lambda: False)
    # Never open a real browser from tests; individual tests override/capture.
    monkeypatch.setattr(up.webbrowser, "open", lambda url: True)


@pytest.fixture
def no_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("unexpected process spawn")

    monkeypatch.setattr(up.subprocess, "Popen", fail)


def _write_env(root: Path, *, extra: str = "", local_ui: bool = True) -> Path:
    path = root / ".env"
    lines = (
        f"FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_API_KEYS={KEY}\nFP_ALLOW_ANONYMOUS=false\n"
        + ("FP_ADMIN_API_KEY=\nFP_LOCAL_UI=1\n" if local_ui else "")
        + extra
    )
    path.write_text(lines, encoding="utf-8")
    return path


def _write_providers_config(root: Path) -> Path:
    target = root / "config" / "providers.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(REPO_PROVIDERS.read_text(encoding="utf-8"), encoding="utf-8")
    return target


def _write_custom_provider_config(
    root: Path,
    *,
    provider_id: str,
    native: str | None = None,
    auth_required: bool = True,
    api_key: str = "",
    auth_mode: str = "none",
    enabled: bool = True,
) -> Path:
    model = f"{provider_id}-chat"
    provider: dict[str, object] = {
        "id": provider_id,
        "name": f"{provider_id} custom",
        "base_url": f"http://{provider_id}.test/v1",
        "api_key": api_key,
        "auth_mode": auth_mode,
        "allow_insecure_http": bool(api_key and auth_mode != "none"),
        "auth_required": auth_required,
        "prefix": provider_id,
        "enabled": enabled,
        "models": [model],
        "default_model": model,
    }
    if native is not None:
        provider["native"] = native
    target = root / "config" / "providers.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            {
                "version": 1,
                "providers": [provider],
                "aliases": {"auto": [f"{provider_id}/{model}"]},
            }
        ),
        encoding="utf-8",
    )
    return target


def _write_auth_store(
    root: Path,
    provider: str = "deepseek",
    *,
    relative: str = "secrets/tokens.json",
    extra_providers: tuple[str, ...] = (),
) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    providers = {
        name: {
            "token": "t" * 40,
            "updated_at": "2026-01-01T00:00:00Z",
        }
        for name in (provider, *extra_providers)
    }
    path.write_text(
        json.dumps({"version": 1, "providers": providers}),
        encoding="utf-8",
    )
    return path


def _serve(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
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


def _handler(
    *,
    health: int | None = 200,
    models: int = 200,
    expected_key: str | None = KEY,
    anonymous: bool = False,
) -> Callable[[httpx.Request], httpx.Response]:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            if health is None:
                raise httpx.ConnectError("connection refused")
            return httpx.Response(health, json={"status": "ok"})
        if request.url.path == "/v1/models":
            if anonymous:
                assert request.headers.get("Authorization") is None
            elif expected_key is not None:
                assert request.headers.get("Authorization") == f"Bearer {expected_key}"
            else:
                assert request.headers.get("Authorization", "").startswith("Bearer ")
            return httpx.Response(models, json={"data": []})
        return httpx.Response(404)

    return handle


def _fake_popen(monkeypatch: pytest.MonkeyPatch, calls: list[tuple[list[str], dict[str, object]]]):
    class Process:
        pid = 4242

    def fake(args: list[str], **kwargs: object) -> Process:
        calls.append((args, kwargs))
        return Process()

    monkeypatch.setattr(up.subprocess, "Popen", fake)


class _RecordingProcess:
    """Stand-in for a spawned gateway that records terminate/wait/kill."""

    def __init__(self, *, pid: int = 4242, stubborn: bool = False) -> None:
        self.pid = pid
        self.terminated = False
        self.killed = False
        self.waits: list[float | None] = []
        self._stubborn = stubborn

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        if self._stubborn and not self.killed:
            raise subprocess.TimeoutExpired("gateway", timeout)
        return 0

    def kill(self) -> None:
        self.killed = True


def _spawn_recording(
    monkeypatch: pytest.MonkeyPatch,
    process: _RecordingProcess,
) -> list[tuple[list[str], dict[str, object]]]:
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake(args: list[str], **kwargs: object) -> _RecordingProcess:
        calls.append((args, kwargs))
        return process

    monkeypatch.setattr(up.subprocess, "Popen", fake)
    return calls


# ---------------------------------------------------------------------------
# Environment file


def test_dry_run_without_env_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(up, "run_checks", lambda **kwargs: (_ for _ in ()).throw(AssertionError))
    monkeypatch.setattr(
        up, "launch_opencode", lambda **kwargs: (_ for _ in ()).throw(AssertionError)
    )

    code = up.main(["--dry-run"])

    assert code == 0
    assert not (tmp_path / ".env").exists()
    output = capsys.readouterr().out
    assert "FreeProxyAPI up (dry run)" in output
    assert "No changes were made." in output
    assert "FreeProxyAPI ready" not in output


def test_creates_env_with_private_mode_and_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _serve(monkeypatch, _handler(expected_key=None))

    code = up.main(["--no-opencode"])

    assert code == 0
    env_file = tmp_path / ".env"
    assert env_file.is_file()
    assert_private_mode(env_file)
    values = dict(
        line.split("=", 1)
        for line in env_file.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert len(values["FP_API_KEYS"]) >= 32
    assert values["FP_ADMIN_API_KEY"] == ""
    assert values["FP_ALLOW_ANONYMOUS"] == "false"
    assert values["FP_LOCAL_UI"] == "1"
    assert not list(tmp_path.glob(".env.bak-*"))
    output = capsys.readouterr().out
    assert "client key stored in .env" in output
    assert "Cleared FP_ADMIN_API_KEY and set FP_LOCAL_UI=1" in output


def test_existing_env_is_not_rewritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_spawn: None
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path)
    before = env_file.read_bytes()
    _serve(monkeypatch, _handler())

    code = up.main(["--no-opencode"])

    assert code == 0
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))


def test_existing_anonymous_env_with_lowercase_names_stays_keyless(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "fp_host=127.0.0.1\nfp_port=18080\nfp_api_keys=\nfp_allow_anonymous=true\n"
        "fp_admin_api_key=\nfp_local_ui=1\n",
        encoding="utf-8",
    )
    before = env_file.read_bytes()
    _serve(monkeypatch, _handler(anonymous=True))

    code = up.main(["--no-opencode"])

    assert code == 0
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))
    output = capsys.readouterr().out
    assert "Gateway already running at http://127.0.0.1:18080." in output
    assert "anonymous access accepted" in output
    assert "auth      anonymous" in output


def test_existing_env_with_lowercase_key_is_used_without_rewrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"fp_host=127.0.0.1\nfp_port=18081\nfp_api_keys={KEY}\nfp_allow_anonymous=false\n"
        "fp_admin_api_key=\nfp_local_ui=1\n",
        encoding="utf-8",
    )
    before = env_file.read_bytes()
    _serve(monkeypatch, _handler(expected_key=KEY))

    code = up.main(["--no-opencode"])

    assert code == 0
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))
    output = capsys.readouterr().out
    assert "Gateway already running at http://127.0.0.1:18081." in output
    assert "client key accepted" in output


def test_existing_anonymous_env_stays_keyless(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_API_KEYS=\nFP_ALLOW_ANONYMOUS=true\n"
        "FP_ADMIN_API_KEY=\nFP_LOCAL_UI=1\n",
        encoding="utf-8",
    )
    _write_providers_config(tmp_path)
    before = env_file.read_bytes()
    _serve(monkeypatch, _handler(anonymous=True))

    code = up.main(["--no-opencode"])

    assert code == 0
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))
    output = capsys.readouterr().out
    assert "anonymous access accepted" in output
    assert "auth      anonymous" in output
    assert "FreeProxyAPI ready" not in output
    assert "FreeProxyAPI started, but no provider is authorized yet" in output


def test_anonymous_env_rejected_by_gateway_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_API_KEYS=\nFP_ALLOW_ANONYMOUS=true\n",
        encoding="utf-8",
    )
    _serve(monkeypatch, _handler(anonymous=True, models=401))

    code = up.main(["--no-opencode"])

    assert code == 1
    assert "rejected anonymous access" in capsys.readouterr().err


def test_anonymous_env_skips_opencode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_API_KEYS=\nFP_ALLOW_ANONYMOUS=true\n",
        encoding="utf-8",
    )
    _serve(monkeypatch, _handler(anonymous=True))
    monkeypatch.setattr(up, "_can_launch_opencode", lambda: True)
    monkeypatch.setattr(
        up,
        "launch_opencode",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("OpenCode must be skipped")),
    )

    code = up.main(["--opencode"])

    assert code == 0
    assert "OpenCode: skipped (anonymous gateway" in capsys.readouterr().out


def test_existing_env_placeholders_are_repaired(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FP_HOST=127.0.0.1\n"
        "FP_PORT=8080\n"
        "FP_API_KEYS=replace-with-a-long-random-key-0123456789\n"
        "FP_ADMIN_API_KEY=replace-with-an-admin-key-0123456789\n",
        encoding="utf-8",
    )
    before = env_file.read_text(encoding="utf-8")

    plan = up.ensure_env(tmp_path)

    assert plan.action == "repaired"
    assert plan.client_key
    assert "replace-with" not in plan.client_key
    values = dict(
        line.split("=", 1)
        for line in env_file.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert values["FP_API_KEYS"] == plan.client_key
    # Both public placeholders are replaced with fresh real keys.
    assert len(values["FP_ADMIN_API_KEY"]) >= 32
    assert "replace-with" not in env_file.read_text(encoding="utf-8")
    backups = list(tmp_path.glob(".env.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == before
    assert_private_mode(env_file)


def test_real_admin_key_is_kept_when_env_is_not_forced(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_API_KEYS={KEY}\nFP_ADMIN_API_KEY={ADMIN_KEY}\n",
        encoding="utf-8",
    )
    before = env_file.read_bytes()

    plan = up.ensure_env(tmp_path)

    assert plan.action == "existing"
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))


def test_existing_env_empty_key_is_repaired(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("FP_API_KEYS=\nFP_ALLOW_ANONYMOUS=false\n", encoding="utf-8")

    plan = up.ensure_env(tmp_path)

    assert plan.action == "repaired"
    assert plan.client_key
    assert f"FP_API_KEYS={plan.client_key}" in env_file.read_text(encoding="utf-8")


def test_lowercase_placeholder_is_repaired_in_place(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "fp_api_keys=replace-with-a-long-random-key-0123456789\n",
        encoding="utf-8",
    )

    plan = up.ensure_env(tmp_path)

    assert plan.action == "repaired"
    content = env_file.read_text(encoding="utf-8")
    assert f"fp_api_keys={plan.client_key}\n" in content
    assert "FP_API_KEYS=" not in content
    assert "replace-with" not in content


def test_placeholder_is_dropped_when_a_real_key_exists(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_API_KEYS=replace-with-a-long-random-key-0123456789,{KEY}\n",
        encoding="utf-8",
    )

    plan = up.ensure_env(tmp_path)

    assert plan.action == "repaired"
    assert plan.client_key == KEY
    content = env_file.read_text(encoding="utf-8")
    assert f"FP_API_KEYS={KEY}\n" in content
    assert "replace-with" not in content


def test_placeholder_key_is_repaired_in_dry_run(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("FP_API_KEYS=replace-with-a-long-random-key-0123456789\n", encoding="utf-8")
    before = env_file.read_bytes()

    plan = up.ensure_env(tmp_path, dry_run=True)

    assert plan.action == "would-repair"
    assert plan.client_key
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))


def test_missing_effective_key_fails_before_touching_gateway(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path)
    before = env_file.read_bytes()
    # The process environment wins over .env, so this blanks the effective key
    # while leaving .env itself valid and untouched.
    monkeypatch.setenv("FP_API_KEYS", "")
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        return httpx.Response(200, json={})

    _serve(monkeypatch, handler)

    code = up.main(["--no-opencode"])

    assert code == 1
    assert "no client API key" in capsys.readouterr().err
    assert requested == []
    assert env_file.read_bytes() == before


def test_up_refuses_public_key_from_process_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", "replace-with-a-long-random-key-0123456789")

    code = up.main(["--no-opencode"])

    assert code == 1
    assert "public placeholder" in capsys.readouterr().err


def test_up_repairs_placeholder_key_before_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FP_HOST=127.0.0.1\n"
        "FP_PORT=8080\n"
        "FP_API_KEYS=replace-with-a-long-random-key-0123456789\n"
        "FP_ALLOW_ANONYMOUS=false\n",
        encoding="utf-8",
    )
    _serve(monkeypatch, _handler(expected_key=None))

    code = up.main(["--no-opencode"])

    assert code == 0
    content = env_file.read_text(encoding="utf-8")
    assert "replace-with" not in content
    assert list(tmp_path.glob(".env.bak-*"))
    assert "missing or public keys replaced" in capsys.readouterr().out


def test_up_repairs_placeholder_key_with_quoted_loopback_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FP_HOST='127.0.0.1'\n"
        "FP_PORT=8080\n"
        "FP_API_KEYS=replace-with-a-long-random-key-0123456789\n"
        "FP_ALLOW_ANONYMOUS=false\n",
        encoding="utf-8",
    )
    _serve(monkeypatch, _handler(expected_key=None))

    code = up.main(["--no-opencode"])

    assert code == 0
    captured = capsys.readouterr()
    assert "allow-insecure-http" not in captured.err
    assert "plaintext HTTP to non-loopback" not in captured.err
    assert list(tmp_path.glob(".env.bak-*"))
    values = dotenv_values(env_file)
    assert values["FP_HOST"] == "127.0.0.1"
    new_key = values["FP_API_KEYS"]
    assert new_key != "replace-with-a-long-random-key-0123456789"
    assert new_key not in captured.out + captured.err
    assert KEY not in captured.out + captured.err


@requires_posix
def test_existing_env_permissions_are_tightened(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path)
    os.chmod(env_file, 0o644)
    _serve(monkeypatch, _handler())

    code = up.main(["--no-opencode"])

    assert code == 0
    assert_private_mode(env_file)
    assert "Tightened permissions" in capsys.readouterr().out


def test_existing_env_permissions_untouched_in_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path)
    os.chmod(env_file, 0o644)

    code = up.main(["--dry-run"])

    assert code == 0
    assert_mode(env_file, 0o644)
    assert "Tightened permissions" not in capsys.readouterr().out


def test_force_env_backs_up_and_regenerates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_spawn: None
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path)
    before = env_file.read_text(encoding="utf-8")
    _serve(monkeypatch, _handler(expected_key=None, models=401))  # gateway still holds the old key

    # The regenerated key no longer matches this mock gateway, so expect a 401.
    code = up.main(["--force-env", "--no-opencode"])

    assert code == 1
    backups = list(tmp_path.glob(".env.bak-*"))
    assert len(backups) == 2
    original = next(backup for backup in backups if backup.read_text(encoding="utf-8") == before)
    assert f"FP_API_KEYS={KEY}" in original.read_text(encoding="utf-8")
    for backup in backups:
        assert_private_mode(backup)
    assert_private_mode(env_file)
    assert f"FP_API_KEYS={KEY}" not in env_file.read_text(encoding="utf-8")


def test_force_env_regenerates_a_valid_admin_key(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_HOST=127.0.0.1\nFP_API_KEYS={KEY}\nFP_ADMIN_API_KEY={ADMIN_KEY}\n",
        encoding="utf-8",
    )

    plan = up.ensure_env(tmp_path, force_env=True)

    assert plan.action == "overwrite"
    values = dict(
        line.split("=", 1)
        for line in env_file.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert values["FP_ADMIN_API_KEY"] != ADMIN_KEY
    assert len(values["FP_ADMIN_API_KEY"]) >= 32
    assert values["FP_API_KEYS"] != KEY
    assert plan.client_key == values["FP_API_KEYS"]


def test_force_env_replaces_a_placeholder_admin_key(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_API_KEYS={KEY}\nFP_ADMIN_API_KEY=replace-with-an-admin-key-0123456789\n",
        encoding="utf-8",
    )

    up.ensure_env(tmp_path, force_env=True)

    values = dict(
        line.split("=", 1)
        for line in env_file.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert len(values["FP_ADMIN_API_KEY"]) >= 32
    assert "replace-with" not in env_file.read_text(encoding="utf-8")


def test_force_env_backup_failure_aborts_without_overwrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path)
    before = env_file.read_bytes()
    original = up._write_private

    def fail_backup(path: Path, text: str) -> None:
        if ".bak-" in path.name:
            raise OSError(28, "No space left on device")
        original(path, text)

    monkeypatch.setattr(up, "_write_private", fail_backup)

    code = up.main(["--force-env", "--no-opencode"])

    assert code == 1
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))
    error = capsys.readouterr().err
    assert "cannot back up" in error
    assert "refusing to overwrite" in error


def test_local_ui_clears_admin_key_with_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n")
    before = env_file.read_text(encoding="utf-8")
    _serve(monkeypatch, _handler())

    code = up.main(["--keyless-ui", "--no-opencode"])

    assert code == 0
    content = env_file.read_text(encoding="utf-8")
    assert "FP_ADMIN_API_KEY=\n" in content
    assert ADMIN_KEY not in content
    backups = list(tmp_path.glob(".env.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == before
    assert_private_mode(backups[0])
    output = capsys.readouterr().out
    assert "Cleared FP_ADMIN_API_KEY and set FP_LOCAL_UI=1" in output
    assert "backup:" in output
    assert "loopback only" in output
    assert "/admin/* stays key-protected" in output
    assert "same-host reverse proxy is NOT detected" in output
    assert "Restart a running gateway" in output


def test_local_ui_with_missing_env_creates_without_admin_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _serve(monkeypatch, _handler(expected_key=None))

    code = up.main(["--no-opencode"])

    assert code == 0
    values = dict(
        line.split("=", 1)
        for line in (tmp_path / ".env").read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert values["FP_API_KEYS"]
    assert values["FP_ADMIN_API_KEY"] == ""
    assert values["FP_LOCAL_UI"] == "1"
    assert not list(tmp_path.glob(".env.bak-*"))
    assert "loopback only" in capsys.readouterr().out


def test_dry_run_with_existing_admin_key_shows_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n", local_ui=False)
    before = env_file.read_bytes()

    code = up.main(["--dry-run"])

    assert code == 0
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))
    output = capsys.readouterr().out
    assert "would keep the existing FP_ADMIN_API_KEY" in output
    assert "preserved" in output
    assert "--keyless-ui" in output
    assert "would clear FP_ADMIN_API_KEY" not in output


def test_keyless_ui_dry_run_shows_would_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n", local_ui=False)
    before = env_file.read_bytes()

    code = up.main(["--keyless-ui", "--dry-run"])

    assert code == 0
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))
    output = capsys.readouterr().out
    assert "would clear FP_ADMIN_API_KEY" in output
    assert (
        "local UI     would clear FP_ADMIN_API_KEY and set FP_LOCAL_UI=1 "
        "(loopback only; a same-host reverse proxy is not detected)" in output
    )
    assert "would keep the existing FP_ADMIN_API_KEY" not in output


def test_existing_admin_key_is_preserved_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n", local_ui=False)
    before = env_file.read_text(encoding="utf-8")
    _serve(monkeypatch, _handler())

    code = up.main(["--no-opencode"])

    assert code == 0
    content = env_file.read_text(encoding="utf-8")
    assert content == before
    assert f"FP_ADMIN_API_KEY={ADMIN_KEY}\n" in content
    assert "FP_LOCAL_UI" not in content
    assert not list(tmp_path.glob(".env.bak-*"))
    output = capsys.readouterr().out
    assert "existing FP_ADMIN_API_KEY" in output
    assert "preserved" in output
    assert "UI stays protected" in output
    assert "uv run freeproxy-up --keyless-ui" in output
    assert "with a backup" in output
    assert "Cleared FP_ADMIN_API_KEY" not in output


def test_existing_admin_key_is_cleared_by_keyless_ui_with_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n", local_ui=False)
    before = env_file.read_text(encoding="utf-8")
    _serve(monkeypatch, _handler())

    code = up.main(["--keyless-ui", "--no-opencode"])

    assert code == 0
    content = env_file.read_text(encoding="utf-8")
    assert "FP_ADMIN_API_KEY=\n" in content
    assert "FP_LOCAL_UI=1\n" in content
    assert ADMIN_KEY not in content
    backups = list(tmp_path.glob(".env.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == before
    assert_private_mode(backups[0])
    output = capsys.readouterr().out
    assert "Cleared FP_ADMIN_API_KEY and set FP_LOCAL_UI=1" in output


def test_existing_env_without_admin_key_enables_keyless_ui_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra="FP_ADMIN_API_KEY=\n", local_ui=False)
    _serve(monkeypatch, _handler())

    code = up.main(["--no-opencode"])

    assert code == 0
    content = env_file.read_text(encoding="utf-8")
    assert "FP_ADMIN_API_KEY=\n" in content
    assert "FP_LOCAL_UI=1\n" in content
    assert len(list(tmp_path.glob(".env.bak-*"))) == 1
    output = capsys.readouterr().out
    assert "Set FP_LOCAL_UI=1" in output
    assert "loopback only" in output


def test_default_preserves_existing_admin_key_on_non_loopback_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_HOST=0.0.0.0\nFP_PORT=8080\nFP_API_KEYS={KEY}\n"
        f"FP_ALLOW_ANONYMOUS=false\nFP_ADMIN_API_KEY={ADMIN_KEY}\n",
        encoding="utf-8",
    )
    before = env_file.read_text(encoding="utf-8")
    _serve(monkeypatch, _handler())

    code = up.main(["--no-opencode"])

    assert code == 0
    assert env_file.read_text(encoding="utf-8") == before
    assert not list(tmp_path.glob(".env.bak-*"))
    output = capsys.readouterr().out
    assert "existing FP_ADMIN_API_KEY" in output
    assert "preserved" in output


def test_default_preserves_process_environment_admin_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n", local_ui=False)
    before = env_file.read_bytes()
    monkeypatch.setenv("FP_ADMIN_API_KEY", ADMIN_KEY)
    _serve(monkeypatch, _handler())

    code = up.main(["--no-opencode"])

    assert code == 0
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))
    output = capsys.readouterr().out
    assert "FP_ADMIN_API_KEY is set in the process environment" in output
    assert "stays protected" in output
    assert "Cleared FP_ADMIN_API_KEY" not in output


def test_default_leaves_admin_settings_unchanged_for_false_process_local_ui(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n", local_ui=False)
    before = env_file.read_bytes()
    monkeypatch.setenv("FP_LOCAL_UI", "false")
    _serve(monkeypatch, _handler())

    code = up.main(["--no-opencode"])

    assert code == 0
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))
    output = capsys.readouterr().out
    assert "FP_LOCAL_UI is set to 'false' in the process environment" in output
    assert "admin auth is left unchanged" in output
    assert "Cleared FP_ADMIN_API_KEY" not in output


@pytest.mark.parametrize(
    ("extra_process", "expected_reason"),
    [
        ({"FP_HOST": "0.0.0.0"}, "FP_HOST in the process environment=0.0.0.0"),
        (
            {"FP_TRUST_PROXY_HEADERS": "true"},
            "FP_TRUST_PROXY_HEADERS=true in the process environment",
        ),
    ],
)
def test_default_fresh_env_does_not_enable_keyless_ui_when_unsafe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
    extra_process: dict[str, str],
    expected_reason: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    for name, value in extra_process.items():
        monkeypatch.setenv(name, value)
    _serve(monkeypatch, _handler(expected_key=None))

    code = up.main(["--no-opencode"])

    assert code == 0
    values = dict(
        line.split("=", 1)
        for line in (tmp_path / ".env").read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert values["FP_ADMIN_API_KEY"]
    assert values["FP_LOCAL_UI"] == "false"
    assert not list(tmp_path.glob(".env.bak-*"))
    output = capsys.readouterr().out
    assert "WARNING: Admin UI:" in output
    assert "keyless loopback UI not enabled" in output
    assert expected_reason in output
    assert "preserved" in output


def test_default_existing_empty_admin_on_unsafe_host_is_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_HOST=0.0.0.0\nFP_PORT=8080\nFP_API_KEYS={KEY}\n"
        "FP_ALLOW_ANONYMOUS=false\nFP_ADMIN_API_KEY=\n",
        encoding="utf-8",
    )
    before = env_file.read_text(encoding="utf-8")
    _serve(monkeypatch, _handler())

    code = up.main(["--no-opencode"])

    assert code == 0
    assert env_file.read_text(encoding="utf-8") == before
    assert "FP_LOCAL_UI" not in env_file.read_text(encoding="utf-8")
    assert not list(tmp_path.glob(".env.bak-*"))
    output = capsys.readouterr().out
    assert "WARNING: Admin UI:" in output
    assert "keyless loopback UI not enabled" in output
    assert "FP_HOST in .env=0.0.0.0" in output


def test_local_ui_flag_is_rejected(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as info:
        up.main(["--local-ui", "--no-opencode"])

    assert info.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err


def test_local_ui_refuses_a_process_environment_admin_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n")
    before = env_file.read_bytes()
    monkeypatch.setenv("FP_ADMIN_API_KEY", ADMIN_KEY)

    code = up.main(["--keyless-ui", "--no-opencode"])

    assert code == 1
    error = capsys.readouterr().err
    assert "process environment" in error
    assert "freeproxy-up only clears .env" in error
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))


@pytest.mark.parametrize("value", ["0", "false", "no", "off"])
def test_local_ui_refuses_a_false_process_local_ui(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
    value: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n")
    before = env_file.read_bytes()
    monkeypatch.setenv("FP_LOCAL_UI", value)

    code = up.main(["--keyless-ui", "--no-opencode"])

    assert code == 1
    error = capsys.readouterr().err
    assert f"FP_LOCAL_UI is set to {value!r} in the process environment" in error
    assert "freeproxy-up only writes .env" in error
    assert "process value overrides .env" in error
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))


def test_local_ui_rechecks_the_values_ensure_env_planned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n")
    before = env_file.read_bytes()

    def unsafe_plan(*args: object, **kwargs: object) -> up.EnvPlan:
        return up.EnvPlan(
            path=env_file,
            action="existing",
            values={"FP_HOST": "0.0.0.0", "FP_TRUST_PROXY_HEADERS": "false"},
            client_key=KEY,
        )

    monkeypatch.setattr(up, "ensure_env", unsafe_plan)

    code = up.main(["--keyless-ui", "--no-opencode"])

    assert code == 1
    error = capsys.readouterr().err
    assert "FP_HOST in .env=0.0.0.0 is not a loopback address" in error
    assert "would clear admin auth" in error
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))


def test_local_ui_unchanged_still_prints_the_restart_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path, extra="FP_ADMIN_API_KEY=\nFP_LOCAL_UI=1\n")
    _serve(monkeypatch, _handler(expected_key=None))

    code = up.main(["--no-opencode"])

    assert code == 0
    output = capsys.readouterr().out
    assert "Local UI: already keyless in" in output
    assert "FP_LOCAL_UI=1" in output
    assert "Set FP_LOCAL_UI=1" not in output
    assert "loopback only" in output
    assert "Restart a running gateway" in output


def test_local_ui_refuses_a_non_loopback_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_HOST=0.0.0.0\nFP_API_KEYS={KEY}\n"
        f"FP_ALLOW_ANONYMOUS=false\nFP_ADMIN_API_KEY={ADMIN_KEY}\n",
        encoding="utf-8",
    )
    before = env_file.read_bytes()

    code = up.main(["--keyless-ui", "--no-opencode"])

    assert code == 1
    error = capsys.readouterr().err
    assert "not a loopback address" in error
    assert "reverse proxy" in error
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))


def test_local_ui_refuses_a_non_loopback_base_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n")
    before = env_file.read_bytes()

    code = up.main(["--keyless-ui", "--base-url", "http://0.0.0.0:8080", "--no-opencode"])

    assert code == 1
    error = capsys.readouterr().err
    assert "--base-url host=0.0.0.0" in error
    assert "not a loopback address" in error
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))


def test_local_ui_refuses_a_non_loopback_fp_host_with_a_loopback_base_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_HOST=0.0.0.0\nFP_API_KEYS={KEY}\n"
        f"FP_ALLOW_ANONYMOUS=false\nFP_ADMIN_API_KEY={ADMIN_KEY}\n",
        encoding="utf-8",
    )
    before = env_file.read_bytes()

    code = up.main(["--keyless-ui", "--base-url", "http://127.0.0.1:8080", "--no-opencode"])

    assert code == 1
    error = capsys.readouterr().err
    assert "FP_HOST in .env=0.0.0.0" in error
    assert "not a loopback address" in error
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))


def test_local_ui_refuses_a_process_fp_host_with_a_loopback_base_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n")
    before = env_file.read_bytes()
    monkeypatch.setenv("FP_HOST", "0.0.0.0")

    code = up.main(["--keyless-ui", "--base-url", "http://127.0.0.1:8080", "--no-opencode"])

    assert code == 1
    error = capsys.readouterr().err
    assert "FP_HOST in the process environment=0.0.0.0" in error
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))


@pytest.mark.parametrize(
    ("file_host", "process_host", "needle"),
    [
        ("", None, "FP_HOST in .env is empty or whitespace"),
        ("0.0.0.0", "127.0.0.1", "FP_HOST in .env=0.0.0.0 is not a loopback address"),
        (
            "127.0.0.1",
            "0.0.0.0",
            "FP_HOST in the process environment=0.0.0.0 is not a loopback address",
        ),
        ("   ", "127.0.0.1", "FP_HOST in .env is empty or whitespace"),
    ],
)
def test_local_ui_checks_persisted_and_process_hosts_independently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
    file_host: str,
    process_host: str | None,
    needle: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_HOST={file_host}\nFP_API_KEYS={KEY}\n"
        f"FP_ALLOW_ANONYMOUS=false\nFP_ADMIN_API_KEY={ADMIN_KEY}\n",
        encoding="utf-8",
    )
    before = env_file.read_bytes()
    if process_host is not None:
        monkeypatch.setenv("FP_HOST", process_host)

    code = up.main(["--keyless-ui", "--no-opencode"])

    assert code == 1
    error = capsys.readouterr().err
    assert needle in error
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))


def test_local_ui_passes_when_file_and_process_hosts_are_loopback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_HOST=127.0.0.1\nFP_API_KEYS={KEY}\n"
        f"FP_ALLOW_ANONYMOUS=false\nFP_ADMIN_API_KEY={ADMIN_KEY}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FP_HOST", "::1")
    _serve(monkeypatch, _handler())

    code = up.main(["--keyless-ui", "--no-opencode"])

    assert code == 0
    content = env_file.read_text(encoding="utf-8")
    assert "FP_ADMIN_API_KEY=\n" in content
    assert "FP_LOCAL_UI=1\n" in content


def test_local_ui_refuses_a_blank_process_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n")
    before = env_file.read_bytes()
    monkeypatch.setenv("FP_HOST", "   ")

    code = up.main(["--keyless-ui", "--no-opencode"])

    assert code == 1
    error = capsys.readouterr().err
    assert "FP_HOST in the process environment is empty or whitespace" in error
    assert env_file.read_bytes() == before


@pytest.mark.parametrize("value", ["", "   ", "\t"])
def test_settings_reject_a_blank_host(value: str) -> None:
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None, host=value)
    assert "FP_HOST must not be empty or whitespace" in str(excinfo.value)


def test_local_ui_refuses_a_private_lan_base_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n")
    before = env_file.read_bytes()

    code = up.main(["--keyless-ui", "--base-url", "http://192.168.1.10:8080", "--no-opencode"])

    assert code == 1
    error = capsys.readouterr().err
    assert "--base-url host=192.168.1.10" in error
    assert "not a loopback address" in error
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))


def test_local_ui_accepts_a_loopback_base_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n")
    _serve(monkeypatch, _handler())

    code = up.main(["--keyless-ui", "--base-url", "http://127.0.0.1:8080", "--no-opencode"])

    assert code == 0
    content = env_file.read_text(encoding="utf-8")
    assert "FP_ADMIN_API_KEY=\n" in content
    assert "FP_LOCAL_UI=1\n" in content
    assert ADMIN_KEY not in content
    assert len(list(tmp_path.glob(".env.bak-*"))) == 1


@requires_posix
def test_local_ui_never_reads_a_symlinked_env_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "real.env"
    target_text = f"FP_HOST=0.0.0.0\nFP_API_KEYS={KEY}\nFP_ADMIN_API_KEY={ADMIN_KEY}\n"
    target.write_text(target_text, encoding="utf-8")
    (tmp_path / ".env").symlink_to(target)

    code = up.main(["--keyless-ui", "--no-opencode"])

    assert code == 1
    error = capsys.readouterr().err
    assert "symlink" in error
    # The precheck must not learn the target's non-loopback host.
    assert "not a loopback" not in error
    assert target.read_text(encoding="utf-8") == target_text


def test_local_ui_refuses_trusted_proxy_headers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_HOST=127.0.0.1\nFP_API_KEYS={KEY}\n"
        f"FP_ALLOW_ANONYMOUS=false\nFP_TRUST_PROXY_HEADERS=true\n"
        f"FP_ADMIN_API_KEY={ADMIN_KEY}\n",
        encoding="utf-8",
    )
    before = env_file.read_bytes()

    code = up.main(["--keyless-ui", "--no-opencode"])

    assert code == 1
    error = capsys.readouterr().err
    assert "FP_TRUST_PROXY_HEADERS=true" in error
    assert "reverse proxy" in error
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))


def test_local_ui_force_clears_admin_key_on_a_non_loopback_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_HOST=0.0.0.0\nFP_PORT=8080\nFP_API_KEYS={KEY}\n"
        f"FP_ALLOW_ANONYMOUS=false\nFP_ADMIN_API_KEY={ADMIN_KEY}\n",
        encoding="utf-8",
    )
    _serve(monkeypatch, _handler())

    code = up.main(["--keyless-ui", "--force", "--no-opencode"])

    assert code == 0
    output = capsys.readouterr().out
    assert "WARNING:" in output
    assert output.count("WARNING: freeproxy-up would clear admin auth") == 1
    content = env_file.read_text(encoding="utf-8")
    assert "FP_ADMIN_API_KEY=\n" in content
    assert "FP_LOCAL_UI=1\n" in content
    assert ADMIN_KEY not in content
    assert len(list(tmp_path.glob(".env.bak-*"))) == 1


def test_force_env_with_keyless_ui_ends_with_an_empty_admin_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n", local_ui=False)
    _serve(monkeypatch, _handler(expected_key=None))

    code = up.main(["--force-env", "--keyless-ui", "--no-opencode"])

    assert code == 0
    values = dict(
        line.split("=", 1)
        for line in env_file.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert values["FP_API_KEYS"] != KEY
    assert values["FP_ADMIN_API_KEY"] == ""
    assert values["FP_LOCAL_UI"] == "1"
    backups = list(tmp_path.glob(".env.bak-*"))
    assert len(backups) == 2
    assert any(ADMIN_KEY in backup.read_text(encoding="utf-8") for backup in backups)


def test_force_env_rotates_existing_admin_key_without_keyless_ui(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n", local_ui=False)
    before = env_file.read_text(encoding="utf-8")
    _serve(monkeypatch, _handler(expected_key=None))

    code = up.main(["--force-env", "--no-opencode"])

    assert code == 0
    values = dict(
        line.split("=", 1)
        for line in env_file.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert values["FP_API_KEYS"] != KEY
    assert values["FP_ADMIN_API_KEY"] not in {"", ADMIN_KEY}
    assert len(values["FP_ADMIN_API_KEY"]) >= 32
    assert values.get("FP_LOCAL_UI") != "1"
    backups = list(tmp_path.glob(".env.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == before
    assert f"FP_ADMIN_API_KEY={ADMIN_KEY}" in backups[0].read_text(encoding="utf-8")
    assert_private_mode(backups[0])
    output = capsys.readouterr().out
    assert "--force-env rotated FP_ADMIN_API_KEY" in output
    assert "UI stays protected" in output
    assert "--keyless-ui" in output
    assert "with a backup" in output
    assert "Cleared FP_ADMIN_API_KEY" not in output


def test_force_env_dry_run_with_existing_admin_key_shows_rotation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n", local_ui=False)
    before = env_file.read_bytes()

    code = up.main(["--force-env", "--dry-run"])

    assert code == 0
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))
    output = capsys.readouterr().out
    assert "would rotate FP_ADMIN_API_KEY" in output
    assert "admin auth preserved" in output
    assert "--keyless-ui" in output
    assert "would clear FP_ADMIN_API_KEY" not in output
    assert "local UI     would clear" not in output


def test_force_env_without_previous_admin_key_is_keyless_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, local_ui=False)
    _serve(monkeypatch, _handler(expected_key=None))

    code = up.main(["--force-env", "--no-opencode"])

    assert code == 0
    values = dict(
        line.split("=", 1)
        for line in env_file.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert values["FP_API_KEYS"] != KEY
    assert values["FP_ADMIN_API_KEY"] == ""
    assert values["FP_LOCAL_UI"] == "1"
    backups = list(tmp_path.glob(".env.bak-*"))
    assert len(backups) == 2
    assert "Cleared FP_ADMIN_API_KEY" in capsys.readouterr().out


def test_force_env_replaces_a_short_admin_key(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_API_KEYS={KEY}\nFP_ADMIN_API_KEY=short-key\n",
        encoding="utf-8",
    )

    up.ensure_env(tmp_path, force_env=True)

    values = dict(
        line.split("=", 1)
        for line in env_file.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert len(values["FP_ADMIN_API_KEY"]) >= 32
    assert values["FP_ADMIN_API_KEY"] != "short-key"


def test_local_ui_treats_a_quoted_empty_admin_key_as_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra='FP_ADMIN_API_KEY=""\n', local_ui=False)
    before = env_file.read_bytes()
    _serve(monkeypatch, _handler())

    code = up.main(["--no-opencode"])

    assert code == 0
    assert env_file.read_bytes() != before
    content = env_file.read_text(encoding="utf-8")
    assert "FP_LOCAL_UI=1\n" in content
    assert len(list(tmp_path.glob(".env.bak-*"))) == 1
    output = capsys.readouterr().out
    assert "Cleared FP_ADMIN_API_KEY" not in output
    assert "Set FP_LOCAL_UI=1" in output
    assert "loopback only" in output


def test_local_ui_backup_failure_aborts_without_clearing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n")
    before = env_file.read_bytes()
    original = up._write_private

    def fail_backup(path: Path, text: str) -> None:
        if ".bak-" in path.name:
            raise OSError(28, "No space left on device")
        original(path, text)

    monkeypatch.setattr(up, "_write_private", fail_backup)

    code = up.main(["--keyless-ui", "--no-opencode"])

    assert code == 1
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))
    error = capsys.readouterr().err
    assert "cannot back up" in error
    assert "refusing to modify" in error


def test_missing_env_example_uses_fallback_template(tmp_path: Path) -> None:
    # A repo root without .env.example must fall back to the built-in template.
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")

    plan = up.ensure_env(tmp_path)

    assert plan.action == "create"
    env_file = tmp_path / ".env"
    content = env_file.read_text(encoding="utf-8")
    assert "FreeProxyAPI gateway settings" in content
    assert "FP_HOST=127.0.0.1" in content
    assert "FP_ALLOW_ANONYMOUS=false" in content
    assert_private_mode(env_file)
    assert plan.client_key
    assert plan.client_key in content


def test_template_lookup_does_not_read_an_unrelated_parent(tmp_path: Path) -> None:
    (tmp_path / ".env.example").write_text(
        "FP_API_KEYS=untrusted-parent-secret\n", encoding="utf-8"
    )
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (repo / ".env.example").write_text("FP_API_KEYS=project-template\n", encoding="utf-8")
    cwd = repo / "work"
    cwd.mkdir()

    assert up._template_text(cwd) == "FP_API_KEYS=project-template\n"

    loose = tmp_path / "loose" / "work"
    loose.mkdir(parents=True)
    assert up._template_text(loose) == up.FALLBACK_ENV


def test_env_example_ships_no_public_client_key() -> None:
    root = Path(__file__).resolve().parents[1]
    lines = [
        line
        for line in (root / ".env.example").read_text(encoding="utf-8").splitlines()
        if line.startswith("FP_API_KEYS=")
    ]
    assert lines == ["FP_API_KEYS="]


def test_secrets_never_appear_in_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _write_providers_config(tmp_path)
    _serve(monkeypatch, _handler(expected_key=None))

    up.main(["--no-opencode"])

    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert "FreeProxyAPI ready" not in text
    assert "FP_API_KEYS in .env" in text
    content = (tmp_path / ".env").read_text(encoding="utf-8")
    for line in content.splitlines():
        if line.startswith(("FP_API_KEYS=", "FP_ADMIN_API_KEY=")):
            value = line.split("=", 1)[1]
            if value:
                assert value not in text


def test_up_without_authorized_provider_does_not_claim_ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _write_providers_config(tmp_path)
    _serve(monkeypatch, _handler())

    code = up.main(["--no-opencode"])

    assert code == 0
    output = capsys.readouterr().out
    assert "FreeProxyAPI ready" not in output
    assert "FreeProxyAPI started, but no provider is authorized yet" in output
    assert "uv run freeproxy-auth login deepseek" in output
    assert "FP_API_KEYS" in output and ".env" in output
    assert KEY not in output


def test_up_ready_with_authorized_deepseek_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _write_providers_config(tmp_path)
    _write_auth_store(tmp_path, "deepseek")
    _serve(monkeypatch, _handler())

    code = up.main(["--no-opencode"])

    assert code == 0
    output = capsys.readouterr().out
    assert "FreeProxyAPI ready" in output
    assert "providers 1 configured: deepseek" in output
    assert KEY not in output


def test_up_ready_with_authorized_giga_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _write_providers_config(tmp_path)
    _serve(monkeypatch, _handler())
    monkeypatch.setenv("GIGA_AUTH_KEY", "fake-giga-auth-key")
    monkeypatch.setenv("GIGA_VERIFY_SSL", "false")

    code = up.main(["--no-opencode"])

    assert code == 0
    output = capsys.readouterr().out
    assert "FreeProxyAPI ready" in output
    assert "providers 1 configured: giga" in output
    assert "fake-giga-auth-key" not in output


def test_up_placeholder_giga_env_is_not_ready_and_does_not_need_ca(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path, extra="GIGA_AUTH_KEY=replace-with-a-real-key\n")
    _write_providers_config(tmp_path)
    _serve(monkeypatch, _handler())
    monkeypatch.setattr(
        up, "install_ca", lambda target, **kwargs: pytest.fail("CA install must not run")
    )

    code = up.main(["--no-opencode"])

    assert code == 0
    output = capsys.readouterr().out
    assert "FreeProxyAPI ready" not in output
    assert "FreeProxyAPI started, but no provider is authorized yet" in output
    assert "replace-with-a-real-key" not in output


def test_up_placeholder_giga_process_env_overrides_real_dotenv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path, extra="GIGA_AUTH_KEY=real-looking-giga-key\n")
    _write_providers_config(tmp_path)
    _serve(monkeypatch, _handler())
    monkeypatch.setenv("GIGA_AUTH_KEY", "replace-with-a-real-key")
    monkeypatch.setenv("GIGA_VERIFY_SSL", "false")

    code = up.main(["--no-opencode"])

    assert code == 0
    output = capsys.readouterr().out
    assert "FreeProxyAPI ready" not in output
    assert "FreeProxyAPI started, but no provider is authorized yet" in output
    assert "replace-with-a-real-key" not in output


@pytest.mark.parametrize(
    ("dotenv_lines", "process_env", "expected", "expected_store"),
    [
        (
            {"FP_AUTH_STORE_PATH": "secrets/dotenv-canonical.json"},
            {"FP_AUTH_STORE": ""},
            "qwen",
            "secrets/tokens.json",
        ),
        (
            {"FP_AUTH_STORE_PATH": "secrets/dotenv-canonical.json"},
            {"FP_AUTH_STORE": "secrets/process-alias.json"},
            "qwen",
            "secrets/process-alias.json",
        ),
        (
            {
                "FP_AUTH_STORE_PATH": "secrets/dotenv-canonical.json",
                "FP_AUTH_STORE": "secrets/dotenv-alias.json",
            },
            {},
            "deepseek",
            "secrets/dotenv-canonical.json",
        ),
        (
            {"FP_AUTH_STORE": "secrets/dotenv-alias.json"},
            {
                "FP_AUTH_STORE_PATH": "secrets/process-canonical.json",
                "FP_AUTH_STORE": "secrets/process-alias.json",
            },
            "deepseek",
            "secrets/process-canonical.json",
        ),
    ],
)
def test_configured_providers_match_settings_auth_store_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dotenv_lines: dict[str, str],
    process_env: dict[str, str],
    expected: str,
    expected_store: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_providers_config(tmp_path)
    _write_auth_store(tmp_path, "qwen")
    _write_auth_store(tmp_path, "qwen", relative="secrets/dotenv-alias.json")
    _write_auth_store(tmp_path, "qwen", relative="secrets/process-alias.json")
    _write_auth_store(tmp_path, "deepseek", relative="secrets/dotenv-canonical.json")
    _write_auth_store(tmp_path, "deepseek", relative="secrets/process-canonical.json")
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_API_KEYS={KEY}\n"
        + "".join(f"{name}={value}\n" for name, value in dotenv_lines.items()),
        encoding="utf-8",
    )
    for name, value in process_env.items():
        monkeypatch.setenv(name, value)

    dotenv = up._read_dotenv(env_file)
    raw = {**dotenv, **dict(os.environ)}
    names = up._configured_provider_names(
        tmp_path, raw, process_env=dict(os.environ), env_file=dotenv
    )

    assert names == [expected]
    settings = Settings(_env_file=str(env_file), api_keys=KEY)
    settings_store = tmp_path / settings.auth_store_path
    assert settings_store == tmp_path / expected_store
    statuses = {
        item.name: item.configured
        for item in initializer_providers.provider_statuses(tmp_path, dict(os.environ), dotenv)
    }
    assert statuses[expected] is True
    assert statuses["deepseek" if expected == "qwen" else "qwen"] is False


def test_up_with_glm_token_only_does_not_claim_ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _write_providers_config(tmp_path)
    _write_auth_store(tmp_path, "glm")
    _serve(monkeypatch, _handler())

    code = up.main(["--no-opencode"])

    assert code == 0
    output = capsys.readouterr().out
    assert "FreeProxyAPI ready" not in output
    assert "FreeProxyAPI started, but no provider is authorized yet" in output
    assert "configured: glm" not in output
    dotenv = up._read_dotenv(tmp_path / ".env")
    assert (
        up._configured_provider_names(
            tmp_path, {**dotenv, **os.environ}, process_env=dict(os.environ), env_file=dotenv
        )
        == []
    )


def test_up_ready_with_deepseek_and_glm_lists_only_deepseek(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _write_providers_config(tmp_path)
    _write_auth_store(tmp_path, "deepseek", extra_providers=("glm",))
    _serve(monkeypatch, _handler())

    code = up.main(["--no-opencode"])

    assert code == 0
    output = capsys.readouterr().out
    assert "FreeProxyAPI ready" in output
    assert "providers 1 configured: deepseek" in output
    assert "glm" not in output


def test_up_giga_declined_ca_install_is_not_ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path, extra="GIGA_AUTH_KEY=fake-giga-auth-key\n")
    _write_providers_config(tmp_path)
    _serve(monkeypatch, _handler())
    monkeypatch.setattr(up, "_confirm_ca_install", lambda target: False)

    code = up.main(["--no-opencode"])

    assert code == 0
    output = capsys.readouterr().out
    assert "Skipping the GigaChat CA install" in output
    assert "FreeProxyAPI ready" not in output
    assert "FreeProxyAPI started, but no provider is authorized yet" in output


@pytest.mark.parametrize("bundle_kind", [None, "missing", "broken"])
def test_giga_not_ready_without_loadable_ca_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bundle_kind: str | None,
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_providers_config(tmp_path)
    dotenv = {"GIGA_AUTH_KEY": "fake-giga-auth-key"}
    if bundle_kind == "missing":
        dotenv["GIGA_CA_BUNDLE"] = str(tmp_path / "missing-ca.pem")
    elif bundle_kind == "broken":
        broken = tmp_path / "broken-ca.pem"
        broken.write_text("not a PEM bundle", encoding="utf-8")
        dotenv["GIGA_CA_BUNDLE"] = str(broken)
    assert (
        up._configured_provider_names(
            tmp_path, {**dotenv, **os.environ}, process_env=dict(os.environ), env_file=dotenv
        )
        == []
    )


def test_up_giga_with_loadable_ca_is_ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    bundle = tmp_path / "giga-ca.pem"
    bundle.write_text(TEST_CA_PEM, encoding="utf-8")
    _write_env(
        tmp_path,
        extra=f"GIGA_AUTH_KEY=fake-giga-auth-key\nGIGA_CA_BUNDLE={bundle}\n",
    )
    _write_providers_config(tmp_path)
    _serve(monkeypatch, _handler())

    code = up.main(["--no-opencode"])

    assert code == 0
    output = capsys.readouterr().out
    assert "FreeProxyAPI ready" in output
    assert "providers 1 configured: giga" in output
    assert "fake-giga-auth-key" not in output


@pytest.mark.parametrize("override_kind", ["blank", "broken"])
def test_giga_process_ca_bundle_overrides_good_dotenv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    override_kind: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_providers_config(tmp_path)
    valid = tmp_path / "valid-ca.pem"
    valid.write_text(TEST_CA_PEM, encoding="utf-8")
    dotenv = {
        "GIGA_AUTH_KEY": "fake-giga-auth-key",
        "GIGA_CA_BUNDLE": str(valid),
    }
    if override_kind == "blank":
        override = ""
    else:
        broken = tmp_path / "broken-ca.pem"
        broken.write_text("not a PEM bundle", encoding="utf-8")
        override = str(broken)
    process_env = {"GIGA_CA_BUNDLE": override}
    monkeypatch.setenv("GIGA_CA_BUNDLE", override)
    assert (
        up._configured_provider_names(
            tmp_path, {**dotenv, **process_env}, process_env=process_env, env_file=dotenv
        )
        == []
    )


def test_up_giga_process_blank_ca_overrides_good_dotenv_not_ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    valid = tmp_path / "valid-ca.pem"
    valid.write_text(TEST_CA_PEM, encoding="utf-8")
    _write_env(
        tmp_path,
        extra=f"GIGA_AUTH_KEY=fake-giga-auth-key\nGIGA_CA_BUNDLE={valid}\n",
    )
    _write_providers_config(tmp_path)
    _serve(monkeypatch, _handler())
    monkeypatch.setenv("GIGA_CA_BUNDLE", "")
    monkeypatch.setattr(up, "_confirm_ca_install", lambda target: False)

    code = up.main(["--no-opencode"])

    assert code == 0
    output = capsys.readouterr().out
    assert "FreeProxyAPI ready" not in output
    assert "FreeProxyAPI started, but no provider is authorized yet" in output


def test_up_giga_becomes_ready_after_successful_ca_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra="GIGA_AUTH_KEY=fake-giga-auth-key\n")
    _write_providers_config(tmp_path)
    _serve(monkeypatch, _handler())
    bundle = tmp_path / "secrets" / "certs" / "giga-ca-bundle.pem"
    bundle.parent.mkdir(parents=True)
    bundle.write_text(TEST_CA_PEM, encoding="utf-8")
    monkeypatch.setattr(up, "install_ca", lambda target, **kwargs: SimpleNamespace(bundle=bundle))

    code = up.main(["--yes", "--no-opencode"])

    assert code == 0
    output = capsys.readouterr().out
    assert "FreeProxyAPI ready" in output
    assert "providers 1 configured: giga" in output
    assert dotenv_values(env_file)["GIGA_CA_BUNDLE"] == str(bundle)


@pytest.mark.parametrize(
    (
        "provider_id",
        "auth_required",
        "api_key",
        "auth_mode",
        "extra_process",
        "store_deepseek",
        "expected",
    ),
    [
        ("deepseek", True, "", "none", {}, True, []),
        (
            "deepseek",
            True,
            "custom-provider-key-0123456789",
            "bearer",
            {},
            True,
            ["deepseek"],
        ),
        ("deepseek", False, "", "none", {}, False, ["deepseek"]),
        (
            "giga",
            True,
            "",
            "none",
            {"GIGA_AUTH_KEY": "fake-giga", "GIGA_VERIFY_SSL": "false"},
            False,
            [],
        ),
        (
            "giga",
            True,
            "custom-provider-key-0123456789",
            "bearer",
            {},
            False,
            ["giga"],
        ),
        ("giga", False, "", "none", {}, False, ["giga"]),
    ],
)
def test_custom_http_provider_readiness_uses_generic_branch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider_id: str,
    auth_required: bool,
    api_key: str,
    auth_mode: str,
    extra_process: dict[str, str],
    store_deepseek: bool,
    expected: list[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_custom_provider_config(
        tmp_path,
        provider_id=provider_id,
        native=None,
        auth_required=auth_required,
        api_key=api_key,
        auth_mode=auth_mode,
    )
    if store_deepseek:
        _write_auth_store(tmp_path, "deepseek")
    for name, value in extra_process.items():
        monkeypatch.setenv(name, value)
    dotenv = up._read_dotenv(tmp_path / ".env")
    process = dict(os.environ)
    names = up._configured_provider_names(
        tmp_path, {**dotenv, **process}, process_env=process, env_file=dotenv
    )

    assert names == expected


def test_builtin_yandex_is_checked_from_env_or_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_providers_config(tmp_path)
    env_file = {
        "FP_API_KEYS": KEY,
        "YANDEX_API_KEY": "fake-yandex-key",
        "YANDEX_FOLDER_ID": "folder-1",
    }
    assert up._configured_provider_names(
        tmp_path, dict(env_file), process_env={}, env_file=env_file
    ) == ["yandex"]

    store = tmp_path / "secrets" / "tokens.json"
    store.parent.mkdir(parents=True)
    store.write_text(
        json.dumps(
            {
                "version": 1,
                "providers": {
                    "yandex": {
                        "api_key": "fake-yandex-key",
                        "folder_id": "folder-1",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    dotenv = {"FP_API_KEYS": KEY}
    assert up._configured_provider_names(
        tmp_path, dict(dotenv), process_env={}, env_file=dotenv
    ) == ["yandex"]


# ---------------------------------------------------------------------------
# Doctor


def test_doctor_error_aborts_without_force(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    monkeypatch.setattr(
        up,
        "run_checks",
        lambda **kwargs: [Finding(ERROR, "providers", "Providers config is invalid.")],
    )

    code = up.main(["--no-opencode"])

    assert code == 1
    assert "blocking ERROR" in capsys.readouterr().err


def test_doctor_error_continues_with_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_spawn: None
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler())
    monkeypatch.setattr(
        up,
        "run_checks",
        lambda **kwargs: [Finding(ERROR, "providers", "Providers config is invalid.")],
    )

    code = up.main(["--force", "--no-opencode"])

    assert code == 0


# ---------------------------------------------------------------------------
# CA bundle


def _giga_env(root: Path) -> Path:
    return _write_env(root, extra="GIGA_CLIENT_ID=client-id\nGIGA_CLIENT_SECRET=client-secret\n")


def _assert_ca_value_round_trips(env_file: Path, value: str) -> None:
    """The raw dotenv parser and Settings must both read *value* back exactly."""
    assert dotenv_values(env_file)["GIGA_CA_BUNDLE"] == value
    settings = Settings(_env_file=str(env_file), api_keys=KEY)
    assert settings.giga_ca_bundle is not None
    assert str(settings.giga_ca_bundle) == value


def test_ca_install_requires_yes_when_non_interactive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _giga_env(tmp_path)
    calls: list[Path] = []
    monkeypatch.setattr(up, "install_ca", lambda target, **kwargs: calls.append(target))

    code = up.main(["--no-opencode"])

    assert code == 1
    assert calls == []
    assert "--yes" in capsys.readouterr().err


def test_ca_install_runs_with_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_spawn: None
) -> None:
    monkeypatch.chdir(tmp_path)
    _giga_env(tmp_path)
    _serve(monkeypatch, _handler())
    calls: list[tuple[Path, dict[str, object]]] = []

    def fake_install(target: Path, **kwargs: object) -> SimpleNamespace:
        calls.append((target, kwargs))
        return SimpleNamespace(bundle=tmp_path / "secrets" / "certs" / "giga-ca-bundle.pem")

    monkeypatch.setattr(up, "install_ca", fake_install)

    code = up.main(["--yes", "--no-opencode"])

    assert code == 0
    assert len(calls) == 1
    assert calls[0][0] == tmp_path / "secrets" / "certs"
    assert calls[0][1]["force"] is True


@pytest.mark.parametrize("shadow", ["GIGA_CA_BUNDLE", "FP_GIGA_CA_BUNDLE"])
def test_ca_install_refuses_blank_process_ca_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
    shadow: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _giga_env(tmp_path)
    before = env_file.read_bytes()
    _serve(monkeypatch, _handler())
    bundle = tmp_path / "secrets" / "certs" / "giga-ca-bundle.pem"
    bundle.parent.mkdir(parents=True)
    bundle.write_text(TEST_CA_PEM, encoding="utf-8")
    monkeypatch.setattr(up, "install_ca", lambda target, **kwargs: SimpleNamespace(bundle=bundle))
    monkeypatch.setenv(shadow, "")

    code = up.main(["--yes", "--no-opencode"])

    assert code == 1
    captured = capsys.readouterr()
    assert f"{shadow} is blank in the process environment" in captured.err
    assert f"Unset {shadow}" in captured.err
    assert "GIGA_CA_BUNDLE recorded" not in captured.out
    assert env_file.read_bytes() == before


def test_ca_install_records_bundle_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _giga_env(tmp_path)
    _serve(monkeypatch, _handler())
    bundle = tmp_path / "secrets" / "certs" / "giga-ca-bundle.pem"
    bundle.parent.mkdir(parents=True)
    bundle.write_text(TEST_CA_PEM, encoding="utf-8")
    monkeypatch.setattr(up, "install_ca", lambda target, **kwargs: SimpleNamespace(bundle=bundle))

    code = up.main(["--yes", "--no-opencode"])

    assert code == 0
    assert dotenv_values(env_file)["GIGA_CA_BUNDLE"] == str(bundle)
    assert_private_mode(env_file)
    output = capsys.readouterr().out
    assert f"GIGA_CA_BUNDLE recorded in {env_file}" in output
    assert KEY not in output


def test_up_non_loopback_http_without_flag_refuses_before_http_or_doctor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path)
    before = env_file.read_bytes()
    monkeypatch.setattr(
        up,
        "_new_client",
        lambda: pytest.fail("unsafe target must not create an HTTP client"),
    )
    monkeypatch.setattr(
        up,
        "run_checks",
        lambda **kwargs: pytest.fail("doctor must not run for an unsafe origin"),
    )

    code = up.main(["--base-url", "http://192.0.2.10:8080", "--no-opencode"])

    assert code == 1
    captured = capsys.readouterr()
    assert "allow-insecure-http" in captured.err
    assert "plaintext HTTP" in captured.err
    assert KEY not in captured.out + captured.err
    assert env_file.read_bytes() == before


def test_up_non_loopback_http_dry_run_without_flag_refuses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path)
    before = env_file.read_bytes()

    code = up.main(["--base-url", "http://192.0.2.10:8080", "--dry-run", "--no-opencode"])

    assert code == 1
    captured = capsys.readouterr()
    assert "allow-insecure-http" in captured.err
    assert "FreeProxyAPI up (dry run)" not in captured.out
    assert env_file.read_bytes() == before


def test_up_non_loopback_http_with_flag_warns_and_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler())

    code = up.main(
        [
            "--base-url",
            "http://192.0.2.10:8080",
            "--allow-insecure-http",
            "--no-opencode",
        ]
    )

    assert code == 0
    captured = capsys.readouterr()
    assert "warning:" in captured.err
    assert captured.err.count("warning:") == 1
    assert "plaintext HTTP" in captured.err
    assert "allow-insecure-http" in captured.err
    assert KEY not in captured.out + captured.err


def test_up_loopback_http_warns_and_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler())

    code = up.main(["--no-opencode"])

    assert code == 0
    captured = capsys.readouterr()
    assert "warning:" in captured.err
    assert captured.err.count("warning:") == 1
    assert "plaintext HTTP" in captured.err
    assert KEY not in captured.out + captured.err


@pytest.mark.parametrize("dry_run", [False, True])
def test_up_env_key_is_not_hidden_by_blank_process_fp_api_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
    dry_run: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path)
    before = env_file.read_bytes()
    # A blank process value overrides .env for pydantic, but check_models still
    # falls back to the .env key; safety must treat that key as sent.
    monkeypatch.setenv("FP_API_KEYS", "")
    monkeypatch.setenv("FP_ALLOW_ANONYMOUS", "true")
    monkeypatch.setattr(
        up,
        "_new_client",
        lambda: pytest.fail("unsafe target must not create an HTTP client"),
    )
    monkeypatch.setattr(
        up,
        "run_checks",
        lambda **kwargs: pytest.fail("doctor must not run for an unsafe origin"),
    )
    monkeypatch.setattr(
        up,
        "check_models",
        lambda *args, **kwargs: pytest.fail("unsafe target must not send Authorization"),
    )

    argv = ["--base-url", "http://192.0.2.10:8080", "--no-opencode"]
    if dry_run:
        argv.append("--dry-run")
    code = up.main(argv)

    assert code == 1
    captured = capsys.readouterr()
    assert "allow-insecure-http" in captured.err
    assert "plaintext HTTP" in captured.err
    assert KEY not in captured.out + captured.err
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))


def test_up_refuses_unsafe_http_before_creating_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        up,
        "_new_client",
        lambda: pytest.fail("unsafe target must not create an HTTP client"),
    )
    monkeypatch.setattr(
        up,
        "run_checks",
        lambda **kwargs: pytest.fail("doctor must not run for an unsafe origin"),
    )

    code = up.main(["--base-url", "http://192.0.2.10:8080", "--no-opencode"])

    assert code == 1
    error = capsys.readouterr().err
    assert "allow-insecure-http" in error
    assert "plaintext HTTP" in error
    assert not (tmp_path / ".env").exists()
    assert not list(tmp_path.glob(".env.bak-*"))


def test_up_refuses_unsafe_http_before_force_env_writes_or_backs_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path)
    before = env_file.read_bytes()
    monkeypatch.setattr(
        up,
        "_new_client",
        lambda: pytest.fail("unsafe target must not create an HTTP client"),
    )

    code = up.main(["--force-env", "--base-url", "http://192.0.2.10:8080", "--no-opencode"])

    assert code == 1
    captured = capsys.readouterr()
    assert "allow-insecure-http" in captured.err
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))


def test_up_refuses_unsafe_http_before_local_ui_force_clears_admin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path, extra=f"FP_ADMIN_API_KEY={ADMIN_KEY}\n")
    before = env_file.read_bytes()
    monkeypatch.setattr(
        up,
        "_new_client",
        lambda: pytest.fail("unsafe target must not create an HTTP client"),
    )

    code = up.main(
        [
            "--keyless-ui",
            "--force",
            "--base-url",
            "http://192.0.2.10:8080",
            "--no-opencode",
        ]
    )

    assert code == 1
    captured = capsys.readouterr()
    assert "allow-insecure-http" in captured.err
    assert env_file.read_bytes() == before
    assert ADMIN_KEY in env_file.read_text(encoding="utf-8")
    assert not list(tmp_path.glob(".env.bak-*"))


def test_ca_install_replaces_unloadable_existing_bundle_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    existing = tmp_path / "custom-ca.pem"
    existing.write_text("not a real bundle", encoding="utf-8")
    env_file = _write_env(
        tmp_path,
        extra=(
            "GIGA_CLIENT_ID=client-id\nGIGA_CLIENT_SECRET=client-secret\n"
            f"GIGA_CA_BUNDLE={existing}\n"
        ),
    )
    _serve(monkeypatch, _handler())
    new_bundle = tmp_path / "secrets" / "certs" / "giga-ca-bundle.pem"
    new_bundle.parent.mkdir(parents=True)
    new_bundle.write_text(TEST_CA_PEM, encoding="utf-8")
    monkeypatch.setattr(
        up, "install_ca", lambda target, **kwargs: SimpleNamespace(bundle=new_bundle)
    )

    code = up.main(["--yes", "--no-opencode"])

    assert code == 0
    parsed = dotenv_values(env_file)
    assert parsed["GIGA_CA_BUNDLE"] == str(new_bundle)
    assert str(existing) not in parsed["GIGA_CA_BUNDLE"]
    output = capsys.readouterr().out
    assert f"GIGA_CA_BUNDLE recorded in {env_file}" in output
    assert "preserved" not in output


def test_ca_install_preserves_loadable_existing_bundle_path(tmp_path: Path) -> None:
    existing = tmp_path / "custom-ca.pem"
    existing.write_text(TEST_CA_PEM, encoding="utf-8")
    env_file = _write_env(tmp_path, extra=f"GIGA_CA_BUNDLE={existing}\n")
    before = env_file.read_bytes()

    action = up._persist_ca_bundle(env_file, tmp_path / "new-bundle.pem")

    assert action == "preserved"
    assert env_file.read_bytes() == before


def test_ca_install_preserves_loadable_dotenv_when_process_env_shadows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    valid = tmp_path / "custom-ca.pem"
    valid.write_text(TEST_CA_PEM, encoding="utf-8")
    env_file = _write_env(
        tmp_path,
        extra=(
            f"GIGA_CLIENT_ID=client-id\nGIGA_CLIENT_SECRET=client-secret\nGIGA_CA_BUNDLE={valid}\n"
        ),
    )
    before = env_file.read_bytes()
    # The process value wins over the loadable .env bundle in the gateway, so
    # `up` must refuse instead of installing a bundle the gateway would ignore.
    monkeypatch.setenv("GIGA_CA_BUNDLE", str(tmp_path / "missing.pem"))
    _serve(monkeypatch, _handler())
    monkeypatch.setattr(
        up, "install_ca", lambda target, **kwargs: pytest.fail("CA install must not run")
    )
    monkeypatch.setattr(up, "_confirm_ca_install", lambda target: pytest.fail("must not prompt"))

    code = up.main(["--no-opencode"])

    assert code == 1
    assert env_file.read_bytes() == before
    error = capsys.readouterr().err
    assert "GIGA_CA_BUNDLE" in error
    assert "would override .env in the gateway" in error
    assert "loadable PEM bundle" in error


@pytest.mark.parametrize("shadow", ["GIGA_CA_BUNDLE", "FP_GIGA_CA_BUNDLE"])
@pytest.mark.parametrize("kind", ["missing", "unloadable"])
def test_ca_install_refuses_unloadable_nonblank_process_ca(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
    shadow: str,
    kind: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _giga_env(tmp_path)
    before = env_file.read_bytes()
    process_path = tmp_path / "process-ca.pem"
    if kind == "unloadable":
        process_path.write_text("not a real bundle", encoding="utf-8")
    monkeypatch.setenv(shadow, str(process_path))
    _serve(monkeypatch, _handler())
    calls: list[Path] = []
    monkeypatch.setattr(
        up,
        "install_ca",
        lambda target, **kwargs: calls.append(target),
    )
    monkeypatch.setattr(up, "_confirm_ca_install", lambda target: pytest.fail("must not prompt"))

    code = up.main(["--yes", "--no-opencode"])

    assert code == 1
    assert calls == []
    assert env_file.read_bytes() == before
    error = capsys.readouterr().err
    assert shadow in error
    assert "would override .env in the gateway" in error
    assert f"Unset {shadow}" in error


def test_valid_process_ca_bundle_skips_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_spawn: None
) -> None:
    monkeypatch.chdir(tmp_path)
    bundle = tmp_path / "giga-ca.pem"
    bundle.write_text(TEST_CA_PEM, encoding="utf-8")
    env_file = _giga_env(tmp_path)
    before = env_file.read_bytes()
    monkeypatch.setenv("GIGA_CA_BUNDLE", str(bundle))
    _serve(monkeypatch, _handler())
    monkeypatch.setattr(
        up, "install_ca", lambda target, **kwargs: pytest.fail("CA install must not run")
    )
    monkeypatch.setattr(up, "_confirm_ca_install", lambda target: pytest.fail("must not prompt"))

    code = up.main(["--no-opencode"])

    assert code == 0
    assert env_file.read_bytes() == before
    assert dotenv_values(env_file).get("GIGA_CA_BUNDLE") is None


def test_ca_declined_reports_existing_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _giga_env(tmp_path)
    _serve(monkeypatch, _handler())
    monkeypatch.setattr(up, "_confirm_ca_install", lambda target: False)
    monkeypatch.setattr(
        up, "install_ca", lambda target, **kwargs: pytest.fail("CA install must not run")
    )

    code = up.main(["--no-opencode"])

    assert code == 0
    output = capsys.readouterr().out
    assert "CA bundle unchanged:" in output
    assert "GIGA_CA_BUNDLE is not set" in output


def test_valid_ca_bundle_skips_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_spawn: None
) -> None:
    monkeypatch.chdir(tmp_path)
    bundle = tmp_path / "giga-ca.pem"
    bundle.write_text(TEST_CA_PEM, encoding="utf-8")
    env_file = _write_env(
        tmp_path,
        extra=(
            f"GIGA_CLIENT_ID=client-id\nGIGA_CLIENT_SECRET=client-secret\nGIGA_CA_BUNDLE={bundle}\n"
        ),
    )
    _serve(monkeypatch, _handler())
    monkeypatch.setattr(
        up, "install_ca", lambda target, **kwargs: pytest.fail("CA install must not run")
    )
    monkeypatch.setattr(up, "_confirm_ca_install", lambda target: pytest.fail("must not prompt"))

    code = up.main(["--no-opencode"])

    assert code == 0
    assert dotenv_values(env_file)["GIGA_CA_BUNDLE"] == str(bundle)


def test_giga_credentials_accept_canonical_and_fp_aliases() -> None:
    assert up._giga_credentials({"GIGA_AUTH_KEY": "key"})
    assert up._giga_credentials({"FP_GIGA_AUTH_KEY": "key"})
    assert up._giga_credentials({"GIGA_CLIENT_ID": "id", "GIGA_CLIENT_SECRET": "secret"})
    assert up._giga_credentials({"FP_GIGA_CLIENT_ID": "id", "FP_GIGA_CLIENT_SECRET": "secret"})
    assert up._giga_credentials({"FP_GIGA_CLIENT_ID": "id"}) is False
    assert up._giga_credentials({"FP_GIGA_CLIENT_SECRET": "secret"}) is False


@pytest.mark.parametrize(
    "values",
    [
        {"GIGA_AUTH_KEY": "replace-with-a-real-key"},
        {"GIGA_AUTH_KEY": "${GIGA_AUTH_KEY}"},
        {"GIGA_AUTH_KEY": "   "},
        {"GIGA_CLIENT_ID": "replace-with-a-client-id", "GIGA_CLIENT_SECRET": "secret"},
        {"GIGA_CLIENT_ID": "client-id", "GIGA_CLIENT_SECRET": "replace-with-a-secret"},
        {"GIGA_CLIENT_ID": "client-id", "GIGA_CLIENT_SECRET": "${GIGA_CLIENT_SECRET}"},
    ],
)
def test_giga_credentials_reject_placeholders_and_unexpanded_values(
    values: dict[str, str],
) -> None:
    assert up._giga_credentials(values) is False


def test_giga_ca_bundle_accepts_fp_alias(tmp_path: Path) -> None:
    bundle = tmp_path / "giga-ca.pem"
    bundle.write_text(TEST_CA_PEM, encoding="utf-8")

    raw = {"FP_GIGA_AUTH_KEY": "key", "FP_GIGA_CA_BUNDLE": str(bundle)}

    assert up._ca_bundle_ok(raw) is True
    assert up.ca_needed(raw) is False


@pytest.mark.parametrize("blank", ["", "   ", "\t"])
def test_blank_dotenv_canonical_giga_values_use_fp_aliases(tmp_path: Path, blank: str) -> None:
    bundle = tmp_path / "giga-ca.pem"
    bundle.write_text(TEST_CA_PEM, encoding="utf-8")

    env_file = {
        "GIGA_AUTH_KEY": blank,
        "FP_GIGA_AUTH_KEY": "key",
        "GIGA_CA_BUNDLE": blank,
        "FP_GIGA_CA_BUNDLE": str(bundle),
    }

    assert up._giga_credentials({}, env_file) is True
    assert up._ca_bundle_ok({}, env_file) is True
    assert up.ca_needed({}, env_file) is False


@pytest.mark.parametrize("blank", ["", "   ", "\t"])
def test_blank_process_canonical_giga_values_win_over_dotenv_alias(
    tmp_path: Path, blank: str
) -> None:
    bundle = tmp_path / "giga-ca.pem"
    bundle.write_text(TEST_CA_PEM, encoding="utf-8")

    process_env = {"GIGA_AUTH_KEY": blank, "GIGA_CA_BUNDLE": blank}
    env_file = {
        "FP_GIGA_AUTH_KEY": "key",
        "FP_GIGA_CA_BUNDLE": str(bundle),
    }

    assert up._giga_credentials(process_env, env_file) is False
    assert up._ca_bundle_ok(process_env, env_file) is False
    assert up.ca_needed(process_env, env_file) is False


def test_giga_ca_bundle_canonical_name_wins_over_fp_alias(tmp_path: Path) -> None:
    valid = tmp_path / "valid.pem"
    valid.write_text(TEST_CA_PEM, encoding="utf-8")
    missing = tmp_path / "missing.pem"

    assert up._ca_bundle_ok({"GIGA_CA_BUNDLE": str(valid), "FP_GIGA_CA_BUNDLE": str(missing)})
    assert (
        up._ca_bundle_ok({"GIGA_CA_BUNDLE": str(missing), "FP_GIGA_CA_BUNDLE": str(valid)}) is False
    )


def test_fp_giga_aliases_make_ca_pending_and_honour_verify_ssl() -> None:
    assert up.ca_needed({"FP_GIGA_AUTH_KEY": "key"}) is True
    assert up.ca_needed({"FP_GIGA_CLIENT_ID": "id", "FP_GIGA_CLIENT_SECRET": "secret"}) is True
    assert up.ssl_verification_enabled({"FP_GIGA_VERIFY_SSL": "false"}) is False


def test_ca_install_uses_fp_alias_directory_and_updates_alias(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    cert_dir = tmp_path / "certificates"
    env_file = _write_env(
        tmp_path,
        extra=(
            "FP_GIGA_CLIENT_ID=client-id\nFP_GIGA_CLIENT_SECRET=client-secret\n"
            f"FP_GIGA_CA_BUNDLE={cert_dir / 'custom-ca.pem'}\n"
        ),
    )
    _serve(monkeypatch, _handler())
    calls: list[Path] = []
    new_bundle = cert_dir / "installed-ca.pem"
    new_bundle.parent.mkdir()
    new_bundle.write_text(TEST_CA_PEM, encoding="utf-8")

    def fake_install(target: Path, **kwargs: object) -> SimpleNamespace:
        calls.append(target)
        return SimpleNamespace(bundle=new_bundle)

    monkeypatch.setattr(up, "install_ca", fake_install)

    code = up.main(["--yes", "--no-opencode"])

    assert code == 0
    assert calls == [cert_dir]
    parsed = dotenv_values(env_file)
    assert parsed["FP_GIGA_CA_BUNDLE"] == str(new_bundle)
    assert "GIGA_CA_BUNDLE" not in parsed
    assert f"GIGA_CA_BUNDLE recorded in {env_file}" in capsys.readouterr().out


def test_persist_ca_bundle_preserves_loadable_fp_alias(tmp_path: Path) -> None:
    existing = tmp_path / "custom-ca.pem"
    existing.write_text(TEST_CA_PEM, encoding="utf-8")
    env_file = _write_env(tmp_path, extra=f"FP_GIGA_CA_BUNDLE={existing}\n")
    before = env_file.read_bytes()

    action = up._persist_ca_bundle(env_file, tmp_path / "new-bundle.pem")

    assert action == "preserved"
    assert env_file.read_bytes() == before


def test_persist_ca_bundle_rewrites_unloadable_fp_alias_in_place(tmp_path: Path) -> None:
    existing = tmp_path / "broken-ca.pem"
    existing.write_text("not a real bundle", encoding="utf-8")
    env_file = _write_env(tmp_path, extra=f"FP_GIGA_CA_BUNDLE={existing}\n")
    new_bundle = tmp_path / "new-bundle.pem"

    action = up._persist_ca_bundle(env_file, new_bundle)

    assert action == "recorded"
    parsed = dotenv_values(env_file)
    assert parsed["FP_GIGA_CA_BUNDLE"] == str(new_bundle)
    assert "GIGA_CA_BUNDLE" not in parsed


def test_verify_disabled_skips_ca_prompt_and_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_spawn: None
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(
        tmp_path,
        extra=(
            "GIGA_CLIENT_ID=client-id\nGIGA_CLIENT_SECRET=client-secret\nGIGA_VERIFY_SSL=false\n"
        ),
    )
    _serve(monkeypatch, _handler())
    monkeypatch.setattr(
        up,
        "run_checks",
        lambda **kwargs: [
            Finding(
                WARN, "gigachat", "GigaChat TLS verification is disabled (GIGA_VERIFY_SSL=false)."
            )
        ],
    )
    monkeypatch.setattr(
        up, "install_ca", lambda target, **kwargs: pytest.fail("CA install must not run")
    )
    monkeypatch.setattr(up, "_confirm_ca_install", lambda target: pytest.fail("must not prompt"))

    raw = up.merged_env(tmp_path)
    assert up.ca_needed(raw) is False

    code = up.main(["--no-opencode"])

    assert code == 0


def test_ca_prompt_eof_declines_without_hanging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _giga_env(tmp_path)
    _serve(monkeypatch, _handler())
    monkeypatch.setattr(up, "_is_interactive", lambda: True)

    def eof(prompt: str = "") -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", eof)
    monkeypatch.setattr(
        up, "install_ca", lambda target, **kwargs: pytest.fail("CA install must not run")
    )

    code = up.main(["--no-opencode"])

    assert code == 0
    assert "declined" in capsys.readouterr().out


@pytest.mark.parametrize("value", ["0", "false", "f", "no", "n", "off", "F", "N"])
def test_ssl_verification_false_values(value: str) -> None:
    assert up.ssl_verification_enabled({"GIGA_VERIFY_SSL": value}) is False


@pytest.mark.parametrize("value", ["1", "true", "t", "yes", "y", "on"])
def test_ssl_verification_true_values(value: str) -> None:
    assert up.ssl_verification_enabled({"GIGA_VERIFY_SSL": value}) is True


@pytest.mark.parametrize("value", ["", "   ", "\t"])
def test_ssl_verification_blank_process_value_is_an_error(value: str) -> None:
    # A present-but-blank process value is authoritative and must not silently
    # enable verification.
    with pytest.raises(ValueError, match="GIGA_VERIFY_SSL must not be blank"):
        up.ssl_verification_enabled({"GIGA_VERIFY_SSL": value})


def test_ssl_verification_blank_dotenv_value_uses_default() -> None:
    # A blank .env value means "unset", so the default (verification on) applies.
    assert up.ssl_verification_enabled({}, {"GIGA_VERIFY_SSL": ""}) is True


def test_ssl_verification_process_alias_beats_dotenv_canonical() -> None:
    assert (
        up.ssl_verification_enabled(
            {"FP_GIGA_VERIFY_SSL": "false"},
            {"GIGA_VERIFY_SSL": "true"},
        )
        is False
    )


def test_ssl_verification_process_canonical_beats_dotenv_alias() -> None:
    assert (
        up.ssl_verification_enabled(
            {"GIGA_VERIFY_SSL": "true"},
            {"FP_GIGA_VERIFY_SSL": "false"},
        )
        is True
    )


def test_persist_ca_bundle_updates_alias_when_canonical_is_empty(tmp_path: Path) -> None:
    env_file = _write_env(
        tmp_path,
        extra=(f"GIGA_CA_BUNDLE=\nFP_GIGA_CA_BUNDLE={tmp_path / 'missing.pem'}\n"),
    )
    new_bundle = tmp_path / "new-bundle.pem"

    action = up._persist_ca_bundle(env_file, new_bundle)

    assert action == "recorded"
    parsed = dotenv_values(env_file)
    assert parsed["GIGA_CA_BUNDLE"] == ""
    assert parsed["FP_GIGA_CA_BUNDLE"] == str(new_bundle)


def test_persist_ca_bundle_updates_last_duplicate_line(tmp_path: Path) -> None:
    first = tmp_path / "first.pem"
    second = tmp_path / "second.pem"
    env_file = _write_env(
        tmp_path,
        extra=f"GIGA_CA_BUNDLE={first}\n# keep this comment\nGIGA_CA_BUNDLE={second}\n",
    )
    new_bundle = tmp_path / "new-bundle.pem"

    action = up._persist_ca_bundle(env_file, new_bundle)

    assert action == "recorded"
    lines = env_file.read_text(encoding="utf-8").splitlines()
    matches = [line for line in lines if line.upper().startswith("GIGA_CA_BUNDLE=")]
    assert len(matches) == 2
    assert str(first) in matches[0]
    assert str(new_bundle) in matches[1]


def test_persist_ca_bundle_updates_lowercase_key_in_place(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path, extra=f"giga_ca_bundle={tmp_path / 'missing.pem'}\n")
    new_bundle = tmp_path / "new-bundle.pem"

    action = up._persist_ca_bundle(env_file, new_bundle)

    assert action == "recorded"
    parsed = dotenv_values(env_file)
    assert parsed["giga_ca_bundle"] == str(new_bundle)
    assert "GIGA_CA_BUNDLE" not in parsed


def test_persist_ca_bundle_keeps_export_prefix(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path, extra=f"export GIGA_CA_BUNDLE={tmp_path / 'missing.pem'}\n")
    new_bundle = tmp_path / "new-bundle.pem"

    action = up._persist_ca_bundle(env_file, new_bundle)

    assert action == "recorded"
    content = env_file.read_text(encoding="utf-8")
    assert "export GIGA_CA_BUNDLE=" in content
    assert dotenv_values(env_file)["GIGA_CA_BUNDLE"] == str(new_bundle)


def test_persist_ca_bundle_updates_canonical_when_both_names_exist(tmp_path: Path) -> None:
    canonical = tmp_path / "broken-canonical.pem"
    alias = tmp_path / "broken-alias.pem"
    env_file = _write_env(
        tmp_path,
        extra=f"GIGA_CA_BUNDLE={canonical}\nFP_GIGA_CA_BUNDLE={alias}\n",
    )
    new_bundle = tmp_path / "new-bundle.pem"

    action = up._persist_ca_bundle(env_file, new_bundle)

    assert action == "recorded"
    parsed = dotenv_values(env_file)
    assert parsed["GIGA_CA_BUNDLE"] == str(new_bundle)
    assert parsed["FP_GIGA_CA_BUNDLE"] == str(alias)


def test_persist_ca_bundle_appends_when_no_line_matches(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path)
    new_bundle = tmp_path / "new-bundle.pem"

    action = up._persist_ca_bundle(env_file, new_bundle)

    assert action == "recorded"
    lines = env_file.read_text(encoding="utf-8").splitlines()
    assert lines[-1].startswith("GIGA_CA_BUNDLE=")
    assert dotenv_values(env_file)["GIGA_CA_BUNDLE"] == str(new_bundle)


@pytest.mark.parametrize(
    "value",
    [
        r"C:\certs\my bundle #1\ca.pem",
        r"C:\certs\$cash\ca.pem",
        r"C:\certs\back\slash\ca.pem",
        'C:\\certs\\"quoted"\\ca.pem',
    ],
)
def test_persist_ca_bundle_quotes_values_round_trip(tmp_path: Path, value: str) -> None:
    env_file = _write_env(tmp_path, extra="GIGA_CA_BUNDLE=old.pem\n")

    action = up._persist_ca_bundle(env_file, Path(value))

    assert action == "recorded"
    assert dotenv_values(env_file)["GIGA_CA_BUNDLE"] == value
    _assert_ca_value_round_trips(env_file, value)


def test_persist_ca_bundle_round_trips_crlf_file(tmp_path: Path) -> None:
    value = r"C:\certs\my bundle #1\ca.pem"
    env_file = tmp_path / ".env"
    env_file.write_bytes(
        f"FP_HOST=127.0.0.1\r\nFP_API_KEYS={KEY}\r\nGIGA_CA_BUNDLE=old.pem\r\n".encode()
    )

    up._persist_ca_bundle(env_file, Path(value))

    _assert_ca_value_round_trips(env_file, value)


def test_persist_ca_bundle_round_trips_without_trailing_newline(tmp_path: Path) -> None:
    value = r"C:\certs\my bundle #1\ca.pem"
    env_file = tmp_path / ".env"
    env_file.write_text(f"FP_API_KEYS={KEY}\nGIGA_CA_BUNDLE=old.pem", encoding="utf-8")

    up._persist_ca_bundle(env_file, Path(value))

    _assert_ca_value_round_trips(env_file, value)


def test_persist_ca_bundle_updates_last_duplicate_and_round_trips(tmp_path: Path) -> None:
    value = r"C:\certs\my bundle #1\ca.pem"
    env_file = _write_env(
        tmp_path,
        extra="GIGA_CA_BUNDLE=first.pem\nGIGA_CA_BUNDLE=second.pem\n",
    )

    up._persist_ca_bundle(env_file, Path(value))

    _assert_ca_value_round_trips(env_file, value)
    lines = env_file.read_text(encoding="utf-8").splitlines()
    matches = [line for line in lines if line.upper().startswith("GIGA_CA_BUNDLE=")]
    assert len(matches) == 2
    assert "first.pem" in matches[0]
    assert value in matches[1]


def test_persist_ca_bundle_rejects_single_quote(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path, extra="GIGA_CA_BUNDLE=old.pem\n")
    before = env_file.read_bytes()

    with pytest.raises(up.UpError, match="single quote"):
        up._persist_ca_bundle(env_file, Path(r"C:\certs\O'Brien\ca.pem"))

    assert env_file.read_bytes() == before


@pytest.mark.parametrize("value", ["line\nbreak.pem", "carriage\rreturn.pem", "bell\x07.pem"])
def test_set_last_env_value_rejects_control_characters(value: str) -> None:
    with pytest.raises(up.UpError, match="control character"):
        up._set_last_env_value("GIGA_CA_BUNDLE=old.pem\n", "GIGA_CA_BUNDLE", value)


def test_persist_ca_bundle_rejects_newline_without_writing(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path, extra="GIGA_CA_BUNDLE=old.pem\n")
    before = env_file.read_bytes()

    with pytest.raises(up.UpError, match="control character"):
        up._persist_ca_bundle(env_file, Path("bundle\ninjected.pem"))

    assert env_file.read_bytes() == before


@pytest.mark.parametrize("raw_port", ["0", "abc", "70000"])
def test_up_rejects_invalid_fp_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw_port: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT={raw_port}\nFP_API_KEYS={KEY}\n",
        encoding="utf-8",
    )

    code = up.main(["--dry-run", "--no-opencode"])

    assert code == 1
    error = capsys.readouterr().err
    assert "FP_PORT" in error
    assert "65535" in error
    assert "занят" not in error


@pytest.mark.parametrize("raw_port", ["abc", "0", "70000"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_force_env_rejects_invalid_port_before_writing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw_port: str,
    dry_run: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT={raw_port}\nFP_API_KEYS={KEY}\n",
        encoding="utf-8",
    )
    before = env_file.read_bytes()

    argv = ["--force-env", "--no-opencode"]
    if dry_run:
        argv.append("--dry-run")
    code = up.main(argv)

    assert code == 1
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))
    error = capsys.readouterr().err
    assert "FP_PORT" in error
    assert "65535" in error
    assert "Traceback" not in error


@pytest.mark.parametrize("raw_port", ["abc", "0", "70000"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_force_env_rejects_invalid_port_in_process_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw_port: str,
    dry_run: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path)
    before = env_file.read_bytes()
    monkeypatch.setenv("FP_PORT", raw_port)

    argv = ["--force-env", "--no-opencode"]
    if dry_run:
        argv.append("--dry-run")
    code = up.main(argv)

    assert code == 1
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))
    error = capsys.readouterr().err
    assert "FP_PORT" in error
    assert "process environment" in error
    assert "Traceback" not in error


def test_force_env_port_flag_overrides_invalid_process_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path)
    before = env_file.read_bytes()
    monkeypatch.setenv("FP_PORT", "abc")

    code = up.main(["--force-env", "--dry-run", "--no-opencode", "--port", "9090"])

    assert code == 0
    assert env_file.read_bytes() == before
    assert "would-overwrite" in capsys.readouterr().out


@pytest.mark.parametrize("blank", ["", "   "])
def test_settings_treats_blank_dotenv_port_as_default(tmp_path: Path, blank: str) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"FP_PORT={blank}\n", encoding="utf-8")

    settings = Settings(_env_file=env_file, api_keys=KEY)

    assert settings.port == 8080


def test_settings_blank_process_port_overrides_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("FP_PORT=9090\n", encoding="utf-8")
    monkeypatch.setenv("FP_PORT", "")

    settings = Settings(_env_file=env_file, api_keys=KEY)

    assert settings.port == 8080


@pytest.mark.parametrize("blank", ["", "   "])
def test_settings_blank_providers_file_uses_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blank: str
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("FP_PROVIDERS_FILE=custom/providers.json\n", encoding="utf-8")
    monkeypatch.setenv("FP_PROVIDERS_FILE", blank)

    settings = Settings(_env_file=env_file, api_keys=KEY)

    assert settings.providers_file == Path("config/providers.json")


@pytest.mark.parametrize("blank", ["", "   "])
def test_settings_blank_dotenv_providers_file_uses_default(tmp_path: Path, blank: str) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"FP_PROVIDERS_FILE={blank}\n", encoding="utf-8")

    settings = Settings(_env_file=env_file, api_keys=KEY)

    assert settings.providers_file == Path("config/providers.json")


def test_up_dry_run_accepts_blank_dotenv_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT=\nFP_API_KEYS={KEY}\n",
        encoding="utf-8",
    )
    before = env_file.read_bytes()

    code = up.main(["--dry-run", "--no-opencode"])

    assert code == 0
    assert env_file.read_bytes() == before
    assert "http://127.0.0.1:8080" in capsys.readouterr().out


@pytest.mark.parametrize("dry_run", [False, True])
def test_force_env_accepts_blank_process_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
    dry_run: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT=9090\nFP_API_KEYS={KEY}\n",
        encoding="utf-8",
    )
    before = env_file.read_bytes()
    monkeypatch.setenv("FP_PORT", "")
    _serve(monkeypatch, _handler(expected_key=None))

    argv = ["--force-env", "--no-opencode"]
    if dry_run:
        argv.append("--dry-run")
    code = up.main(argv)

    assert code == 0
    if dry_run:
        assert env_file.read_bytes() == before
        assert not list(tmp_path.glob(".env.bak-*"))
        assert "would-overwrite" in capsys.readouterr().out
    else:
        values = dict(
            line.split("=", 1)
            for line in env_file.read_text(encoding="utf-8").splitlines()
            if "=" in line
        )
        assert values["FP_PORT"] == "8080"
        backups = list(tmp_path.glob(".env.bak-*"))
        assert len(backups) == 2
        assert any("FP_PORT=9090" in backup.read_text(encoding="utf-8") for backup in backups)


@pytest.mark.parametrize(
    ("base_url", "expected_port"),
    [("http://127.0.0.1", "80"), ("https://127.0.0.1", "443")],
)
def test_force_env_writes_scheme_default_port_from_base_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    base_url: str,
    expected_port: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = _write_env(tmp_path)
    _serve(monkeypatch, _handler(expected_key=None))

    code = up.main(["--base-url", base_url, "--force-env", "--no-opencode"])

    assert code == 0
    values = dict(
        line.split("=", 1)
        for line in env_file.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert values["FP_PORT"] == expected_port


def test_force_env_uses_valid_process_port_over_invalid_dotenv_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT=abc\nFP_API_KEYS={KEY}\n",
        encoding="utf-8",
    )
    before = env_file.read_text(encoding="utf-8")
    monkeypatch.setenv("FP_PORT", "9090")
    _serve(monkeypatch, _handler(expected_key=None))

    code = up.main(["--force-env", "--no-opencode"])

    assert code == 0
    values = dict(
        line.split("=", 1)
        for line in env_file.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert values["FP_PORT"] == "9090"
    backups = list(tmp_path.glob(".env.bak-*"))
    assert len(backups) == 2
    original = next(backup for backup in backups if backup.read_text(encoding="utf-8") == before)
    assert "FP_PORT=abc" in original.read_text(encoding="utf-8")
    assert f"FP_API_KEYS={KEY}" in original.read_text(encoding="utf-8")


@pytest.mark.parametrize("dotenv_port", ["abc", "8080"])
@pytest.mark.parametrize("process_port", [None, "abc"])
def test_base_url_overrides_invalid_port_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dotenv_port: str,
    process_port: str | None,
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT={dotenv_port}\nFP_API_KEYS={KEY}\n",
        encoding="utf-8",
    )
    before = env_file.read_bytes()
    if process_port is not None:
        monkeypatch.setenv("FP_PORT", process_port)

    code = up.main(["--base-url", "http://127.0.0.1:9090", "--dry-run", "--no-opencode"])

    assert code == 0
    assert env_file.read_bytes() == before
    captured = capsys.readouterr()
    assert "http://127.0.0.1:9090" in captured.out
    assert "FP_PORT" not in captured.err


@pytest.mark.parametrize("raw_port", ["+1", "1_000", "0x50", "80 80"])
def test_parse_port_rejects_non_canonical_digits(raw_port: str) -> None:
    with pytest.raises(ValueError, match="1 and 65535"):
        up.parse_port(raw_port)


def test_normalise_origin_broken_netloc_does_not_echo_userinfo() -> None:
    value = "http://user:supersecret@host：80"
    with pytest.raises(ValueError) as excinfo:
        up.normalise_origin(value)
    message = str(excinfo.value)
    assert message == "base URL is malformed"
    assert "user" not in message
    assert "supersecret" not in message
    assert "host" not in message


def test_parse_port_accepts_blank_and_canonical_digits() -> None:
    assert up.parse_port(None) == 8080
    assert up.parse_port("  ") == 8080
    assert up.parse_port("8080") == 8080
    assert up.parse_port("00008080") == 8080
    assert up.parse_port("1") == 1
    assert up.parse_port("65535") == 65535


def test_parse_port_rejects_overlong_digit_string() -> None:
    with pytest.raises(ValueError, match="1 and 65535"):
        up.parse_port("9" * 5000)


def test_check_port_only_probes_local_hosts() -> None:
    assert up._check_port("127.0.0.1") is True
    assert up._check_port("[::1]") is True
    assert up._check_port("example.com") is False


def test_port_is_free_detects_real_loopback_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    # Use the real probe, not the autouse stub, and bind a real loopback socket.
    monkeypatch.setattr(up, "_port_is_free", _REAL_PORT_IS_FREE)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        assert up._port_is_free("127.0.0.1", port) is False
    assert up._port_is_free("127.0.0.1", port) is True


@pytest.mark.parametrize("listener_active", [False, True])
def test_windows_port_collision_checks_for_live_listener(
    monkeypatch: pytest.MonkeyPatch, listener_active: bool
) -> None:
    monkeypatch.setattr(up, "_port_is_free", _REAL_PORT_IS_FREE)

    class ProbeSocket:
        def __init__(self, _family: int, _kind: int) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def setsockopt(self, *_args: object) -> None:
            return None

        def settimeout(self, _timeout: float) -> None:
            return None

        def bind(self, _address: tuple[str, int]) -> None:
            raise OSError(10048, "address already in use")

        def connect_ex(self, _address: tuple[str, int]) -> int:
            return 0 if listener_active else 10061

    monkeypatch.setattr(ports.os, "name", "nt")
    monkeypatch.setattr(ports.socket, "socket", ProbeSocket)

    assert up._port_is_free("127.0.0.1", 8080) is not listener_active


# ---------------------------------------------------------------------------
# Gateway


def test_healthy_gateway_is_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_spawn: None
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler())
    monkeypatch.setattr(up, "launch_opencode", lambda **kwargs: None)

    code = up.main([])

    assert code == 0


def test_gateway_down_with_no_start_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler(health=None))

    code = up.main(["--no-start", "--no-opencode"])

    assert code == 1
    error = capsys.readouterr().err
    assert "not reachable" in error
    assert "uv run freeproxy" in error


def test_gateway_down_starts_and_verifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler(health=None))
    calls: list[tuple[list[str], dict[str, object]]] = []
    _fake_popen(monkeypatch, calls)
    monkeypatch.setattr(up, "_wait_for_health", lambda client, origin, timeout: True)
    monkeypatch.setattr(up, "launch_opencode", lambda **kwargs: None)

    code = up.main([])

    assert code == 0
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args == [up.sys.executable, "-m", "freeproxy"]
    assert kwargs["cwd"] == str(tmp_path)
    if os.name == "nt":
        assert isinstance(kwargs.get("creationflags"), int)
        assert kwargs["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        assert kwargs["start_new_session"] is True
    state = tmp_path / "state"
    assert (state / "gateway.log").is_file()
    assert (state / "gateway.pid").read_text(encoding="utf-8") == "4242\n"
    output = capsys.readouterr().out
    assert "GET /v1/models -> 200" in output
    assert "log" in output


def test_spawn_error_is_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler(health=None))

    def refuse(*args: object, **kwargs: object) -> None:
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(up.subprocess, "Popen", refuse)

    code = up.main(["--no-opencode"])

    assert code == 1
    captured = capsys.readouterr()
    error = captured.err
    assert "cannot start the gateway" in error
    assert "Permission denied" in error
    assert "Traceback" not in captured.out + error


def test_gateway_health_timeout_terminates_spawned_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler(health=None))
    log = tmp_path / "state" / "gateway.log"
    log.parent.mkdir(parents=True)
    log.write_text(
        f"[error] address already in use\n[debug] old client key {KEY}\n",
        encoding="utf-8",
    )
    process = _RecordingProcess()
    _spawn_recording(monkeypatch, process)

    code = up.main(["--no-opencode", "--timeout", "0.01"])

    assert code == 1
    assert process.terminated is True
    assert process.killed is False
    assert process.waits
    assert not (tmp_path / "state" / "gateway.pid").exists()
    captured = capsys.readouterr()
    error = captured.err
    assert "did not become healthy" in error
    assert "address already in use" in error
    assert "<redacted>" in error
    assert KEY not in error
    assert "Traceback" not in captured.out + error


def test_models_check_failure_stops_spawned_gateway(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler(health=None, models=401))
    process = _RecordingProcess()
    _spawn_recording(monkeypatch, process)
    monkeypatch.setattr(up, "_wait_for_health", lambda client, origin, timeout: True)

    code = up.main(["--no-opencode"])

    assert code == 1
    assert process.terminated is True
    assert not (tmp_path / "state" / "gateway.pid").exists()
    assert "does not accept the key" in capsys.readouterr().err


def test_gateway_health_timeout_kills_stubborn_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler(health=None))
    process = _RecordingProcess(stubborn=True)
    _spawn_recording(monkeypatch, process)

    code = up.main(["--no-opencode", "--timeout", "0.01"])

    assert code == 1
    assert process.terminated is True
    assert process.killed is True
    assert not (tmp_path / "state" / "gateway.pid").exists()


def test_port_conflict_reports_clear_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler(health=None))
    monkeypatch.setattr(up, "_port_is_free", lambda host, port: False)
    monkeypatch.setattr(
        up.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("must not spawn")
    )

    code = up.main(["--no-opencode"])

    assert code == 1
    captured = capsys.readouterr()
    error = captured.err
    assert "already in use" in error
    assert "--port" in error
    assert "Traceback" not in captured.out + error
    assert not (tmp_path / "state" / "gateway.pid").exists()


def test_live_foreign_pid_file_blocks_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler(health=None))
    state = tmp_path / "state"
    state.mkdir()
    pid_file = state / "gateway.pid"
    pid_file.write_text(f"{os.getpid()}\n", encoding="utf-8")
    monkeypatch.setattr(
        up.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("must not spawn")
    )

    code = up.main(["--no-opencode"])

    assert code == 1
    error = capsys.readouterr().err
    assert "still running" in error
    assert str(pid_file) in error
    assert f"PID {os.getpid()}" in error
    # The foreign PID file must not be overwritten.
    assert pid_file.read_text(encoding="utf-8") == f"{os.getpid()}\n"


def test_stale_pid_file_is_overwritten(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler(health=None))
    state = tmp_path / "state"
    state.mkdir()
    (state / "gateway.pid").write_text("999999\n", encoding="utf-8")
    monkeypatch.setattr(up, "_pid_alive", lambda pid: False)
    calls: list[tuple[list[str], dict[str, object]]] = []
    _fake_popen(monkeypatch, calls)
    monkeypatch.setattr(up, "_wait_for_health", lambda client, origin, timeout: True)

    code = up.main(["--no-opencode"])

    assert code == 0
    assert len(calls) == 1
    assert (state / "gateway.pid").read_text(encoding="utf-8") == "4242\n"


def test_models_401_reports_key_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler(models=401))

    code = up.main(["--no-opencode"])

    assert code == 1
    error = capsys.readouterr().err
    assert "401" in error
    assert "restart freeproxy" in error
    assert "another checkout" in error
    assert "stale gateway" in error


# ---------------------------------------------------------------------------
# OpenCode


def test_no_opencode_does_not_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_spawn: None
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler())
    monkeypatch.setattr(up, "_can_launch_opencode", lambda: True)
    monkeypatch.setattr(
        up, "launch_opencode", lambda **kwargs: (_ for _ in ()).throw(AssertionError)
    )

    assert up.main(["--no-opencode"]) == 0


def test_default_does_not_launch_opencode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler())
    # Even with a usable terminal, the default stays gateway-only.
    monkeypatch.setattr(up, "_can_launch_opencode", lambda: True)
    monkeypatch.setattr(
        up, "launch_opencode", lambda **kwargs: (_ for _ in ()).throw(AssertionError)
    )

    assert up.main([]) == 0
    output = capsys.readouterr().out
    assert "OpenCode: skipped (default; use --opencode to launch)." in output
    assert "opencode  skipped" in output


def test_opencode_is_launched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_spawn: None
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler())
    monkeypatch.setattr(up, "_can_launch_opencode", lambda: True)
    launched: list[dict[str, object]] = []
    monkeypatch.setattr(up, "launch_opencode", lambda **kwargs: launched.append(kwargs))

    code = up.main(["--opencode"])

    assert code == 0
    assert launched == [
        {
            "origin": "http://127.0.0.1:8080",
            "cwd": tmp_path,
            "allow_insecure_http": False,
            "already_warned": check_http_key_safety("http://127.0.0.1:8080", has_secret=True),
        }
    ]


def test_opencode_forwards_allow_insecure_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_spawn: None
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler())
    monkeypatch.setattr(up, "_can_launch_opencode", lambda: True)
    launched: list[dict[str, object]] = []
    monkeypatch.setattr(up, "launch_opencode", lambda **kwargs: launched.append(kwargs))

    code = up.main(["--base-url", "http://192.0.2.10:8080", "--allow-insecure-http", "--opencode"])

    assert code == 0
    assert launched == [
        {
            "origin": "http://192.0.2.10:8080",
            "cwd": tmp_path,
            "allow_insecure_http": True,
            "already_warned": check_http_key_safety(
                "http://192.0.2.10:8080",
                has_secret=True,
                allow_insecure_http=True,
            ),
        }
    ]


def test_launch_opencode_gates_project_config_and_forwards_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", KEY)
    (tmp_path / "opencode.jsonc").write_text(
        "{\n"
        '  "providers": {\n'
        '    "freeproxy": {\n'
        '      "env": ["FREEPROXY_API_KEY"],\n'
        '      "settings": {"baseURL": "http://192.0.2.10:8080/v1"}\n'
        "    }\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(opencode, "_gateway_problem", lambda base_url, api_key: None)
    monkeypatch.setattr(opencode.shutil, "which", lambda name: "/usr/bin/opencode")
    spawned: list[list[str]] = []

    def fake_popen(args: list[str], **kwargs: object) -> object:
        spawned.append(args)
        return object()

    monkeypatch.setattr(up.subprocess, "Popen", fake_popen)

    with pytest.raises(up.UpError) as excinfo:
        up.launch_opencode(origin="http://127.0.0.1:8080", cwd=tmp_path)

    assert "allow-insecure-http" in excinfo.value.message
    assert spawned == []
    assert capsys.readouterr().err == ""

    already_warned = check_http_key_safety("http://127.0.0.1:8080", has_secret=True)
    up.launch_opencode(
        origin="http://127.0.0.1:8080",
        cwd=tmp_path,
        allow_insecure_http=True,
        already_warned=already_warned,
    )

    assert len(spawned) == 1
    assert spawned[0][0] == "/usr/bin/opencode"
    captured = capsys.readouterr()
    assert "warning:" in captured.err
    assert "192.0.2.10" in captured.err
    assert "127.0.0.1" not in captured.err
    assert KEY not in captured.out + captured.err


def test_opencode_skipped_in_non_interactive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler())
    monkeypatch.setattr(up, "_can_launch_opencode", lambda: False)
    monkeypatch.setattr(
        up, "launch_opencode", lambda **kwargs: (_ for _ in ()).throw(AssertionError)
    )

    code = up.main(["--opencode"])

    assert code == 0
    output = capsys.readouterr().out
    assert "non-interactive" in output
    assert "opencode" in output


def test_summary_printed_before_opencode_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _write_providers_config(tmp_path)
    _write_auth_store(tmp_path, "deepseek")
    _serve(monkeypatch, _handler())
    monkeypatch.setattr(up, "_can_launch_opencode", lambda: True)
    monkeypatch.setattr(up, "launch_opencode", lambda **kwargs: print("LAUNCH-MARKER"))

    code = up.main(["--opencode"])

    assert code == 0
    output = capsys.readouterr().out
    assert "FreeProxyAPI ready" in output
    assert "providers 1 configured: deepseek" in output
    assert "ui        http://127.0.0.1:8080/ui" in output
    assert "Opening UI in browser: http://127.0.0.1:8080/ui" in output
    assert "LAUNCH-MARKER" in output
    assert output.index("FreeProxyAPI ready") < output.index("LAUNCH-MARKER")
    assert output.index("Opening UI in browser:") < output.index("LAUNCH-MARKER")


def test_up_opens_ui_in_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler())
    opened: list[str] = []
    monkeypatch.setattr(up.webbrowser, "open", lambda url: opened.append(url) or True)

    code = up.main(["--no-opencode"])

    assert code == 0
    assert opened == ["http://127.0.0.1:8080/ui"]
    output = capsys.readouterr().out
    assert "ui        http://127.0.0.1:8080/ui" in output
    assert "Opening UI in browser: http://127.0.0.1:8080/ui" in output


def test_up_opens_ui_with_custom_host_and_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        f"FP_HOST=localhost\nFP_PORT=19090\nFP_API_KEYS={KEY}\n"
        "FP_ALLOW_ANONYMOUS=false\nFP_ADMIN_API_KEY=\nFP_LOCAL_UI=1\n",
        encoding="utf-8",
    )
    _serve(monkeypatch, _handler())
    opened: list[str] = []
    monkeypatch.setattr(up.webbrowser, "open", lambda url: opened.append(url) or True)

    code = up.main(["--no-opencode"])

    assert code == 0
    assert opened == ["http://localhost:19090/ui"]
    output = capsys.readouterr().out
    assert "ui        http://localhost:19090/ui" in output
    assert "Opening UI in browser: http://localhost:19090/ui" in output


def test_up_reports_manual_ui_url_when_browser_open_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler())

    def fail(url: str) -> bool:
        raise RuntimeError("no browser")

    monkeypatch.setattr(up.webbrowser, "open", fail)

    code = up.main(["--no-opencode"])

    assert code == 0
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "Open UI manually: http://127.0.0.1:8080/ui" in output
    assert "Traceback" not in output


def test_dry_run_does_not_open_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    monkeypatch.setattr(
        up.webbrowser, "open", lambda url: pytest.fail("dry run must not open a browser")
    )

    code = up.main(["--dry-run"])

    assert code == 0
    output = capsys.readouterr().out
    assert "Opening UI in browser" not in output
    assert (
        "local UI     would clear FP_ADMIN_API_KEY and set FP_LOCAL_UI=1 "
        "(loopback only; a same-host reverse proxy is not detected)" in output
    )


def test_start_error_does_not_open_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_spawn: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _serve(monkeypatch, _handler(health=None))
    monkeypatch.setattr(
        up.webbrowser, "open", lambda url: pytest.fail("failed start must not open a browser")
    )

    code = up.main(["--no-start", "--no-opencode"])

    assert code == 1
    assert "not reachable" in capsys.readouterr().err


def test_opencode_flags_are_mutually_exclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as info:
        up.main(["--opencode", "--no-opencode"])
    assert info.value.code == 2


@pytest.mark.parametrize(
    ("argv", "terminal", "expected"),
    [
        ([], True, "skipped (default; use --opencode)"),
        (["--opencode"], True, "would launch `opencode --standalone`"),
        (["--opencode"], False, "skipped (non-interactive terminal)"),
        (["--no-opencode"], True, "skipped (--no-opencode)"),
    ],
)
def test_dry_run_opencode_variants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    terminal: bool,
    expected: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    monkeypatch.setattr(up, "_can_launch_opencode", lambda: terminal)
    monkeypatch.setattr(
        up, "launch_opencode", lambda **kwargs: pytest.fail("dry run must not launch")
    )

    code = up.main(["--dry-run", *argv])

    assert code == 0
    output = capsys.readouterr().out
    assert f"  opencode     {expected}" in output


# ---------------------------------------------------------------------------
# Exit codes


def test_port_and_base_url_are_mutually_exclusive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as info:
        up.main(["--port", "8080", "--base-url", "http://127.0.0.1:8080"])
    assert info.value.code == 2
    assert "mutually exclusive" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("0", "greater than zero"),
        ("-1", "greater than zero"),
        ("nan", "finite"),
        ("inf", "finite"),
    ],
)
def test_timeout_must_be_finite_and_positive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str,
    message: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as info:
        up.main(["--timeout", value, "--no-opencode"])
    assert info.value.code == 2
    assert message in capsys.readouterr().err


def test_usage_error_exits_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as info:
        up.main(["--port", "0"])
    assert info.value.code == 2


def test_base_url_with_credentials_is_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as info:
        up.main(["--base-url", "http://user:pass@127.0.0.1:8080"])
    assert info.value.code == 2


def test_base_url_with_zero_port_is_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as info:
        up.main(["--base-url", "http://127.0.0.1:0"])
    assert info.value.code == 2


# ---------------------------------------------------------------------------
# Symlink-safe .env handling


def _symlink_or_skip(target: Path, link: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:  # pragma: no cover - platform guard
        pytest.skip(f"cannot create a symlink in this environment: {exc}")


def test_symlinked_env_is_refused_without_force_env(tmp_path: Path) -> None:
    outside = tmp_path / "real.env"
    sentinel = "FP_HOST=10.9.9.9\nFP_PORT=9999\nFP_API_KEYS=outside-secret\n"
    outside.write_text(sentinel, encoding="utf-8")
    os.chmod(outside, 0o640)
    env_file = tmp_path / ".env"
    _symlink_or_skip(outside, env_file)

    with pytest.raises(up.UpError) as info:
        up.ensure_env(tmp_path)

    assert "symlink" in info.value.message.lower()
    assert env_file.is_symlink()
    assert_symlink_target(env_file, outside)
    assert outside.read_text(encoding="utf-8") == sentinel
    assert_mode(outside, 0o640)
    assert not list(tmp_path.glob(".env.bak-*"))


def test_dangling_env_symlink_is_refused_without_force_env(tmp_path: Path) -> None:
    outside = tmp_path / "missing.env"
    env_file = tmp_path / ".env"
    _symlink_or_skip(outside, env_file)

    with pytest.raises(up.UpError):
        up.ensure_env(tmp_path)

    assert env_file.is_symlink()
    assert_symlink_target(env_file, outside)
    assert not outside.exists()
    assert not list(tmp_path.glob(".env.bak-*"))


def test_force_env_symlink_backs_up_link_and_writes_regular_env(tmp_path: Path) -> None:
    outside = tmp_path / "real.env"
    sentinel = "FP_HOST=10.9.9.9\nFP_PORT=9999\nFP_API_KEYS=outside-secret\n"
    outside.write_text(sentinel, encoding="utf-8")
    os.chmod(outside, 0o640)
    env_file = tmp_path / ".env"
    _symlink_or_skip(outside, env_file)

    plan = up.ensure_env(tmp_path, force_env=True)

    assert plan.action == "overwrite"
    assert plan.values["FP_HOST"] == "127.0.0.1"
    assert not env_file.is_symlink()
    assert env_file.is_file()
    content = env_file.read_text(encoding="utf-8")
    assert "outside-secret" not in content
    assert "10.9.9.9" not in content
    assert_private_mode(env_file)
    backups = list(tmp_path.glob(".env.bak-*"))
    assert len(backups) == 1
    assert backups[0].is_symlink()
    assert_symlink_target(backups[0], outside)
    assert outside.read_text(encoding="utf-8") == sentinel
    assert_mode(outside, 0o640)


def test_force_env_dangling_symlink_backs_up_link_without_creating_target(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "missing.env"
    env_file = tmp_path / ".env"
    _symlink_or_skip(outside, env_file)

    plan = up.ensure_env(tmp_path, force_env=True)

    assert plan.action == "overwrite"
    assert not env_file.is_symlink()
    assert env_file.is_file()
    backups = list(tmp_path.glob(".env.bak-*"))
    assert len(backups) == 1
    assert backups[0].is_symlink()
    assert_symlink_target(backups[0], outside)
    assert not outside.exists()


def test_force_env_skips_dangling_bak_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moment = datetime(2024, 1, 2, 3, 4, 5)
    monkeypatch.setattr(up, "datetime", SimpleNamespace(now=lambda: moment))
    env_file = _write_env(tmp_path)
    outside = tmp_path / "missing.bak"
    occupied = tmp_path / ".env.bak-20240102-030405"
    _symlink_or_skip(outside, occupied)

    plan = up.ensure_env(tmp_path, force_env=True)

    assert plan.action == "overwrite"
    assert occupied.is_symlink()
    assert_symlink_target(occupied, outside)
    assert not outside.exists()
    fresh = tmp_path / ".env.bak-20240102-030405-1"
    assert fresh.is_file() and not fresh.is_symlink()
    assert_private_mode(fresh)
    assert_private_mode(env_file)


def test_tighten_env_permissions_never_chmods_symlink_target(tmp_path: Path) -> None:
    outside = tmp_path / "real.env"
    outside.write_text("FP_API_KEYS=outside-secret\n", encoding="utf-8")
    os.chmod(outside, 0o644)
    env_file = tmp_path / ".env"
    _symlink_or_skip(outside, env_file)

    assert up._tighten_env_permissions(env_file) is False
    assert_mode(outside, 0o644)


def test_write_private_replaces_symlink_without_touching_target(tmp_path: Path) -> None:
    outside = tmp_path / "real.env"
    outside.write_text("outside sentinel\n", encoding="utf-8")
    env_file = tmp_path / ".env"
    _symlink_or_skip(outside, env_file)

    up._write_private(env_file, "FP_API_KEYS=fresh\n")

    assert not env_file.is_symlink()
    assert env_file.read_text(encoding="utf-8") == "FP_API_KEYS=fresh\n"
    assert outside.read_text(encoding="utf-8") == "outside sentinel\n"
