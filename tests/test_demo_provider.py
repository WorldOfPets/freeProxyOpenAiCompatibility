from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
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
    cmd = (ROOT / "Запустить_демо.cmd").read_text(encoding="utf-8")
    shell = (ROOT / "start-demo.sh").read_text(encoding="utf-8")

    for script in (cmd, shell):
        assert "FP_HOST=127.0.0.1" in script or "FP_HOST:=127.0.0.1" in script
        assert "0.0.0.0" not in script
        assert (
            "FP_ANONYMOUS_DAILY_REQUESTS=5" in script
            or "FP_ANONYMOUS_DAILY_REQUESTS:=5" in script
            or "FP_ANONYMOUS_DAILY_REQUESTS 5" in script
        )
        assert "FP_CLIENT_DAILY_REQUESTS=5" not in script
        assert "FP_CLIENT_DAILY_REQUESTS:=5" not in script
        assert "opencode.demo.jsonc" in script
        assert "opencode.jsonc.normal-backup-" in script

    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "opencode.jsonc.normal-backup-*" in gitignore

    # The Windows launcher must only set demo flags when neither the process
    # environment nor .env already defines them.
    assert 'if defined %~1 set "FP_DEFAULT_FOUND=1"' in cmd
    assert 'findstr /R /C:"^[ ]*%~1[ ]*=" ".env"' in cmd
    assert 'set "FP_ALLOW_ANONYMOUS=true"' not in cmd
    # The shell launcher must treat explicit .env values as authoritative.
    assert "env_has()" in shell
    assert 'grep -Eq "^[[:space:]]*$1[[:space:]]*=" .env' in shell
    assert ': "${FP_DEMO_PROVIDER:=true}"' not in shell


def _fake_uv(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        (bin_dir / "uv.cmd").write_text(
            "@echo off\r\n"
            "echo UV_FP_DEMO_PROVIDER=%FP_DEMO_PROVIDER%\r\n"
            "echo UV_FP_ALLOW_ANONYMOUS=%FP_ALLOW_ANONYMOUS%\r\n"
            "echo UV_FP_ANONYMOUS_DAILY_REQUESTS=%FP_ANONYMOUS_DAILY_REQUESTS%\r\n",
            encoding="utf-8",
        )
    uv = bin_dir / "uv"
    uv.write_text(
        "#!/usr/bin/env sh\n"
        "echo UV_FP_DEMO_PROVIDER=$FP_DEMO_PROVIDER\n"
        "echo UV_FP_ALLOW_ANONYMOUS=$FP_ALLOW_ANONYMOUS\n"
        "echo UV_FP_ANONYMOUS_DAILY_REQUESTS=$FP_ANONYMOUS_DAILY_REQUESTS\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)
    return bin_dir


def _launcher_output(stdout: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in stdout.splitlines():
        if line.startswith("UV_"):
            name, _, value = line.partition("=")
            values[name] = value
    return values


@pytest.mark.parametrize("launcher", ["start-demo.sh", "Запустить_демо.cmd"])
def test_demo_launcher_honors_dotenv_false(tmp_path: Path, launcher: str) -> None:
    if launcher.endswith(".sh") and os.name == "nt":
        pytest.skip("POSIX launcher is covered on Linux/macOS")
    if launcher.endswith(".cmd") and os.name != "nt":
        pytest.skip("Windows launcher is covered on Windows")

    shutil.copy2(ROOT / launcher, tmp_path / launcher)
    examples = tmp_path / "examples"
    examples.mkdir()
    shutil.copy2(ROOT / "examples" / "opencode.demo.jsonc", examples / "opencode.demo.jsonc")
    shutil.copy2(ROOT / "opencode.jsonc", tmp_path / "opencode.jsonc")
    (tmp_path / ".env").write_text("FP_DEMO_PROVIDER=false\n", encoding="utf-8")
    bin_dir = _fake_uv(tmp_path)
    env = {k: v for k, v in os.environ.items() if not k.startswith("FP_")}
    env["HOME"] = str(tmp_path)
    env["USERPROFILE"] = str(tmp_path)
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")

    if launcher.endswith(".sh"):
        command = ["sh", str(tmp_path / launcher)]
    else:
        command = [os.environ.get("COMSPEC", "cmd.exe"), "/c", str(tmp_path / launcher)]
    proc = subprocess.run(
        command,
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr + proc.stdout
    values = _launcher_output(proc.stdout)
    # The launcher leaves the process variable unset; the gateway then reads
    # the explicit `false` from .env. What matters is that demo was not forced.
    assert values["UV_FP_DEMO_PROVIDER"] == ""
    assert values["UV_FP_ALLOW_ANONYMOUS"] == ""
    assert values["UV_FP_ANONYMOUS_DAILY_REQUESTS"] == ""


@pytest.mark.parametrize("launcher", ["start-demo.sh", "Запустить_демо.cmd"])
def test_demo_launcher_installs_and_restores_root_opencode_config(
    tmp_path: Path, launcher: str
) -> None:
    if launcher.endswith(".sh") and os.name == "nt":
        pytest.skip("POSIX launcher is covered on Linux/macOS")
    if launcher.endswith(".cmd") and os.name != "nt":
        pytest.skip("Windows launcher is covered on Windows")

    shutil.copy2(ROOT / launcher, tmp_path / launcher)
    examples = tmp_path / "examples"
    examples.mkdir()
    demo = examples / "opencode.demo.jsonc"
    normal = tmp_path / "opencode.jsonc"
    shutil.copy2(ROOT / "examples" / "opencode.demo.jsonc", demo)
    shutil.copy2(ROOT / "opencode.jsonc", normal)
    normal_original = normal.read_text(encoding="utf-8")

    bin_dir = _fake_uv(tmp_path)
    env = {k: v for k, v in os.environ.items() if not k.startswith("FP_")}
    env["HOME"] = str(tmp_path)
    env["USERPROFILE"] = str(tmp_path)
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    command = (
        ["sh", str(tmp_path / launcher)]
        if launcher.endswith(".sh")
        else [os.environ.get("COMSPEC", "cmd.exe"), "/c", str(tmp_path / launcher)]
    )

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command,
            cwd=tmp_path,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    proc = run()
    assert proc.returncode == 0, proc.stderr + proc.stdout
    backups = sorted(tmp_path.glob("opencode.jsonc.normal-backup-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == normal_original
    assert normal.read_bytes() == demo.read_bytes()

    # An exact match means another demo run must not create a new backup.
    proc = run()
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert sorted(tmp_path.glob("opencode.jsonc.normal-backup-*")) == backups

    # A freshly written normal config must be backed up before replacement.
    normal_b = normal_original + "\n// user edit B\n"
    normal.write_text(normal_b, encoding="utf-8")
    proc = run()
    assert proc.returncode == 0, proc.stderr + proc.stdout
    backups = sorted(tmp_path.glob("opencode.jsonc.normal-backup-*"))
    assert len(backups) == 2
    assert backups[0].read_text(encoding="utf-8") == normal_original
    assert backups[1].read_text(encoding="utf-8") == normal_b
    assert normal.read_bytes() == demo.read_bytes()


@pytest.mark.parametrize("launcher", ["start-demo.sh", "Запустить_демо.cmd"])
def test_demo_launcher_does_not_touch_opencode_config_when_demo_disabled(
    tmp_path: Path, launcher: str
) -> None:
    if launcher.endswith(".sh") and os.name == "nt":
        pytest.skip("POSIX launcher is covered on Linux/macOS")
    if launcher.endswith(".cmd") and os.name != "nt":
        pytest.skip("Windows launcher is covered on Windows")

    shutil.copy2(ROOT / launcher, tmp_path / launcher)
    examples = tmp_path / "examples"
    examples.mkdir()
    (examples / "opencode.demo.jsonc").write_text(
        '{"providers":{"freeproxy-demo":{}}}\n', encoding="utf-8"
    )
    normal = tmp_path / "opencode.jsonc"
    original = '{"model":"freeproxy/auto","providers":{"freeproxy":{}}}\n'
    normal.write_text(original, encoding="utf-8")
    (tmp_path / ".env").write_text("FP_DEMO_PROVIDER=false\n", encoding="utf-8")

    bin_dir = _fake_uv(tmp_path)
    env = {k: v for k, v in os.environ.items() if not k.startswith("FP_")}
    env["HOME"] = str(tmp_path)
    env["USERPROFILE"] = str(tmp_path)
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    command = (
        ["sh", str(tmp_path / launcher)]
        if launcher.endswith(".sh")
        else [os.environ.get("COMSPEC", "cmd.exe"), "/c", str(tmp_path / launcher)]
    )
    proc = subprocess.run(
        command,
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert normal.read_text(encoding="utf-8") == original
    assert list(tmp_path.glob("opencode.jsonc.normal-backup-*")) == []


@pytest.mark.parametrize("launcher", ["start-demo.sh", "Запустить_демо.cmd"])
def test_demo_launcher_keeps_explicit_anonymous_false_from_dotenv(
    tmp_path: Path, launcher: str
) -> None:
    if launcher.endswith(".sh") and os.name == "nt":
        pytest.skip("POSIX launcher is covered on Linux/macOS")
    if launcher.endswith(".cmd") and os.name != "nt":
        pytest.skip("Windows launcher is covered on Windows")

    shutil.copy2(ROOT / launcher, tmp_path / launcher)
    examples = tmp_path / "examples"
    examples.mkdir()
    shutil.copy2(ROOT / "examples" / "opencode.demo.jsonc", examples / "opencode.demo.jsonc")
    shutil.copy2(ROOT / "opencode.jsonc", tmp_path / "opencode.jsonc")
    (tmp_path / ".env").write_text("FP_ALLOW_ANONYMOUS=false\n", encoding="utf-8")
    bin_dir = _fake_uv(tmp_path)
    env = {k: v for k, v in os.environ.items() if not k.startswith("FP_")}
    env["HOME"] = str(tmp_path)
    env["USERPROFILE"] = str(tmp_path)
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")

    if launcher.endswith(".sh"):
        command = ["sh", str(tmp_path / launcher)]
    else:
        command = [os.environ.get("COMSPEC", "cmd.exe"), "/c", str(tmp_path / launcher)]
    proc = subprocess.run(
        command,
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr + proc.stdout
    values = _launcher_output(proc.stdout)
    assert values["UV_FP_DEMO_PROVIDER"] == "true"
    # Explicit `.env` values are not exported into the launcher process; they
    # must simply win over the launcher's default when Settings loads .env.
    assert values["UV_FP_ALLOW_ANONYMOUS"] == ""
    assert values["UV_FP_ANONYMOUS_DAILY_REQUESTS"] == "5"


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
