from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from freeproxy import check, doctor, status, up
from freeproxy.config import Settings, is_placeholder_key, validation_errors

PLACEHOLDER = "replace-with-a-long-random-key-0123456789"
REAL_KEY = "real-client-key-0123456789"
REAL_ADMIN = "real-admin-key-0123456789"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("FP_", "GIGA_")):
            monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    "placeholder",
    [
        "replace-with-a-long-random-key-0123456789",
        "replace_with-a-long-random-key-0123456789",
        "replaceme-a-long-random-key-0123456789",
        "changeme-a-long-random-key-0123456789",
        "change-me-a-long-random-key-0123456789",
        "your-key-0123456789",
        "your_key_0123456789",
        "<your-key-0123456789>",
        "sk-your-key-0123456789",
        "sk-test-key-0123456789",
        "sk-placeholder-key-0123456789",
    ],
)
def test_public_placeholder_client_keys_are_rejected(placeholder: str) -> None:
    with pytest.raises(ValidationError) as info:
        Settings(_env_file=None, api_keys=f"{REAL_KEY},{placeholder}", allow_anonymous=False)

    message = str(info.value)
    assert "public placeholder" in message
    assert "process environment" in message
    assert "freeproxy-up --force-env" in message
    assert placeholder not in message
    assert REAL_KEY not in message


def test_public_placeholder_admin_key_is_rejected() -> None:
    with pytest.raises(ValidationError) as info:
        Settings(
            _env_file=None,
            api_keys=REAL_KEY,
            admin_api_key=PLACEHOLDER,
            allow_anonymous=False,
        )

    message = str(info.value)
    assert "FP_ADMIN_API_KEY" in message
    assert "public placeholder" in message
    assert "freeproxy-up --force-env" in message
    assert PLACEHOLDER not in message
    assert REAL_KEY not in message


def test_placeholder_detection_is_case_insensitive() -> None:
    assert is_placeholder_key("RePlAcE-WiTh-a-key") is True
    with pytest.raises(ValidationError, match="public placeholder"):
        Settings(_env_file=None, api_keys="CHANGEME-a-long-random-key", allow_anonymous=False)


def test_real_keys_are_accepted() -> None:
    sk_live = "sk-live-key-0123456789"
    settings = Settings(
        _env_file=None,
        api_keys=f"{REAL_KEY},{'second-real-key-0123456789'},{sk_live}",
        admin_api_key=REAL_ADMIN,
        allow_anonymous=False,
    )
    assert settings.api_key_list == [REAL_KEY, "second-real-key-0123456789", sk_live]
    assert settings.admin_key == REAL_ADMIN


def test_empty_keys_with_anonymous_loopback_are_valid() -> None:
    settings = Settings(
        _env_file=None,
        api_keys="",
        admin_api_key="",
        allow_anonymous=True,
        host="127.0.0.1",
    )
    assert settings.api_key_list == []
    assert settings.admin_key == ""


def test_placeholder_is_rejected_even_with_anonymous_loopback() -> None:
    with pytest.raises(ValidationError, match="public placeholder"):
        Settings(
            _env_file=None,
            api_keys=PLACEHOLDER,
            allow_anonymous=True,
            host="127.0.0.1",
        )


def test_short_keys_are_still_rejected() -> None:
    with pytest.raises(ValidationError, match="at least 16 characters"):
        Settings(_env_file=None, api_keys="short-key", allow_anonymous=False)


def test_force_env_dry_run_with_placeholder_shows_plan_without_writing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "FP_HOST=127.0.0.1",
                "FP_PORT=8080",
                "FP_API_KEYS=replace-with-a-long-random-key-0123456789",
                "FP_ADMIN_API_KEY=changeme-a-long-random-admin-key-0123456789",
                "FP_ALLOW_ANONYMOUS=false",
                "",
            ]
        ),
        encoding="utf-8",
    )
    before = env_file.read_bytes()

    code = up.main(["--force-env", "--dry-run", "--no-opencode"])

    assert code == 0
    assert env_file.read_bytes() == before
    assert not list(tmp_path.glob(".env.bak-*"))
    output = capsys.readouterr().out
    assert "would-overwrite" in output
    assert "FP_ALLOW_ANONYMOUS=false" in output
    assert "No changes were made." in output
    assert "replace-with" not in output
    assert "changeme" not in output


def test_status_reports_placeholder_and_force_env_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", PLACEHOLDER)
    monkeypatch.setenv("FP_ALLOW_ANONYMOUS", "false")
    monkeypatch.delenv("FP_ADMIN_API_KEY", raising=False)

    code = status.main(["--no-network"])

    assert code == 0
    output = capsys.readouterr().out
    assert "public placeholder" in output
    assert "freeproxy-up --force-env" in output
    assert PLACEHOLDER not in output
    assert status.main(["--no-network", "--strict"]) == 1


def test_hide_input_in_errors_hides_nonsecret_input() -> None:
    with pytest.raises(ValidationError) as info:
        Settings(_env_file=None, api_keys=REAL_KEY, port="not-a-port")

    # SecretStr already masks API keys, so use a non-secret field to prove
    # that hide_input_in_errors actually removes the parsed input mapping.
    assert "input_value" not in str(info.value)


def test_placeholder_from_real_dotenv_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_bytes(
        b'export FP_API_KEYS="replace-with-a-long-random-key-0123456789"\r\n'
        b"FP_ADMIN_API_KEY='changeme-a-long-random-admin-key'\r\n"
    )

    with pytest.raises(ValidationError) as info:
        Settings()

    message = str(info.value)
    assert "public placeholder" in message
    assert "replace-with" not in message
    assert "changeme" not in message


def test_validation_helpers_drop_parsed_input() -> None:
    with pytest.raises(ValidationError) as info:
        Settings(_env_file=None, api_keys=PLACEHOLDER, allow_anonymous=False)
    exc = info.value

    # Pydantic's default errors() still carries input; the shared helper must
    # strip it before any formatter sees the error.
    assert any("input" in error for error in exc.errors())
    assert all("input" not in error for error in validation_errors(exc))
    assert PLACEHOLDER not in doctor._validation_summary(exc)


def test_doctor_flags_placeholder_admin_key() -> None:
    findings = doctor._client_auth_findings(
        {"FP_API_KEYS": REAL_KEY, "FP_ADMIN_API_KEY": PLACEHOLDER},
        None,
    )
    errors = [
        finding
        for finding in findings
        if finding.level == "error" and finding.check == "client-auth"
    ]
    assert any("FP_ADMIN_API_KEY" in finding.message for finding in errors)
    assert any("public placeholder" in finding.message for finding in errors)
    assert all(PLACEHOLDER not in finding.message for finding in errors)


def test_doctor_does_not_duplicate_placeholder_settings_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FP_API_KEYS", PLACEHOLDER)
    monkeypatch.delenv("FP_ADMIN_API_KEY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(f"FP_API_KEYS={PLACEHOLDER}\n", encoding="utf-8")

    settings, findings = doctor._load_settings(env_file)

    assert settings is None
    assert findings == []


def test_check_reports_placeholder_and_force_env_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", PLACEHOLDER)
    monkeypatch.setenv("FP_ALLOW_ANONYMOUS", "false")
    monkeypatch.delenv("FP_ADMIN_API_KEY", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"providers": {"glm": {"ok": True}}})
        if request.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={"object": "list", "data": [{"id": "auto", "object": "model"}]},
            )
        return httpx.Response(200, json={"status": "ok"})

    code = check.main(
        ["--base-url", "http://127.0.0.1:8080", "--no-chat"],
        transport=httpx.MockTransport(handler),
    )

    # Settings errors are informational for check; the probe itself is healthy.
    assert code == 0
    output = capsys.readouterr().out
    assert "public placeholder" in output
    assert "freeproxy-up --force-env" in output
    assert PLACEHOLDER not in output


def test_local_ui_defaults_off() -> None:
    settings = Settings(_env_file=None, api_keys=REAL_KEY)
    assert settings.local_ui is False


@pytest.mark.parametrize(
    ("value", "expected"),
    [("0", False), ("false", False), ("no", False), ("1", True), ("true", True)],
)
def test_local_ui_reads_the_process_environment(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: bool
) -> None:
    monkeypatch.setenv("FP_LOCAL_UI", value)
    settings = Settings(_env_file=None, api_keys=REAL_KEY)
    assert settings.local_ui is expected


@pytest.mark.parametrize("value", ["", "   ", b"", b"   "])
def test_blank_host_including_bytes_is_rejected(value: object) -> None:
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None, api_keys=REAL_KEY, host=value)
    assert "FP_HOST must not be empty or whitespace" in str(excinfo.value)
