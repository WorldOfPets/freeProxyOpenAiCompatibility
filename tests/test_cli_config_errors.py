"""CLI configuration mistakes must fail with one clean error, not a traceback.

The four commands below load configuration from different places: ``Settings``
for the gateway and OpenCode launcher, raw ``FP_HOST``/``FP_PORT`` for the
status-based check and the verification CLI. A bad value must be reported the
same way at every boundary, including the ``--json`` shape.
"""

from __future__ import annotations

import json
import os

import pytest
from pydantic import ValidationError

from freeproxy import check, opencode
from freeproxy import main as main_module
from freeproxy.config import Settings
from freeproxy.verification import cli as verify_cli

KEY = "client-key-0123456789abcdef"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("FP_", "GIGA_")):
            monkeypatch.delenv(name, raising=False)


def _exit_code(exc: SystemExit) -> int:
    """Return the process exit code; a message string exits 1."""
    if exc.code is None:
        return 0
    return exc.code if isinstance(exc.code, int) else 1


# --- Settings validation ----------------------------------------------------


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1:8080",
        "[::1]:8000",
        "::1:8080/health",
        "[",
        "::1]",
        "[not-an-ip]",
        "[127.0.0.1]",
        "http://127.0.0.1",
    ],
)
def test_settings_reject_host_with_port_or_bad_brackets(host: str) -> None:
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None, api_keys=KEY, host=host)

    message = str(excinfo.value)
    assert "FP_HOST" in message
    assert host in message


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "localhost", "0.0.0.0", "*", "::", "::1", "[::1]", "fe80::1", "fe80::1%eth0"],
)
def test_settings_accept_hostnames_and_ipv6_literals(host: str) -> None:
    settings = Settings(_env_file=None, api_keys=KEY, host=host)
    assert settings.host == host


@pytest.mark.parametrize("port", ["abc", "0", "65536", "-1", "12x"])
def test_settings_reject_non_numeric_or_out_of_range_port(port: str) -> None:
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None, api_keys=KEY, port=port)

    message = str(excinfo.value)
    assert "FP_PORT" in message
    assert port in message


def test_settings_reject_digit_only_port_past_int_digit_limit() -> None:
    """A huge digit-only FP_PORT must name FP_PORT, not int()'s digit limit."""
    port = "9" * 5000

    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None, api_keys=KEY, port=port)

    message = str(excinfo.value)
    assert "FP_PORT" in message
    assert port in message
    assert "Exceeds the limit" not in message


@pytest.mark.parametrize(("port", "expected"), [("1", 1), ("8080", 8080), ("65535", 65535)])
def test_settings_accept_valid_ports(port: str, expected: int) -> None:
    assert Settings(_env_file=None, api_keys=KEY, port=port).port == expected


def test_settings_keep_blank_port_default() -> None:
    assert Settings(_env_file=None, api_keys=KEY, port="").port == 8080


# --- freeproxy --------------------------------------------------------------


def test_freeproxy_missing_providers_file_is_a_clean_config_error(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", KEY)
    monkeypatch.setenv("FP_PROVIDERS_FILE", str(tmp_path / "missing-providers.json"))
    factories: list[object] = []

    def fake_run(target: object, **_kwargs: object) -> None:
        factories.append(target)
        # uvicorn's Config.load() calls the factory without catching errors.
        assert callable(target)
        target()

    monkeypatch.setattr(main_module.uvicorn, "run", fake_run)

    with pytest.raises(SystemExit) as excinfo:
        main_module.cli([])

    assert factories
    assert _exit_code(excinfo.value) == 1
    message = str(excinfo.value)
    assert message.startswith("Configuration error: ")
    assert "Providers config not found" in message
    assert "Traceback" not in capsys.readouterr().err


# --- freeproxy-check --------------------------------------------------------


def test_check_invalid_host_reports_one_error(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", KEY)
    monkeypatch.setenv("FP_HOST", "127.0.0.1:8080")

    code = check.main(["--no-chat"])

    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == ""
    assert captured.err.startswith("freeproxy-check: error: invalid gateway URL:")
    assert "Traceback" not in captured.out + captured.err


def test_check_invalid_host_json_is_a_single_error_object(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", KEY)
    monkeypatch.setenv("FP_HOST", "127.0.0.1:8080")

    code = check.main(["--no-chat", "--json"])

    captured = capsys.readouterr()
    assert code == 1
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "invalid gateway URL" in payload["error"]
    assert captured.err == ""
    assert "Traceback" not in captured.out + captured.err


# --- freeproxy-verify -------------------------------------------------------


def test_verify_invalid_port_reports_one_error(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_PORT", "abc")

    with pytest.raises(SystemExit) as excinfo:
        verify_cli.main(["--list"])

    captured = capsys.readouterr()
    assert _exit_code(excinfo.value) == 1
    assert captured.out == ""
    assert captured.err.startswith("ERROR: invalid gateway URL:")
    assert "Traceback" not in captured.out + captured.err


def test_verify_invalid_port_json_is_a_single_error_object(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_PORT", "abc")

    with pytest.raises(SystemExit) as excinfo:
        verify_cli.main(["--list", "--json"])

    captured = capsys.readouterr()
    assert _exit_code(excinfo.value) == 1
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "invalid gateway URL" in payload["error"]
    assert captured.err == ""
    assert "Traceback" not in captured.out + captured.err


# --- freeproxy-opencode -----------------------------------------------------


def test_opencode_invalid_host_reports_one_error(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", KEY)
    monkeypatch.setenv("FP_HOST", "[")

    code = opencode.main(["--dry-run"])

    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == ""
    assert "FP_HOST" in captured.err
    assert "'['" in captured.err
    assert "Traceback" not in captured.out + captured.err


def test_opencode_wraps_a_url_building_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Settings:
        host = "["
        port = 8080

    monkeypatch.setattr(opencode, "_load_settings", lambda: _Settings())

    with pytest.raises(opencode.OpenCodeError, match="invalid gateway URL"):
        opencode.prepare(dry_run=True)
