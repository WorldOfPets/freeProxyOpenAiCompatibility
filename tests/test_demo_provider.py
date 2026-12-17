from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from freeproxy import demo
from freeproxy.config import ProviderConfig, ProxyConfig, Settings, load_proxy_config
from freeproxy.doctor import WARN, run_checks
from freeproxy.errors import ConfigurationError
from freeproxy.services.proxy import trim_demo_payload

from .conftest import completion, gateway, json_body, make_config, make_settings, sse_response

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
async def test_models_endpoint_hides_demo_until_opt_in(auth_headers) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"discovery must not be requested: {request.url}")

    async with gateway(make_settings(), _load_registry(), handler) as (_app, client):
        disabled = await client.get("/v1/models", headers=auth_headers)
    async with gateway(make_settings(), _load_registry(FP_DEMO_PROVIDER="true"), handler) as (
        _app,
        client,
    ):
        enabled = await client.get("/v1/models", headers=auth_headers)

    assert disabled.status_code == 200
    assert enabled.status_code == 200
    disabled_ids = {item["id"] for item in disabled.json()["data"]}
    enabled_ids = {item["id"] for item in enabled.json()["data"]}
    assert "pollinations/openai-fast" not in disabled_ids
    assert "pollinations/openai-fast" in enabled_ids


@pytest.mark.asyncio
async def test_demo_only_lists_demo_model_and_hides_normal_routes(auth_headers) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"upstream must not be called: {request.url}")

    config = _load_registry(FP_DEMO_PROVIDER="true", FP_DEMO_ONLY="1")
    payload = {"messages": [{"role": "user", "content": "ping"}]}

    async with gateway(make_settings(), config, handler) as (_app, client):
        listed = await client.get("/v1/models", headers=auth_headers)
        auto = await client.post(
            "/v1/chat/completions", json={**payload, "model": "auto"}, headers=auth_headers
        )
        glm = await client.post(
            "/v1/chat/completions",
            json={**payload, "model": "glm/glm-5.3-flash"},
            headers=auth_headers,
        )

    assert listed.status_code == 200
    assert {item["id"] for item in listed.json()["data"]} == {"pollinations/openai-fast"}
    for response in (auto, glm):
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "model_not_found"


@pytest.mark.asyncio
async def test_disabled_demo_is_not_contacted_for_discovery() -> None:
    requested: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request)
        return httpx.Response(200, json={"data": [{"id": "openai-fast"}]})

    config = _demo_config()
    config.providers[0].enabled = False
    async with gateway(make_settings(), config, handler, start_discovery=True):
        await asyncio.sleep(0.05)

    assert requested == []


@pytest.mark.asyncio
async def test_enabled_provider_is_contacted_for_discovery() -> None:
    discovered = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/models"
        discovered.set()
        return httpx.Response(200, json={"data": [{"id": "openai-fast"}]})

    async with gateway(make_settings(), _demo_config(), handler, start_discovery=True):
        await asyncio.wait_for(discovered.wait(), timeout=1)

    assert discovered.is_set()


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
    assert "disable the demo provider" in body["error"]["hint"].lower()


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


def _prepare_demo_tree(tmp_path: Path, *, template: bytes | None = None) -> tuple[Path, Path]:
    examples = tmp_path / "examples"
    examples.mkdir()
    demo_config = examples / "opencode.demo.jsonc"
    demo_config.write_bytes(
        template
        if template is not None
        else (ROOT / "examples" / "opencode.demo.jsonc").read_bytes()
    )
    return demo_config, tmp_path / "opencode.jsonc"


def _capture_gateway_call(
    monkeypatch: pytest.MonkeyPatch,
    *,
    result: int | BaseException = 0,
) -> list[tuple[list[str], dict[str, str], Path | None]]:
    calls: list[tuple[list[str], dict[str, str], Path | None]] = []

    def fake_call(
        command: list[str],
        env: dict[str, str] | None = None,
        *,
        cwd: Path | None = None,
    ) -> int:
        assert env is not None
        calls.append((command, env, cwd))
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(demo.subprocess, "call", fake_call)
    return calls


@pytest.fixture(autouse=True)
def clean_demo_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("FP_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("freeproxy.doctor._probe_browser_executable", lambda executable: True)


def test_demo_launcher_refuses_explicit_opt_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    root = tmp_path / "opencode.jsonc"
    root.write_text("user config\n", encoding="utf-8")
    (tmp_path / ".env").write_text(
        "export FP_ALLOW_ANONYMOUS=false\nexport FP_DEMO_PROVIDER=false\n",
        encoding="utf-8",
    )
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 1

    assert calls == []
    assert root.read_text(encoding="utf-8") == "user config\n"
    assert list(tmp_path.glob("opencode.jsonc.normal-backup-*")) == []
    assert "FP_DEMO_PROVIDER" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["", "f", "n", "maybe"], ids=["empty", "f", "n", "maybe"])
def test_demo_launcher_refuses_any_non_true_opt_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    (tmp_path / ".env").write_bytes(f"FP_DEMO_PROVIDER={value}\n".encode())
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 1

    assert calls == []
    assert "FP_DEMO_PROVIDER" in capsys.readouterr().err


def test_demo_launcher_refuses_case_insensitive_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    (tmp_path / ".env").write_bytes(b"fp_demo_provider=false\n")
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 1
    assert calls == []


def test_demo_launcher_refuses_empty_export_shadowing_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    (tmp_path / ".env").write_bytes(b"FP_DEMO_PROVIDER=false\n")
    monkeypatch.setenv("FP_DEMO_PROVIDER", "")
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 1
    assert calls == []


def test_demo_launcher_refuses_empty_export_shadowing_true_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    (tmp_path / ".env").write_bytes(b"FP_DEMO_PROVIDER=true\n")
    monkeypatch.setenv("FP_DEMO_PROVIDER", "")
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 1
    assert calls == []


def test_demo_launcher_reads_dotenv_from_checkout_root_in_subdirectory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _prepare_demo_tree(tmp_path)
    root_config = tmp_path / "opencode.jsonc"
    root_config.write_text("user config\n", encoding="utf-8")
    (tmp_path / ".env").write_text("FP_DEMO_PROVIDER=false\n", encoding="utf-8")
    subdir = tmp_path / "sub" / "dir"
    subdir.mkdir(parents=True)
    monkeypatch.chdir(subdir)
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 1

    assert calls == []
    assert root_config.read_text(encoding="utf-8") == "user config\n"
    assert list(tmp_path.glob("opencode.jsonc.normal-backup-*")) == []
    err = capsys.readouterr().err
    assert "FP_DEMO_PROVIDER" in err
    assert "1/true/yes/on/t/y" in err


def test_demo_launcher_starts_child_from_checkout_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    demo_config, root_config = _prepare_demo_tree(tmp_path)
    (tmp_path / ".env").write_text("FP_DEMO_PROVIDER=true\n", encoding="utf-8")
    subdir = tmp_path / "sub"
    subdir.mkdir()
    monkeypatch.chdir(subdir)
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 0

    assert len(calls) == 1
    assert calls[0][2] == tmp_path.resolve()
    assert root_config.read_bytes() == demo_config.read_bytes()


def test_demo_launcher_process_env_overrides_dotenv_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    demo_config, root = _prepare_demo_tree(tmp_path)
    (tmp_path / ".env").write_text("FP_DEMO_PROVIDER=false\n", encoding="utf-8")
    monkeypatch.setenv("FP_DEMO_PROVIDER", "true")
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 0

    assert len(calls) == 1
    assert calls[0][1]["FP_DEMO_PROVIDER"] == "true"
    assert root.read_bytes() == demo_config.read_bytes()


def test_demo_launcher_refuses_bom_with_false_opt_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    root_config = tmp_path / "opencode.jsonc"
    root_config.write_text("user config\n", encoding="utf-8")
    (tmp_path / ".env").write_bytes(b"\xef\xbb\xbfFP_DEMO_PROVIDER=false\n")
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 1

    assert calls == []
    assert root_config.read_text(encoding="utf-8") == "user config\n"
    assert list(tmp_path.glob("opencode.jsonc.normal-backup-*")) == []
    assert "FP_DEMO_PROVIDER" in capsys.readouterr().err


@pytest.mark.parametrize(
    "env_bytes",
    [
        b"\xef\xbb\xbfFP_DEMO_PROVIDER=true\n",
        b"\tFP_DEMO_PROVIDER=true\n",
        b"fp_demo_provider=true\n",
        b"FP_DEMO_PROVIDER=t\n",
    ],
    ids=["utf8-bom", "tab-indented", "lowercase", "letter-t"],
)
def test_demo_launcher_honours_dotenv_syntax(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_bytes: bytes
) -> None:
    monkeypatch.chdir(tmp_path)
    demo_config, root = _prepare_demo_tree(tmp_path)
    root.write_text("user config\n", encoding="utf-8")
    (tmp_path / ".env").write_bytes(env_bytes)
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 0

    assert len(calls) == 1
    command, child_env, cwd = calls[0]
    assert command[1:] == ["-m", "freeproxy"]
    assert cwd == tmp_path.resolve()
    assert child_env["FP_DEMO_PROVIDER"] == "true"
    assert child_env["FP_ALLOW_ANONYMOUS"] == "true"
    assert child_env["FP_ANONYMOUS_DAILY_REQUESTS"] == "5"
    assert child_env["FP_DEMO_ONLY"] == "1"
    assert child_env["FP_CORS_ORIGINS"] == ""
    assert root.read_bytes() == demo_config.read_bytes()
    backups = sorted(tmp_path.glob("opencode.jsonc.normal-backup-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "user config\n"


def test_demo_launcher_clears_client_keys_and_forces_loopback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    (tmp_path / ".env").write_text(
        "FP_API_KEYS=client-key-0123456789abcdef\nFP_ALLOW_ANONYMOUS=false\nFP_CORS_ORIGINS=*\n",
        encoding="utf-8",
    )
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 0

    child_env = calls[0][1]
    assert child_env["FP_API_KEYS"] == ""
    assert child_env["FP_ALLOW_ANONYMOUS"] == "true"
    assert child_env["FP_HOST"] == "127.0.0.1"
    assert child_env["FP_ANONYMOUS_DAILY_REQUESTS"] == "5"
    assert child_env["FP_DEMO_ONLY"] == "1"
    assert child_env["FP_CORS_ORIGINS"] == ""
    assert "FP_API_KEYS" in capsys.readouterr().out


def test_demo_child_env_clears_keys_for_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    (tmp_path / ".env").write_text(
        "FP_API_KEYS=client-key-0123456789abcdef\nFP_ALLOW_ANONYMOUS=false\nFP_CORS_ORIGINS=*\n",
        encoding="utf-8",
    )
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 0

    child_env = calls[0][1]
    for name, value in child_env.items():
        if name.startswith(("FP_", "GIGA_")):
            monkeypatch.setenv(name, value)
    settings = Settings(_env_file=tmp_path / ".env")

    assert settings.api_key_list == []
    assert settings.cors_origins == ""


def test_demo_launcher_installs_byte_identical_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    template = b'{\r\n  "model": "freeproxy-demo/pollinations-demo"\r\n}\r\n'
    demo_config, root = _prepare_demo_tree(tmp_path, template=template)
    root.write_bytes(b'{\r\n  "model": "freeproxy/auto"\r\n}\r\n')
    _capture_gateway_call(monkeypatch)

    assert demo.main() == 0

    # Byte-for-byte, including CRLF: a text-mode rewrite would produce LF here.
    assert demo_config.read_bytes() == template
    assert root.read_bytes() == template


def test_demo_launcher_installs_config_once_then_numbers_backups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    demo_config, root = _prepare_demo_tree(tmp_path)
    root.write_text("user config A\n", encoding="utf-8")
    _capture_gateway_call(monkeypatch)

    assert demo.main() == 0
    backups = sorted(tmp_path.glob("opencode.jsonc.normal-backup-*"))
    assert len(backups) == 1
    assert backups[0].name == "opencode.jsonc.normal-backup-1"
    assert backups[0].read_text(encoding="utf-8") == "user config A\n"
    assert root.read_bytes() == demo_config.read_bytes()

    # An identical demo config means another run must not create a new backup.
    assert demo.main() == 0
    assert sorted(tmp_path.glob("opencode.jsonc.normal-backup-*")) == backups

    # A freshly written normal config is backed up under the next free index.
    root.write_text("user config B\n", encoding="utf-8")
    assert demo.main() == 0
    backups = sorted(tmp_path.glob("opencode.jsonc.normal-backup-*"))
    assert [path.name for path in backups] == [
        "opencode.jsonc.normal-backup-1",
        "opencode.jsonc.normal-backup-2",
    ]
    assert backups[1].read_text(encoding="utf-8") == "user config B\n"
    assert root.read_bytes() == demo_config.read_bytes()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes are not enforced on Windows")
def test_demo_backup_file_mode_is_private(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    root = tmp_path / "opencode.jsonc"
    root.write_text("user config\n", encoding="utf-8")
    os.chmod(root, 0o644)
    _capture_gateway_call(monkeypatch)

    assert demo.main() == 0

    backup = tmp_path / "opencode.jsonc.normal-backup-1"
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600


def test_demo_launcher_refuses_symlinked_opencode_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    target = tmp_path / "elsewhere.jsonc"
    target.write_text("user config\n", encoding="utf-8")
    root = tmp_path / "opencode.jsonc"
    try:
        os.symlink(target, root)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create a symlink in this environment: {exc}")
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 1

    assert calls == []
    assert root.is_symlink()
    assert target.read_text(encoding="utf-8") == "user config\n"


def test_demo_launcher_refuses_symlinked_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    examples = tmp_path / "examples"
    examples.mkdir()
    target = tmp_path / "template.jsonc"
    target.write_bytes(b'{\n  "model": "freeproxy-demo/pollinations-demo"\n}\n')
    demo_config = examples / "opencode.demo.jsonc"
    try:
        os.symlink(target, demo_config)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create a symlink in this environment: {exc}")
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 1

    assert calls == []
    assert not (tmp_path / "opencode.jsonc").exists()


def test_demo_launcher_refuses_non_regular_opencode_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    (tmp_path / "opencode.jsonc").mkdir()
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 1

    assert calls == []


def test_demo_launcher_refuses_dotenv_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    root = tmp_path / "opencode.jsonc"
    root.write_text("user config\n", encoding="utf-8")
    (tmp_path / ".env").mkdir()
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 1

    captured = capsys.readouterr()
    assert "not a regular file" in captured.err
    assert "Starting FreeProxyAPI" not in captured.out
    assert calls == []
    assert root.read_text(encoding="utf-8") == "user config\n"
    assert list(tmp_path.glob("opencode.jsonc.normal-backup-*")) == []


def test_demo_launcher_removes_backup_when_install_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    root = tmp_path / "opencode.jsonc"
    root.write_text("user config\n", encoding="utf-8")
    calls = _capture_gateway_call(monkeypatch)

    def fail_write(path: Path, content: bytes) -> None:
        raise OSError("simulated write failure")

    monkeypatch.setattr(demo, "atomic_write_bytes", fail_write)

    assert demo.main() == 1

    captured = capsys.readouterr()
    assert "simulated write failure" in captured.err
    assert "Starting FreeProxyAPI" not in captured.out
    assert calls == []
    assert root.read_text(encoding="utf-8") == "user config\n"
    assert list(tmp_path.glob("opencode.jsonc.normal-backup-*")) == []


def test_demo_launcher_reports_missing_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(demo, "_candidate_roots", lambda: [tmp_path.resolve()])
    root = tmp_path / "opencode.jsonc"
    root.write_bytes(b"user config\n")
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 1

    assert calls == []
    assert root.read_bytes() == b"user config\n"
    err = capsys.readouterr().err
    assert "checkout" in err.lower()
    assert "Traceback" not in err


def test_demo_launcher_rejects_parent_without_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parent = tmp_path / "project"
    subdir = parent / "sub" / "dir"
    subdir.mkdir(parents=True)
    root = parent / "opencode.jsonc"
    root.write_text("user config\n", encoding="utf-8")
    (parent / ".env").write_text("FP_DEMO_PROVIDER=false\n", encoding="utf-8")
    monkeypatch.chdir(subdir)
    # Simulate an unrelated parent: no examples/opencode.demo.jsonc anywhere.
    monkeypatch.setattr(
        demo,
        "_candidate_roots",
        lambda: [subdir.resolve(), parent.resolve(), tmp_path.resolve()],
    )
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 1

    assert calls == []
    assert root.read_text(encoding="utf-8") == "user config\n"
    assert list(parent.glob("opencode.jsonc.normal-backup-*")) == []
    err = capsys.readouterr().err
    assert "Demo OpenCode config not found" in err
    assert "checkout" in err.lower()
    assert "FP_DEMO_PROVIDER" not in err


def test_demo_launcher_reports_non_utf8_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    (tmp_path / ".env").write_bytes(b"\xff\xfeFP_DEMO_PROVIDER=true\n")
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 1

    assert calls == []
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert "hint:" in err


@pytest.mark.skipif(
    os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0,
    reason="cannot make a file unreadable for its owner here",
)
def test_demo_launcher_reports_unreadable_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    env_path = tmp_path / ".env"
    env_path.write_text("FP_DEMO_PROVIDER=true\n", encoding="utf-8")
    env_path.chmod(0o000)
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 1

    assert calls == []
    assert "Traceback" not in capsys.readouterr().err


def test_demo_launcher_reports_non_utf8_opencode_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    root = tmp_path / "opencode.jsonc"
    root.write_bytes(b"\xff\xfeuser config")
    calls = _capture_gateway_call(monkeypatch)

    assert demo.main() == 1

    assert calls == []
    assert root.read_bytes() == b"\xff\xfeuser config"
    assert list(tmp_path.glob("opencode.jsonc.normal-backup-*")) == []
    err = capsys.readouterr().err
    assert "UTF-8" in err
    assert "Traceback" not in err


def test_demo_gateway_exit_code_propagates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    calls = _capture_gateway_call(monkeypatch, result=7)

    assert demo.main() == 7
    assert len(calls) == 1


def test_demo_keyboard_interrupt_returns_130(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    _capture_gateway_call(monkeypatch, result=KeyboardInterrupt())

    assert demo.main() == 130


def test_demo_launcher_prints_restore_hint_on_child_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    demo_config, root_config = _prepare_demo_tree(tmp_path)
    # Identical config: install is a no-op and creates no extra backup.
    root_config.write_bytes(demo_config.read_bytes())
    older = tmp_path / "opencode.jsonc.normal-backup-9"
    newer = tmp_path / "opencode.jsonc.normal-backup-1"
    older.write_text("older\n", encoding="utf-8")
    newer.write_text("newer\n", encoding="utf-8")
    os.utime(older, (1_000_000, 1_000_000))
    os.utime(newer, (2_000_000, 2_000_000))
    _capture_gateway_call(monkeypatch, result=1)

    assert demo.main() == 1

    err = capsys.readouterr().err
    assert "copy the newest backup" in err
    assert os.fspath(newer) in err
    assert os.fspath(root_config) in err
    assert "normal-backup-9" not in err
    assert "git status" not in err
    assert "cp " not in err


def test_demo_launcher_skips_restore_hint_when_wrapped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    (tmp_path / "opencode.jsonc").write_text("user config\n", encoding="utf-8")
    monkeypatch.setenv("FP_DEMO_WRAPPED", "1")
    calls = _capture_gateway_call(monkeypatch, result=1)

    assert demo.main() == 1

    assert "FP_DEMO_WRAPPED" not in calls[0][1]
    assert "copy the newest backup" not in capsys.readouterr().err


def test_demo_restore_hint_skips_unreadable_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    readable = tmp_path / "opencode.jsonc.normal-backup-1"
    unreadable = tmp_path / "opencode.jsonc.normal-backup-2"
    readable.write_text("readable\n", encoding="utf-8")
    unreadable.write_text("unreadable\n", encoding="utf-8")
    real_stat = Path.stat

    def fake_stat(self: Path, *args: object, **kwargs: object) -> os.stat_result:
        if self.name == unreadable.name:
            raise OSError("simulated stat failure")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)
    demo._print_restore_hint(tmp_path)

    err = capsys.readouterr().err
    assert os.fspath(readable) in err
    assert unreadable.name not in err


def test_demo_launcher_prints_no_restore_hint_without_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    _capture_gateway_call(monkeypatch, result=1)

    assert demo.main() == 1

    assert "normal-backup" not in capsys.readouterr().err


def test_demo_launcher_prints_no_restore_hint_on_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _prepare_demo_tree(tmp_path)
    (tmp_path / "opencode.jsonc").write_text("user config\n", encoding="utf-8")
    _capture_gateway_call(monkeypatch)

    assert demo.main() == 0

    err = capsys.readouterr().err
    assert "pick a backup by modification time" not in err


def test_demo_launchers_are_thin_wrappers() -> None:
    cmd = (ROOT / "Запустить_демо.cmd").read_text(encoding="utf-8")
    shell = (ROOT / "start-demo.sh").read_text(encoding="utf-8")

    for script in (cmd, shell):
        assert "freeproxy-demo" in script
        assert "grep" not in script
        assert "findstr" not in script
        assert "set_demo_default" not in script
        assert "copy /Y" not in script
        assert "eval" not in script
        assert "opencode.demo.jsonc" not in script
    assert "pause" in cmd
    assert "failed with exit code" in cmd
    assert 'if exist "opencode.jsonc.normal-backup-*"' in cmd
    assert "pick a backup by modification time" in cmd
    assert "dir /o:-d opencode.jsonc.normal-backup-*" in cmd
    assert "chosen-backup" in cmd
    assert "if ls opencode.jsonc.normal-backup-*" in shell
    assert "pick a backup by modification time" in shell
    assert "ls -lt opencode.jsonc.normal-backup-*" in shell
    assert "cp <chosen-backup> opencode.jsonc" in shell
    assert "highest N" not in shell
    assert "FP_DEMO_WRAPPED" in shell
    assert "FP_DEMO_WRAPPED" in cmd

    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "opencode.jsonc.normal-backup-*" in gitignore


def _bash_for_tests() -> str | None:
    # Prefer Git Bash on Windows.  C:\Windows\System32\bash.exe is WSL, which
    # cannot run a script from a Windows temporary directory by its C:\ path.
    for candidate in (
        Path(r"C:\Program Files\Git\bin\bash.exe"),
        Path(r"C:\Program Files\Git\usr\bin\bash.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("bash")
    if found and "system32" in found.lower():
        return None
    return found


def _run_shell_wrapper(tmp_path: Path, *, with_backup: bool) -> subprocess.CompletedProcess[str]:
    bash = _bash_for_tests()
    assert bash is not None
    (tmp_path / "start-demo.sh").write_bytes((ROOT / "start-demo.sh").read_bytes())
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    fake_uv = bin_dir / "uv"
    fake_uv.write_bytes(b"#!/bin/sh\nexit 3\n")
    fake_uv.chmod(0o755)
    if with_backup:
        (tmp_path / "opencode.jsonc.normal-backup-1").write_text("{}", encoding="utf-8")
    env = dict(os.environ)
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    return subprocess.run(
        [bash, (tmp_path / "start-demo.sh").as_posix()],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.skipif(_bash_for_tests() is None, reason="bash is not available")
@pytest.mark.parametrize("with_backup", [False, True], ids=["no-backup", "backup"])
def test_demo_shell_launcher_prints_restore_hint_only_when_backup_exists(
    tmp_path: Path, with_backup: bool
) -> None:
    result = _run_shell_wrapper(tmp_path, with_backup=with_backup)

    assert result.returncode == 3
    assert "Gateway stopped." not in result.stdout
    assert "Demo gateway failed with exit code 3." in result.stderr
    if with_backup:
        assert "pick a backup by modification time" in result.stdout
        assert "ls -lt opencode.jsonc.normal-backup-*" in result.stdout
        assert "cp <chosen-backup> opencode.jsonc" in result.stdout
    else:
        assert "normal-backup" not in result.stdout


def test_demo_only_restricts_gateway_to_demo_provider() -> None:
    config = _load_registry(FP_DEMO_PROVIDER="true", FP_DEMO_ONLY="1")

    enabled = {provider.id for provider in config.providers if provider.enabled}
    assert enabled == {"pollinations"}
    assert {"glm", "qwen", "deepseek", "giga"} <= set(config.provider_map)
    assert config.provider_map["pollinations"].demo is True


def test_demo_only_requires_an_enabled_demo_provider() -> None:
    with pytest.raises(ConfigurationError, match="FP_DEMO_ONLY"):
        _load_registry(FP_DEMO_ONLY="1")


@pytest.mark.parametrize("name", ["FP_DEMO_PROVIDER", "fp_demo_provider"])
def test_demo_opt_in_is_case_insensitive(name: str) -> None:
    config = load_proxy_config(ROOT / "config" / "providers.json", env={name: "true"})
    assert config.provider_map["pollinations"].enabled is True


def test_demo_only_flag_is_case_insensitive() -> None:
    config = load_proxy_config(
        ROOT / "config" / "providers.json",
        env={"fp_demo_only": "1", "FP_DEMO_PROVIDER": "true"},
    )
    enabled = {provider.id for provider in config.providers if provider.enabled}
    assert enabled == {"pollinations"}


@pytest.mark.parametrize("demo_value", ["true", "y", 1], ids=["string-true", "letter-y", "int-one"])
def test_raw_demo_flag_is_coerced_like_pydantic(tmp_path: Path, demo_value: object) -> None:
    registry = tmp_path / "providers.json"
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
                        "demo": demo_value,
                        "enabled": False,
                        "models": ["openai-fast"],
                        "default_model": "openai-fast",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    enabled = load_proxy_config(registry, env={"FP_DEMO_PROVIDER": "true"})
    assert enabled.providers[0].demo is True
    assert enabled.providers[0].enabled is True

    demo_only = load_proxy_config(registry, env={"FP_DEMO_PROVIDER": "true", "FP_DEMO_ONLY": "1"})
    assert demo_only.providers[0].enabled is True


def test_demo_opt_in_validates_the_final_enabled_state(tmp_path: Path) -> None:
    registry = tmp_path / "providers.json"
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "providers": [
                    {
                        "id": "pollinations",
                        "name": "Pollinations Classic (demo, no auth)",
                        "base_url": "https://text.pollinations.ai",
                        "auth_mode": "bearer",
                        "auth_required": True,
                        "api_key": "",
                        "demo": True,
                        "enabled": False,
                        "models": ["openai-fast"],
                        "default_model": "openai-fast",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # Disabled providers may omit the key; the opt-in flips `enabled` and the
    # validation must see that final state before the gateway starts.
    assert load_proxy_config(registry, env={}).providers[0].enabled is False
    with pytest.raises(ConfigurationError, match="api_key is empty"):
        load_proxy_config(registry, env={"FP_DEMO_PROVIDER": "true"})


@pytest.mark.asyncio
async def test_non_demo_upstream_402_hint_does_not_mention_demo(auth_headers) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            402,
            headers={"Retry-After": "60"},
            json={"error": {"message": "daily limit reached", "code": "quota_exhausted"}},
        )

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "ping"}],
    }
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 402
    assert response.headers["retry-after"] == "60"
    hint = response.json()["error"]["hint"]
    assert "quota" in hint.lower()
    assert "demo" not in hint.lower()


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
