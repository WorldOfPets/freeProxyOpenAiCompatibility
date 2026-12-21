from __future__ import annotations

import json
import os
import stat
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from freeproxy import check, doctor, status, up
from freeproxy.auth import fslinks
from freeproxy.auth.store import TokenStore
from freeproxy.config import (
    GIGA_ENV_FIELDS,
    GIGA_ENV_NAMES,
    ConfigurationError,
    ProviderConfig,
    ProxyConfig,
    Settings,
    env_flag,
    load_env_values,
    load_proxy_config,
    resolve_giga_env,
)
from freeproxy.errors import InvalidRequest, ModelNotFound, RateLimitExceeded
from freeproxy.http_safety import InsecureHTTPError, check_http_key_safety
from freeproxy.providers.http import ProviderHTTP
from freeproxy.rate_limit import ClientLimiter, DailyQuota, SlidingWindowLimiter
from freeproxy.services.proxy import derive_session_id
from freeproxy.services.routing import ModelRouter
from freeproxy.setup import cli as setup_cli
from freeproxy.verification import cli as verify_cli

from .conftest import gateway, make_config, make_provider, make_settings


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def wall_clock(self) -> float:
        return 1_700_000_000.0 + self.now


def test_sliding_window_limit_and_reset():
    clock = FakeClock()
    limiter = SlidingWindowLimiter(
        2,
        60,
        monotonic=clock.monotonic,
        wall_clock=clock.wall_clock,
    )
    first = limiter.consume("client")
    second = limiter.consume("client")
    assert first.allowed and first.remaining == 1
    assert second.allowed and second.remaining == 0

    denied = limiter.consume("client")
    assert not denied.allowed
    assert denied.retry_after == 60

    clock.now = 30
    assert limiter.preview("client").retry_after == 30
    clock.now = 61
    assert limiter.consume("client").allowed


def test_daily_quota_resets_on_next_utc_day():
    current = [date(2026, 1, 1)]
    limiter = DailyQuota(
        2,
        wall_clock=lambda: 1_700_000_000.0,
        today=lambda: current[0],
    )
    assert limiter.consume("a").allowed
    assert limiter.consume("a").allowed
    assert not limiter.consume("a").allowed
    current[0] = current[0] + timedelta(days=1)
    assert limiter.consume("a").allowed


def test_client_limiter_does_not_consume_when_rejected():
    limiter = ClientLimiter(client_rpm=1, daily_requests=10, global_rpm=10)
    first = limiter.check("client")
    assert first.rpm.remaining == 0
    with pytest.raises(RateLimitExceeded) as exc_info:
        limiter.check("client")
    assert exc_info.value.scope == "client_rpm"
    assert exc_info.value.headers["X-RateLimit-Scope"] == "client_rpm"
    # The daily slot must not be consumed by the rejected request.
    assert limiter.daily.preview("client").remaining == 9


def test_default_provider_config_is_native_and_valid():
    for path in ("config/providers.json", "config/providers.docker.json"):
        config = load_proxy_config(path, env={})
        assert {provider.id for provider in config.providers} == {
            "glm",
            "qwen",
            "deepseek",
            "giga",
            "yandex",
            "arena",
            "pollinations",
        }
        native_providers = [
            provider
            for provider in config.providers
            if not provider.demo and provider.id != "yandex"
        ]
        assert all(provider.native is not None for provider in native_providers)
        assert {provider.native for provider in native_providers} == {
            "glm",
            "qwen",
            "deepseek",
            "giga",
            "arena",
        }
        assert all(provider.base_url.endswith(".native") for provider in native_providers)
        assert config.provider_map["arena"].enabled is False
        yandex = config.provider_map["yandex"]
        assert yandex.enabled is False
        assert yandex.auto_enable is True
        assert yandex.native is None
        assert yandex.auth_mode == "api-key"
        assert yandex.auth_required is True
        assert yandex.model_template == "gpt://{folder}/{model}"
        assert yandex.max_tokens_field == "max_completion_tokens"
        assert yandex.discover_models is False
        assert yandex.supports_vision is False
        assert yandex.rewrite_response_model is True
        assert yandex.folder_id == ""
        assert yandex.base_url == "https://llm.api.cloud.yandex.net/v1"
        assert yandex.health_url == "https://llm.api.cloud.yandex.net/v1/models"
        assert yandex.api_key.get_secret_value() == ""
        demo = config.provider_map["pollinations"]
        assert demo.demo and not demo.enabled and demo.auth_mode == "none"
        assert set(config.aliases) == {
            "auto",
            "fast",
            "coding",
            "reasoning",
            "vision",
            "arena-ai",
        }
        for alias, targets in config.aliases.items():
            assert targets, alias
            for target in targets:
                provider_id = target.partition("/")[0]
                assert provider_id in config.provider_map

        for alias in ("reasoning", "vision"):
            assert all(not target.startswith("arena/") for target in config.aliases[alias]), alias
        assert config.aliases["auto"] == [
            "deepseek/deepseek-chat",
            "qwen/qwen3.7-max",
            "glm/glm-5.3-flash",
            "arena/gemini-3.8-flash-high",
        ]
        assert config.aliases["fast"] == [
            "deepseek/deepseek-chat",
            "qwen/qwen3.7-plus",
            "glm/glm-5.3-flash",
            "arena/gemini-3.8-flash-high",
        ]
        assert config.aliases["coding"] == [
            "deepseek/deepseek-chat",
            "qwen/qwen3.7-plus",
            "glm/glm-4.7",
            "arena/gemini-3.8-flash-high",
        ]
        assert config.aliases["reasoning"] == [
            "deepseek/deepseek-reasoner",
            "qwen/qwen3.7-max",
            "glm/glm-5.3",
        ]


def _runtimes(config):
    return {
        provider.id: SimpleNamespace(
            id=provider.id,
            config=provider,
            advertised_models=provider.models,
        )
        for provider in config.providers
    }


def test_arena_ai_alias_skips_disabled_arena_by_default():
    expected = [
        "arena/gemini-3.8-flash-high",
        "qwen/qwen3.7-max",
        "deepseek/deepseek-chat",
    ]
    for path in ("config/providers.json", "config/providers.docker.json"):
        config = load_proxy_config(path, env={})
        assert config.provider_map["arena"].enabled is False
        assert config.aliases["arena-ai"] == expected

        router = ModelRouter(config, _runtimes(config))
        targets = router.resolve("arena-ai")
        assert [(target.provider_id, target.model) for target in targets] == [
            ("qwen", "qwen3.7-max"),
            ("deepseek", "deepseek-chat"),
        ]

        by_id = {model["id"]: model for model in router.available_models()}
        assert by_id["arena-ai"]["routing"] == expected[1:]


def test_arena_ai_alias_resolves_when_locally_enabled(tmp_path):
    expected = [
        "arena/gemini-3.8-flash-high",
        "qwen/qwen3.7-max",
        "deepseek/deepseek-chat",
    ]
    root = Path(__file__).resolve().parents[1]
    for path in ("config/providers.json", "config/providers.docker.json"):
        data = json.loads((root / path).read_text(encoding="utf-8"))
        for provider in data["providers"]:
            if provider["id"] == "arena":
                provider["enabled"] = True
        local = tmp_path / path.replace("/", "_")
        local.write_text(json.dumps(data), encoding="utf-8")

        config = load_proxy_config(local, env={})
        assert config.provider_map["arena"].enabled is True
        router = ModelRouter(config, _runtimes(config))
        targets = router.resolve("arena-ai")
        assert [(target.provider_id, target.model) for target in targets] == [
            ("arena", "gemini-3.8-flash-high"),
            ("qwen", "qwen3.7-max"),
            ("deepseek", "deepseek-chat"),
        ]

        by_id = {model["id"]: model for model in router.available_models()}
        assert by_id["arena-ai"]["routing"] == expected


def test_load_env_values_merges_dotenv_and_process(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("YANDEX_API_KEY=dotenv-key\n", encoding="utf-8")
    monkeypatch.setenv("YANDEX_FOLDER_ID", "process-folder")
    monkeypatch.delenv("YANDEX_API_KEY", raising=False)

    values = load_env_values(env_file)
    assert values["YANDEX_API_KEY"] == "dotenv-key"
    assert values["YANDEX_FOLDER_ID"] == "process-folder"

    monkeypatch.setenv("YANDEX_API_KEY", "process-key")
    values = load_env_values(env_file)
    assert values["YANDEX_API_KEY"] == "process-key"


def test_env_expansion_and_missing_variable(tmp_path, monkeypatch):
    config_path = tmp_path / "providers.json"
    config_path.write_text(
        json.dumps(
            {
                "providers": [
                    {
                        "id": "glm",
                        "name": "GLM",
                        "base_url": "http://127.0.0.1:3001/v1",
                        "allow_insecure_http": True,
                        "api_key": "${TEST_UPSTREAM_KEY}",
                        "models": ["glm-4.7"],
                        "default_model": "glm-4.7",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_UPSTREAM_KEY", "top-secret-value")
    config = load_proxy_config(config_path)
    assert config.providers[0].api_key.get_secret_value() == "top-secret-value"

    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            "${TEST_UPSTREAM_KEY}", "${TEST_MISSING_KEY}"
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("TEST_MISSING_KEY", raising=False)
    with pytest.raises(ConfigurationError) as exc_info:
        load_proxy_config(config_path)
    assert "TEST_MISSING_KEY" in str(exc_info.value)


def test_yandex_registry_env_expansion_and_model_uri():
    config = load_proxy_config(
        "config/providers.json",
        env={
            "YANDEX_API_KEY": "test-yandex-key",
            "YANDEX_FOLDER_ID": "folder-1",
            "YANDEX_BASE_URL": "https://yandex.test/v1",
        },
    )
    yandex = config.provider_map["yandex"]
    assert yandex.folder_id == "folder-1"
    assert yandex.api_key.get_secret_value() == "test-yandex-key"
    assert yandex.base_url == "https://yandex.test/v1"
    assert yandex.health_url == "https://yandex.test/v1/models"
    assert yandex.extra_headers == {
        "OpenAI-Project": "folder-1",
        "x-project": "folder-1",
    }
    assert yandex.upstream_model("yandexgpt-5.1") == "gpt://folder-1/yandexgpt-5.1"


def _yandex_store(tmp_path: Path, values: dict[str, str]) -> Path:
    path = tmp_path / "tokens.json"
    TokenStore(path).upsert("yandex", values)
    return path


def test_auto_enable_uses_token_store_credentials(tmp_path):
    store_path = _yandex_store(
        tmp_path,
        {"api_key": "test-yandex-key", "folder_id": "folder-1"},
    )
    config = load_proxy_config("config/providers.json", env={}, auth_store=store_path)
    yandex = config.provider_map["yandex"]
    assert yandex.auto_enable is True
    assert yandex.enabled is True
    assert yandex.api_key.get_secret_value() == "test-yandex-key"
    assert yandex.folder_id == "folder-1"
    assert yandex.extra_headers == {
        "OpenAI-Project": "folder-1",
        "x-project": "folder-1",
    }


def test_auto_enable_incomplete_store_keeps_yandex_disabled(tmp_path):
    store_path = _yandex_store(tmp_path, {"api_key": "test-yandex-key"})
    config = load_proxy_config("config/providers.json", env={}, auth_store=store_path)
    yandex = config.provider_map["yandex"]
    assert yandex.enabled is False
    assert yandex.api_key.get_secret_value() == "test-yandex-key"
    assert yandex.folder_id == ""


def test_auto_enable_unreadable_store_keeps_yandex_disabled(tmp_path):
    store_path = tmp_path / "tokens.json"
    store_path.write_text("{not json", encoding="utf-8")
    config = load_proxy_config("config/providers.json", env={}, auth_store=store_path)
    assert config.provider_map["yandex"].enabled is False


def test_auto_enable_env_values_win_over_store(tmp_path):
    store_path = _yandex_store(
        tmp_path,
        {"api_key": "store-key", "folder_id": "store-folder"},
    )
    config = load_proxy_config(
        "config/providers.json",
        env={
            "YANDEX_API_KEY": "env-key",
            "YANDEX_FOLDER_ID": "env-folder",
        },
        auth_store=store_path,
    )
    yandex = config.provider_map["yandex"]
    assert yandex.enabled is True
    assert yandex.api_key.get_secret_value() == "env-key"
    assert yandex.folder_id == "env-folder"
    assert yandex.extra_headers["OpenAI-Project"] == "env-folder"


def test_auto_enable_defaults_to_false():
    provider = ProviderConfig(
        id="custom",
        name="Custom",
        base_url="http://custom.test/v1",
        default_model="m",
        auth_mode="none",
        auth_required=False,
    )
    assert provider.auto_enable is False


def _yandex_registry(tmp_path: Path, **overrides: object) -> Path:
    data = json.loads(
        (Path(__file__).resolve().parents[1] / "config" / "providers.json").read_text(
            encoding="utf-8"
        )
    )
    for provider in data["providers"]:
        if provider.get("id") != "yandex":
            continue
        for key, value in overrides.items():
            if value is None:
                provider.pop(key, None)
            else:
                provider[key] = value
    path = tmp_path / "providers.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_auto_enable_respects_explicit_enabled_flag(tmp_path):
    store_path = _yandex_store(
        tmp_path,
        {"api_key": "test-yandex-key", "folder_id": "folder-1"},
    )

    explicit_false = _yandex_registry(tmp_path / "false", enabled=False)
    assert (
        load_proxy_config(explicit_false, env={}, auth_store=store_path)
        .provider_map["yandex"]
        .enabled
        is False
    )

    explicit_true = _yandex_registry(tmp_path / "true", enabled=True)
    assert (
        load_proxy_config(explicit_true, env={}, auth_store=store_path)
        .provider_map["yandex"]
        .enabled
        is True
    )

    no_flag = _yandex_registry(tmp_path / "auto", enabled=None)
    assert (
        load_proxy_config(no_flag, env={}, auth_store=store_path).provider_map["yandex"].enabled
        is True
    )

    auto_off = _yandex_registry(tmp_path / "off", enabled=None, auto_enable=False)
    assert (
        load_proxy_config(auto_off, env={}, auth_store=store_path).provider_map["yandex"].enabled
        is False
    )


def test_auto_enable_placeholder_store_key_keeps_yandex_disabled(tmp_path):
    store_path = _yandex_store(
        tmp_path,
        {
            "api_key": "replace-with-a-yandex-key",
            "folder_id": "folder-1",
        },
    )
    config = load_proxy_config("config/providers.json", env={}, auth_store=store_path)
    assert config.provider_map["yandex"].enabled is False


def test_enabled_yandex_rejects_placeholder_api_key(tmp_path):
    config_path = _yandex_registry(
        tmp_path,
        enabled=True,
        api_key="replace-with-a-yandex-key",
        folder_id="folder-1",
        auto_enable=None,
    )
    with pytest.raises(ConfigurationError, match="public placeholder"):
        load_proxy_config(config_path, env={})


def test_yandex_model_template_env_expansion(tmp_path):
    config_path = tmp_path / "providers.json"
    config_path.write_text(
        json.dumps(
            {
                "providers": [
                    {
                        "id": "yandex",
                        "name": "Yandex",
                        "base_url": "https://yandex.test/v1",
                        "api_key": "${TEST_YANDEX_KEY}",
                        "auth_mode": "api-key",
                        "auth_required": False,
                        "folder_id": "${TEST_YANDEX_FOLDER}",
                        "model_template": "${TEST_YANDEX_TEMPLATE}",
                        "discover_models": False,
                        "rewrite_response_model": True,
                        "models": ["yandexgpt-5.1"],
                        "default_model": "yandexgpt-5.1",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    config = load_proxy_config(
        config_path,
        env={
            "TEST_YANDEX_KEY": "test-yandex-key",
            "TEST_YANDEX_FOLDER": "folder-1",
            "TEST_YANDEX_TEMPLATE": "svc://{folder}/{model}",
        },
    )
    provider = config.provider_map["yandex"]
    assert provider.model_template == "svc://{folder}/{model}"
    assert provider.upstream_model("yandexgpt-5.1") == "svc://folder-1/yandexgpt-5.1"


def test_literal_gpt_template_requires_rewrite_and_static_discovery():
    base = {
        "id": "yandex",
        "name": "Yandex",
        "base_url": "https://yandex.test/v1",
        "auth_mode": "none",
        "auth_required": False,
        "enabled": False,
        "models": ["yandexgpt-5.1"],
        "default_model": "yandexgpt-5.1",
        "model_template": "gpt://known-folder/{model}",
    }
    with pytest.raises(ValidationError, match="rewrite_response_model"):
        ProviderConfig(**base, discover_models=False, rewrite_response_model=False)
    with pytest.raises(ValidationError, match="discover_models"):
        ProviderConfig(**base, discover_models=True, rewrite_response_model=True)
    provider = ProviderConfig(**base, discover_models=False, rewrite_response_model=True)
    assert provider.upstream_model("yandexgpt-5.1") == "gpt://known-folder/yandexgpt-5.1"


def test_upstream_model_does_not_interpret_model_as_format_string():
    provider = make_provider(
        "yandex",
        base_url="https://yandex.test/v1",
        prefix="yandex",
        models=["yandexgpt-5.1"],
        default_model="yandexgpt-5.1",
        api_key="test-yandex-key",
        auth_mode="api-key",
        folder_id="folder-1",
        model_template="gpt://{folder}/{model}",
        discover_models=False,
        rewrite_response_model=True,
    )
    assert provider.upstream_model("model-{folder}") == "gpt://folder-1/model-{folder}"


def test_folder_placeholder_requires_folder_id():
    with pytest.raises(ValidationError, match="folder_id is required"):
        ProviderConfig(
            id="yandex",
            name="Yandex",
            base_url="https://yandex.test/v1",
            auth_mode="api-key",
            auth_required=False,
            enabled=True,
            discover_models=False,
            rewrite_response_model=True,
            models=["yandexgpt-5.1"],
            default_model="yandexgpt-5.1",
            model_template="gpt://{folder}/{model}",
        )
    # A disabled provider may keep the placeholder unresolved until opt-in.
    provider = ProviderConfig(
        id="yandex",
        name="Yandex",
        base_url="https://yandex.test/v1",
        auth_mode="api-key",
        auth_required=False,
        enabled=False,
        discover_models=False,
        rewrite_response_model=True,
        models=["yandexgpt-5.1"],
        default_model="yandexgpt-5.1",
        model_template="gpt://{folder}/{model}",
    )
    with pytest.raises(ValueError, match="folder_id is required"):
        provider.upstream_model("yandexgpt-5.1")


@pytest.mark.parametrize(
    "template",
    [
        "",
        "{folder}",
        "{model}/{model}",
        "gpt://{folder}/{model}/{unknown}",
        "gpt://{folder}/{model}\n",
        "gpt://{folder}/{model",
    ],
)
def test_invalid_model_templates_are_rejected(template):
    with pytest.raises(ValidationError):
        ProviderConfig(
            id="yandex",
            name="Yandex",
            base_url="https://yandex.test/v1",
            auth_mode="api-key",
            auth_required=False,
            enabled=False,
            folder_id="folder-1",
            models=["yandexgpt-5.1"],
            default_model="yandexgpt-5.1",
            model_template=template,
        )


@pytest.mark.parametrize("folder", ["folder/1", "folder 1", "x" * 65])
def test_invalid_folder_ids_are_rejected(folder):
    with pytest.raises(ValidationError):
        ProviderConfig(
            id="yandex",
            name="Yandex",
            base_url="https://yandex.test/v1",
            auth_mode="api-key",
            auth_required=False,
            enabled=False,
            folder_id=folder,
            models=["yandexgpt-5.1"],
            default_model="yandexgpt-5.1",
        )


@pytest.mark.parametrize("model", ["gpt://folder-1/yandexgpt-5.1", "emb://folder-1/embed"])
def test_folder_scoped_uris_are_rejected_in_static_models(model):
    with pytest.raises(ValidationError, match="without '://'"):
        ProviderConfig(
            id="yandex",
            name="Yandex",
            base_url="https://yandex.test/v1",
            auth_mode="none",
            auth_required=False,
            enabled=False,
            models=["yandexgpt-5.1"],
            default_model=model,
        )
    with pytest.raises(ValidationError, match="without '://'"):
        ProviderConfig(
            id="yandex",
            name="Yandex",
            base_url="https://yandex.test/v1",
            auth_mode="none",
            auth_required=False,
            enabled=False,
            models=[model],
            default_model="yandexgpt-5.1",
        )
    provider = make_provider(
        "custom",
        base_url="https://custom.test/v1",
        prefix="custom",
        models=["public-model"],
        default_model="public-model",
        auth_mode="none",
        auth_required=False,
    )
    with pytest.raises(ValidationError, match="no '://'"):
        ProxyConfig(
            providers=[provider],
            aliases={"auto": [f"custom/{model}"]},
        )


def test_namespaced_and_bare_model_ids_are_still_valid():
    provider = make_provider(
        "custom",
        base_url="https://custom.test/v1",
        prefix="custom",
        models=["glm-4.7", "qwen/qwen3.7-max"],
        default_model="glm-4.7",
        auth_mode="none",
        auth_required=False,
    )
    config = ProxyConfig(
        providers=[provider],
        aliases={"auto": ["custom/glm-4.7", "custom/qwen/qwen3.7-max"]},
    )
    assert config.provider_map["custom"].default_model == "glm-4.7"
    assert config.aliases["auto"] == ["custom/glm-4.7", "custom/qwen/qwen3.7-max"]


@pytest.mark.parametrize(
    ("discover_models", "rewrite_response_model", "message"),
    [
        (True, True, "discover_models"),
        (False, False, "rewrite_response_model"),
    ],
)
def test_folder_model_template_requires_static_discovery_and_rewrite(
    discover_models,
    rewrite_response_model,
    message,
):
    with pytest.raises(ValidationError, match=message):
        ProviderConfig(
            id="yandex",
            name="Yandex",
            base_url="https://yandex.test/v1",
            auth_mode="api-key",
            auth_required=False,
            enabled=False,
            folder_id="folder-1",
            model_template="gpt://{folder}/{model}",
            discover_models=discover_models,
            rewrite_response_model=rewrite_response_model,
            models=["yandexgpt-5.1"],
            default_model="yandexgpt-5.1",
        )


@pytest.mark.parametrize(
    "template",
    [
        "gpt://{folder}/ {model}",
        "gpt://{folder}/\t{model}",
        "gpt://{folder}/{model}\x00",
        "gpt://{folder}/{model} ",
    ],
)
def test_model_template_rejects_whitespace_and_control_characters(template):
    with pytest.raises(ValidationError, match="whitespace or control"):
        ProviderConfig(
            id="yandex",
            name="Yandex",
            base_url="https://yandex.test/v1",
            auth_mode="api-key",
            auth_required=False,
            enabled=False,
            folder_id="folder-1",
            discover_models=False,
            rewrite_response_model=True,
            models=["yandexgpt-5.1"],
            default_model="yandexgpt-5.1",
            model_template=template,
        )


def test_enabled_provider_with_folder_template_requires_api_key():
    with pytest.raises(ValidationError, match="auth_required is true but api_key is empty"):
        ProviderConfig(
            id="yandex",
            name="Yandex",
            base_url="https://yandex.test/v1",
            api_key="",
            auth_mode="api-key",
            auth_required=True,
            enabled=True,
            folder_id="folder-1",
            discover_models=False,
            rewrite_response_model=True,
            models=["yandexgpt-5.1"],
            default_model="yandexgpt-5.1",
            model_template="gpt://{folder}/{model}",
        )
    disabled = ProviderConfig(
        id="yandex",
        name="Yandex",
        base_url="https://yandex.test/v1",
        api_key="",
        auth_mode="api-key",
        auth_required=True,
        enabled=False,
        folder_id="folder-1",
        discover_models=False,
        rewrite_response_model=True,
        models=["yandexgpt-5.1"],
        default_model="yandexgpt-5.1",
        model_template="gpt://{folder}/{model}",
    )
    assert disabled.auth_required is True


def test_folder_id_is_excluded_from_model_dump_and_repr():
    provider = make_provider(
        "yandex",
        base_url="https://yandex.test/v1",
        prefix="yandex",
        models=["yandexgpt-5.1"],
        default_model="yandexgpt-5.1",
        auth_mode="none",
        auth_required=False,
        folder_id="folder-1",
        extra_headers={
            "OpenAI-Project": "folder-1",
            "x-project": "folder-1",
        },
    )
    # Runtime code still needs the headers for upstream requests.
    assert provider.extra_headers["OpenAI-Project"] == "folder-1"
    dumped = provider.model_dump(mode="json")
    as_json = json.dumps(dumped)
    assert "folder_id" not in dumped
    assert "extra_headers" not in dumped
    assert "OpenAI-Project" not in as_json
    assert "folder-1" not in as_json
    assert "folder-1" not in repr(provider)


def test_health_url_collapses_duplicate_path_slashes():
    provider = ProviderConfig(
        id="yandex",
        name="Yandex",
        base_url="https://yandex.test/v1",
        auth_mode="none",
        auth_required=False,
        health_url="https://yandex.test/v1//models",
        default_model="m",
    )
    assert provider.health_url == "https://yandex.test/v1/models"
    assert provider.health_check_url == "https://yandex.test/v1/models"


def test_yandex_health_url_normalizes_env_trailing_slash():
    config = load_proxy_config(
        "config/providers.json",
        env={
            "YANDEX_API_KEY": "test-yandex-key",
            "YANDEX_FOLDER_ID": "folder-1",
            "YANDEX_BASE_URL": "https://yandex.test/v1/",
        },
    )
    yandex = config.provider_map["yandex"]
    assert yandex.base_url == "https://yandex.test/v1"
    assert yandex.health_url == "https://yandex.test/v1/models"
    assert yandex.health_check_url == "https://yandex.test/v1/models"


@pytest.mark.parametrize(
    "name",
    ["Authorization", "X-API-Key", "x-freeproxy-chat-key", "X-FreeProxy-Chat-Reused"],
)
def test_reserved_extra_headers_are_rejected(name):
    with pytest.raises(ValidationError, match="reserved"):
        ProviderConfig(
            id="yandex",
            name="Yandex",
            base_url="https://yandex.test/v1",
            auth_mode="none",
            auth_required=False,
            default_model="m",
            extra_headers={name: "secret"},
        )


@pytest.mark.asyncio
async def test_discovery_filters_folder_scoped_model_uris():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "gpt://folder-1/yandexgpt-5.1"},
                    {"id": "yandexgpt-5-pro"},
                ]
            },
        )

    provider = make_provider(
        "yandex",
        base_url="https://yandex.test/v1",
        prefix="yandex",
        models=["yandexgpt-5.1"],
        default_model="yandexgpt-5.1",
        api_key="test-yandex-key",
        auth_mode="api-key",
        folder_id="folder-1",
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        http = ProviderHTTP(client, provider)
        models = await http.list_models(1)
    finally:
        await client.aclose()
    assert models == ["yandexgpt-5-pro"]


def test_max_tokens_field_defaults_and_validation():
    provider = ProviderConfig(
        id="custom",
        name="Custom",
        base_url="http://custom.test/v1",
        default_model="m",
        auth_mode="none",
        auth_required=False,
    )
    assert provider.max_tokens_field == "max_tokens"
    assert provider.discover_models is True
    assert provider.supports_vision is True
    assert provider.rewrite_response_model is False
    with pytest.raises(ValidationError):
        ProviderConfig(
            id="custom",
            name="Custom",
            base_url="http://custom.test/v1",
            default_model="m",
            auth_mode="none",
            auth_required=False,
            max_tokens_field="max_output_tokens",
        )


def test_required_provider_auth_fails_closed():
    with pytest.raises(ValidationError):
        ProviderConfig(
            id="glm",
            name="GLM",
            base_url="http://127.0.0.1:3001/v1",
            api_key="",
            auth_mode="bearer",
            auth_required=True,
            models=["glm-4.7"],
            default_model="glm-4.7",
        )
    optional = ProviderConfig(
        id="deepseek",
        name="DeepSeek",
        base_url="http://127.0.0.1:9655/v1",
        api_key="",
        auth_mode="bearer",
        auth_required=False,
        models=["deepseek-chat"],
        default_model="deepseek-chat",
    )
    assert optional.auth_required is False


def test_retry_after_http_date_is_supported():
    retry_at = datetime.now(UTC) + timedelta(seconds=60)
    response = httpx.Response(
        429,
        headers={"Retry-After": format_datetime(retry_at, usegmt=True)},
    )
    seconds = ProviderHTTP.retry_after_seconds(response)
    assert seconds is not None
    assert 55 <= seconds <= 60


def test_namespace_and_alias_collisions_are_rejected():
    first = make_provider(
        "glm",
        base_url="http://glm.test/v1",
        prefix="shared",
        models=["glm-4.7"],
        default_model="glm-4.7",
        api_key="upstream-key",
    )
    second = make_provider(
        "shared",
        base_url="http://other.test/v1",
        prefix="other",
        models=["other-model"],
        default_model="other-model",
        auth_mode="none",
    )
    with pytest.raises(ValidationError):
        ProxyConfig(providers=[first, second], aliases={})

    third = make_provider(
        "glm",
        base_url="http://glm.test/v1",
        prefix="glm",
        models=["glm-4.7"],
        default_model="glm-4.7",
        api_key="upstream-key",
    )
    with pytest.raises(ValidationError):
        ProxyConfig(providers=[third], aliases={"glm": ["glm/glm-4.7"]})


def test_settings_ignore_empty_giga_values_and_use_fp_alias(tmp_path, monkeypatch):
    for name in (
        "GIGA_AUTH_KEY",
        "GIGA_CA_BUNDLE",
        "FP_GIGA_AUTH_KEY",
        "FP_GIGA_CA_BUNDLE",
    ):
        monkeypatch.delenv(name, raising=False)
    ca_path = tmp_path / "ca.pem"
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FP_API_KEYS=key-0123456789abcdef\n"
        "GIGA_AUTH_KEY=\n"
        "FP_GIGA_AUTH_KEY=alias-key\n"
        "GIGA_CA_BUNDLE=\n"
        f"FP_GIGA_CA_BUNDLE={ca_path}\n",
        encoding="utf-8",
    )

    settings = Settings(_env_file=str(env_file))

    assert settings.giga_auth_key.get_secret_value() == "alias-key"
    assert settings.giga_ca_bundle == ca_path


def test_settings_nonempty_canonical_giga_value_wins_over_alias(tmp_path, monkeypatch):
    for name in (
        "GIGA_AUTH_KEY",
        "GIGA_CA_BUNDLE",
        "FP_GIGA_AUTH_KEY",
        "FP_GIGA_CA_BUNDLE",
    ):
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FP_API_KEYS=key-0123456789abcdef\n"
        "GIGA_AUTH_KEY=canonical-key\n"
        "FP_GIGA_AUTH_KEY=alias-key\n"
        f"GIGA_CA_BUNDLE={tmp_path / 'canonical.pem'}\n"
        f"FP_GIGA_CA_BUNDLE={tmp_path / 'alias.pem'}\n",
        encoding="utf-8",
    )

    settings = Settings(_env_file=str(env_file))

    assert settings.giga_auth_key.get_secret_value() == "canonical-key"
    assert settings.giga_ca_bundle == tmp_path / "canonical.pem"


def test_settings_whitespace_only_giga_value_in_dotenv_falls_back_to_alias(tmp_path, monkeypatch):
    ca_path = tmp_path / "ca.pem"
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FP_API_KEYS=key-0123456789abcdef\n"
        "GIGA_AUTH_KEY=   \n"
        "FP_GIGA_AUTH_KEY=alias-key\n"
        "GIGA_CA_BUNDLE=\t\n"
        f"FP_GIGA_CA_BUNDLE={ca_path}\n",
        encoding="utf-8",
    )

    settings = Settings(_env_file=str(env_file))

    assert settings.giga_auth_key.get_secret_value() == "alias-key"
    assert settings.giga_ca_bundle == ca_path


def test_settings_blank_process_giga_value_is_explicitly_empty(tmp_path, monkeypatch):
    ca_path = tmp_path / "ca.pem"
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"FP_API_KEYS=key-0123456789abcdef\nGIGA_AUTH_KEY=dotenv-key\nGIGA_CA_BUNDLE={ca_path}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIGA_AUTH_KEY", "")
    monkeypatch.setenv("GIGA_CA_BUNDLE", "")

    settings = Settings(_env_file=str(env_file))

    assert settings.giga_auth_key.get_secret_value() == ""
    assert settings.giga_ca_bundle is None


@pytest.mark.parametrize("value", ["", "   ", "\t"])
def test_blank_process_giga_ca_bundle_is_none(value: str) -> None:
    # Pydantic would otherwise turn "" into Path(".") (the current directory).
    settings = Settings(
        _env_file=None,
        api_keys="key-0123456789abcdef",
        GIGA_CA_BUNDLE=value,
    )

    assert settings.giga_ca_bundle is None


@pytest.mark.parametrize("value", ["", "   ", "\t"])
def test_blank_process_giga_ca_bundle_agrees_with_resolver(value: str) -> None:
    settings = Settings(
        _env_file=None,
        api_keys="key-0123456789abcdef",
        GIGA_CA_BUNDLE=value,
    )
    process_env = {"GIGA_CA_BUNDLE": value}

    resolved = resolve_giga_env(process_env, "GIGA_CA_BUNDLE") or ""

    assert settings.giga_ca_bundle is None
    assert resolved == ""
    assert up._ca_bundle_ok(process_env) is False
    assert up._ca_bundle_state(process_env) == "GIGA_CA_BUNDLE is not set"


@pytest.mark.parametrize("value", ["", "   ", "\t"])
def test_blank_process_giga_verify_ssl_is_an_error(value: str) -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(
            _env_file=None,
            api_keys="key-0123456789abcdef",
            GIGA_VERIFY_SSL=value,
        )
    assert [error["loc"] for error in exc_info.value.errors()] == [("GIGA_VERIFY_SSL",)]
    assert "GIGA_VERIFY_SSL must not be blank" in str(exc_info.value)

    with pytest.raises(ValueError, match="GIGA_VERIFY_SSL must not be blank"):
        up.ssl_verification_enabled({"GIGA_VERIFY_SSL": value})

    findings = doctor._gigachat_findings(
        {},
        process_env={"GIGA_AUTH_KEY": "key", "GIGA_VERIFY_SSL": value},
        env_file_values={},
    )
    assert any(
        item.level == "error" and "GIGA_VERIFY_SSL must not be blank" in item.message
        for item in findings
    )


@pytest.mark.parametrize("value", ["", "   ", "\t"])
def test_blank_process_giga_timeout_is_an_error(value: str) -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(
            _env_file=None,
            api_keys="key-0123456789abcdef",
            GIGA_TIMEOUT_SECONDS=value,
        )

    errors = exc_info.value.errors()
    assert [error["loc"] for error in errors] == [("GIGA_TIMEOUT_SECONDS",)]
    assert "GIGA_TIMEOUT_SECONDS must not be blank" in str(exc_info.value)


def test_blank_process_giga_model_is_an_error() -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(
            _env_file=None,
            api_keys="key-0123456789abcdef",
            GIGA_MODEL="",
        )

    errors = exc_info.value.errors()
    assert [error["loc"] for error in errors] == [("GIGA_MODEL",)]
    assert "GIGA_MODEL must not be blank" in str(exc_info.value)


def test_blank_process_giga_credentials_mean_not_configured() -> None:
    settings = Settings(
        _env_file=None,
        api_keys="key-0123456789abcdef",
        GIGA_AUTH_KEY="",
        GIGA_CLIENT_ID="   ",
        GIGA_CLIENT_SECRET="\t",
    )

    assert settings.giga_auth_key.get_secret_value() == ""
    assert settings.giga_client_id.get_secret_value() == ""
    assert settings.giga_client_secret.get_secret_value() == ""


def test_settings_blank_giga_values_are_unset(tmp_path, monkeypatch):
    for name in (
        "GIGA_AUTH_KEY",
        "GIGA_CA_BUNDLE",
        "FP_GIGA_AUTH_KEY",
        "FP_GIGA_CA_BUNDLE",
    ):
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FP_API_KEYS=key-0123456789abcdef\n"
        "GIGA_AUTH_KEY=\n"
        "FP_GIGA_AUTH_KEY=\n"
        "GIGA_CA_BUNDLE=\n"
        "FP_GIGA_CA_BUNDLE=\n",
        encoding="utf-8",
    )

    settings = Settings(_env_file=str(env_file))

    assert settings.giga_auth_key.get_secret_value() == ""
    assert settings.giga_ca_bundle is None


def test_blank_dotenv_giga_timeout_uses_default(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FP_API_KEYS=key-0123456789abcdef\nGIGA_TIMEOUT_SECONDS=\n",
        encoding="utf-8",
    )

    settings = Settings(_env_file=str(env_file))

    assert settings.giga_timeout_seconds == 120


def test_blank_dotenv_giga_model_and_verify_ssl_use_defaults(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FP_API_KEYS=key-0123456789abcdef\nGIGA_MODEL=\nGIGA_VERIFY_SSL=\n",
        encoding="utf-8",
    )

    settings = Settings(_env_file=str(env_file))

    assert settings.giga_model == "GigaChat-3-Ultra"
    assert settings.giga_verify_ssl is True


@pytest.mark.parametrize("blank", ["", "   "])
def test_empty_fp_port_uses_default(monkeypatch, blank):
    monkeypatch.setenv("FP_PORT", blank)

    settings = Settings(_env_file=None, api_keys="key-0123456789abcdef")

    assert settings.port == 8080


GIGA_RESOLUTION_CASES = [
    ({}, {"GIGA_AUTH_KEY": "dotenv"}, "dotenv"),
    ({}, {"FP_GIGA_AUTH_KEY": "alias"}, "alias"),
    ({}, {"GIGA_AUTH_KEY": "", "FP_GIGA_AUTH_KEY": "alias"}, "alias"),
    ({}, {"GIGA_AUTH_KEY": "   ", "FP_GIGA_AUTH_KEY": "alias"}, "alias"),
    ({}, {"GIGA_AUTH_KEY": "dotenv", "FP_GIGA_AUTH_KEY": "alias"}, "dotenv"),
    (
        {"GIGA_AUTH_KEY": "process"},
        {"GIGA_AUTH_KEY": "dotenv", "FP_GIGA_AUTH_KEY": "alias"},
        "process",
    ),
    ({"FP_GIGA_AUTH_KEY": "process"}, {"GIGA_AUTH_KEY": "dotenv"}, "process"),
    (
        {"GIGA_AUTH_KEY": ""},
        {"GIGA_AUTH_KEY": "dotenv", "FP_GIGA_AUTH_KEY": "alias"},
        "",
    ),
    ({"FP_GIGA_AUTH_KEY": ""}, {"GIGA_AUTH_KEY": "dotenv"}, ""),
    ({"GIGA_AUTH_KEY": "   "}, {"FP_GIGA_AUTH_KEY": "alias"}, ""),
    ({"GIGA_AUTH_KEY": ""}, {"GIGA_AUTH_KEY": "dotenv"}, ""),
    ({"FP_GIGA_AUTH_KEY": ""}, {"FP_GIGA_AUTH_KEY": "alias"}, ""),
    ({"giga_auth_key": "process"}, {"FP_GIGA_AUTH_KEY": "alias"}, "process"),
    ({}, {"giga_auth_key": "", "fp_giga_auth_key": "alias"}, "alias"),
    (
        {"GIGA_AUTH_KEY": "process", "FP_GIGA_AUTH_KEY": "alias"},
        {},
        "process",
    ),
    ({"GIGA_AUTH_KEY": "", "FP_GIGA_AUTH_KEY": "alias"}, {}, ""),
    ({}, {"GIGA_AUTH_KEY": "", "FP_GIGA_AUTH_KEY": ""}, ""),
]


@pytest.mark.parametrize(("process_env", "dotenv_env", "expected"), GIGA_RESOLUTION_CASES)
def test_resolve_giga_env_matches_settings(
    tmp_path, monkeypatch, process_env, dotenv_env, expected
):
    env_file = tmp_path / ".env"
    lines = ["FP_API_KEYS=key-0123456789abcdef"]
    lines.extend(f"{key}={value}" for key, value in dotenv_env.items())
    env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    for name, value in process_env.items():
        monkeypatch.setenv(name, value)

    settings = Settings(_env_file=str(env_file))

    assert settings.giga_auth_key.get_secret_value() == expected
    assert (resolve_giga_env(process_env, "GIGA_AUTH_KEY", dotenv_env) or "") == expected


@pytest.mark.parametrize("value", ["off", "n", "false", "0"])
def test_giga_verify_ssl_all_call_sites_agree_on_false(value, monkeypatch):
    monkeypatch.setenv("GIGA_VERIFY_SSL", value)
    settings = Settings(_env_file=None, api_keys="key-0123456789abcdef")

    assert settings.giga_verify_ssl is False
    assert up.ssl_verification_enabled({"GIGA_VERIFY_SSL": value}) is False
    findings = doctor._gigachat_findings(
        {},
        process_env={"GIGA_AUTH_KEY": "key", "GIGA_VERIFY_SSL": value},
        env_file_values={},
    )
    assert any(
        item.level == "warn" and "verification is disabled" in item.message for item in findings
    )


def test_giga_verify_ssl_invalid_is_rejected_everywhere(monkeypatch):
    monkeypatch.setenv("GIGA_VERIFY_SSL", "maybe")

    with pytest.raises(ValidationError):
        Settings(_env_file=None, api_keys="key-0123456789abcdef")
    with pytest.raises(ValueError):
        up.ssl_verification_enabled({"GIGA_VERIFY_SSL": "maybe"})
    findings = doctor._gigachat_findings(
        {},
        process_env={"GIGA_AUTH_KEY": "key", "GIGA_VERIFY_SSL": "maybe"},
        env_file_values={},
    )
    assert any(
        item.level == "error" and "GIGA_VERIFY_SSL must be a boolean" in item.message
        for item in findings
    )


def test_giga_env_names_cover_every_aliased_giga_field() -> None:
    expected = {
        f"giga_{base.removeprefix('GIGA_').lower()}": (base, f"FP_{base}")
        for base in GIGA_ENV_FIELDS
    }
    aliases: set[str] = set()
    for name, field in Settings.model_fields.items():
        if not name.startswith("giga_"):
            continue
        validation_alias = field.validation_alias
        choices = getattr(validation_alias, "choices", ())
        names = {choice for choice in choices if isinstance(choice, str)}
        assert names, f"{name} has no string AliasChoices"
        assert tuple(choices) == expected[name]
        aliases.update(names)

    assert aliases == set(GIGA_ENV_NAMES)


def test_default_alias_validation():
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            api_keys="key-0123456789abcdef",
            default_alias="not a valid alias",
        )
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            api_keys="same-key-0123456789",
            admin_api_key="same-key-0123456789",
        )


@pytest.mark.parametrize("value", ["1", "true", "TRUE", " yes ", "on", "t", "T", "y", "Y"])
def test_env_flag_accepts_pydantic_true_values(value: str) -> None:
    assert env_flag({"FP_FLAG": value}, "FP_FLAG") is True


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "f", "n", "maybe"])
def test_env_flag_rejects_non_true_values(value: str) -> None:
    assert env_flag({"FP_FLAG": value}, "FP_FLAG") is False


def test_env_flag_absent_is_false() -> None:
    assert env_flag({}, "FP_FLAG") is False


def test_dotenv_values_expand_provider_secrets(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TEST_DOTENV_KEY", raising=False)
    config_path = tmp_path / "providers.json"
    config_path.write_text(
        json.dumps(
            {
                "providers": [
                    {
                        "id": "glm",
                        "name": "GLM",
                        "base_url": "http://127.0.0.1:3001/v1",
                        "allow_insecure_http": True,
                        "api_key": "${TEST_DOTENV_KEY}",
                        "models": ["glm-4.7"],
                        "default_model": "glm-4.7",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("TEST_DOTENV_KEY=from-dotenv\n", encoding="utf-8")

    config = load_proxy_config(config_path)
    assert config.providers[0].api_key.get_secret_value() == "from-dotenv"

    monkeypatch.setenv("TEST_DOTENV_KEY", "from-real-env")
    config = load_proxy_config(config_path)
    assert config.providers[0].api_key.get_secret_value() == "from-real-env"


def test_provider_config_rejects_unknown_keys(tmp_path):
    config_path = tmp_path / "providers.json"
    config_path.write_text(
        json.dumps(
            {
                "providers": [
                    {
                        "id": "glm",
                        "name": "GLM",
                        "base_url": "http://127.0.0.1:3001/v1",
                        "api_key": "x",
                        "models": ["glm-4.7"],
                        "default_model": "glm-4.7",
                        "typo_key": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError) as exc_info:
        load_proxy_config(config_path)
    assert "typo_key" in str(exc_info.value)


@pytest.mark.asyncio
async def test_router_aliases_and_forced_provider():
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call: {request.url}")

    async with gateway(make_settings(), make_config(), handler) as (app, _client):
        router = app.state.router
        auto = router.resolve("auto")
        assert [target.provider_id for target in auto] == ["glm", "qwen", "deepseek"]
        coding = router.resolve("coding")
        assert [target.provider_id for target in coding] == ["qwen", "glm"]
        namespaced = router.resolve("qwen/qwen3.7-max")
        assert namespaced[0].provider_id == "qwen"
        assert namespaced[0].model == "qwen3.7-max"
        default_namespaced = router.resolve("glm/")
        assert default_namespaced[0].model == "glm-4.7"
        forced = router.resolve("auto", "qwen")
        assert [target.provider_id for target in forced] == ["qwen"]
        with pytest.raises(InvalidRequest):
            router.resolve("glm/glm-4.7", "qwen")
        with pytest.raises(ModelNotFound):
            router.resolve("missing/model")


@pytest.mark.asyncio
async def test_available_models_include_aliases_and_namespaces():
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call: {request.url}")

    async with gateway(make_settings(), make_config(), handler) as (app, _client):
        models = app.state.router.available_models()
        by_id = {model["id"]: model for model in models}
        assert by_id["auto"]["routing"] == [
            "glm/glm-4.7",
            "qwen/qwen3.7-max",
            "deepseek/deepseek-chat",
        ]
        assert by_id["glm/glm-4.7"]["root"] == "glm-4.7"
        assert by_id["glm/glm-4.7"]["provider"] == "glm"


def test_session_id_is_stable_and_supports_explicit_header():
    payload = {"messages": [{"role": "user", "content": "hello"}]}
    first = derive_session_id("client", payload, httpx.Headers(), "auto")
    second = derive_session_id("client", payload, httpx.Headers(), "auto")
    other = derive_session_id("client", payload, httpx.Headers(), "coding")
    assert first == second
    assert first != other
    explicit = derive_session_id(
        "client", payload, httpx.Headers({"x-agent-session": "my-session"}), "auto"
    )
    assert explicit.startswith("fp-")
    other_client = derive_session_id(
        "other-client", payload, httpx.Headers({"x-agent-session": "my-session"}), "auto"
    )
    assert other_client != explicit
    sanitized = derive_session_id(
        "client",
        payload,
        {"x-agent-session": "safe\r\nМодель"},
        "auto",
    )
    assert sanitized.startswith("fp-")
    assert sanitized != explicit
    # An unusable first explicit header must not hide a valid second one.
    fallback_headers = {
        "X-FreeProxy-Session": "///",
        "X-Agent-Session": "second-session",
    }
    second = derive_session_id("client", payload, {"x-agent-session": "second-session"}, "auto")
    assert derive_session_id("client", payload, fallback_headers, "auto") == second
    assert second != derive_session_id("client", payload, {}, "auto")


def test_ensure_private_dir_creates_nested_directory(tmp_path):
    target = tmp_path / "secrets" / "browser" / "glm"

    created = fslinks.ensure_private_dir(target)

    assert created == target
    assert target.is_dir()
    assert fslinks.ensure_private_dir(target) == target
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o700


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits only")
def test_ensure_private_dir_fails_closed_when_mode_not_applied(tmp_path, monkeypatch):
    target = tmp_path / "profile"
    target.mkdir()
    target.chmod(0o755)
    monkeypatch.setattr(fslinks, "chmod_no_follow", lambda path, mode: None)

    with pytest.raises(PermissionError, match="expected 700"):
        fslinks.ensure_private_dir(target)


# --- plaintext HTTP API key safety (issue #222) ------------------------------

KEY = "client-key-0123456789abcdef"
ADMIN = "admin-key-0123456789abcdefgh"
REMOTE = "http://remote.test:1234"
LOOPBACK = "http://127.0.0.1:18080"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("FP_", "FREEPROXY_")):
            monkeypatch.delenv(name, raising=False)


def _write_env(root: Path, values: dict[str, str]) -> Path:
    path = root / ".env"
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    return path


# --- ProviderConfig / auth-store overlay -------------------------------------


def _provider(**overrides: Any) -> ProviderConfig:
    values: dict[str, Any] = {
        "id": "custom",
        "name": "Custom",
        "base_url": "https://api.example/v1",
        "api_key": "secret-upstream-key",
        "default_model": "m",
    }
    values.update(overrides)
    return ProviderConfig(**values)


def test_allow_insecure_http_defaults_to_false() -> None:
    assert _provider().allow_insecure_http is False


def test_http_base_url_with_api_key_is_rejected_by_default() -> None:
    with pytest.raises(ValidationError, match="allow_insecure_http"):
        _provider(base_url="http://api.example/v1", api_key="secret")


def test_http_base_url_with_api_key_is_allowed_by_explicit_opt_in() -> None:
    provider = _provider(
        base_url="http://api.example/v1",
        api_key="secret",
        allow_insecure_http=True,
    )
    assert provider.allow_insecure_http is True
    assert provider.base_url == "http://api.example/v1"


def test_https_base_url_with_api_key_is_always_allowed() -> None:
    provider = _provider(base_url="https://api.example/v1", api_key="secret")
    assert provider.base_url == "https://api.example/v1"


def test_http_base_url_without_api_key_is_allowed() -> None:
    provider = ProviderConfig(
        id="native",
        name="Native",
        base_url="http://native.test",
        api_key="",
        auth_mode="none",
        auth_required=False,
        default_model="m",
    )
    assert provider.base_url == "http://native.test"
    assert provider.allow_insecure_http is False


def test_disabled_http_provider_with_api_key_is_allowed() -> None:
    provider = _provider(
        base_url="http://api.example/v1",
        api_key="secret",
        enabled=False,
    )
    assert provider.enabled is False
    assert provider.allow_insecure_http is False
    assert provider.base_url == "http://api.example/v1"


def test_auth_mode_none_http_provider_with_api_key_is_allowed() -> None:
    provider = _provider(
        base_url="http://api.example/v1",
        api_key="secret",
        auth_mode="none",
    )
    assert provider.auth_mode == "none"
    assert provider.allow_insecure_http is False
    assert provider.base_url == "http://api.example/v1"


@pytest.mark.parametrize("auth_mode", ["bearer", "x-api-key", "api-key"])
def test_enabled_http_provider_with_auth_and_key_requires_opt_in(auth_mode: str) -> None:
    with pytest.raises(ValidationError, match="allow_insecure_http"):
        _provider(
            base_url="http://api.example/v1",
            api_key="secret",
            auth_mode=auth_mode,
        )


def test_auth_store_overlay_http_base_url_requires_opt_in(tmp_path: Path) -> None:
    store_path = tmp_path / "tokens.json"
    TokenStore(store_path).upsert(
        "yandex",
        {
            "api_key": "test-yandex-key",
            "folder_id": "folder-1",
            "base_url": "http://store.example/v1",
        },
    )
    provider: dict[str, Any] = {
        "id": "yandex",
        "name": "Yandex",
        "auth_mode": "api-key",
        "auth_required": True,
        "auto_enable": True,
        "model_template": "gpt://{folder}/{model}",
        "rewrite_response_model": True,
        "discover_models": False,
        "models": ["yandexgpt-5.1"],
        "default_model": "yandexgpt-5.1",
    }
    config_path = tmp_path / "providers.json"
    config_path.write_text(
        json.dumps({"version": 1, "providers": [provider]}),
        encoding="utf-8",
    )

    with pytest.raises(ConfigurationError, match="allow_insecure_http"):
        load_proxy_config(config_path, env={}, auth_store=store_path)

    provider["allow_insecure_http"] = True
    config_path.write_text(
        json.dumps({"version": 1, "providers": [provider]}),
        encoding="utf-8",
    )
    config = load_proxy_config(config_path, env={}, auth_store=store_path)
    yandex = config.provider_map["yandex"]
    assert yandex.base_url == "http://store.example/v1"
    assert yandex.enabled is True
    assert yandex.allow_insecure_http is True


# --- Shared helper ------------------------------------------------------------


def test_helper_loopback_with_secret_warns_and_non_loopback_raises() -> None:
    warning = check_http_key_safety(LOOPBACK, has_secret=True)
    assert warning is not None
    assert "warning:" in warning
    assert KEY not in warning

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


# --- freeproxy-status ---------------------------------------------------------


def _status_handler(seen: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready", "providers": {}})
        if request.url.path == "/admin/providers":
            assert request.headers["x-admin-key"] == ADMIN
            return httpx.Response(200, json={"providers": []})
        raise AssertionError(f"unexpected path {request.url.path}")

    return handler


def _status_client(handler) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(handler),
        timeout=1.0,
        follow_redirects=False,
        trust_env=False,
    )


def test_status_loopback_http_warns_and_sends_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_env(
        tmp_path,
        {
            "FP_API_KEYS": KEY,
            "FP_ADMIN_API_KEY": ADMIN,
            "FP_HOST": "127.0.0.1",
            "FP_PORT": "18080",
        },
    )
    monkeypatch.chdir(tmp_path)
    seen: list[str] = []
    monkeypatch.setattr(status, "_new_client", lambda: _status_client(_status_handler(seen)))

    assert status.main(["--json"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["gateway"]["up"] is True
    assert "/admin/providers" in seen
    assert "warning:" in captured.err
    assert "plaintext HTTP" in captured.err
    assert KEY not in captured.out + captured.err
    assert ADMIN not in captured.out + captured.err


@pytest.mark.parametrize("as_json", [False, True])
def test_status_non_loopback_http_without_flag_sends_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    as_json: bool,
) -> None:
    _write_env(
        tmp_path,
        {
            "FP_API_KEYS": KEY,
            "FP_ADMIN_API_KEY": ADMIN,
            "FP_HOST": "127.0.0.1",
            "FP_PORT": "18080",
        },
    )
    monkeypatch.chdir(tmp_path)

    def fail() -> httpx.Client:
        raise AssertionError("unsafe target must not create an HTTP client")

    monkeypatch.setattr(status, "_new_client", fail)
    argv = ["--base-url", REMOTE] + (["--json"] if as_json else [])
    with pytest.raises(SystemExit) as excinfo:
        status.main(argv)
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    if as_json:
        payload = json.loads(captured.out)
        assert payload["ok"] is False
        assert "allow-insecure-http" in payload["error"]
        assert captured.err == ""
    else:
        assert "allow-insecure-http" in captured.err


def test_status_non_loopback_http_with_flag_warns_and_probes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_env(
        tmp_path,
        {
            "FP_API_KEYS": KEY,
            "FP_ADMIN_API_KEY": ADMIN,
            "FP_HOST": "127.0.0.1",
            "FP_PORT": "18080",
        },
    )
    monkeypatch.chdir(tmp_path)
    seen: list[str] = []
    monkeypatch.setattr(status, "_new_client", lambda: _status_client(_status_handler(seen)))

    assert status.main(["--base-url", REMOTE, "--allow-insecure-http", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["gateway"]["up"] is True
    assert seen
    assert "warning:" in captured.err


def test_status_non_loopback_http_without_keys_is_allowed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_env(
        tmp_path,
        {
            "FP_ALLOW_ANONYMOUS": "true",
            "FP_HOST": "127.0.0.1",
            "FP_PORT": "18080",
        },
    )
    monkeypatch.chdir(tmp_path)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready", "providers": {}})
        raise AssertionError(f"unexpected path {request.url.path}")

    monkeypatch.setattr(status, "_new_client", lambda: _status_client(handler))
    assert status.main(["--base-url", REMOTE, "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["gateway"]["up"] is True
    assert "warning:" not in captured.err


# --- freeproxy-check ----------------------------------------------------------


def _check_transport(seen: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"providers": {}})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "auto"}]})
        raise AssertionError(f"unexpected path {request.url.path}")

    return httpx.MockTransport(handler)


def test_check_loopback_http_warns_and_sends_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    seen: list[httpx.Request] = []
    code = check.main(
        ["--base-url", "http://127.0.0.1:8080", "--api-key", KEY, "--no-chat"],
        transport=_check_transport(seen),
    )
    captured = capsys.readouterr()
    assert code == 0
    assert seen
    assert any(req.headers.get("authorization") == f"Bearer {KEY}" for req in seen)
    assert "warning:" in captured.err
    assert KEY not in captured.out + captured.err


@pytest.mark.parametrize("as_json", [False, True])
def test_check_non_loopback_http_without_flag_sends_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    as_json: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("unsafe target must not send a request")

    argv = ["--base-url", REMOTE, "--api-key", KEY, "--no-chat"]
    if as_json:
        argv.append("--json")
    with pytest.raises(SystemExit) as excinfo:
        check.main(argv, transport=httpx.MockTransport(handler))
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    if as_json:
        payload = json.loads(captured.out)
        assert payload["ok"] is False
        assert "allow-insecure-http" in payload["error"]
        assert captured.err == ""
    else:
        assert "allow-insecure-http" in captured.err
    assert seen == []


def test_check_non_loopback_http_with_flag_warns_and_sends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    seen: list[httpx.Request] = []
    code = check.main(
        [
            "--base-url",
            REMOTE,
            "--api-key",
            KEY,
            "--no-chat",
            "--allow-insecure-http",
        ],
        transport=_check_transport(seen),
    )
    captured = capsys.readouterr()
    assert code == 0
    assert any(req.headers.get("authorization") == f"Bearer {KEY}" for req in seen)
    assert "warning:" in captured.err
    assert KEY not in captured.out + captured.err


def test_check_non_loopback_http_without_key_is_allowed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    seen: list[httpx.Request] = []
    code = check.main(
        ["--base-url", REMOTE, "--no-chat"],
        transport=_check_transport(seen),
    )
    captured = capsys.readouterr()
    assert code == 0
    assert seen
    assert all(req.headers.get("authorization") is None for req in seen)
    assert "warning:" not in captured.err


# --- freeproxy-verify ---------------------------------------------------------


class _FakeAdminClient:
    instances: list[_FakeAdminClient] = []

    def __init__(self, base_url: str, admin_key: str, timeout: float) -> None:
        self.base_url = base_url
        self.admin_key = admin_key
        self.timeout = timeout
        self.__class__.instances.append(self)

    async def aclose(self) -> None:
        return None

    async def list(self, provider: str | None = None) -> list[dict[str, Any]]:
        return []


@pytest.fixture
def fake_admin(monkeypatch: pytest.MonkeyPatch) -> type[_FakeAdminClient]:
    _FakeAdminClient.instances = []
    monkeypatch.setattr(verify_cli, "AdminClient", _FakeAdminClient)
    monkeypatch.setattr(verify_cli, "_dotenv_config", lambda: {})
    return _FakeAdminClient


def _run_verify(argv: list[str]) -> int:
    with pytest.raises(SystemExit) as excinfo:
        verify_cli.main(argv)
    return int(excinfo.value.code)


def test_verify_loopback_http_with_admin_key_warns_and_runs(
    fake_admin: type[_FakeAdminClient],
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = _run_verify(["--list", "--admin-key", ADMIN, "--base-url", "http://127.0.0.1:8080"])
    captured = capsys.readouterr()
    assert code == 0
    assert fake_admin.instances
    assert fake_admin.instances[0].admin_key == ADMIN
    assert "warning:" in captured.err
    assert ADMIN not in captured.out + captured.err


@pytest.mark.parametrize("as_json", [False, True])
def test_verify_non_loopback_http_without_flag_sends_nothing(
    fake_admin: type[_FakeAdminClient],
    capsys: pytest.CaptureFixture[str],
    as_json: bool,
) -> None:
    argv = ["--list", "--admin-key", ADMIN, "--base-url", REMOTE]
    if as_json:
        argv.append("--json")
    with pytest.raises(SystemExit) as excinfo:
        verify_cli.main(argv)
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    if as_json:
        payload = json.loads(captured.out)
        assert payload["ok"] is False
        assert "allow-insecure-http" in payload["error"]
        assert captured.err == ""
    else:
        assert "allow-insecure-http" in captured.err
    assert fake_admin.instances == []


def test_verify_non_loopback_http_with_flag_warns_and_runs(
    fake_admin: type[_FakeAdminClient],
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = _run_verify(
        [
            "--list",
            "--admin-key",
            ADMIN,
            "--base-url",
            REMOTE,
            "--allow-insecure-http",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert fake_admin.instances
    assert fake_admin.instances[0].base_url == REMOTE
    assert "warning:" in captured.err
    assert ADMIN not in captured.out + captured.err


def test_verify_non_loopback_http_without_admin_key_is_allowed(
    fake_admin: type[_FakeAdminClient],
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = _run_verify(["--list", "--base-url", REMOTE])
    captured = capsys.readouterr()
    assert code == 0
    assert fake_admin.instances
    assert "warning:" not in captured.err


# --- freeproxy-setup ----------------------------------------------------------


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home_path = tmp_path / "home"
    home_path.mkdir()
    monkeypatch.setenv("HOME", str(home_path))
    monkeypatch.setenv("USERPROFILE", str(home_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home_path / ".config"))
    monkeypatch.setattr("freeproxy.setup.agents.codex.detect_codex_version", lambda **kwargs: None)
    return home_path


def test_setup_loopback_http_warns(
    home: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert setup_cli.main(["--agent", "opencode", "--print", "--no-verify"]) == 0
    captured = capsys.readouterr()
    assert "warning:" in captured.err
    assert "plaintext HTTP" in captured.err
    assert not (home / ".config" / "opencode" / "opencode.jsonc").exists()


@pytest.mark.parametrize("extra", [["--print"], []])
def test_setup_non_loopback_http_without_flag_refuses(
    tmp_path: Path,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
) -> None:
    target = tmp_path / "opencode.jsonc"
    argv = [
        "--agent",
        "opencode",
        "--path",
        str(target),
        "--base-url",
        "http://remote.test:8080/v1",
        "--no-verify",
        *extra,
    ]
    with pytest.raises(SystemExit) as excinfo:
        setup_cli.main(argv)
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert "allow-insecure-http" in captured.err
    assert "plaintext HTTP" in captured.err
    assert captured.out == ""
    assert not target.exists()


def test_setup_non_loopback_http_with_flag_warns_and_prints(
    tmp_path: Path,
    home: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "opencode.jsonc"
    assert (
        setup_cli.main(
            [
                "--agent",
                "opencode",
                "--path",
                str(target),
                "--base-url",
                "http://remote.test:8080/v1",
                "--no-verify",
                "--print",
                "--allow-insecure-http",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "http://remote.test:8080/v1" in captured.out
    assert "warning:" in captured.err
    assert not target.exists()
