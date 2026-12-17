"""Tests for the FreeProxy Smart Setup wizard (``freeproxy-init``).

The suite is fully network-free: every gateway/provider/agent interaction is
either patched in the wizard namespace or replaced by an injected stub. Secrets
are never asserted by value except to prove they do NOT leak into output.
"""

from __future__ import annotations

import io
import os
import shutil
from collections.abc import Callable, Iterable
from pathlib import Path
from unittest import mock

import httpx
import pytest

from freeproxy import ports, up
from freeproxy.auth.store import TokenStore
from freeproxy.check import CheckReport, CheckResult
from freeproxy.config import DEFAULT_AUTH_STORE_PATH, Settings
from freeproxy.doctor import ERROR, OK, WARN, Finding
from freeproxy.initializer import (
    checks,
    clients,
    envfile,
    launch,
    providers,
    recovery,
    verify,
    wizard,
)
from freeproxy.initializer.checks import PreflightReport
from freeproxy.initializer.clients import ClientInfo
from freeproxy.initializer.envfile import EnvState
from freeproxy.initializer.errors import InitializerError, WizardCancelled
from freeproxy.initializer.launch import LaunchResult
from freeproxy.initializer.recovery import InstallationState
from freeproxy.initializer.ui import Console
from freeproxy.initializer.verify import VerifyOutcome
from freeproxy.setup.agents.base import SetupContext
from freeproxy.setup.agents.codex import CodexAgent, select_wire_api
from freeproxy.setup.cli import main as setup_main
from freeproxy.up import merged_env, read_dotenv


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _console() -> tuple[Console, io.StringIO]:
    stream = io.StringIO()
    return Console(stream=stream, color=False), stream


def feed(*answers: str) -> Callable[[str], str]:
    """Return an ``input`` replacement that yields *answers* then raises EOFError."""
    iterator: Iterable[str] = iter(answers)

    def _read(_prompt: str = "") -> str:
        try:
            return next(iterator)  # type: ignore[arg-type]
        except StopIteration:
            raise EOFError from None

    return _read


def _first_run_state(cwd: Path) -> InstallationState:
    env = EnvState(
        path=cwd / ".env",
        exists=False,
        has_client_key=False,
        client_key_length=0,
        has_admin_key=False,
        host="127.0.0.1",
        port=8080,
        giga_configured=False,
    )
    return InstallationState(
        env=env,
        providers=[],
        clients=[],
        gateway_healthy=False,
        auth_store_present=False,
        issues=["в .env нет клиентского ключа"],
    )


def _existing_state(cwd: Path) -> InstallationState:
    env = EnvState(
        path=cwd / ".env",
        exists=True,
        has_client_key=True,
        client_key_length=43,
        has_admin_key=True,
        host="127.0.0.1",
        port=8080,
        giga_configured=False,
    )
    return InstallationState(
        env=env,
        providers=["deepseek"],
        clients=["codex"],
        gateway_healthy=True,
        auth_store_present=True,
        issues=[],
    )


def _ok_report() -> CheckReport:
    return CheckReport(
        "http://127.0.0.1:8080",
        [CheckResult("health", True, "HTTP 200"), CheckResult("chat", True, "ok")],
    )


def _patch_happy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    first_run: bool,
    patch_preflight: bool = True,
) -> None:
    """Patch the wizard's network/agent boundaries for a deterministic run."""
    state = _first_run_state(tmp_path) if first_run else _existing_state(tmp_path)
    if patch_preflight:
        monkeypatch.setattr(
            wizard,
            "run_preflight",
            lambda cwd=None, include_network=True, **kwargs: PreflightReport(
                [Finding(OK, "python", "Python 3.12")]
            ),
        )
    monkeypatch.setattr(
        recovery,
        "detect_installation",
        lambda cwd, raw, include_network=True, env_file=None: state,
    )
    monkeypatch.setattr(
        wizard,
        "start_or_reuse_gateway",
        lambda cwd, raw, timeout=30.0: LaunchResult(
            "http://127.0.0.1:8080",
            started=True,
            already_running=False,
            log_path=tmp_path / "gateway.log",
        ),
    )
    monkeypatch.setattr(
        wizard, "verify_gateway", lambda cwd, raw, origin, **kw: VerifyOutcome(_ok_report())
    )
    monkeypatch.setattr(
        clients,
        "client_choices",
        lambda: [ClientInfo("codex", "Codex CLI", "auto", tmp_path / "codex.toml")],
    )


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("FP_", "GIGA_")):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("freeproxy.doctor._probe_browser_executable", lambda executable: True)


# --------------------------------------------------------------------------- #
# ui.py
# --------------------------------------------------------------------------- #
def test_console_no_color_has_no_escape_codes() -> None:
    console, stream = _console()
    console.ok("готово")
    console.error("ошибка", "подсказка")
    output = stream.getvalue()
    assert "\033[" not in output
    assert "готово" in output


def test_console_color_emits_reset() -> None:
    console = Console(stream=io.StringIO(), color=True)
    assert "\033[0m" in console.paint("x", "green")


def test_banner_mentions_key_facts() -> None:
    from freeproxy.initializer.ui import banner

    text = "\n".join(banner())
    assert "Smart Setup" in text
    assert "Ctrl+C" in text


# --------------------------------------------------------------------------- #
# checks.py (stage 1)
# --------------------------------------------------------------------------- #
def test_check_python_ok() -> None:
    assert checks.check_python().level == OK


def test_check_dependencies_returns_findings() -> None:
    findings = checks.check_dependencies()
    assert findings
    assert all(isinstance(item, Finding) for item in findings)


def test_check_write_access_ok(tmp_path: Path) -> None:
    findings = checks.check_write_access(tmp_path)
    assert all(item.level == OK for item in findings)


def test_check_write_access_missing_root_is_error(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    findings = checks.check_write_access(missing)
    assert any(item.level == ERROR for item in findings)


def test_check_write_access_without_probe_creates_no_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "secrets").mkdir()
    (tmp_path / "config").mkdir()
    monkeypatch.setattr(checks.os, "name", "posix")
    monkeypatch.setattr(checks.os, "access", lambda *a: True)
    monkeypatch.setattr(
        checks.tempfile,
        "mkstemp",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("probe file created")),
    )
    findings = checks.check_write_access(tmp_path, probe_writes=False)
    assert all(item.level == OK for item in findings)
    assert not list(tmp_path.rglob(".fp-write-*"))


def test_check_write_access_windows_without_probe_does_not_claim_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "secrets").mkdir()
    (tmp_path / "config").mkdir()
    monkeypatch.setattr(checks.os, "name", "nt")
    monkeypatch.setattr(checks.os, "access", lambda *a: True)
    monkeypatch.setattr(
        checks.tempfile,
        "mkstemp",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("probe file created")),
    )
    findings = checks.check_write_access(tmp_path, probe_writes=False)
    write_findings = [item for item in findings if item.check == "write"]
    assert len(write_findings) == 3
    assert all(item.level == WARN for item in write_findings)
    assert all("не проверены" in item.message for item in write_findings)
    assert not any(item.level == OK for item in write_findings)
    assert not list(tmp_path.rglob(".fp-write-*"))


def test_check_ai_clients_reports_presence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeAgent:
        name = "codex"

        def target_path(self, ctx: SetupContext) -> Path:
            return tmp_path / "config.toml"

    (tmp_path / "config.toml").write_text("[ok]\n", encoding="utf-8")
    monkeypatch.setattr(checks, "AGENTS", [_FakeAgent()])
    findings = checks.check_ai_clients(tmp_path)
    assert findings and "codex" in findings[0].message


def test_run_preflight_composes_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checks, "run_checks", lambda **kw: [Finding(OK, "env", "ok")])
    monkeypatch.setattr(checks, "check_ai_clients", lambda cwd: [Finding(OK, "ai-clients", "none")])
    report = checks.run_preflight(tmp_path)
    assert isinstance(report, PreflightReport)
    assert report.ok
    assert report.counts()["ok"] >= 1


# --------------------------------------------------------------------------- #
# envfile.py (stage 2)
# --------------------------------------------------------------------------- #
def test_inspect_env_missing(tmp_path: Path) -> None:
    state = envfile.inspect_env(tmp_path, {})
    assert not state.exists
    assert not state.has_client_key
    assert (state.host, state.port) == ("127.0.0.1", 8080)


def test_inspect_env_ignores_placeholder_key(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("FP_API_KEYS=replace-with-a-long-random-key\n", encoding="utf-8")
    raw = {"FP_API_KEYS": "replace-with-a-long-random-key"}
    assert envfile.inspect_env(tmp_path, raw).has_client_key is False


def test_inspect_env_invalid_port_falls_back_for_display(tmp_path: Path) -> None:
    state = envfile.inspect_env(tmp_path, {"FP_PORT": "70000"})
    assert state.port == 8080


def test_inspect_env_marks_placeholder_admin(tmp_path: Path) -> None:
    state = envfile.inspect_env(
        tmp_path,
        {
            "FP_API_KEYS": "a" * 40,
            "FP_ADMIN_API_KEY": "replace-with-a-long-random-admin-key",
        },
    )
    assert state.has_admin_key is False
    assert state.admin_key_placeholder is True
    assert "публичная заглушка" in state.summary()


def test_inspect_env_detects_real_key_and_giga(tmp_path: Path) -> None:
    raw = {"FP_API_KEYS": "a" * 60, "GIGA_AUTH_KEY": "secret"}
    state = envfile.inspect_env(tmp_path, raw)
    assert state.has_client_key
    assert state.client_key_length == 60
    assert state.giga_configured


def test_inspect_env_reads_lowercase_dotenv_keys(tmp_path: Path) -> None:
    key = "lowercase-key-" + "x" * 40
    (tmp_path / ".env").write_text(
        "fp_host=localhost\nfp_port=9090\nfp_api_keys=" + key + "\nfp_admin_api_key=admin-key\n",
        encoding="utf-8",
    )
    state = envfile.inspect_env(tmp_path, {}, read_dotenv(tmp_path))
    assert (state.host, state.port) == ("localhost", 9090)
    assert state.has_client_key
    assert state.client_key_length == len(key)
    assert state.has_admin_key
    assert not state.allow_anonymous


def test_inspect_env_reads_lowercase_anonymous_flag(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("fp_api_keys=\nfp_allow_anonymous=true\n", encoding="utf-8")
    state = envfile.inspect_env(tmp_path, {}, read_dotenv(tmp_path))
    assert not state.has_client_key
    assert state.allow_anonymous
    assert "анонимный режим" in state.summary()


def test_inspect_env_process_env_overrides_lowercase_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text("fp_host=localhost\nfp_port=9090\n", encoding="utf-8")
    monkeypatch.setenv("FP_PORT", "7777")

    state = envfile.inspect_env(tmp_path, dict(os.environ), read_dotenv(tmp_path))

    assert state.port == 7777
    assert state.host == "localhost"


def test_giga_configured_accepts_fp_alias_with_blank_dotenv_canonical() -> None:
    dotenv = {"GIGA_AUTH_KEY": "", "FP_GIGA_AUTH_KEY": "fake-giga-auth-key"}
    assert envfile.giga_configured({}, dotenv)
    assert envfile.giga_configured({}, {"GIGA_AUTH_KEY": "", "FP_GIGA_AUTH_KEY": ""}) is False


@pytest.mark.parametrize("blank_name", ["GIGA_AUTH_KEY", "FP_GIGA_AUTH_KEY"])
def test_initializer_matches_settings_for_blank_process_giga(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blank_name: str
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("GIGA_AUTH_KEY=dotenv-auth-key\n", encoding="utf-8")
    monkeypatch.setenv(blank_name, "")

    process_env = dict(os.environ)
    dotenv = read_dotenv(tmp_path)
    settings = Settings(_env_file=str(env_file), api_keys="key-0123456789abcdef")

    assert settings.giga_auth_key.get_secret_value() == ""
    state = envfile.inspect_env(tmp_path, process_env, dotenv)
    assert state.giga_configured is False
    statuses = {
        item.name: item for item in providers.provider_statuses(tmp_path, process_env, dotenv)
    }
    assert statuses["giga"].configured is False


def test_initializer_uses_blank_dotenv_canonical_alias_like_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("FP_GIGA_AUTH_KEY=alias-auth-key\nGIGA_AUTH_KEY=\n", encoding="utf-8")
    monkeypatch.delenv("GIGA_AUTH_KEY", raising=False)
    monkeypatch.delenv("FP_GIGA_AUTH_KEY", raising=False)

    process_env = dict(os.environ)
    dotenv = read_dotenv(tmp_path)
    settings = Settings(_env_file=str(env_file), api_keys="key-0123456789abcdef")

    assert settings.giga_auth_key.get_secret_value() == "alias-auth-key"
    assert envfile.inspect_env(tmp_path, process_env, dotenv).giga_configured is True
    statuses = {
        item.name: item for item in providers.provider_statuses(tmp_path, process_env, dotenv)
    }
    assert statuses["giga"].configured is True


def test_ensure_environment_creates_then_reuses(tmp_path: Path) -> None:
    plan = envfile.ensure_environment(tmp_path)
    assert plan.action == "create"
    assert (tmp_path / ".env").is_file()
    assert len(plan.client_key) >= 16
    again = envfile.ensure_environment(tmp_path)
    assert again.action == "existing"


def test_env_summary_never_contains_key(tmp_path: Path) -> None:
    plan = envfile.ensure_environment(tmp_path)
    state = envfile.inspect_env(tmp_path, plan.values)
    assert plan.client_key not in state.summary()


# --------------------------------------------------------------------------- #
# providers.py (stage 3)
# --------------------------------------------------------------------------- #
def _store(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    path = tmp_path / "tokens.json"
    raw = {"FP_AUTH_STORE_PATH": str(path)}
    return path, raw


def test_provider_statuses_reads_token_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FP_AUTH_STORE_PATH", raising=False)
    path, raw = _store(tmp_path)
    store = TokenStore(path)
    store.save({"providers": {"deepseek": {"token": "t" * 30, "updated_at": 1}}})
    statuses = {item.name: item for item in providers.provider_statuses(tmp_path, raw)}
    assert statuses["deepseek"].configured
    assert not statuses["glm"].configured
    assert not statuses["giga"].configured


def test_provider_statuses_giga_from_env(tmp_path: Path) -> None:
    path, raw = _store(tmp_path)
    raw["GIGA_CLIENT_ID"] = "id"
    raw["GIGA_CLIENT_SECRET"] = "secret"
    statuses = {item.name: item for item in providers.provider_statuses(tmp_path, raw)}
    assert statuses["giga"].configured


def _write_token_store(path: Path, provider: str = "deepseek") -> None:
    TokenStore(path).save({"providers": {provider: {"token": "t" * 30, "updated_at": 1}}})


def _settings_store(cwd: Path) -> Path:
    settings = Settings(api_keys="k" * 32, _env_file=cwd / ".env")
    return cwd / settings.auth_store_path


def test_store_path_raw_fallback_without_env_layers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, raw = _store(tmp_path)
    monkeypatch.delenv("FP_AUTH_STORE", raising=False)
    assert providers.store_path(tmp_path, raw) == path


def test_provider_statuses_blank_dotenv_canonical_uses_process_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text("FP_AUTH_STORE_PATH=\n", encoding="utf-8")
    monkeypatch.setenv("FP_AUTH_STORE", "legacy-env.json")
    expected = tmp_path / "legacy-env.json"
    _write_token_store(expected)

    assert providers.store_path(tmp_path, {}) == expected == _settings_store(tmp_path)
    statuses = {item.name: item for item in providers.provider_statuses(tmp_path, {})}
    assert statuses["deepseek"].configured
    state = recovery.detect_installation(tmp_path, {}, include_network=False)
    assert state.auth_store_present
    assert "deepseek" in state.providers


def test_provider_statuses_dotenv_canonical_defers_to_process_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text("FP_AUTH_STORE_PATH=dotenv-canonical.json\n", encoding="utf-8")
    monkeypatch.setenv("FP_AUTH_STORE", "env-legacy.json")
    expected = tmp_path / "env-legacy.json"
    _write_token_store(expected)

    assert providers.store_path(tmp_path, {}) == expected == _settings_store(tmp_path)
    statuses = {item.name: item for item in providers.provider_statuses(tmp_path, {})}
    assert statuses["deepseek"].configured


def test_provider_statuses_blank_process_legacy_stops_dotenv_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text("FP_AUTH_STORE_PATH=dotenv-canonical.json\n", encoding="utf-8")
    monkeypatch.setenv("FP_AUTH_STORE", "")
    expected = tmp_path / DEFAULT_AUTH_STORE_PATH
    _write_token_store(expected)

    assert providers.store_path(tmp_path, {}) == expected == _settings_store(tmp_path)
    statuses = {item.name: item for item in providers.provider_statuses(tmp_path, {})}
    assert statuses["deepseek"].configured
    state = recovery.detect_installation(tmp_path, {}, include_network=False)
    assert state.auth_store_present
    assert "deepseek" in state.providers


def test_provider_statuses_reads_lowercase_legacy_dotenv_key(
    tmp_path: Path,
) -> None:
    (tmp_path / ".env").write_text("fp_auth_store=dotenv-legacy.json\n", encoding="utf-8")
    expected = tmp_path / "dotenv-legacy.json"
    _write_token_store(expected)

    assert providers.store_path(tmp_path, {}) == expected == _settings_store(tmp_path)
    statuses = {item.name: item for item in providers.provider_statuses(tmp_path, {})}
    assert statuses["deepseek"].configured


def test_run_auth_login_delegates_and_places_store_first(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_main(argv: list[str]) -> None:
        calls.append(list(argv))
        raise SystemExit(0)

    monkeypatch.setattr(providers.auth_cli, "main", fake_main)
    assert providers.run_auth_login("deepseek") == 0
    assert calls[-1] == ["login", "deepseek"]
    assert providers.run_auth_login("glm", store=Path("store.json")) == 0
    assert calls[-1] == ["--store", "store.json", "login", "glm"]


def test_run_auth_login_rejects_giga() -> None:
    with pytest.raises(ValueError):
        providers.run_auth_login("giga")


# --------------------------------------------------------------------------- #
# clients.py (stage 4)
# --------------------------------------------------------------------------- #
def test_client_choices_includes_codex() -> None:
    names = {item.name for item in clients.client_choices()}
    assert "codex" in names


def test_is_known_client() -> None:
    assert clients.is_known_client("codex")
    assert not clients.is_known_client("nope")


def test_configure_client_builds_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[list[str], object]] = []

    def fake_main(argv: list[str], *, transport: object = None) -> int:
        captured.append((list(argv), transport))
        return 0

    monkeypatch.setattr(clients.setup_cli, "main", fake_main)
    rc = clients.configure_client("codex", base_url="http://127.0.0.1:8080/v1")
    assert rc == 0
    argv, _ = captured[0]
    assert argv[:2] == ["--agent", "codex"]
    assert "--yes" in argv and "--no-verify" in argv
    assert "--force" not in argv

    rc = clients.configure_client("codex", base_url="http://127.0.0.1:8080/v1", force=True)
    assert rc == 0
    argv, _ = captured[1]
    assert "--force" in argv


def test_configure_client_rejects_unknown() -> None:
    with pytest.raises(ValueError):
        clients.configure_client("nope", base_url="http://127.0.0.1:8080/v1")


def test_codex_render_keeps_responses_wire_api() -> None:
    """Regression: Codex config for 0.84+ must keep wire_api = \"responses\"."""
    ctx = SetupContext(
        base_url="http://127.0.0.1:8080/v1",
        api_key_env="FREEPROXY_API_KEY",
        wire_api=select_wire_api((0, 84, 0)),
    )
    content = CodexAgent().render(ctx)
    assert 'wire_api = "responses"' in content
    assert "/v1/responses" in content


def test_codex_render_legacy_chat_wire_api() -> None:
    ctx = SetupContext(
        base_url="http://127.0.0.1:8080/v1",
        api_key_env="FREEPROXY_API_KEY",
        wire_api=select_wire_api((0, 70, 0)),
    )
    assert 'wire_api = "chat"' in CodexAgent().render(ctx)


def test_setup_print_codex_responses(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """End-to-end through the real freeproxy-setup: printed config keeps responses."""
    target = tmp_path / "config.toml"
    rc = setup_main(
        [
            "--agent",
            "codex",
            "--path",
            str(target),
            "--base-url",
            "http://127.0.0.1:8080/v1",
            "--api-key-env",
            "FREEPROXY_API_KEY",
            "--print",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert 'wire_api = "responses"' in out


# --------------------------------------------------------------------------- #
# launch.py (stage 5)
# --------------------------------------------------------------------------- #
def test_gateway_origin_defaults() -> None:
    assert launch.gateway_origin({}) == "http://127.0.0.1:8080"


def test_gateway_origin_reads_lowercase_dotenv(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("fp_host=localhost\nfp_port=9090\n", encoding="utf-8")
    assert launch.gateway_origin(read_dotenv(tmp_path)) == "http://localhost:9090"


def test_gateway_origin_process_env_overrides_lowercase_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text("fp_host=localhost\nfp_port=9090\n", encoding="utf-8")
    monkeypatch.setenv("FP_PORT", "7777")
    assert launch.gateway_origin(merged_env(tmp_path)) == "http://localhost:7777"


def test_start_or_reuse_gateway_uses_lowercase_dotenv_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: dict[str, object] = {}

    def fake_port_free(host: str, port: int) -> bool:
        seen.update(host=host, port=port)
        return False

    monkeypatch.setattr(launch, "_health_ok", lambda client, origin: False)
    monkeypatch.setattr(launch, "_port_free", fake_port_free)
    with pytest.raises(InitializerError) as excinfo:
        launch.start_or_reuse_gateway(cwd=tmp_path, raw={"fp_host": "localhost", "fp_port": "9091"})
    assert seen == {"host": "localhost", "port": 9091}
    assert "9091" in excinfo.value.message


def test_launch_reuses_running_gateway(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(launch, "_health_ok", lambda client, origin: True)
    result = launch.start_or_reuse_gateway(cwd=tmp_path, raw={})
    assert result.already_running and not result.started


def test_launch_port_busy_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(launch, "_health_ok", lambda client, origin: False)
    monkeypatch.setattr(launch, "_port_free", lambda host, port: False)
    with pytest.raises(InitializerError):
        launch.start_or_reuse_gateway(cwd=tmp_path, raw={})


def test_launch_starts_gateway(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(launch, "_health_ok", lambda client, origin: False)
    monkeypatch.setattr(launch, "_port_free", lambda host, port: True)
    monkeypatch.setattr(launch, "_wait_for_health", lambda client, origin, timeout: True)
    monkeypatch.setattr(launch.up, "start_gateway", lambda **kwargs: object())
    monkeypatch.setattr(launch.up, "log_path", lambda: tmp_path / "gateway.log")
    monkeypatch.setattr(launch.up, "pid_path", lambda: tmp_path / "gateway.pid")
    result = launch.start_or_reuse_gateway(cwd=tmp_path, raw={})
    assert result.started and not result.already_running


def _launch_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env_body: str
) -> tuple[dict, dict]:
    """Run the launcher with fakes and return ``(merged raw, captured kwargs)``."""
    (tmp_path / ".env").write_text(env_body, encoding="utf-8")
    for name in ("GIGA_AUTH_KEY", "FP_GIGA_AUTH_KEY", "GIGA_VERIFY_SSL"):
        monkeypatch.delenv(name, raising=False)
    captured: dict = {}

    def fake_start(**kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(launch, "_health_ok", lambda client, origin: False)
    monkeypatch.setattr(launch, "_port_free", lambda host, port: True)
    monkeypatch.setattr(launch, "_wait_for_health", lambda client, origin, timeout: True)
    monkeypatch.setattr(launch.up, "start_gateway", fake_start)
    monkeypatch.setattr(launch.up, "log_path", lambda: tmp_path / "gateway.log")
    monkeypatch.setattr(launch.up, "pid_path", lambda: tmp_path / "gateway.pid")
    raw = merged_env(tmp_path)
    launch.start_or_reuse_gateway(cwd=tmp_path, raw=raw)
    return raw, captured


def test_launch_child_env_excludes_blank_dotenv_giga_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    raw, captured = _launch_env(
        monkeypatch,
        tmp_path,
        "FP_HOST=127.0.0.1\nFP_PORT=8080\n"
        "GIGA_AUTH_KEY=\nFP_GIGA_AUTH_KEY=real-alias-key\nGIGA_VERIFY_SSL=\n",
    )

    assert raw["FP_GIGA_AUTH_KEY"] == "real-alias-key"
    assert raw["GIGA_AUTH_KEY"] == ""
    child_env = captured["env"]
    # The child reads .env itself; it must not receive blank .env values as
    # authoritative variables that would hide the populated alias.
    assert "GIGA_AUTH_KEY" not in child_env
    assert "FP_GIGA_AUTH_KEY" not in child_env
    assert "GIGA_VERIFY_SSL" not in child_env


def test_launch_child_env_excludes_dotenv_alias(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    raw, captured = _launch_env(
        monkeypatch,
        tmp_path,
        "FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_GIGA_AUTH_KEY=alias-only-key\n",
    )

    assert raw["FP_GIGA_AUTH_KEY"] == "alias-only-key"
    assert "FP_GIGA_AUTH_KEY" not in captured["env"]


def _capture_child_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw: dict[str, str]
) -> dict[str, str]:
    """Run the launch path and return the env passed to ``up.start_gateway``."""
    monkeypatch.setattr(launch, "_health_ok", lambda client, origin: False)
    monkeypatch.setattr(launch, "_port_free", lambda host, port: True)
    monkeypatch.setattr(launch, "_wait_for_health", lambda client, origin, timeout: True)
    captured: dict[str, object] = {}

    def fake_start_gateway(**kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(launch.up, "start_gateway", fake_start_gateway)
    monkeypatch.setattr(launch.up, "log_path", lambda: tmp_path / "gateway.log")
    monkeypatch.setattr(launch.up, "pid_path", lambda: tmp_path / "gateway.pid")
    launch.start_or_reuse_gateway(cwd=tmp_path, raw=raw)
    env = captured["env"]
    assert isinstance(env, dict)
    return env


def test_launch_child_env_is_process_env_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text("FP_AUTH_STORE_PATH=dotenv.json\n", encoding="utf-8")
    monkeypatch.setenv("FP_AUTH_STORE", "process.json")
    # `merged_env` flattens `.env` over the process env; the launch path must not
    # forward that flattened mapping to the child.
    raw = {"FP_AUTH_STORE_PATH": "dotenv.json", "FP_AUTH_STORE": "process.json"}

    env = _capture_child_env(monkeypatch, tmp_path, raw)

    assert env["FP_AUTH_STORE"] == "process.json"
    assert "FP_AUTH_STORE_PATH" not in env


@pytest.mark.parametrize(
    "dotenv_line",
    [
        "FP_AUTH_STORE_PATH=dotenv.json\n",
        "FP_AUTH_STORE_PATH=\n",
    ],
)
def test_launch_child_env_preserves_store_precedence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, dotenv_line: str
) -> None:
    """The child must resolve the auth store exactly like the parent wizard.

    `up._run` (and thus `freeproxy-up`) spawns with `os.environ.copy()`, so the
    child's Settings sees the process env plus `cwd/.env`. Modelling the child
    with the captured env proves init matches that source precedence and would
    fail if `.env` were flattened into the child env again.
    """
    (tmp_path / ".env").write_text(dotenv_line, encoding="utf-8")
    monkeypatch.setenv("FP_AUTH_STORE", "process.json")
    dotenv_value = dotenv_line.split("=", 1)[1].strip()
    raw = {"FP_AUTH_STORE_PATH": dotenv_value, "FP_AUTH_STORE": "process.json"}

    child_env = _capture_child_env(monkeypatch, tmp_path, raw)

    assert child_env["FP_AUTH_STORE"] == "process.json"

    parent_store = providers.store_path(tmp_path, {})
    with mock.patch.dict(os.environ, child_env, clear=True):
        child_store = _settings_store(tmp_path)
    assert parent_store == child_store == tmp_path / "process.json"


def test_launch_timeout_stops_spawned(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    stopped: list[object] = []
    monkeypatch.setattr(launch, "_health_ok", lambda client, origin: False)
    monkeypatch.setattr(launch, "_port_free", lambda host, port: True)
    monkeypatch.setattr(launch, "_wait_for_health", lambda client, origin, timeout: False)
    monkeypatch.setattr(launch.up, "start_gateway", lambda **kwargs: object())
    monkeypatch.setattr(launch.up, "log_path", lambda: tmp_path / "gateway.log")
    monkeypatch.setattr(launch.up, "pid_path", lambda: tmp_path / "gateway.pid")
    monkeypatch.setattr(launch.up, "_stop_spawned", lambda proc, pid: stopped.append(proc))
    with pytest.raises(InitializerError):
        launch.start_or_reuse_gateway(cwd=tmp_path, raw={})
    assert stopped


def test_launch_result_state_text() -> None:
    reused = LaunchResult(
        "http://127.0.0.1:8080", started=False, already_running=True, log_path=None
    )
    started = LaunchResult(
        "http://127.0.0.1:8080", started=True, already_running=False, log_path=None
    )

    assert "переиспользован" in reused.state
    assert "запущен" in started.state


@pytest.mark.parametrize("port", ["not-a-port", "", "0", "-1", "65536", "999999"])
def test_gateway_origin_falls_back_for_invalid_port(port: str) -> None:
    assert launch.gateway_origin({"FP_PORT": port}) == "http://127.0.0.1:8080"


def test_gateway_origin_blank_host_uses_default() -> None:
    assert launch.gateway_origin({"FP_HOST": "   ", "FP_PORT": "9090"}) == "http://127.0.0.1:9090"


class _FailingClient:
    def __init__(self, error_type: type[Exception]) -> None:
        self.error_type = error_type

    def get(self, url: str) -> httpx.Response:
        raise self.error_type("transport failed")


@pytest.mark.parametrize(
    "error_type",
    [httpx.ConnectError, httpx.InvalidURL, ValueError, OSError, UnicodeError],
)
def test_health_ok_swallows_transport_errors(error_type: type[Exception]) -> None:
    assert launch._health_ok(_FailingClient(error_type), "http://127.0.0.1:1") is False


def test_health_ok_requires_a_2xx_status() -> None:
    class _Client:
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code

        def get(self, url: str) -> httpx.Response:
            return httpx.Response(self.status_code)

    assert launch._health_ok(_Client(200), "http://127.0.0.1:1") is True
    assert launch._health_ok(_Client(204), "http://127.0.0.1:1") is True
    assert launch._health_ok(_Client(302), "http://127.0.0.1:1") is False
    assert launch._health_ok(_Client(503), "http://127.0.0.1:1") is False


def test_wait_for_health_polls_until_success(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter([False, True])
    sleeps: list[float] = []
    monkeypatch.setattr(launch, "_health_ok", lambda client, origin: next(answers))
    monkeypatch.setattr(launch.time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(launch.time, "sleep", lambda seconds: sleeps.append(seconds))

    assert launch._wait_for_health(object(), "http://127.0.0.1:8080", timeout=5.0) is True
    assert sleeps == [launch.POLL_INTERVAL_SECONDS]


def test_wait_for_health_times_out_without_sleeping(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(launch, "_health_ok", lambda client, origin: False)
    monkeypatch.setattr(launch.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(launch.time, "sleep", lambda seconds: sleeps.append(seconds))

    assert launch._wait_for_health(object(), "http://127.0.0.1:8080", timeout=0.0) is False
    assert sleeps == []


def test_port_free_delegates_to_up(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, int]] = []

    def fake_port_is_free(host: str, port: int) -> bool:
        calls.append((host, port))
        return False

    monkeypatch.setattr(up, "_port_is_free", fake_port_is_free)

    assert launch._port_free("0.0.0.0", 8123) is False
    assert calls == [("0.0.0.0", 8123)]


@pytest.mark.parametrize(("connect_result", "expected"), [(0, False), (10061, True)])
def test_port_free_uses_up_windows_listener_probe(
    monkeypatch: pytest.MonkeyPatch,
    connect_result: int,
    expected: bool,
) -> None:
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
            return connect_result

    monkeypatch.setattr(ports.os, "name", "nt")
    monkeypatch.setattr(ports.socket, "socket", ProbeSocket)

    assert launch._port_free("127.0.0.1", 8080) is expected


@pytest.mark.parametrize("raw_port", ["not-a-port", "0", "-1", "65536", "999999"])
def test_launch_rejects_invalid_port_before_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_port: str
) -> None:
    def unexpected(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("health/probe/spawn must not run for invalid FP_PORT")

    monkeypatch.setattr(launch, "_health_ok", unexpected)
    monkeypatch.setattr(launch, "_port_free", unexpected)
    monkeypatch.setattr(launch.up, "start_gateway", unexpected)

    with pytest.raises(InitializerError) as excinfo:
        launch.start_or_reuse_gateway(cwd=tmp_path, raw={"FP_PORT": raw_port})

    message = excinfo.value.message
    assert "FP_PORT" in message
    assert "некоррект" in message.lower()
    assert "занят" not in message


@pytest.mark.parametrize(
    ("raw_port", "expected_port"),
    [
        ("", up.DEFAULT_PORT),
        ("1", 1),
        ("65535", 65535),
    ],
)
def test_launch_uses_the_validated_port(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    raw_port: str,
    expected_port: int,
) -> None:
    seen: dict[str, object] = {}
    started: list[dict[str, object]] = []

    def fake_port_free(host: str, port: int) -> bool:
        seen.update(host=host, port=port)
        return True

    def fake_start_gateway(**kwargs: object) -> object:
        started.append(kwargs)
        return object()

    monkeypatch.setattr(launch, "_health_ok", lambda client, origin: False)
    monkeypatch.setattr(launch, "_port_free", fake_port_free)
    monkeypatch.setattr(launch, "_wait_for_health", lambda client, origin, timeout: True)
    monkeypatch.setattr(launch.up, "start_gateway", fake_start_gateway)
    monkeypatch.setattr(launch.up, "log_path", lambda: tmp_path / "gateway.log")
    monkeypatch.setattr(launch.up, "pid_path", lambda: tmp_path / "gateway.pid")

    result = launch.start_or_reuse_gateway(cwd=tmp_path, raw={"FP_PORT": raw_port})

    assert seen == {"host": up.DEFAULT_HOST, "port": expected_port}
    assert result.origin == launch.gateway_origin({"FP_PORT": raw_port})
    assert result.origin == f"http://127.0.0.1:{expected_port}"
    assert result.started
    assert started


@pytest.mark.parametrize("raw_port", ["1", "65535"])
def test_launch_busy_error_uses_the_configured_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_port: str
) -> None:
    monkeypatch.setattr(launch, "_health_ok", lambda client, origin: False)
    monkeypatch.setattr(launch, "_port_free", lambda host, port: False)

    with pytest.raises(InitializerError) as excinfo:
        launch.start_or_reuse_gateway(cwd=tmp_path, raw={"FP_PORT": raw_port})

    assert f"порт {raw_port} " in excinfo.value.message


def test_launch_wraps_start_gateway_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def boom(**kwargs: object) -> object:
        raise up.UpError("не удалось запустить", "проверьте журнал")

    monkeypatch.setattr(launch, "_health_ok", lambda client, origin: False)
    monkeypatch.setattr(launch, "_port_free", lambda host, port: True)
    monkeypatch.setattr(launch.up, "log_path", lambda: tmp_path / "gateway.log")
    monkeypatch.setattr(launch.up, "pid_path", lambda: tmp_path / "gateway.pid")
    monkeypatch.setattr(launch.up, "start_gateway", boom)

    with pytest.raises(InitializerError) as excinfo:
        launch.start_or_reuse_gateway(cwd=tmp_path, raw={})

    assert excinfo.value.message == "не удалось запустить"
    assert excinfo.value.hint == "проверьте журнал"


# --------------------------------------------------------------------------- #
# verify.py (stage 6)
# --------------------------------------------------------------------------- #
def test_verify_wraps_check_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report = _ok_report()
    (tmp_path / ".env").write_text("FP_API_KEYS=" + "a" * 40 + "\n", encoding="utf-8")
    monkeypatch.setattr(verify, "_resolve_key", lambda cwd, raw: "key")
    monkeypatch.setattr(verify, "run_checks", lambda *a, **k: report)
    outcome = verify.verify_gateway(tmp_path, {"FP_API_KEYS": "a" * 40}, "http://127.0.0.1:8080")
    assert outcome.ok
    assert outcome.report is report
    assert outcome.failed_checks() == []


def test_verify_reports_failed_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report = CheckReport(
        "http://127.0.0.1:8080",
        [CheckResult("health", True, "ok"), CheckResult("chat", False, "503")],
    )
    monkeypatch.setattr(verify, "_resolve_key", lambda cwd, raw: "key")
    monkeypatch.setattr(verify, "run_checks", lambda *a, **k: report)
    outcome = verify.verify_gateway(tmp_path, {}, "http://127.0.0.1:8080")
    assert not outcome.ok
    assert outcome.failed_checks() == ["chat"]


def test_verify_non_loopback_http_with_key_refuses_before_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "client-key-0123456789abcdef"
    monkeypatch.setattr(verify, "_resolve_key", lambda cwd, raw: secret)
    monkeypatch.setattr(
        verify,
        "run_checks",
        lambda *a, **k: pytest.fail("network check must not run before the safety gate"),
    )

    with pytest.raises(InitializerError) as excinfo:
        verify.verify_gateway(tmp_path, {}, "http://192.0.2.10:8080")

    message = str(excinfo.value)
    hint = excinfo.value.hint or ""
    assert "--allow-insecure-http" in message
    assert "https://" in hint
    assert "--allow-insecure-http" in hint
    assert secret not in message + hint


def test_verify_non_loopback_http_with_flag_warns_and_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "client-key-0123456789abcdef"
    report = _ok_report()
    seen: dict[str, object] = {}

    def fake_run_checks(origin: str, api_key: str, **kwargs: object) -> CheckReport:
        seen.update(origin=origin, api_key=api_key, kwargs=kwargs)
        return report

    monkeypatch.setattr(verify, "_resolve_key", lambda cwd, raw: secret)
    monkeypatch.setattr(verify, "run_checks", fake_run_checks)

    outcome = verify.verify_gateway(
        tmp_path,
        {},
        "http://192.0.2.10:8080",
        allow_insecure_http=True,
    )

    assert outcome.ok
    assert outcome.report is report
    assert outcome.warning is not None
    assert "--allow-insecure-http" in outcome.warning
    assert secret not in outcome.warning
    assert seen["origin"] == "http://192.0.2.10:8080"
    assert seen["api_key"] == secret


# --------------------------------------------------------------------------- #
# recovery.py
# --------------------------------------------------------------------------- #
def test_detect_installation_summarises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("FP_API_KEYS=" + "a" * 40 + "\n", encoding="utf-8")
    monkeypatch.setattr(
        recovery, "configured_providers", lambda cwd, raw, env_file=None: ["deepseek"]
    )
    monkeypatch.setattr(
        recovery, "client_choices", lambda: [ClientInfo("codex", "Codex", "auto", tmp_path / "c")]
    )
    state = recovery.detect_installation(
        tmp_path,
        {"FP_API_KEYS": "a" * 40, "FP_AUTH_STORE_PATH": str(tmp_path / "t.json")},
        include_network=False,
    )
    assert state.env.has_client_key
    assert state.providers == ["deepseek"]
    lines = "\n".join(state.summary_lines())
    assert "deepseek" in lines


def test_detect_installation_reports_placeholder_admin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text(
        "FP_API_KEYS=" + "a" * 40 + "\nFP_ADMIN_API_KEY=replace-with-a-long-random-admin-key\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        recovery, "configured_providers", lambda cwd, raw, env_file=None: ["deepseek"]
    )
    monkeypatch.setattr(recovery, "client_choices", lambda: [])
    state = recovery.detect_installation(
        tmp_path,
        {
            "FP_API_KEYS": "a" * 40,
            "FP_ADMIN_API_KEY": "replace-with-a-long-random-admin-key",
        },
        include_network=False,
    )
    assert state.env.admin_key_placeholder is True
    assert any("FP_ADMIN_API_KEY" in issue and "заглушк" in issue for issue in state.issues)
    assert "публичная заглушка" in "\n".join(state.summary_lines())


def test_detect_installation_reports_invalid_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        recovery, "configured_providers", lambda cwd, raw, env_file=None: ["deepseek"]
    )
    monkeypatch.setattr(recovery, "client_choices", lambda: [])
    state = recovery.detect_installation(
        tmp_path,
        {"FP_API_KEYS": "a" * 40, "FP_PORT": "abc"},
        include_network=False,
    )
    assert any("FP_PORT" in issue for issue in state.issues)


@pytest.mark.parametrize("blank", ["", "   "])
def test_detect_installation_accepts_blank_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blank: str
) -> None:
    monkeypatch.setattr(
        recovery, "configured_providers", lambda cwd, raw, env_file=None: ["deepseek"]
    )
    monkeypatch.setattr(recovery, "client_choices", lambda: [])
    state = recovery.detect_installation(
        tmp_path,
        {"FP_API_KEYS": "a" * 40, "FP_PORT": blank},
        include_network=False,
    )
    assert not any("FP_PORT" in issue for issue in state.issues)


def test_detect_installation_empty_env_file_keeps_sources_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, object] = {}

    def fake_configured(
        cwd: Path, raw: dict[str, str], env_file: dict[str, str] | None = None
    ) -> list[str]:
        seen["providers_env_file"] = env_file
        return []

    real_inspect = recovery.inspect_env

    def spy_inspect(
        cwd: Path, values: dict[str, str], env_file: dict[str, str] | None = None
    ) -> EnvState:
        seen["inspect_env_file"] = env_file
        return real_inspect(cwd, values, env_file)

    monkeypatch.setattr(recovery, "configured_providers", fake_configured)
    monkeypatch.setattr(recovery, "inspect_env", spy_inspect)
    monkeypatch.setattr(recovery, "client_choices", lambda: [])
    raw = {
        "FP_API_KEYS": "a" * 40,
        "GIGA_AUTH_KEY": "",
        "FP_GIGA_AUTH_KEY": "alias-key",
    }

    state = recovery.detect_installation(
        tmp_path,
        raw,
        include_network=False,
        env_file={},
    )

    # An empty .env is still a separate source, not "no env file": the blank
    # process canonical is authoritative and the populated alias must not
    # resurrect the provider.
    assert seen == {"providers_env_file": {}, "inspect_env_file": {}}
    assert state.env.giga_configured is False


def test_safe_repairs_reports_noop(tmp_path: Path) -> None:
    # No .env -> nothing to tighten.
    done = recovery.safe_repairs(tmp_path, {})
    assert done and "не требуется" in done[0]


def test_safe_repairs_tightens_loose_permissions(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("FP_API_KEYS=" + "a" * 40 + "\n", encoding="utf-8")
    os.chmod(env, 0o666)
    done = recovery.safe_repairs(tmp_path, {})
    # On Windows chmod is limited; accept either the tightened or the warning line.
    assert done
    if (env.stat().st_mode & 0o077) == 0:
        assert any("0600" in item for item in done)


# --------------------------------------------------------------------------- #
# wizard.py (flow)
# --------------------------------------------------------------------------- #
def test_first_time_happy_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=True)
    console, stream = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=False)
    assert wiz.run() == 0
    assert (tmp_path / ".env").is_file()
    output = stream.getvalue()
    assert "Проверка окружения" in output
    assert "Готово" in output


def test_first_time_dry_run_creates_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=True)
    console, stream = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=False, dry_run=True)
    assert wiz.run() == 0
    assert not (tmp_path / ".env").exists()
    assert "[dry-run]" in stream.getvalue()


def test_first_time_dry_run_preflight_skips_write_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=True)
    seen: dict[str, object] = {}

    def fake_preflight(cwd: Path | None = None, **kw: object) -> PreflightReport:
        seen.update(kw)
        return PreflightReport([Finding(OK, "python", "Python 3.12")])

    monkeypatch.setattr(wizard, "run_preflight", fake_preflight)
    console, _ = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=False, dry_run=True)
    assert wiz.run() == 0
    assert seen["probe_writes"] is False
    # `--dry-run` must not create temporary write-probe files.
    assert not list(tmp_path.glob(".fp-write-*"))


def test_first_time_normal_run_probes_writes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=True)
    seen: dict[str, object] = {}

    def fake_preflight(cwd: Path | None = None, **kw: object) -> PreflightReport:
        seen.update(kw)
        return PreflightReport([Finding(OK, "python", "Python 3.12")])

    monkeypatch.setattr(wizard, "run_preflight", fake_preflight)
    console, _ = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=False)
    assert wiz.run() == 0
    assert seen["probe_writes"] is True


def test_first_time_blocks_on_preflight_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        wizard,
        "run_preflight",
        lambda cwd=None, include_network=True, **kwargs: PreflightReport(
            [Finding(ERROR, "python", "слишком старый")]
        ),
    )
    monkeypatch.setattr(
        recovery,
        "detect_installation",
        lambda cwd, raw, include_network=True, env_file=None: _first_run_state(tmp_path),
    )
    console, _ = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=False)
    assert wiz.run() == 1
    assert not (tmp_path / ".env").exists()


def test_first_time_skips_providers_when_noninteractive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=True)
    console, stream = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=False)
    wiz.run()
    assert "вход в браузере пропущен" in stream.getvalue()


def test_repairable_placeholder_uses_structural_marker() -> None:
    assert wizard._is_repairable_placeholder(
        Finding(
            ERROR,
            "settings",
            "Settings validation failed: FP_API_KEYS contains a public placeholder",
            repairable=True,
        )
    )
    # Message text alone is not a contract; unrelated settings errors must
    # stay blocking even if their text happens to mention placeholder.
    assert not wizard._is_repairable_placeholder(
        Finding(ERROR, "settings", "Settings validation failed: public placeholder typo")
    )
    assert not wizard._is_repairable_placeholder(
        Finding(ERROR, "settings", "Settings validation failed: invalid port")
    )


def test_first_time_repairs_placeholder_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=True)
    monkeypatch.setattr(
        wizard,
        "run_preflight",
        lambda cwd=None, **kw: PreflightReport(
            [
                Finding(OK, "python", "Python 3.12"),
                Finding(
                    ERROR,
                    "client-auth",
                    "Client API key #1 is a public placeholder; anyone who knows it "
                    "can authenticate.",
                    repairable=True,
                ),
            ]
        ),
    )
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FP_HOST=127.0.0.1\nFP_API_KEYS=replace-with-a-long-random-key-0123456789\n",
        encoding="utf-8",
    )
    console, stream = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=False)
    assert wiz.run() == 0
    content = env_file.read_text(encoding="utf-8")
    assert "replace-with" not in content
    assert list(tmp_path.glob(".env.bak-*"))
    output = stream.getvalue()
    assert "будет заменён на этапе 2" in output
    assert "ключи в существующем .env исправлены" in output
    if os.name == "posix":
        assert (env_file.stat().st_mode & 0o777) == 0o600


def test_first_time_real_preflight_repairs_placeholder_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A real doctor/preflight settings ERROR must not block stage 2."""
    _patch_happy(monkeypatch, tmp_path, first_run=True, patch_preflight=False)
    (tmp_path / "config").mkdir()
    shutil.copyfile(
        Path(__file__).resolve().parents[1] / "config" / "providers.json",
        tmp_path / "config" / "providers.json",
    )
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FP_HOST=127.0.0.1\n"
        "FP_PORT=18089\n"
        "FP_API_KEYS=replace-with-a-long-random-key-0123456789\n"
        "FP_ADMIN_API_KEY=replace-with-a-long-random-admin-key-0123456789\n",
        encoding="utf-8",
    )

    console, stream = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=False)

    assert wiz.run() == 0
    content = env_file.read_text(encoding="utf-8")
    assert "replace-with" not in content
    assert "replace-with-a-long-random-admin-key" not in content
    assert list(tmp_path.glob(".env.bak-*"))
    output = stream.getvalue()
    assert "будет заменён на этапе 2" in output
    assert "ключи в существующем .env исправлены" in output


@pytest.mark.parametrize("source", ["missing", "example"])
def test_first_time_real_preflight_creates_client_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source: str,
) -> None:
    """Missing/empty .env must reach stage 2 and get a generated key."""
    _patch_happy(monkeypatch, tmp_path, first_run=True, patch_preflight=False)
    monkeypatch.setenv("FP_PORT", "18089")
    (tmp_path / "config").mkdir()
    shutil.copyfile(
        Path(__file__).resolve().parents[1] / "config" / "providers.json",
        tmp_path / "config" / "providers.json",
    )
    if source == "example":
        shutil.copyfile(Path(__file__).resolve().parents[1] / ".env.example", tmp_path / ".env")
    else:
        assert not (tmp_path / ".env").exists()

    console, stream = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=False)

    assert wiz.run() == 0
    env_file = tmp_path / ".env"
    assert env_file.is_file()
    values = read_dotenv(tmp_path)
    client_key = values.get("FP_API_KEYS", "")
    assert len(client_key) >= 16
    assert not client_key.startswith("replace-with")
    assert not client_key.startswith("sk-your-")
    if source == "missing":
        assert not list(tmp_path.glob(".env.bak-*"))
    else:
        assert list(tmp_path.glob(".env.bak-*"))
        # A copied .env.example already exists, so its empty admin key is
        # deliberately left empty by the repair step.
        assert values.get("FP_ADMIN_API_KEY", "") == ""


def test_first_time_invalid_port_blocks_before_env_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=True)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=abc\nFP_API_KEYS=replace-with-a-long-random-key-0123456789\n",
        encoding="utf-8",
    )
    before = env_file.read_bytes()

    console, stream = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=False)

    assert wiz.run() == 1
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))
    output = stream.getvalue()
    assert "FP_PORT" in output
    assert ".env не изменялся" in output


def test_first_time_valid_process_port_overrides_invalid_dotenv_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Stage 1 and stage 2 must agree on the effective (merged) port."""
    _patch_happy(monkeypatch, tmp_path, first_run=True)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=abc\nFP_API_KEYS=replace-with-a-long-random-key-0123456789\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FP_PORT", "18089")

    console, _stream = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=False)

    assert wiz.run() == 0
    values = read_dotenv(tmp_path)
    # Without --force-env the existing file is repaired, not rewritten, but
    # the process-environment port wins at runtime and must not block stage 2.
    assert values["FP_PORT"] == "abc"
    assert not values["FP_API_KEYS"].startswith("replace-with")


def test_first_time_blocks_placeholder_in_process_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=True)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FP_HOST=127.0.0.1\nFP_API_KEYS=" + "real-client-key-0123456789" + "\n",
        encoding="utf-8",
    )
    before = env_file.read_bytes()
    monkeypatch.setenv("FP_API_KEYS", "replace-with-a-long-random-key-0123456789")

    console, stream = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=False)

    assert wiz.run() == 1
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))
    output = stream.getvalue()
    assert "process environment" in output
    assert "unset" in output.lower()
    assert "replace-with" not in output


def test_first_time_eof_in_the_middle_cancels(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=True)
    console, _ = _console()
    rc = wizard.run_setup(cwd=tmp_path, console=console, interactive=True, input_fn=feed())
    assert rc == 130
    assert (tmp_path / ".env").is_file()


def test_first_time_keeps_explicit_anonymous_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=True)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_API_KEYS=\nFP_ALLOW_ANONYMOUS=true\n",
        encoding="utf-8",
    )
    before = env_file.read_bytes()
    console, stream = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=False)
    assert wiz.run() == 0
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))
    assert "Анонимный режим" in stream.getvalue()

    monkeypatch.setattr(
        wizard, "verify_gateway", lambda cwd, raw, origin, **kw: VerifyOutcome(_ok_report())
    )
    console, stream = _console()
    assert wizard.run_check(cwd=tmp_path, console=console) == 0
    assert "Анонимный режим" in stream.getvalue()


def test_stage2_blocks_placeholder_client_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=True)
    (tmp_path / ".env").write_text(
        "FP_API_KEYS=replace-with-a-long-random-key-0123456789\n", encoding="utf-8"
    )
    started: list[object] = []
    monkeypatch.setattr(wizard, "start_or_reuse_gateway", lambda **kwargs: started.append(kwargs))

    from freeproxy.up import EnvPlan

    monkeypatch.setattr(
        wizard,
        "ensure_environment",
        lambda cwd, **kwargs: EnvPlan(
            path=tmp_path / ".env",
            action="existing",
            values={"FP_API_KEYS": "replace-with-a-long-random-key-0123456789"},
            client_key="",
        ),
    )
    console, stream = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=False)
    assert wiz.run() == 1
    assert not started
    assert "клиентского ключа" in stream.getvalue()


def test_yes_skips_provider_prompt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    overview = [
        ("deepseek", "DeepSeek", False, "нет"),
        ("qwen", "Qwen", True, "ок"),
        ("glm", "GLM", True, "ок"),
        ("giga", "GigaChat", False, "нет"),
    ]
    monkeypatch.setattr(recovery, "provider_overview", lambda cwd, raw, env_file=None: overview)
    logins: list[str] = []
    monkeypatch.setattr(providers, "run_auth_login", lambda name: logins.append(name) or 0)

    def _no_prompt(_text: str = "") -> str:
        raise AssertionError("--yes must not prompt")

    console, stream = _console()
    wiz = wizard.Wizard(
        cwd=tmp_path,
        console=console,
        interactive=True,
        assume_yes=True,
        input_fn=_no_prompt,
    )
    assert wiz._stage_providers() is False
    assert logins == []
    assert "Режим --yes" in stream.getvalue()


def test_yes_skips_client_prompt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        clients,
        "client_choices",
        lambda: [ClientInfo("codex", "Codex CLI", "auto", tmp_path / "codex.toml")],
    )
    configured: list[object] = []
    monkeypatch.setattr(
        clients, "configure_client", lambda *args, **kwargs: configured.append(args)
    )

    def _no_prompt(_text: str = "") -> str:
        raise AssertionError("--yes must not prompt")

    console, stream = _console()
    wiz = wizard.Wizard(
        cwd=tmp_path,
        console=console,
        interactive=True,
        assume_yes=True,
        input_fn=_no_prompt,
    )
    assert wiz._stage_clients(dry_run=False) is False
    assert configured == []
    assert "Режим --yes" in stream.getvalue()


def test_confirm_with_yes_uses_safe_defaults(tmp_path: Path) -> None:
    def _no_prompt(_text: str = "") -> str:
        raise AssertionError("--yes must not prompt")

    console, _ = _console()
    wiz = wizard.Wizard(
        cwd=tmp_path,
        console=console,
        interactive=True,
        assume_yes=True,
        input_fn=_no_prompt,
    )
    assert wiz._confirm("Удалить всё?", default=False) is False
    assert wiz._confirm("Продолжить установку?", default=True) is True


def test_recovery_menu_unavailable_noninteractive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=False)
    console, stream = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=False)
    assert wiz.run() == 0
    assert "Найдена существующая установка" in stream.getvalue()


def test_recovery_yes_skips_menu(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=False)

    def _no_prompt(_text: str = "") -> str:
        raise AssertionError("--yes must not prompt")

    console, stream = _console()
    wiz = wizard.Wizard(
        cwd=tmp_path,
        console=console,
        interactive=True,
        assume_yes=True,
        input_fn=_no_prompt,
    )
    assert wiz.run() == 0
    assert "меню восстановления пропущено" in stream.getvalue()


def test_recovery_dry_run_skips_menu(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=False)
    console, stream = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=False, dry_run=True)
    assert wiz.run() == 0
    assert "[dry-run]" in stream.getvalue()


def test_recovery_menu_quit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=False)
    console, _ = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=True, input_fn=feed("8"))
    assert wiz.run() == 0


def test_recovery_menu_check_action(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=False)
    console, stream = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=True, input_fn=feed("1", ""))
    assert wiz.run() == 0
    assert "Итог проверки" in stream.getvalue() or "python" in stream.getvalue()


def test_menu_key_mapping() -> None:
    assert wizard.Wizard._menu_key("1") == "check"
    assert wizard.Wizard._menu_key("diagnostics") == "diagnostics"
    assert wizard.Wizard._menu_key("99") is None


def test_stage_providers_delegates_login(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    overview = [
        ("deepseek", "DeepSeek", False, "нет"),
        ("qwen", "Qwen", True, "ок"),
        ("glm", "GLM", True, "ок"),
        ("giga", "GigaChat", False, "нет"),
    ]
    monkeypatch.setattr(recovery, "provider_overview", lambda cwd, raw, env_file=None: overview)
    calls: list[tuple[str, dict[str, object]]] = []

    def fake_login(name: str, **kwargs: object) -> int:
        calls.append((name, kwargs))
        return 0

    monkeypatch.setattr(providers, "run_auth_login", fake_login)
    console, _ = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=True, input_fn=feed("1"))
    assert wiz._stage_providers() is True
    assert [name for name, _kwargs in calls] == ["deepseek"]
    assert calls[0][1]["store"] == tmp_path / "secrets" / "tokens.json"


def test_stage_providers_handles_failed_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    overview = [("deepseek", "DeepSeek", False, "нет"), ("giga", "GigaChat", False, "нет")]
    monkeypatch.setattr(recovery, "provider_overview", lambda cwd, raw, env_file=None: overview)
    monkeypatch.setattr(providers, "run_auth_login", lambda name, **kwargs: 1)
    console, stream = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=True, input_fn=feed("1"))
    assert wiz._stage_providers() is False
    assert "не удался" in stream.getvalue()


def test_stage_clients_delegates_setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("FP_API_KEYS=" + "a" * 40 + "\n", encoding="utf-8")
    monkeypatch.setattr(
        clients,
        "client_choices",
        lambda: [ClientInfo("codex", "Codex CLI", "auto", tmp_path / "c.toml")],
    )
    monkeypatch.setattr(clients, "is_known_client", lambda name: name == "codex")
    called: list[str] = []
    monkeypatch.setattr(clients, "configure_client", lambda name, **kw: called.append(name) or 0)
    console, _ = _console()
    wiz = wizard.Wizard(
        cwd=tmp_path, console=console, interactive=True, input_fn=feed("codex", "y")
    )
    assert wiz._stage_clients(dry_run=False) is True
    assert called == ["codex"]


def test_stage_clients_forces_update_for_configured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text("FP_API_KEYS=" + "a" * 40 + "\n", encoding="utf-8")
    target = tmp_path / "codex.toml"
    target.write_text("[existing]\n", encoding="utf-8")
    monkeypatch.setattr(
        clients,
        "client_choices",
        lambda: [ClientInfo("codex", "Codex CLI", "auto", target)],
    )
    monkeypatch.setattr(clients, "is_known_client", lambda name: name == "codex")
    calls: list[dict[str, object]] = []

    def fake_configure(name: str, **kwargs: object) -> int:
        calls.append({"name": name, **kwargs})
        return 0

    monkeypatch.setattr(clients, "configure_client", fake_configure)
    console, _ = _console()
    wiz = wizard.Wizard(
        cwd=tmp_path, console=console, interactive=True, input_fn=feed("codex", "y")
    )
    assert wiz._stage_clients(dry_run=False) is True
    assert calls and calls[0]["force"] is True


def test_stage_clients_skips_unknown(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("FP_API_KEYS=" + "a" * 40 + "\n", encoding="utf-8")
    monkeypatch.setattr(clients, "client_choices", lambda: [])
    monkeypatch.setattr(clients, "is_known_client", lambda name: False)
    console, stream = _console()
    wiz = wizard.Wizard(cwd=tmp_path, console=console, interactive=True, input_fn=feed("bogus"))
    assert wiz._stage_clients(dry_run=False) is False
    assert "Неизвестный клиент" in stream.getvalue()


def test_run_setup_ctrl_c_returns_130(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=False)

    def _boom(_prompt: str = "") -> str:
        raise KeyboardInterrupt

    console, _ = _console()
    rc = wizard.run_setup(cwd=tmp_path, console=console, interactive=True, input_fn=_boom)
    assert rc == 130


def test_run_setup_eof_cancels(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_happy(monkeypatch, tmp_path, first_run=False)
    console, _ = _console()
    rc = wizard.run_setup(cwd=tmp_path, console=console, interactive=True, input_fn=feed())
    assert rc == 130


def test_no_secret_leaks_in_output(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    plan = envfile.ensure_environment(tmp_path)
    secret = plan.client_key
    _patch_happy(monkeypatch, tmp_path, first_run=True)
    console, stream = _console()
    wizard.Wizard(cwd=tmp_path, console=console, interactive=False).run()
    assert secret not in stream.getvalue()


# --------------------------------------------------------------------------- #
# stage 6: chat runs only when /readyz is ready
# --------------------------------------------------------------------------- #
def _gateway_transport(
    *,
    readyz_status: int = 200,
    posted: list[httpx.Request] | None = None,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/chat/completions":
            if posted is not None:
                posted.append(request)
            return httpx.Response(
                200,
                json={
                    "model": "auto",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}}],
                },
            )
        responses = {
            "/health": httpx.Response(200, json={"status": "ok"}),
            "/readyz": (
                httpx.Response(
                    200,
                    json={"status": "ready", "providers": {"deepseek": {"ok": True}}},
                )
                if readyz_status == 200
                else httpx.Response(503, json={"status": "not_ready", "providers": {}})
            ),
            "/v1/models": httpx.Response(200, json={"data": [{"id": "auto"}]}),
        }
        response = responses.get(request.url.path)
        return response if response is not None else httpx.Response(404)

    return httpx.MockTransport(handler)


def _spy_verify_gateway(monkeypatch: pytest.MonkeyPatch, captured: dict[str, object]) -> None:
    real_verify = wizard.verify_gateway

    def spy(cwd: Path, raw: dict[str, str], origin: str, **kw: object) -> VerifyOutcome:
        captured.update(kw)
        return real_verify(cwd, raw, origin, **kw)

    monkeypatch.setattr(wizard, "verify_gateway", spy)


def _stage_verify_wizard(
    tmp_path: Path,
    *,
    assume_yes: bool,
    transport: httpx.BaseTransport,
) -> tuple[wizard.Wizard, io.StringIO]:
    console, stream = _console()
    wiz = wizard.Wizard(
        cwd=tmp_path,
        console=console,
        interactive=False,
        assume_yes=assume_yes,
        transport=transport,
    )
    return wiz, stream


def test_stage_verify_yes_skips_chat(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def fake_verify(cwd: Path, raw: dict[str, str], origin: str, **kw: object) -> VerifyOutcome:
        captured.update(kw)
        return VerifyOutcome(_ok_report())

    monkeypatch.setattr(wizard, "verify_gateway", fake_verify)
    console, _ = _console()
    wiz = wizard.Wizard(
        cwd=tmp_path,
        console=console,
        interactive=False,
        assume_yes=True,
    )
    assert wiz._stage_verify() == 0
    assert captured["include_chat"] is False
    assert captured["chat_skip_reason"] == "режим --yes: chat-запрос не отправляется"


def test_stage_verify_readyz_ready_sends_chat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(verify, "_resolve_key", lambda cwd, raw: "test-client-key")
    captured: dict[str, object] = {}
    _spy_verify_gateway(monkeypatch, captured)
    posted: list[httpx.Request] = []
    wiz, stream = _stage_verify_wizard(
        tmp_path,
        assume_yes=False,
        transport=_gateway_transport(readyz_status=200, posted=posted),
    )

    assert wiz._stage_verify() == 0
    assert len(posted) == 1
    assert captured["include_chat"] is True
    assert captured["skip_chat_when_unready"] is True
    assert captured["chat_skip_reason"] == wizard.READYZ_CHAT_SKIP_REASON
    output = stream.getvalue()
    assert "Готово: FreeProxyAPI работает" in output
    assert "SKIP" not in output


def test_stage_verify_readyz_not_ready_skips_chat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(verify, "_resolve_key", lambda cwd, raw: "test-client-key")
    captured: dict[str, object] = {}
    _spy_verify_gateway(monkeypatch, captured)
    posted: list[httpx.Request] = []
    wiz, stream = _stage_verify_wizard(
        tmp_path,
        assume_yes=False,
        transport=_gateway_transport(readyz_status=503, posted=posted),
    )

    assert wiz._stage_verify() == 1
    assert posted == []
    output = stream.getvalue()
    assert "SKIP" in output
    assert "chat" in output
    assert "readyz не готов" in output
    assert "FAIL" in output
    assert "Готово: FreeProxyAPI работает" not in output


def test_stage_verify_does_not_consult_provider_overview_for_chat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Yandex/Arena/demo-only setups are outside the local status list."""

    def _forbidden(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("provider_overview must not gate the chat probe")

    monkeypatch.setattr(recovery, "provider_overview", _forbidden)
    monkeypatch.setattr(verify, "_resolve_key", lambda cwd, raw: "test-client-key")
    posted: list[httpx.Request] = []
    wiz, _stream = _stage_verify_wizard(
        tmp_path,
        assume_yes=False,
        transport=_gateway_transport(readyz_status=200, posted=posted),
    )

    assert wiz._stage_verify() == 0
    assert len(posted) == 1


def test_stage_verify_yes_never_posts_to_chat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Regression for #151: `--yes` must not spend the 90s chat timeout."""
    monkeypatch.setattr(verify, "_resolve_key", lambda cwd, raw: "test-client-key")
    posted: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posted.append(request)
            raise AssertionError("--yes must not send a chat request")
        responses = {
            "/health": httpx.Response(200, json={"status": "ok"}),
            "/readyz": httpx.Response(
                200,
                json={"status": "ready", "providers": {"deepseek": {"ok": True}}},
            ),
            "/v1/models": httpx.Response(200, json={"data": [{"id": "auto"}]}),
        }
        response = responses.get(request.url.path)
        return response if response is not None else httpx.Response(404)

    console, stream = _console()
    wiz = wizard.Wizard(
        cwd=tmp_path,
        console=console,
        interactive=False,
        assume_yes=True,
        transport=httpx.MockTransport(handler),
    )
    assert wiz._stage_verify() == 0
    assert posted == []
    output = stream.getvalue()
    assert "SKIP" in output
    assert "chat" in output
    assert "chat-запрос не отправляется" in output
    assert "Готово: FreeProxyAPI работает" not in output


def test_stage_verify_yes_with_unready_gateway_exits_one_without_post(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#151: fresh install with `--yes` and readyz 503 fails fast, no POST."""
    monkeypatch.setattr(verify, "_resolve_key", lambda cwd, raw: "test-client-key")
    posted: list[httpx.Request] = []
    wiz, stream = _stage_verify_wizard(
        tmp_path,
        assume_yes=True,
        transport=_gateway_transport(readyz_status=503, posted=posted),
    )

    assert wiz._stage_verify() == 1
    assert posted == []
    output = stream.getvalue()
    assert "SKIP" in output
    assert "chat-запрос не отправляется" in output


# --------------------------------------------------------------------------- #
# recovery menu: check/API also gate chat on /readyz
# --------------------------------------------------------------------------- #
def _menu_wizard(
    tmp_path: Path, *, transport: httpx.BaseTransport
) -> tuple[wizard.Wizard, io.StringIO]:
    console, stream = _console()
    wiz = wizard.Wizard(
        cwd=tmp_path,
        console=console,
        interactive=False,
        transport=transport,
    )
    return wiz, stream


def _write_client_key(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("FP_API_KEYS=" + "a" * 40 + "\n", encoding="utf-8")


def test_menu_check_skips_chat_when_readyz_not_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_client_key(tmp_path)
    monkeypatch.setattr(
        wizard,
        "run_preflight",
        lambda cwd=None, **kw: PreflightReport([Finding(OK, "python", "ok")]),
    )
    monkeypatch.setattr(verify, "_resolve_key", lambda cwd, raw: "test-client-key")
    posted: list[httpx.Request] = []
    wiz, stream = _menu_wizard(
        tmp_path, transport=_gateway_transport(readyz_status=503, posted=posted)
    )

    wiz._menu_check()

    assert posted == []
    output = stream.getvalue()
    assert "SKIP" in output
    assert "readyz не готов" in output


def test_menu_check_sends_chat_when_readyz_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_client_key(tmp_path)
    monkeypatch.setattr(
        wizard,
        "run_preflight",
        lambda cwd=None, **kw: PreflightReport([Finding(OK, "python", "ok")]),
    )
    monkeypatch.setattr(verify, "_resolve_key", lambda cwd, raw: "test-client-key")
    posted: list[httpx.Request] = []
    wiz, _stream = _menu_wizard(
        tmp_path, transport=_gateway_transport(readyz_status=200, posted=posted)
    )

    wiz._menu_check()

    assert len(posted) == 1


def test_menu_api_skips_chat_when_readyz_not_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_client_key(tmp_path)
    monkeypatch.setattr(verify, "_resolve_key", lambda cwd, raw: "test-client-key")
    posted: list[httpx.Request] = []
    wiz, stream = _menu_wizard(
        tmp_path, transport=_gateway_transport(readyz_status=503, posted=posted)
    )

    wiz._menu_api()

    assert posted == []
    output = stream.getvalue()
    assert "SKIP" in output
    assert "readyz не готов" in output


def test_menu_api_sends_chat_when_readyz_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_client_key(tmp_path)
    monkeypatch.setattr(verify, "_resolve_key", lambda cwd, raw: "test-client-key")
    posted: list[httpx.Request] = []
    wiz, _stream = _menu_wizard(
        tmp_path, transport=_gateway_transport(readyz_status=200, posted=posted)
    )

    wiz._menu_api()

    assert len(posted) == 1


def test_menu_diagnostics_forwards_allow_insecure_http(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from freeproxy import doctor

    captured: dict[str, object] = {}

    def fake_run_checks(**kwargs: object) -> list[Finding]:
        captured.update(kwargs)
        return []

    monkeypatch.setattr(doctor, "run_checks", fake_run_checks)
    console, _ = _console()
    wiz = wizard.Wizard(
        cwd=tmp_path,
        console=console,
        interactive=False,
        allow_insecure_http=True,
    )
    wiz._menu_diagnostics()
    assert captured["allow_insecure_http"] is True
    assert captured["include_network"] is True


# --------------------------------------------------------------------------- #
# run_check entry point
# --------------------------------------------------------------------------- #
def test_run_check_passes_with_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("FP_API_KEYS=" + "a" * 40 + "\n", encoding="utf-8")
    monkeypatch.setattr(
        wizard,
        "run_preflight",
        lambda cwd=None, **kw: PreflightReport([Finding(OK, "python", "ok")]),
    )
    captured: dict[str, object] = {}

    def fake_verify(cwd: Path, raw: dict[str, str], origin: str, **kw: object) -> VerifyOutcome:
        captured.update(kw)
        return VerifyOutcome(_ok_report())

    monkeypatch.setattr(wizard, "verify_gateway", fake_verify)
    console, stream = _console()
    rc = wizard.run_check(cwd=tmp_path, console=console)
    assert rc == 0
    assert "Проверка пройдена" in stream.getvalue()
    # `--check` must stay read-only: no real chat request unless opted in.
    assert captured["include_chat"] is False
    assert captured["chat_skip_reason"] == "freeproxy-init --check без --chat"


def test_run_check_chat_is_opt_in(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("FP_API_KEYS=" + "a" * 40 + "\n", encoding="utf-8")
    monkeypatch.setattr(
        wizard,
        "run_preflight",
        lambda cwd=None, **kw: PreflightReport([Finding(OK, "python", "ok")]),
    )
    captured: dict[str, object] = {}

    def fake_verify(cwd: Path, raw: dict[str, str], origin: str, **kw: object) -> VerifyOutcome:
        captured.update(kw)
        return VerifyOutcome(_ok_report())

    monkeypatch.setattr(wizard, "verify_gateway", fake_verify)
    console, _ = _console()
    assert wizard.run_check(cwd=tmp_path, console=console, include_chat=True) == 0
    assert captured["include_chat"] is True
    assert captured["chat_skip_reason"] is None
    # An explicit `--chat` is not gated on /readyz.
    assert "skip_chat_when_unready" not in captured


def test_run_check_explicit_chat_ignores_readyz(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_client_key(tmp_path)
    monkeypatch.setattr(
        wizard,
        "run_preflight",
        lambda cwd=None, **kw: PreflightReport([Finding(OK, "python", "ok")]),
    )
    monkeypatch.setattr(verify, "_resolve_key", lambda cwd, raw: "test-client-key")
    posted: list[httpx.Request] = []
    console, _stream = _console()

    rc = wizard.run_check(
        cwd=tmp_path,
        console=console,
        transport=_gateway_transport(readyz_status=503, posted=posted),
        include_chat=True,
    )

    # readyz failed, so the check reports a failure, but the explicit chat ran.
    assert rc == 1
    assert len(posted) == 1


def test_run_check_does_not_probe_writes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("FP_API_KEYS=" + "a" * 40 + "\n", encoding="utf-8")
    seen: dict[str, object] = {}

    def fake_preflight(cwd: Path | None = None, **kw: object) -> PreflightReport:
        seen.update(kw)
        return PreflightReport([Finding(OK, "python", "ok")])

    monkeypatch.setattr(wizard, "run_preflight", fake_preflight)
    monkeypatch.setattr(
        wizard, "verify_gateway", lambda cwd, raw, origin, **kw: VerifyOutcome(_ok_report())
    )
    console, _ = _console()
    assert wizard.run_check(cwd=tmp_path, console=console) == 0
    assert seen["probe_writes"] is False


def test_run_check_without_key_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        wizard,
        "run_preflight",
        lambda cwd=None, **kw: PreflightReport([Finding(OK, "python", "ok")]),
    )
    monkeypatch.setattr(
        wizard,
        "verify_gateway",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("smoke test must be skipped")),
    )
    console, stream = _console()
    rc = wizard.run_check(cwd=tmp_path, console=console)
    assert rc == 1
    output = stream.getvalue()
    assert "Сквозной тест пропущен" in output
    assert "заглушк" in output


def test_run_check_placeholder_key_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "FP_API_KEYS=replace-with-a-long-random-key-0123456789\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        wizard,
        "run_preflight",
        lambda cwd=None, **kw: PreflightReport([Finding(OK, "python", "ok")]),
    )
    monkeypatch.setattr(
        wizard,
        "verify_gateway",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("smoke test must be skipped")),
    )
    console, stream = _console()
    rc = wizard.run_check(cwd=tmp_path, console=console)
    assert rc == 1
    assert "Проверка не пройдена" in stream.getvalue() or "Есть проблемы" in stream.getvalue()


# --------------------------------------------------------------------------- #
# cli.py
# --------------------------------------------------------------------------- #
def test_cli_help_exits_zero() -> None:
    from freeproxy.initializer import cli

    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--help"])
    assert excinfo.value.code == 0


def test_cli_check_delegates(monkeypatch: pytest.MonkeyPatch) -> None:
    from freeproxy.initializer import cli

    captured: dict[str, object] = {}

    def fake_run_check(**kwargs: object) -> int:
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(cli, "run_check", fake_run_check)
    assert cli.main(["--check"]) == 0
    assert captured["include_chat"] is False
    assert captured["allow_insecure_http"] is False


def test_cli_check_forwards_allow_insecure_http(monkeypatch: pytest.MonkeyPatch) -> None:
    from freeproxy.initializer import cli

    captured: dict[str, object] = {}

    def fake_run_check(**kwargs: object) -> int:
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(cli, "run_check", fake_run_check)
    assert cli.main(["--check", "--allow-insecure-http"]) == 0
    assert captured["allow_insecure_http"] is True


def test_cli_run_setup_forwards_allow_insecure_http(monkeypatch: pytest.MonkeyPatch) -> None:
    from freeproxy.initializer import cli

    captured: dict[str, object] = {}

    def fake_run_setup(**kwargs: object) -> int:
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(cli, "run_setup", fake_run_setup)
    assert cli.main(["--yes", "--allow-insecure-http"]) == 0
    assert captured["allow_insecure_http"] is True


def test_cli_check_non_loopback_http_refuses_before_transport(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from freeproxy.initializer import cli

    secret = "client-key-0123456789abcdef"
    (tmp_path / ".env").write_text(
        f"FP_HOST=192.0.2.10\nFP_PORT=8080\nFP_API_KEYS={secret}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        wizard,
        "run_preflight",
        lambda cwd=None, **kw: PreflightReport([Finding(OK, "python", "ok")]),
    )
    monkeypatch.setattr(
        verify,
        "run_checks",
        lambda *a, **k: pytest.fail("network check must not run before the safety gate"),
    )

    rc = cli.main(["--check"], transport=httpx.MockTransport(lambda r: pytest.fail("request sent")))

    assert rc == 1
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "--allow-insecure-http" in output
    assert "https://" in output
    assert secret not in output


def test_cli_check_non_loopback_http_with_flag_warns_and_passes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from freeproxy.initializer import cli

    secret = "client-key-0123456789abcdef"
    (tmp_path / ".env").write_text(
        f"FP_HOST=192.0.2.10\nFP_PORT=8080\nFP_API_KEYS={secret}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        wizard,
        "run_preflight",
        lambda cwd=None, **kw: PreflightReport([Finding(OK, "python", "ok")]),
    )
    called: dict[str, object] = {}

    def fake_run_checks(origin: str, api_key: str, **kwargs: object) -> CheckReport:
        called.update(origin=origin, api_key=api_key, kwargs=kwargs)
        return _ok_report()

    monkeypatch.setattr(verify, "run_checks", fake_run_checks)

    rc = cli.main(["--check", "--allow-insecure-http"])

    assert rc == 0
    assert called["origin"] == "http://192.0.2.10:8080"
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "--allow-insecure-http" in output
    assert "plaintext HTTP" in output
    assert secret not in output


def test_cli_check_chat_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    from freeproxy.initializer import cli

    captured: dict[str, object] = {}

    def fake_run_check(**kwargs: object) -> int:
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(cli, "run_check", fake_run_check)
    assert cli.main(["--check", "--chat"]) == 0
    assert captured["include_chat"] is True


def test_cli_check_chat_wins_over_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    from freeproxy.initializer import cli

    captured: dict[str, object] = {}

    def fake_run_check(**kwargs: object) -> int:
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(cli, "run_check", fake_run_check)
    assert cli.main(["--check", "--chat", "--yes"]) == 0
    assert captured["include_chat"] is True


def test_cli_chat_without_check_is_usage_error() -> None:
    from freeproxy.initializer import cli

    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--chat"])
    assert excinfo.value.code == 2


def test_cli_dry_run_delegates(monkeypatch: pytest.MonkeyPatch) -> None:
    from freeproxy.initializer import cli

    captured: dict[str, object] = {}

    def fake_run_setup(**kwargs: object) -> int:
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(cli, "run_setup", fake_run_setup)
    assert cli.main(["--dry-run"]) == 0
    assert captured["dry_run"] is True


def test_cli_keyboard_interrupt_returns_130(monkeypatch: pytest.MonkeyPatch) -> None:
    from freeproxy.initializer import cli

    def _raise(**kwargs: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "run_setup", _raise)
    assert cli.main([]) == 130


def test_cli_wizard_cancelled_returns_130(monkeypatch: pytest.MonkeyPatch) -> None:
    from freeproxy.initializer import cli

    def _raise(**kwargs: object) -> int:
        raise WizardCancelled()

    monkeypatch.setattr(cli, "run_setup", _raise)
    assert cli.main([]) == 130
