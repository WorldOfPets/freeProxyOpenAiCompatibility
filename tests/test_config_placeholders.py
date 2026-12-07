from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from freeproxy import check, status, up
from freeproxy.config import Settings, is_placeholder_key

PLACEHOLDER = "replace-with-a-long-random-key-0123456789"
REAL_KEY = "real-client-key-0123456789"
REAL_ADMIN = "real-admin-key-0123456789"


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
    ],
)
def test_public_placeholder_client_keys_are_rejected(placeholder: str) -> None:
    with pytest.raises(ValidationError) as info:
        Settings(_env_file=None, api_keys=f"{REAL_KEY},{placeholder}", allow_anonymous=False)

    message = str(info.value)
    assert "public placeholder" in message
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
    settings = Settings(
        _env_file=None,
        api_keys=f"{REAL_KEY},{'second-real-key-0123456789'}",
        admin_api_key=REAL_ADMIN,
        allow_anonymous=False,
    )
    assert settings.api_key_list == [REAL_KEY, "second-real-key-0123456789"]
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
                "FP_ADMIN_API_KEY=remove-me-a-long-random-key-0123456789",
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
    assert "No changes were made." in output
    assert "replace-with" not in output
    assert "remove-me" not in output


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
