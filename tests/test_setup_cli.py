from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from freeproxy.setup import cli
from freeproxy.setup.agents.codex import (
    codex_version_warning,
    detect_codex_version,
    parse_codex_version,
    select_wire_api,
)
from freeproxy.setup.verify import VerifyResult, verify_gateway

from ._platform import assert_private_mode

AGENT_NAMES = ["opencode", "codex", "continue", "cline", "roo", "cursor", "claude"]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home_path = tmp_path / "home"
    home_path.mkdir()
    monkeypatch.setenv("HOME", str(home_path))
    # pathlib.Path.home() reads USERPROFILE on Windows, not HOME. Keep the
    # setup CLI tests isolated from the real account on every platform.
    monkeypatch.setenv("USERPROFILE", str(home_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home_path / ".config"))
    monkeypatch.delenv("FREEPROXY_API_KEY", raising=False)
    monkeypatch.setattr("freeproxy.setup.agents.codex.detect_codex_version", lambda **kwargs: None)
    return home_path


def _opencode_path(home: Path) -> Path:
    return home / ".config" / "opencode" / "opencode.jsonc"


def _jsonc_body(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("//"))


def test_list_shows_all_agents_and_support(capsys: pytest.CaptureFixture[str], home: Path):
    assert cli.main(["--list"]) == 0
    out = capsys.readouterr().out
    positions = [out.index(name) for name in AGENT_NAMES]
    assert positions == sorted(positions)
    assert "auto" in out
    assert "manual" in out
    assert "incompatible" in out


def test_opencode_create_if_absent(home: Path, capsys: pytest.CaptureFixture[str]):
    assert cli.main(["--agent", "opencode", "--no-verify"]) == 0
    path = _opencode_path(home)
    assert path.exists()
    text = path.read_text(encoding="utf-8")
    assert '"baseURL": "http://127.0.0.1:8080/v1"' in text
    assert '"env": [' in text
    assert "FREEPROXY_API_KEY" in text
    config = json.loads(_jsonc_body(text))
    assert config["model"] == "freeproxy/auto"
    models = config["providers"]["freeproxy"]["models"]
    assert set(models) == {
        "auto",
        "fast",
        "coding",
        "reasoning",
        "vision",
        "arena-ai",
    }
    assert models["auto"]["name"] == "Auto (DeepSeek → Qwen → GLM → Arena)"
    assert models["fast"]["name"] == "Fast (DeepSeek → Qwen Plus → GLM Flash → Arena)"
    assert models["coding"]["name"] == "Coding (DeepSeek → Qwen Plus → GLM → Arena)"
    assert models["reasoning"]["name"] == "Reasoning (DeepSeek → Qwen → GLM)"
    assert models["arena-ai"]["name"] == ("Arena AI (opt-in; enable Arena in providers.local.json)")
    assert models["arena-ai"]["modelID"] == "arena-ai"
    assert models["arena-ai"]["capabilities"]["tools"] is False
    assert "created" in capsys.readouterr().out


def test_opencode_existing_refuses_without_backup(home: Path, capsys: pytest.CaptureFixture[str]):
    path = _opencode_path(home)
    path.parent.mkdir(parents=True)
    path.write_text("// user config\n", encoding="utf-8")
    assert cli.main(["--agent", "opencode", "--no-verify"]) == 1
    assert path.read_text(encoding="utf-8") == "// user config\n"
    assert not list(path.parent.glob("*.bak-*"))
    assert "refused" in capsys.readouterr().out


def test_opencode_force_backs_up_and_overwrites(home: Path):
    path = _opencode_path(home)
    path.parent.mkdir(parents=True)
    path.write_text("// old\n", encoding="utf-8")
    assert cli.main(["--agent", "opencode", "--force", "--no-verify"]) == 0
    assert '"baseURL"' in path.read_text(encoding="utf-8")
    backups = list(path.parent.glob("opencode.jsonc.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "// old\n"


def test_opencode_custom_xdg_and_path_override(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    assert cli.main(["--agent", "opencode", "--no-verify"]) == 0
    assert (xdg / "opencode" / "opencode.jsonc").exists()

    custom = tmp_path / "custom" / "opencode.jsonc"
    assert cli.main(["--agent", "opencode", "--path", str(custom), "--no-verify"]) == 0
    assert custom.exists()


def test_codex_create_full_config(tmp_path: Path, home: Path):
    target = tmp_path / "codex.toml"
    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 0
    data = tomllib.loads(target.read_text(encoding="utf-8"))
    provider = data["model_providers"]["freeproxy"]
    assert provider["env_key"] == "FREEPROXY_API_KEY"
    assert provider["wire_api"] == "responses"
    assert provider["base_url"] == "http://127.0.0.1:8080/v1"
    assert data["profiles"]["freeproxy"]["model"] == "coding"


def test_codex_appends_block_to_existing_config(tmp_path: Path, home: Path):
    target = tmp_path / "codex.toml"
    target.write_text('model = "gpt-5"\n', encoding="utf-8")
    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 0
    text = target.read_text(encoding="utf-8")
    assert text.startswith('model = "gpt-5"\n')
    assert text.count("[model_providers.freeproxy]") == 1
    data = tomllib.loads(text)
    assert data["model"] == "gpt-5"
    assert "freeproxy" in data["model_providers"]
    assert list(target.parent.glob("codex.toml.bak-*"))


def test_codex_existing_block_is_noop(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
):
    target = tmp_path / "codex.toml"
    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 0
    original = target.read_text(encoding="utf-8")
    capsys.readouterr()

    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 0
    out = capsys.readouterr().out
    assert target.read_text(encoding="utf-8") == original
    assert "noop" in out
    assert not list(target.parent.glob("codex.toml.bak-*"))


def test_codex_force_rewrites_with_backup(tmp_path: Path, home: Path):
    target = tmp_path / "codex.toml"
    target.write_text('[model_providers.freeproxy]\ncustom = "keep-me"\n', encoding="utf-8")
    assert cli.main(["--agent", "codex", "--path", str(target), "--force", "--no-verify"]) == 0
    text = target.read_text(encoding="utf-8")
    assert "keep-me" not in text
    assert "wire_api" in text
    assert list(target.parent.glob("codex.toml.bak-*"))


def test_codex_force_without_block_preserves_existing(tmp_path: Path, home: Path):
    target = tmp_path / "codex.toml"
    target.write_text('model = "gpt-5"\n', encoding="utf-8")
    assert cli.main(["--agent", "codex", "--path", str(target), "--force", "--no-verify"]) == 0
    text = target.read_text(encoding="utf-8")
    assert text.startswith('model = "gpt-5"\n')
    assert "[model_providers.freeproxy]" in text


def test_codex_invalid_toml_refuses(tmp_path: Path, home: Path):
    target = tmp_path / "codex.toml"
    target.write_text("this is not = toml [\n", encoding="utf-8")
    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 1
    assert target.read_text(encoding="utf-8") == "this is not = toml [\n"


def test_continue_create_and_refuse(home: Path, capsys: pytest.CaptureFixture[str]):
    path = home / ".continue" / "config.yaml"
    assert cli.main(["--agent", "continue", "--no-verify"]) == 0
    text = path.read_text(encoding="utf-8")
    assert "provider: openai" in text
    assert "model: auto" in text
    assert "apiBase: http://127.0.0.1:8080/v1" in text
    assert "apiKey: ${{ secrets.FREEPROXY_API_KEY }}" in text

    path.write_text("existing: true\n", encoding="utf-8")
    assert cli.main(["--agent", "continue", "--no-verify"]) == 1
    assert path.read_text(encoding="utf-8") == "existing: true\n"
    assert "refused" in capsys.readouterr().out


@pytest.mark.parametrize("agent", ["cline", "roo", "cursor", "claude"])
def test_print_only_agents_never_write(agent: str, home: Path, capsys: pytest.CaptureFixture[str]):
    before = sorted(p for p in home.rglob("*"))
    assert cli.main(["--agent", agent, "--no-verify"]) == 0
    out = capsys.readouterr().out
    assert "http://127.0.0.1:8080/v1" in out
    assert sorted(p for p in home.rglob("*")) == before
    assert not (home / ".codex").exists()
    assert not (home / ".continue").exists()


def test_dry_run_writes_nothing(home: Path, capsys: pytest.CaptureFixture[str]):
    assert cli.main(["--agent", "all", "--dry-run", "--no-verify"]) == 0
    out = capsys.readouterr().out
    assert "would-create" in out
    assert not (home / ".config").exists()
    assert not (home / ".codex").exists()
    assert not (home / ".continue").exists()


def test_print_writes_nothing(home: Path, capsys: pytest.CaptureFixture[str]):
    assert cli.main(["--agent", "opencode", "--print", "--no-verify"]) == 0
    out = capsys.readouterr().out
    assert '"baseURL": "http://127.0.0.1:8080/v1"' in out
    assert not _opencode_path(home).exists()
    assert "action: printed" in out


def test_key_never_appears_in_files_or_output(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    secret = "secret-test-value"
    monkeypatch.setenv("FREEPROXY_API_KEY", secret)
    monkeypatch.setattr(
        cli,
        "verify_gateway",
        lambda *args, **kwargs: VerifyResult(ok=True, skipped=False, message="ok"),
    )
    assert cli.main(["--agent", "all", "--yes"]) == 0
    output = capsys.readouterr()
    assert secret not in output.out
    assert secret not in output.err
    for path in home.rglob("*"):
        if path.is_file():
            assert secret not in path.read_text(encoding="utf-8")


def test_unreachable_gateway_warns_but_still_writes(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("FREEPROXY_API_KEY", "test-key")
    monkeypatch.setattr(
        cli,
        "verify_gateway",
        lambda *args, **kwargs: VerifyResult(
            ok=False, skipped=False, message="gateway unreachable"
        ),
    )
    assert cli.main(["--agent", "opencode"]) == 0
    out = capsys.readouterr().out
    assert "warning: gateway verification failed" in out
    assert _opencode_path(home).exists()


def test_no_verify_skips_verification(home: Path, monkeypatch: pytest.MonkeyPatch):
    def explode(*args, **kwargs):
        raise AssertionError("verification must not run")

    monkeypatch.setattr(cli, "verify_gateway", explode)
    assert cli.main(["--agent", "cursor", "--no-verify"]) == 0


def test_verify_models_ok(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FP_TEST_KEY", "value-not-printed")
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization", "")
        return httpx.Response(200, json={"data": [{"id": "auto"}]})

    result = verify_gateway(
        "http://gw.test/v1", "FP_TEST_KEY", transport=httpx.MockTransport(handler)
    )
    assert result.ok
    assert result.checked
    assert "1 models" in result.message
    assert seen == {
        "url": "http://gw.test/v1/models",
        "auth": "Bearer value-not-printed",
    }


def test_verify_unreachable(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FP_TEST_KEY", "value")

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    result = verify_gateway(
        "http://gw.test/v1", "FP_TEST_KEY", transport=httpx.MockTransport(handler)
    )
    assert not result.ok
    assert result.checked
    assert "unreachable" in result.message


def test_verify_rejected_key_mentions_env_only(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FP_TEST_KEY", "value")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(401)
        return httpx.Response(200, json={"status": "ok"})

    result = verify_gateway(
        "http://gw.test/v1", "FP_TEST_KEY", transport=httpx.MockTransport(handler)
    )
    assert not result.ok
    assert "401" in result.message
    assert "FP_TEST_KEY" in result.message
    assert "value" not in result.message


def test_verify_without_key_is_skipped(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("FP_TEST_KEY", raising=False)
    result = verify_gateway("http://gw.test/v1", "FP_TEST_KEY")
    assert result.skipped
    assert not result.checked
    assert "FP_TEST_KEY" in result.message


def _parse_toml(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _codex_path(home: Path) -> Path:
    return home / ".codex" / "config.toml"


def _continue_path(home: Path) -> Path:
    return home / ".continue" / "config.yaml"


def test_codex_appends_only_missing_provider_block(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
):
    target = tmp_path / "config.toml"
    target.write_text('[profiles.freeproxy]\nmodel = "x"\n', encoding="utf-8")
    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 0
    text = target.read_text(encoding="utf-8")
    assert text.count("[model_providers.freeproxy]") == 1
    assert text.count("[profiles.freeproxy]") == 1
    data = _parse_toml(target)
    assert data["profiles"]["freeproxy"]["model"] == "x"
    assert data["model_providers"]["freeproxy"]["env_key"] == "FREEPROXY_API_KEY"
    note = capsys.readouterr().out
    assert "appended [model_providers.freeproxy]" in note
    assert "existing [profiles.freeproxy] left untouched" in note
    assert list(target.parent.glob("config.toml.bak-*"))


def test_codex_appends_only_missing_profile_block(tmp_path: Path, home: Path):
    target = tmp_path / "config.toml"
    target.write_text(
        '[model_providers.freeproxy]\nbase_url = "http://custom.test/v1"\n',
        encoding="utf-8",
    )
    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 0
    text = target.read_text(encoding="utf-8")
    assert text.count("[model_providers.freeproxy]") == 1
    assert text.count("[profiles.freeproxy]") == 1
    data = _parse_toml(target)
    assert data["model_providers"]["freeproxy"]["base_url"] == "http://custom.test/v1"
    assert data["profiles"]["freeproxy"]["model_provider"] == "freeproxy"


def test_codex_both_present_reports_noop(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
):
    target = tmp_path / "config.toml"
    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 0
    original = target.read_text(encoding="utf-8")
    capsys.readouterr()

    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 0
    out = capsys.readouterr().out
    assert target.read_text(encoding="utf-8") == original
    assert "already exist" in out
    assert not list(target.parent.glob("config.toml.bak-*"))


def test_codex_invalid_toml_refuses_even_with_force(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
):
    target = tmp_path / "config.toml"
    target.write_text("this is not = toml [\n", encoding="utf-8")
    assert cli.main(["--agent", "codex", "--path", str(target), "--force", "--no-verify"]) == 1
    assert target.read_text(encoding="utf-8") == "this is not = toml [\n"
    assert not list(target.parent.glob("config.toml.bak-*"))
    assert "not valid TOML" in capsys.readouterr().out


def test_codex_invalid_merged_toml_aborts_without_writing(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
):
    target = tmp_path / "config.toml"
    original = 'profiles = { other = "x" }\n'
    target.write_text(original, encoding="utf-8")
    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 1
    assert target.read_text(encoding="utf-8") == original
    assert not list(target.parent.glob("config.toml.bak-*"))
    out = capsys.readouterr().out
    assert "merged config would be invalid TOML" in out


def test_codex_force_refuses_inline_definition(tmp_path: Path, home: Path):
    target = tmp_path / "config.toml"
    original = (
        'model_providers = { freeproxy = { name = "x" } }\n'
        '[profiles.freeproxy]\nmodel = "coding"\nmodel_provider = "freeproxy"\n'
    )
    target.write_text(original, encoding="utf-8")
    assert cli.main(["--agent", "codex", "--path", str(target), "--force", "--no-verify"]) == 1
    assert target.read_text(encoding="utf-8") == original
    assert not list(target.parent.glob("config.toml.bak-*"))


def test_codex_dotted_keys_are_detected_as_noop(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
):
    target = tmp_path / "config.toml"
    original = (
        'model_providers.freeproxy.name = "FreeProxyAPI"\n'
        'model_providers.freeproxy.base_url = "http://127.0.0.1:8080/v1"\n'
        'model_providers.freeproxy.env_key = "FREEPROXY_API_KEY"\n'
        'model_providers.freeproxy.wire_api = "responses"\n'
        '[profiles.freeproxy]\nmodel = "coding"\nmodel_provider = "freeproxy"\n'
    )
    target.write_text(original, encoding="utf-8")
    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 0
    text = target.read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert text == original
    assert "[model_providers.freeproxy]" not in text
    assert "# >>> freeproxy-setup" not in text
    assert "action: noop" in out
    assert "already exist" in out
    assert not list(target.parent.glob("config.toml.bak-*"))


def test_codex_new_file_creates_no_backup(tmp_path: Path, home: Path):
    target = tmp_path / "config.toml"
    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 0
    assert target.exists()
    assert (
        tomllib.loads(target.read_text(encoding="utf-8"))["profiles"]["freeproxy"]["model"]
        == "coding"
    )
    assert not list(tmp_path.glob("*.bak-*"))


def test_codex_appends_to_crlf_file_without_trailing_newline(tmp_path: Path, home: Path):
    target = tmp_path / "config.toml"
    target.write_bytes(b'model = "gpt-5"\r\nmodel_provider = "custom"')
    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 0
    data = tomllib.loads(target.read_text(encoding="utf-8"))
    assert data["model"] == "gpt-5"
    assert data["model_provider"] == "custom"
    assert data["model_providers"]["freeproxy"]["env_key"] == "FREEPROXY_API_KEY"
    assert data["profiles"]["freeproxy"]["model_provider"] == "freeproxy"


def test_codex_force_refuses_table_with_multiline_array(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
):
    target = tmp_path / "config.toml"
    original = (
        b"[model_providers.freeproxy]\n"
        b'matrix = [\n  ["a","b"],\n]\n'
        b'[profiles.freeproxy]\nmodel = "coding"\nmodel_provider = "freeproxy"\n'
    )
    target.write_bytes(original)
    assert cli.main(["--agent", "codex", "--path", str(target), "--force", "--no-verify"]) == 1
    assert target.read_bytes() == original
    assert not list(target.parent.glob("config.toml.bak-*"))
    out = capsys.readouterr().out
    assert "merged config would be invalid TOML" in out
    assert "was not changed" in out


@pytest.mark.parametrize(
    ("agent", "make_path"),
    [
        ("opencode", _opencode_path),
        ("continue", _continue_path),
    ],
)
def test_dry_run_existing_file_reports_refusal(
    agent: str,
    make_path,
    home: Path,
    capsys: pytest.CaptureFixture[str],
):
    path = make_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("user config\n", encoding="utf-8")
    assert cli.main(["--agent", agent, "--dry-run", "--no-verify"]) == 0
    out = capsys.readouterr().out
    assert "would-refuse" in out
    assert "use --force" in out
    assert path.read_text(encoding="utf-8") == "user config\n"
    assert not list(path.parent.glob("*.bak-*"))


def test_dry_run_codex_append_shows_exact_block(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
):
    target = tmp_path / "config.toml"
    target.write_text('model = "gpt-5"\n', encoding="utf-8")
    assert cli.main(["--agent", "codex", "--path", str(target), "--dry-run", "--no-verify"]) == 0
    out = capsys.readouterr().out
    assert "would-update" in out
    assert "[model_providers.freeproxy]" in out
    assert 'env_key = "FREEPROXY_API_KEY"' in out
    assert "[profiles.freeproxy]" in out
    assert target.read_text(encoding="utf-8") == 'model = "gpt-5"\n'
    assert not list(target.parent.glob("config.toml.bak-*"))


def test_codex_print_noop_prints_resulting_config(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
):
    target = tmp_path / "config.toml"
    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 0
    original = target.read_text(encoding="utf-8")
    capsys.readouterr()

    assert cli.main(["--agent", "codex", "--path", str(target), "--print", "--no-verify"]) == 0
    out = capsys.readouterr().out
    assert "action: printed" in out
    assert "[model_providers.freeproxy]" in out
    assert "[profiles.freeproxy]" in out
    assert target.read_text(encoding="utf-8") == original


def test_backup_filename_and_mode_preserved(home: Path):
    path = _opencode_path(home)
    path.parent.mkdir(parents=True)
    path.write_text("// old\n", encoding="utf-8")
    path.chmod(0o600)
    assert cli.main(["--agent", "opencode", "--force", "--no-verify"]) == 0
    backups = list(path.parent.glob("opencode.jsonc.bak-*"))
    assert len(backups) == 1
    assert re.fullmatch(r"opencode\.jsonc\.bak-\d{8}-\d{6}", backups[0].name)
    assert backups[0].read_text(encoding="utf-8") == "// old\n"
    assert_private_mode(backups[0])
    assert_private_mode(path)


def test_custom_base_url_and_api_key_env(tmp_path: Path, home: Path):
    opencode = tmp_path / "opencode.jsonc"
    codex = tmp_path / "config.toml"
    continue_ = tmp_path / "config.yaml"
    common = [
        "--base-url",
        "http://127.0.0.1:9099/v1",
        "--api-key-env",
        "MY_PROXY_KEY",
        "--no-verify",
    ]
    assert cli.main(["--agent", "opencode", "--path", str(opencode), *common]) == 0
    assert cli.main(["--agent", "codex", "--path", str(codex), *common]) == 0
    assert cli.main(["--agent", "continue", "--path", str(continue_), *common]) == 0

    opencode_text = opencode.read_text(encoding="utf-8")
    assert "http://127.0.0.1:9099/v1" in opencode_text
    assert "MY_PROXY_KEY" in opencode_text

    provider = _parse_toml(codex)["model_providers"]["freeproxy"]
    assert provider["base_url"] == "http://127.0.0.1:9099/v1"
    assert provider["env_key"] == "MY_PROXY_KEY"

    continue_text = continue_.read_text(encoding="utf-8")
    assert "apiBase: http://127.0.0.1:9099/v1" in continue_text
    assert "${{ secrets.MY_PROXY_KEY }}" in continue_text


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("http://127.0.0.1:9099", "http://127.0.0.1:9099/v1"),
        ("http://127.0.0.1:9099/", "http://127.0.0.1:9099/v1"),
        ("http://127.0.0.1:9099/v1", "http://127.0.0.1:9099/v1"),
        ("http://127.0.0.1:9099/v1/", "http://127.0.0.1:9099/v1"),
        ("https://gw.example", "https://gw.example/v1"),
    ],
)
def test_base_url_is_normalised(value: str, expected: str):
    args = cli.build_parser().parse_args(["--agent", "opencode", "--base-url", value])
    assert args.base_url == expected


def test_default_base_url_goes_through_normaliser():
    args = cli.build_parser().parse_args(["--agent", "opencode"])
    assert args.base_url == cli.DEFAULT_BASE_URL


def test_base_url_without_v1_is_written_with_v1(tmp_path: Path, home: Path):
    target = tmp_path / "opencode.jsonc"
    argv = [
        "--agent",
        "opencode",
        "--path",
        str(target),
        "--base-url",
        "http://127.0.0.1:9099",
        "--no-verify",
    ]
    assert cli.main(argv) == 0
    assert '"baseURL": "http://127.0.0.1:9099/v1"' in target.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "value",
    [
        "ftp://127.0.0.1:9099/v1",
        "http://user:pass@127.0.0.1:9099/v1",
        "http://127.0.0.1:9099/v1?x=1",
        "http://127.0.0.1:9099/v1#frag",
        "http://127.0.0.1:9099/other",
        "127.0.0.1:9099",
    ],
)
def test_invalid_base_url_exits_2_without_writing(
    value: str, tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
):
    target = tmp_path / "opencode.jsonc"
    argv = [
        "--agent",
        "opencode",
        "--path",
        str(target),
        "--base-url",
        value,
        "--no-verify",
    ]
    with pytest.raises(SystemExit) as excinfo:
        cli.main(argv)
    assert excinfo.value.code == 2
    capsys.readouterr()
    assert not target.exists()
    assert not list(tmp_path.glob("*.bak-*"))


def test_invalid_base_url_leaves_existing_file_unchanged(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
):
    target = tmp_path / "opencode.jsonc"
    sentinel = b"// user config sentinel\n"
    target.write_bytes(sentinel)
    argv = [
        "--agent",
        "opencode",
        "--path",
        str(target),
        "--base-url",
        "http://127.0.0.1:9099/other",
        "--no-verify",
    ]
    with pytest.raises(SystemExit) as excinfo:
        cli.main(argv)
    assert excinfo.value.code == 2
    capsys.readouterr()
    assert target.read_bytes() == sentinel
    assert not list(tmp_path.glob("*.bak-*"))


def test_base_url_credentials_are_not_echoed(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
):
    target = tmp_path / "opencode.jsonc"
    argv = [
        "--agent",
        "opencode",
        "--path",
        str(target),
        "--base-url",
        "http://user:pass@127.0.0.1:9099/v1",
        "--no-verify",
    ]
    with pytest.raises(SystemExit) as excinfo:
        cli.main(argv)
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert "credentials" in captured.err
    assert "user:pass@127.0.0.1" not in captured.out + captured.err
    assert not target.exists()


@pytest.mark.parametrize(
    "value", ["1BAD", "BAD-NAME", "BAD NAME", "BAD.NAME", "", "sk-test-not-a-real-key"]
)
def test_invalid_api_key_env_exits_2_without_writing(
    value: str, tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
):
    target = tmp_path / "opencode.jsonc"
    argv = [
        "--agent",
        "opencode",
        "--path",
        str(target),
        "--api-key-env",
        value,
        "--no-verify",
    ]
    with pytest.raises(SystemExit) as excinfo:
        cli.main(argv)
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert "invalid environment variable name" in captured.err
    if value:
        assert value not in captured.err
    assert not target.exists()


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--agent", "cline", "--path", "x"],
        ["--agent", "opencode", "--agent", "codex", "--path", "x"],
    ],
)
def test_bad_usage_exits_2(argv: list[str], capsys: pytest.CaptureFixture[str]):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(argv)
    assert excinfo.value.code == 2
    capsys.readouterr()


def test_continue_force_overwrite_creates_backup(home: Path):
    path = _continue_path(home)
    path.parent.mkdir(parents=True)
    path.write_text("existing: true\n", encoding="utf-8")
    assert cli.main(["--agent", "continue", "--force", "--no-verify"]) == 0
    backups = list(path.parent.glob("config.yaml.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "existing: true\n"
    assert "apiBase:" in path.read_text(encoding="utf-8")


def test_yes_skips_confirmation(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True))

    def fail_input(*args, **kwargs):
        raise AssertionError("--yes must not prompt")

    monkeypatch.setattr("builtins.input", fail_input)
    assert cli.main(["--agent", "opencode", "--yes", "--no-verify"]) == 0
    assert _opencode_path(home).exists()
    capsys.readouterr()


def test_interactive_no_cancels_without_writing(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda *args, **kwargs: "n")
    assert cli.main(["--agent", "opencode", "--no-verify"]) == 0
    assert "Cancelled." in capsys.readouterr().out
    assert not _opencode_path(home).exists()


def test_existing_secret_value_is_never_echoed(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
):
    secret = "sk-existing-secret-value"
    target = tmp_path / "config.toml"
    target.write_text(f'[model_providers.freeproxy]\napi_key = "{secret}"\n', encoding="utf-8")
    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 0
    output = capsys.readouterr()
    assert secret not in output.out
    assert secret not in output.err
    assert "extra keys: api_key" in output.out
    assert _parse_toml(target)["profiles"]["freeproxy"]["model"] == "coding"


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("codex-cli 0.80.0\n", (0, 80, 0)),
        ("codex-cli 0.172.0", (0, 172, 0)),
        ("warning\ncodex-cli 0.83.2\n", (0, 83, 2)),
        ("codex-cli 1.2.3 extra", (1, 2, 3)),
        ("something else", None),
        ("codex-cli 0.80", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_codex_version(output, expected):
    assert parse_codex_version(output) == expected


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ((0, 80, 0), "chat"),
        ((0, 80, 9), "chat"),
        ((0, 81, 0), "responses"),
        ((0, 83, 2), "responses"),
        ((0, 84, 0), "responses"),
        ((0, 172, 0), "responses"),
        ((1, 0, 0), "responses"),
        (None, "responses"),
    ],
)
def test_select_wire_api(version, expected):
    assert select_wire_api(version) == expected


@pytest.mark.parametrize(
    ("version", "warns"),
    [
        ((0, 80, 0), True),
        ((0, 80, 9), True),
        ((0, 81, 0), False),
        ((0, 83, 2), False),
        ((0, 84, 0), False),
        ((0, 172, 0), False),
        ((1, 0, 0), False),
        (None, False),
    ],
)
def test_codex_version_warning_classification(version, warns):
    warning = codex_version_warning(version)
    if not warns:
        assert warning is None
        return
    assert warning is not None
    assert "predates the Responses API" in warning
    assert 'wire_api = "chat"' in warning


_CODEX_MODULE = "freeproxy.setup.agents.codex"


def _fake_which(executable: str | None):
    return lambda *args, **kwargs: executable


def _decode_error() -> UnicodeDecodeError:
    return UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")


def _timeout_error() -> subprocess.TimeoutExpired:
    return subprocess.TimeoutExpired(cmd="codex", timeout=2)


def test_detect_codex_version_none_without_binary(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(f"{_CODEX_MODULE}.shutil.which", _fake_which(None))
    monkeypatch.setattr(
        f"{_CODEX_MODULE}.subprocess.run",
        lambda *args, **kwargs: pytest.fail("subprocess.run must not be called"),
    )
    assert detect_codex_version() is None


def test_detect_codex_version_none_on_nonzero_exit(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(f"{_CODEX_MODULE}.shutil.which", _fake_which("/usr/bin/codex"))
    monkeypatch.setattr(
        f"{_CODEX_MODULE}.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=2, stdout="codex-cli 0.80.0\n", stderr=""
        ),
    )
    assert detect_codex_version() is None


@pytest.mark.parametrize(
    "error_factory",
    [_timeout_error, lambda: OSError("probe failed"), _decode_error],
    ids=["timeout", "oserror", "unicode-decode"],
)
def test_detect_codex_version_none_when_probe_raises(
    monkeypatch: pytest.MonkeyPatch, error_factory
):
    monkeypatch.setattr(f"{_CODEX_MODULE}.shutil.which", _fake_which("/usr/bin/codex"))

    def fake_run(*args, **kwargs):
        raise error_factory()

    monkeypatch.setattr(f"{_CODEX_MODULE}.subprocess.run", fake_run)
    assert detect_codex_version() is None


def test_detect_codex_version_none_when_runner_raises(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(f"{_CODEX_MODULE}.shutil.which", _fake_which("/usr/bin/codex"))

    def runner(executable: str) -> str | None:
        raise _decode_error()

    assert detect_codex_version(runner=runner) is None


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ("codex-cli 0.80.0\n", (0, 80, 0)),
        ("codex-cli 0.172.0\n", (0, 172, 0)),
    ],
)
def test_detect_codex_version_parses_cli_output(
    monkeypatch: pytest.MonkeyPatch, stdout: str, expected: tuple[int, int, int]
):
    monkeypatch.setattr(f"{_CODEX_MODULE}.shutil.which", _fake_which("/usr/bin/codex"))
    monkeypatch.setenv("FP_API_KEYS", "must-not-leak")
    monkeypatch.setenv("SECRET_TOKEN", "must-not-leak")
    monkeypatch.setenv("TEMP", "C:\\Temp")
    monkeypatch.setenv("APPDATA", "C:\\AppData")
    calls: list[tuple[list[str], dict]] = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(f"{_CODEX_MODULE}.subprocess.run", fake_run)
    assert detect_codex_version() == expected
    assert calls[0][0] == ["/usr/bin/codex", "--version"]
    assert calls[0][1]["timeout"] == 2
    assert calls[0][1]["text"] is True
    probe_env = calls[0][1]["env"]
    assert "FP_API_KEYS" not in probe_env
    assert "SECRET_TOKEN" not in probe_env
    assert "PATH" in probe_env
    assert probe_env["TEMP"] == "C:\\Temp"
    assert probe_env["APPDATA"] == "C:\\AppData"


def test_codex_cli_uses_responses_for_modern_version(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setattr(
        "freeproxy.setup.agents.codex.detect_codex_version", lambda **kwargs: (0, 172, 0)
    )
    target = tmp_path / "config.toml"
    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 0
    out = capsys.readouterr().out
    assert "warning:" not in out
    data = tomllib.loads(target.read_text(encoding="utf-8"))
    assert data["model_providers"]["freeproxy"]["wire_api"] == "responses"


def test_codex_cli_falls_back_to_chat_for_legacy_version(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setattr(
        "freeproxy.setup.agents.codex.detect_codex_version", lambda **kwargs: (0, 80, 0)
    )
    target = tmp_path / "config.toml"
    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 0
    out = capsys.readouterr().out
    assert "warning: Codex CLI 0.80.0 predates the Responses API" in out
    data = tomllib.loads(target.read_text(encoding="utf-8"))
    assert data["model_providers"]["freeproxy"]["wire_api"] == "chat"


def test_codex_cli_silent_for_modern_version(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setattr(
        "freeproxy.setup.agents.codex.detect_codex_version", lambda **kwargs: (0, 84, 0)
    )
    target = tmp_path / "config.toml"
    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 0
    assert "warning:" not in capsys.readouterr().out


def test_codex_generated_config_has_version_header(tmp_path: Path, home: Path):
    target = tmp_path / "config.toml"
    assert cli.main(["--agent", "codex", "--path", str(target), "--no-verify"]) == 0
    text = target.read_text(encoding="utf-8")
    assert 'wire_api = "responses"' in text
    assert "OpenAI Responses API" in text
    assert "/v1/responses" in text
