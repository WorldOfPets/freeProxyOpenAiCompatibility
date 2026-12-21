from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from freeproxy.config import Settings
from freeproxy.http_safety import InsecureHTTPError, check_http_key_safety

LOOPBACK = "http://127.0.0.1:18080"
REMOTE = "http://remote.test:1234"
MALFORMED_URLS = [
    "http://127.0.0.1：80@evil.com:8080",
    "http://[::1",
    "http://[127.0.0.1:8080]:8080",
    "http://[evil.com:80]",
    "http://127.0.0.1:notaport",
    "http:///path",
    "not-a-url",
    "http://evil.test\\@127.0.0.1:8080/v1",
    "http://evil.test\\@127.0.0.1:8080",
    "http://127.0.0.1:8080\\@evil.test/v1",
    "http://user:pass@127.0.0.1:8080",
    "http://user@127.0.0.1:8080",
    "http://user:pass@remote.test:8080",
]


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "api_keys": "client-key-0123456789abcdef",
    }
    values.update(overrides)
    return Settings(**values)


def test_helper_loopback_warns_and_non_loopback_requires_opt_in() -> None:
    warning = check_http_key_safety(LOOPBACK, has_secret=True)
    assert warning is not None
    assert "warning:" in warning

    assert check_http_key_safety(LOOPBACK, has_secret=False) is None
    assert check_http_key_safety("https://remote.test", has_secret=True) is None

    with pytest.raises(InsecureHTTPError, match="allow-insecure-http"):
        check_http_key_safety(REMOTE, has_secret=True)

    override = check_http_key_safety(
        REMOTE,
        has_secret=True,
        allow_insecure_http=True,
    )
    assert override is not None
    assert "--allow-insecure-http" in override


@pytest.mark.parametrize("url", MALFORMED_URLS)
def test_malformed_url_with_secret_fails_closed_without_opt_in_bypass(url: str) -> None:
    with pytest.raises(InsecureHTTPError, match="malformed"):
        check_http_key_safety(url, has_secret=True)
    with pytest.raises(InsecureHTTPError, match="malformed"):
        check_http_key_safety(url, has_secret=True, allow_insecure_http=True)

    assert check_http_key_safety(url, has_secret=False) is None
    assert check_http_key_safety(url, has_secret=False, allow_insecure_http=True) is None


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1：80@evil.com:8080",
        "http://user:secret@127.0.0.1:8080",
        "http://evil.test\\@127.0.0.1:8080/v1",
    ],
)
def test_malformed_url_error_does_not_echo_url_or_secret(url: str) -> None:
    with pytest.raises(InsecureHTTPError) as excinfo:
        check_http_key_safety(url, has_secret=True, allow_insecure_http=True)
    message = str(excinfo.value)
    assert "evil.com" not in message
    assert "127.0.0.1" not in message
    assert "user" not in message
    assert "secret" not in message
    assert "evil.test" not in message


def test_giga_allow_insecure_http_defaults_to_false() -> None:
    settings = _settings(
        GIGA_AUTH_KEY="giga-secret-auth",
        GIGA_BASE_URL="https://api.giga.test/v1",
        GIGA_TOKEN_URL="https://api.giga.test/oauth",
    )
    assert settings.giga_allow_insecure_http is False


@pytest.mark.parametrize("field", ["GIGA_BASE_URL", "GIGA_TOKEN_URL"])
@pytest.mark.parametrize("credentials", ["auth_key", "client_pair"])
def test_giga_http_urls_rejected_with_credentials_without_opt_in(
    field: str, credentials: str
) -> None:
    secret = "super-secret-giga-credential-123"
    overrides: dict[str, Any] = {
        field: (
            "http://api.giga.test/v1" if field == "GIGA_BASE_URL" else "http://api.giga.test/oauth"
        )
    }
    if credentials == "auth_key":
        overrides["GIGA_AUTH_KEY"] = secret
    else:
        overrides["GIGA_CLIENT_ID"] = f"{secret}-id"
        overrides["GIGA_CLIENT_SECRET"] = f"{secret}-secret"

    with pytest.raises(ValidationError) as excinfo:
        _settings(**overrides)

    text = str(excinfo.value)
    assert field in text
    assert "GIGA_ALLOW_INSECURE_HTTP" in text
    assert secret not in text


def test_giga_http_urls_allowed_without_credentials() -> None:
    settings = _settings(
        GIGA_BASE_URL="http://api.giga.test/v1",
        GIGA_TOKEN_URL="http://api.giga.test/oauth",
    )
    assert settings.giga_base_url == "http://api.giga.test/v1"
    assert settings.giga_token_url == "http://api.giga.test/oauth"
    assert settings.giga_allow_insecure_http is False


@pytest.mark.parametrize("env_name", ["GIGA_ALLOW_INSECURE_HTTP", "FP_GIGA_ALLOW_INSECURE_HTTP"])
def test_giga_http_urls_allowed_with_env_opt_in(
    monkeypatch: pytest.MonkeyPatch, env_name: str
) -> None:
    monkeypatch.setenv(env_name, "true")
    settings = _settings(
        GIGA_AUTH_KEY="giga-secret-auth",
        GIGA_BASE_URL="http://api.giga.test/v1",
        GIGA_TOKEN_URL="http://api.giga.test/oauth",
    )
    assert settings.giga_allow_insecure_http is True


def test_blank_process_giga_allow_insecure_http_is_named_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIGA_ALLOW_INSECURE_HTTP", "   ")
    with pytest.raises(ValidationError, match="GIGA_ALLOW_INSECURE_HTTP must not be blank"):
        _settings(GIGA_AUTH_KEY="giga-secret-auth")
