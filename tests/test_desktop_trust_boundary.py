"""Regression guards for the desktop shell's HTTP/native trust boundary."""

from __future__ import annotations

import fnmatch
import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from freeproxy import opencode, opencode_install
from freeproxy.contract import cli, commands, desktop
from freeproxy.sanitize import safe_path

ROOT = Path(__file__).resolve().parents[1]
CLIENT_KEY = "desktop-boundary-test-key-1234567"


@pytest.fixture
def fake_opencode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Use a dummy file, never a real binary or a user's configuration."""
    for key in list(os.environ):
        if key.upper().startswith(("FP_", "GIGA_", "YANDEX_")):
            monkeypatch.delenv(key, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    binary = tmp_path / "private tools" / opencode_install.binary_name()
    binary.parent.mkdir()
    binary.write_bytes(b"not an executable; tests must never run this file")
    binary.chmod(0o700)
    binary = binary.resolve()
    monkeypatch.chdir(home)
    monkeypatch.setenv("FP_HOME", str(home))
    monkeypatch.setenv("FP_STATE_DIR", str(home / "state"))
    monkeypatch.setenv("FP_API_KEYS", CLIENT_KEY)
    monkeypatch.setenv("FREEPROXY_DESKTOP", "1")
    monkeypatch.setattr(
        opencode,
        "resolve_binary",
        lambda: opencode_install.BinaryResolution(str(binary), "manual"),
    )
    return binary


def _run_ctl(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any], str]:
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.count("\n") == 1
    assert CLIENT_KEY not in captured.out
    return code, json.loads(captured.out), captured.out


def _unexpected_probe(_path: str) -> tuple[str | None, str | None]:
    pytest.fail("a read-only status check must not execute a binary")


def test_remote_opencode_status_never_executes_or_exposes_private_path(
    fake_opencode: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(commands, "_probe_opencode_version", _unexpected_probe)
    code, envelope, output = _run_ctl(capsys, "opencode", "status", "--no-probe")
    assert code == 0
    assert envelope["schema_version"] == 1
    assert envelope["ok"] is True
    assert envelope["command"] == "opencode status"
    data = envelope["data"]
    assert data["found"] is True
    assert data["source"] == "manual"
    assert data["binary"] == safe_path(fake_opencode)
    assert data["version"] is None
    assert "binary_path" not in data
    assert str(fake_opencode) not in output
    assert json.dumps(str(fake_opencode))[1:-1] not in output
    assert data["client_key_configured"] is True
    assert data["config"]["exists"] is False
    assert data["plugin"]["exists"] is False


def test_native_opencode_preview_has_exact_path_but_never_probes(
    fake_opencode: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(commands, "_probe_opencode_version", _unexpected_probe)
    code, envelope, _output = _run_ctl(capsys, "opencode", "status", "--no-probe", "--native-path")
    assert code == 0
    assert envelope["ok"] is True
    data = envelope["data"]
    assert data["binary_path"] == str(fake_opencode)
    assert data["version"] is None
    assert data["found"] is True


def test_native_path_switch_cannot_be_combined_with_ordinary_version_probe(
    fake_opencode: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(commands, "_probe_opencode_version", _unexpected_probe)
    code, envelope, output = _run_ctl(capsys, "opencode", "status", "--native-path")
    assert code != 0
    assert envelope["ok"] is False
    assert str(fake_opencode) not in output
    assert json.dumps(str(fake_opencode))[1:-1] not in output
    assert "binary_path" not in envelope.get("data", {})


def test_ordinary_local_opencode_status_still_supports_version_probe(
    fake_opencode: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    probed: list[str] = []

    def version(path: str) -> tuple[str, None]:
        probed.append(path)
        return "1.2.3", None

    monkeypatch.setattr(commands, "_probe_opencode_version", version)
    code, envelope, _output = _run_ctl(capsys, "opencode", "status")
    assert code == 0
    assert envelope["data"]["version"] == "1.2.3"
    assert "binary_path" not in envelope["data"]
    assert probed == [str(fake_opencode)]


def test_approved_clear_path_does_not_probe_an_unapproved_fallback(
    fake_opencode: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    desktop.update_settings({"opencode_path": str(fake_opencode)})
    assert desktop.load_settings()["opencode_path"] == str(fake_opencode)
    monkeypatch.setattr(
        opencode,
        "resolve_binary",
        lambda: opencode_install.BinaryResolution(str(fake_opencode), "path"),
    )
    monkeypatch.setattr(commands, "_probe_opencode_version", _unexpected_probe)
    code, envelope, _output = _run_ctl(capsys, "opencode", "clear-path", "--no-probe")
    assert code == 0
    assert envelope["ok"] is True
    assert desktop.load_settings()["opencode_path"] is None
    assert envelope["data"]["source"] == "path"
    assert envelope["data"]["version"] is None


def test_http_ui_has_no_direct_privileged_desktop_permissions() -> None:
    source = (ROOT / "src-tauri" / "src" / "command_names.rs").read_text(encoding="utf-8")
    match = re.search(r"REMOTE_COMMAND_NAMES\s*:\s*&\[&str\]\s*=\s*&\[(.*?)\];", source, re.S)
    assert match is not None
    remote = set(re.findall(r'"([a-z0-9_]+)"', match.group(1)))
    # Fixed independent denylist: adding a dangerous command to the runtime
    # allowlist must not also silently grant it in the expectations.
    denied = {
        "auth_login_start",
        "auth_login_state",
        "browser_deps_cancel",
        "browser_deps_install_start",
        "browser_download_start",
        "download_cancel",
        "gateway_restart",
        "gateway_start",
        "gateway_status",
        "gateway_stop",
        "open_ui",
        "opencode_clear_path",
        "opencode_configure",
        "opencode_install_start",
        "opencode_launch",
        "opencode_set_path",
        "opencode_status",
        "pick_executable",
        "settings_get",
        "settings_set",
        "show_launcher",
    }
    assert not denied & remote
    # The bundled launcher still needs its local settings command; it must
    # never be granted to the HTTP renderer, which could read the full path.
    assert re.search(r'COMMAND_NAMES\s*:\s*&\[&str\]\s*=\s*&\[.*?"settings_get"', source, re.S)
    ui = (ROOT / "src/freeproxy/static/ui/desktop-opencode.js").read_text(encoding="utf-8")
    assert 'call("settings_get")' not in ui
    assert 'manualApi.manualInput.placeholder = "Путь сохранён в приложении"' in ui
    assert {"request_desktop_action", "remote_gateway_status", "remote_opencode_status"} <= remote
    capability = json.loads(
        (ROOT / "src-tauri" / "capabilities" / "launcher.json").read_text(encoding="utf-8")
    )
    assert capability["local"] is True
    assert "remote" not in capability
    permissions = set(capability["permissions"])
    for command in ("request_desktop_action", "remote_gateway_status", "remote_opencode_status"):
        assert f"allow-{command.replace('_', '-')}" not in permissions
    roles = capability["windows"]
    for label in ("remote", "remote-1", "remote-ui-1", "remote-2"):
        assert not any(fnmatch.fnmatchcase(label, role) for role in roles), label
