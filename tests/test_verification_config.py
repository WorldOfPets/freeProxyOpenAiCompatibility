from __future__ import annotations

import pytest
from pydantic import ValidationError

from freeproxy.config import (
    ProviderConfig,
    Settings,
    load_proxy_config,
)

from .conftest import make_settings


def test_verification_defaults_are_safe():
    settings = make_settings()
    assert settings.verification_mode == "hybrid"
    assert settings.verification_hold_seconds == 90
    assert settings.verification_ttl_seconds == 600
    assert settings.verification_max_attempts == 3
    assert settings.verification_retry_after_seconds == 5
    assert settings.verification_fallback_on_timeout is False


@pytest.mark.parametrize("mode", ["off", "async", "hybrid"])
def test_verification_mode_accepts_documented_values(mode):
    assert make_settings(verification_mode=mode).verification_mode == mode


def test_verification_mode_rejects_unknown_value():
    with pytest.raises(ValidationError):
        make_settings(verification_mode="auto-bypass")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("verification_hold_seconds", 0),
        ("verification_hold_seconds", 601),
        ("verification_ttl_seconds", 10),
        ("verification_ttl_seconds", 3601),
        ("verification_max_attempts", 0),
        ("verification_max_attempts", 11),
        ("verification_retry_after_seconds", 0),
        ("verification_retry_after_seconds", 121),
    ],
)
def test_verification_bounds(field, value):
    with pytest.raises(ValidationError):
        make_settings(**{field: value})


def test_hold_must_be_shorter_than_ttl():
    with pytest.raises(ValidationError, match="FP_VERIFICATION_HOLD_SECONDS"):
        make_settings(verification_hold_seconds=600, verification_ttl_seconds=600)
    with pytest.raises(ValidationError, match="FP_VERIFICATION_HOLD_SECONDS"):
        make_settings(verification_hold_seconds=600, verification_ttl_seconds=30)


def test_provider_verification_defaults_to_false():
    provider = ProviderConfig(
        id="custom",
        name="Custom",
        base_url="http://custom.test/v1",
        default_model="m",
        auth_mode="none",
        auth_required=False,
    )
    assert provider.verification is False
    assert ProviderConfig.model_fields["verification"].default is False


def test_registry_enables_verification_for_browser_and_http_web_providers():
    config = load_proxy_config("config/providers.json", env={})
    flags = {provider.id: provider.verification for provider in config.providers}
    assert flags["glm"] is True
    assert flags["qwen"] is True
    assert flags["deepseek"] is True
    assert flags["arena"] is True
    assert flags["giga"] is False
    assert flags["yandex"] is False
    assert flags["pollinations"] is False


def test_docker_registry_matches_verification_flags():
    config = load_proxy_config("config/providers.docker.json", env={})
    flags = {provider.id: provider.verification for provider in config.providers}
    assert flags == {
        "glm": True,
        "qwen": True,
        "deepseek": True,
        "giga": False,
        "yandex": False,
        "arena": True,
        "pollinations": False,
    }


def test_settings_env_names_are_prefixed(monkeypatch):
    monkeypatch.setenv("FP_VERIFICATION_MODE", "async")
    monkeypatch.setenv("FP_VERIFICATION_HOLD_SECONDS", "12.5")
    monkeypatch.setenv("FP_VERIFICATION_TTL_SECONDS", "120")
    monkeypatch.setenv("FP_VERIFICATION_MAX_ATTEMPTS", "4")
    monkeypatch.setenv("FP_VERIFICATION_RETRY_AFTER_SECONDS", "9")
    monkeypatch.setenv("FP_VERIFICATION_FALLBACK_ON_TIMEOUT", "true")
    settings = Settings(_env_file=None, api_keys="test-key-0123456789abcdef")
    assert settings.verification_mode == "async"
    assert settings.verification_hold_seconds == 12.5
    assert settings.verification_ttl_seconds == 120
    assert settings.verification_max_attempts == 4
    assert settings.verification_retry_after_seconds == 9
    assert settings.verification_fallback_on_timeout is True
