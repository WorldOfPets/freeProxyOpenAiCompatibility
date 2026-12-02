from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from freeproxy.config import ProviderConfig, ProxyConfig, Settings, load_proxy_config
from freeproxy.doctor import WARN, run_checks
from freeproxy.services.proxy import trim_demo_payload

from .conftest import completion, gateway, json_body, make_settings, sse_response

ROOT = Path(__file__).resolve().parents[1]


def _load_registry(name: str = "providers.json", **env: str) -> ProxyConfig:
    return load_proxy_config(ROOT / "config" / name, env=env)


def _demo_config(*, max_rpm: int = 100, max_requests_per_day: int = 10) -> ProxyConfig:
    provider = ProviderConfig(
        id="pollinations",
        name="Pollinations Classic (demo, no auth)",
        base_url="https://text.pollinations.ai",
        api_key="",
        auth_mode="none",
        auth_required=False,
        demo=True,
        prefix="pollinations",
        enabled=True,
        models=["openai-fast"],
        default_model="openai-fast",
        models_path="/models",
        chat_path="/openai",
        health_url="https://text.pollinations.ai/models",
        max_rpm=max_rpm,
        max_requests_per_day=max_requests_per_day,
        max_concurrency=1,
        timeout_seconds=30,
        inject_max_tokens=False,
        supports_tools=False,
    )
    return ProxyConfig(providers=[provider], aliases={"auto": ["pollinations/openai-fast"]})


def test_shipped_demo_provider_is_opt_in_and_secretless() -> None:
    config = _load_registry()
    provider = config.provider_map["pollinations"]

    assert provider.enabled is False
    assert provider.demo is True
    assert provider.auth_mode == "none"
    assert provider.auth_required is False
    assert provider.api_key.get_secret_value() == ""
    assert provider.base_url == "https://text.pollinations.ai"
    assert provider.chat_path == "/openai"
    assert provider.models_path == "/models"
    assert provider.default_model == "openai-fast"
    assert provider.max_rpm == 60
    assert provider.max_requests_per_day == 1000
    assert provider.max_concurrency == 1
    assert provider.queue_timeout_seconds == 120
    assert provider.extra_headers == {}
    assert provider.prefix == "pollinations"

    # The demo is never part of a fallback alias; it is only reachable by its
    # fully qualified model name after an explicit opt-in.
    assert all("pollinations" not in targets for targets in config.aliases.values())


def test_docker_registry_is_identical() -> None:
    assert (ROOT / "config" / "providers.json").read_bytes() == (
        ROOT / "config" / "providers.docker.json"
    ).read_bytes()
    assert _load_registry("providers.docker.json").provider_map["pollinations"].enabled is False


@pytest.mark.parametrize("value", ["true", "1", "yes", "ON"])
def test_demo_opt_in_enables_provider(value: str) -> None:
    config = _load_registry(FP_DEMO_PROVIDER=value)
    assert config.provider_map["pollinations"].enabled is True


@pytest.mark.parametrize("value", ["false", "0", "no", "", "maybe"])
def test_demo_opt_out_keeps_provider_disabled(value: str) -> None:
    config = _load_registry(FP_DEMO_PROVIDER=value)
    assert config.provider_map["pollinations"].enabled is False


@pytest.mark.asyncio
async def test_demo_model_is_not_routable_without_opt_in(auth_headers) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"upstream must not be called: {request.url}")

    payload = {
        "model": "pollinations/openai-fast",
        "messages": [{"role": "user", "content": "ping"}],
    }
    async with gateway(make_settings(), _load_registry(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"


@pytest.mark.asyncio
async def test_demo_request_sends_no_client_credentials_upstream(auth_headers) -> None:
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return completion(model="openai-fast", content="pong")

    payload = {
        "model": "pollinations/openai-fast",
        "messages": [{"role": "user", "content": "ping"}],
    }
    client_headers = {
        **auth_headers,
        "Cookie": "session=must-not-leak",
        "X-Custom-Client": "must-not-leak",
    }
    async with gateway(make_settings(), _demo_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=client_headers)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "pong"
    assert response.headers["x-freeproxy-provider"] == "pollinations"
    runtime = app.state.runtimes["pollinations"]
    assert runtime.status()["demo"] is True
    assert runtime.http.client.trust_env is False
    assert len(seen) == 1
    request = seen[0]
    assert request.url == httpx.URL("https://text.pollinations.ai/openai")
    assert "authorization" not in request.headers
    assert "x-api-key" not in request.headers
    assert "x-agent-session" not in request.headers
    assert "cookie" not in request.headers
    assert "x-custom-client" not in request.headers
    assert json_body(request)["model"] == "openai-fast"


@pytest.mark.asyncio
async def test_demo_streaming_is_passed_through(auth_headers) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept"] == "text/event-stream"
        return sse_response()

    payload = {
        "model": "pollinations/openai-fast",
        "messages": [{"role": "user", "content": "ping"}],
        "stream": True,
    }
    async with (
        gateway(make_settings(), _demo_config(), handler) as (_app, client),
        client.stream(
            "POST", "/v1/chat/completions", json=payload, headers=auth_headers
        ) as response,
    ):
        body = b"".join([chunk async for chunk in response.aiter_bytes()])

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert b"[DONE]" in body


@pytest.mark.asyncio
async def test_demo_upstream_402_keeps_retry_after_and_hint(auth_headers) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            402,
            headers={"Retry-After": "3600"},
            json={"error": {"message": "daily limit reached", "code": "quota_exhausted"}},
        )

    payload = {
        "model": "pollinations/openai-fast",
        "messages": [{"role": "user", "content": "ping"}],
    }
    async with gateway(make_settings(), _demo_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 402
    assert response.headers["retry-after"] == "3600"
    assert response.headers["x-freeproxy-upstream-status"] == "402"
    body = response.json()
    assert body["error"]["code"] == "quota_exhausted"
    assert "quota" in body["error"]["hint"].lower()


@pytest.mark.asyncio
async def test_demo_upstream_429_keeps_retry_after(auth_headers) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="slow down", headers={"Retry-After": "30"})

    payload = {
        "model": "pollinations/openai-fast",
        "messages": [{"role": "user", "content": "ping"}],
    }
    async with gateway(make_settings(), _demo_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 429
    assert response.headers["retry-after"] == "30"
    assert response.json()["error"]["code"] == "rate_limit_exceeded"


@pytest.mark.asyncio
async def test_demo_upstream_401_becomes_unavailable_without_leaking_keys(auth_headers) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers
        assert "x-api-key" not in request.headers
        return httpx.Response(401, json={"error": {"message": "unauthorized"}})

    payload = {
        "model": "pollinations/openai-fast",
        "messages": [{"role": "user", "content": "ping"}],
    }
    async with gateway(make_settings(), _demo_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "provider_unavailable"
    assert "test-key-0123456789abcdef" not in response.text


@pytest.mark.asyncio
async def test_demo_daily_quota_stops_after_ten_requests(auth_headers) -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return completion(model="openai-fast")

    payload = {
        "model": "pollinations/openai-fast",
        "messages": [{"role": "user", "content": "ping"}],
    }
    async with gateway(make_settings(), _demo_config(), handler) as (app, client):
        for _ in range(10):
            response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
            assert response.status_code == 200
        limited = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        daily = app.state.runtimes["pollinations"].status()["daily"]

    assert calls == 10
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "rate_limit_exceeded"
    assert daily["limit"] == 10
    assert daily["used"] == 10
    assert daily["remaining"] == 0


@pytest.mark.asyncio
async def test_anonymous_daily_quota_is_separate_from_keyed_quota() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return completion(model="openai-fast")

    payload = {
        "model": "pollinations/openai-fast",
        "messages": [{"role": "user", "content": "ping"}],
    }
    settings = make_settings(
        api_keys="",
        allow_anonymous=True,
        client_daily_requests=1000,
        anonymous_daily_requests=2,
    )
    async with gateway(settings, _demo_config(), handler) as (app, client):
        for _ in range(2):
            response = await client.post("/v1/chat/completions", json=payload)
            assert response.status_code == 200
        limited = await client.post("/v1/chat/completions", json=payload)
        snapshot = app.state.client_limiter.snapshot()

    assert calls == 2
    assert limited.status_code == 429
    assert limited.headers["x-ratelimit-daily-limit"] == "2"
    # The anonymous quota is separate; the keyed client quota stays at 1000.
    assert snapshot["clients_daily"] == []
    assert snapshot["anonymous_daily"][0]["limit"] == 2


@pytest.mark.asyncio
async def test_keyed_client_keeps_client_daily_quota(auth_headers) -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return completion(model="openai-fast")

    payload = {
        "model": "pollinations/openai-fast",
        "messages": [{"role": "user", "content": "ping"}],
    }
    settings = make_settings(
        client_daily_requests=2,
        anonymous_daily_requests=1,
    )
    async with gateway(settings, _demo_config(), handler) as (app, client):
        for _ in range(2):
            response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
            assert response.status_code == 200
        limited = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        snapshot = app.state.client_limiter.snapshot()

    assert calls == 2
    assert limited.status_code == 429
    assert limited.headers["x-ratelimit-daily-limit"] == "2"
    assert snapshot["clients_daily"][0]["limit"] == 2
    assert snapshot["anonymous_daily"] == []


def test_anonymous_mode_rejects_non_loopback_host() -> None:
    with pytest.raises(ValidationError, match="loopback"):
        Settings(_env_file=None, api_keys="", allow_anonymous=True, host="0.0.0.0")

    settings = Settings(
        _env_file=None,
        api_keys="",
        allow_anonymous=True,
        host="127.0.0.1",
        anonymous_daily_requests=5,
    )
    assert settings.allow_anonymous is True
    assert settings.anonymous_daily_requests == 5


def test_demo_launchers_use_loopback_and_separate_anonymous_quota() -> None:
    cmd = (ROOT / "Запустить_шлюз.cmd").read_text(encoding="utf-8")
    shell = (ROOT / "start-gateway.sh").read_text(encoding="utf-8")

    for script in (cmd, shell):
        assert "FP_HOST=127.0.0.1" in script or "FP_HOST:=127.0.0.1" in script
        assert "0.0.0.0" not in script
        assert (
            "FP_ANONYMOUS_DAILY_REQUESTS=5" in script or "FP_ANONYMOUS_DAILY_REQUESTS:=5" in script
        )
        assert "FP_CLIENT_DAILY_REQUESTS=5" not in script
        assert "FP_CLIENT_DAILY_REQUESTS:=5" not in script


def _write_doctor_setup(tmp_path: Path, *, demo_opt_in: bool = False) -> None:
    registry = tmp_path / "config" / "providers.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "providers": [
                    {
                        "id": "pollinations",
                        "name": "Pollinations Classic (demo, no auth)",
                        "base_url": "https://text.pollinations.ai",
                        "auth_mode": "none",
                        "auth_required": False,
                        "demo": True,
                        "enabled": False,
                        "models": ["openai-fast"],
                        "default_model": "openai-fast",
                    },
                    {
                        "id": "giga",
                        "name": "GigaChat",
                        "base_url": "https://api.giga.chat/v1",
                        "auth_mode": "none",
                        "auth_required": False,
                        "models": ["GigaChat-Pro"],
                        "default_model": "GigaChat-Pro",
                    },
                ],
                "aliases": {"auto": ["giga/GigaChat-Pro"]},
            }
        ),
        encoding="utf-8",
    )
    values = [
        "FP_API_KEYS=client-key-0123456789abcdef",
        f"FP_PROVIDERS_FILE={registry}",
    ]
    if demo_opt_in:
        values.append("FP_DEMO_PROVIDER=true")
    (tmp_path / ".env").write_text("\n".join(values) + "\n", encoding="utf-8")


def _demo_findings(tmp_path: Path) -> list:
    return [
        item
        for item in run_checks(include_network=False, cwd=tmp_path)
        if "Demo provider" in item.message
    ]


def test_doctor_warns_only_when_demo_is_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FP_DEMO_PROVIDER", raising=False)
    _write_doctor_setup(tmp_path)
    assert not _demo_findings(tmp_path)

    _write_doctor_setup(tmp_path, demo_opt_in=True)
    findings = _demo_findings(tmp_path)
    assert len(findings) == 1
    assert findings[0].level == WARN
    assert "pollinations" in findings[0].message


def test_demo_payload_trims_tools_and_long_prompt() -> None:
    payload = {
        "model": "pollinations/openai-fast",
        "tools": [{"type": "function", "function": {"name": "x" * 5000}}],
        "tool_choice": "auto",
        "max_tokens": 8192,
        "messages": [
            {"role": "system", "content": "S" * 5000},
            {"role": "user", "content": "U" * 4000},
            {"role": "assistant", "content": "A" * 4000},
            {"role": "user", "content": "привет"},
        ],
    }

    trimmed = trim_demo_payload(payload)

    assert "tools" not in trimmed
    assert "tool_choice" not in trimmed
    assert trimmed["max_tokens"] == 1024
    assert sum(len(m["content"]) for m in trimmed["messages"]) <= 12000
    assert all(len(m["content"]) <= 2000 for m in trimmed["messages"])
    assert trimmed["messages"][-1] == {"role": "user", "content": "привет"}
