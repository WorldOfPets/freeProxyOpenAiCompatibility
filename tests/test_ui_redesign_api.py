"""Focused tests for the redesigned /ui read/action API extensions."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from freeproxy import doctor
from freeproxy.api.health import readyz_payload
from freeproxy.auth.paths import AuthPaths
from freeproxy.config import ProxyConfig
from freeproxy.logging import TextFormatter
from freeproxy.providers.http import HealthResult
from freeproxy.services import admin_ops
from freeproxy.ui import payloads
from freeproxy.verification.detector import VerificationSignal
from freeproxy.verification.models import (
    VerificationAction,
    VerificationReason,
    VerificationSession,
)

from .conftest import gateway, make_config, make_provider, make_settings

CSRF_META = re.compile(r'name="csrf-token" content="([^"]+)"')
CSRF_INPUT = re.compile(r'name="csrf_token" value="([^"]+)"')
SIGNAL = VerificationSignal(
    reason=VerificationReason.CAPTCHA,
    action=VerificationAction.BROWSER_CAPTCHA,
    code="captcha_failed",
)


def _meta_csrf(html: str) -> str:
    match = CSRF_META.search(html)
    assert match is not None
    return match.group(1)


async def _loopback_csrf(client: httpx.AsyncClient) -> str:
    page = await client.get("/ui")
    assert page.status_code == 200
    return _meta_csrf(page.text)


def _input_csrf(html: str) -> str:
    match = CSRF_INPUT.search(html)
    assert match is not None
    return match.group(1)


def _native_config() -> ProxyConfig:
    base = make_config()
    providers = []
    for provider in base.providers:
        if provider.id == "deepseek":
            providers.append(provider.model_copy(update={"native": "deepseek", "chat_reuse": True}))
        elif provider.id == "qwen":
            providers.append(provider.model_copy(update={"native": "qwen"}))
        else:
            providers.append(provider.model_copy(update={"native": "glm"}))
    return ProxyConfig(
        providers=providers,
        aliases={
            "auto": ["deepseek/deepseek-chat", "qwen/qwen3.7-max"],
            "coding": ["qwen/qwen3-coder-plus", "deepseek/deepseek-chat"],
            "glm-only": ["glm/glm-4.7"],
        },
    )


async def _make_verification_session(
    app: Any, *, provider: str = "glm", request_id: str = "req-ui"
):
    return await app.state.verification_broker.request(
        provider=provider,
        signal=SIGNAL,
        request_id=request_id,
        model="glm-4.7",
        route=f"{provider}/glm-4.7",
    )


@pytest.mark.asyncio
async def test_ui_models_and_providers_report_chat_reuse() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), _native_config(), handler) as (
        app,
        client,
    ):
        await _loopback_csrf(client)
        models = (await client.get("/ui/api/models")).json()
        providers = (await client.get("/ui/api/providers")).json()

        aliases = {item["name"]: item for item in models["aliases"]}
        assert aliases["auto"]["chat_reuse"] is True
        assert aliases["coding"]["chat_reuse"] is False
        assert aliases["glm-only"]["chat_reuse"] is False

        entries = {item["id"]: item for item in models["models"]}
        assert entries["auto"]["chat_reuse"] is True
        assert entries["coding"]["chat_reuse"] is False
        assert entries["deepseek/deepseek-chat"]["chat_reuse"] is True
        assert entries["qwen/qwen3.7-max"]["chat_reuse"] is False
        assert entries["glm/glm-4.7"]["chat_reuse"] is False

        by_id = {item["id"]: item for item in providers["providers"]}
        assert by_id["deepseek"]["chat_reuse"] is True
        assert by_id["qwen"]["chat_reuse"] is False
        assert by_id["glm"]["chat_reuse"] is False

        # The primary routing target is the first *enabled* alias target.
        runtime = app.state.runtimes["deepseek"]
        runtime.config = runtime.config.model_copy(update={"enabled": False})
        after_disable = (await client.get("/ui/api/models")).json()
        auto = next(item for item in after_disable["aliases"] if item["name"] == "auto")
        assert auto["chat_reuse"] is False


@pytest.mark.asyncio
async def test_ui_overview_provider_readiness_checked_and_unchecked() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"healthy": True})

    base = make_config()
    disabled = base.providers[0].model_copy(update={"enabled": False})
    config = ProxyConfig(providers=[disabled, *base.providers[1:]], aliases=base.aliases)
    async with gateway(make_settings(admin_api_key=""), config, handler) as (app, client):
        csrf = await _loopback_csrf(client)
        fresh = (await client.get("/ui/api/overview")).json()["providers"]
        assert fresh == {
            "total": 3,
            "enabled": 2,
            "healthy": 0,
            "checked": 0,
            "unchecked": 2,
            "auth_required": 2,
            "breaker_open": 0,
        }

        # A disabled provider's health never contributes to checked/healthy.
        disabled_runtime = app.state.runtimes["glm"]
        disabled_runtime._health = HealthResult(  # noqa: SLF001
            ok=True, status_code=200, latency_ms=1.0
        )
        disabled_runtime._health_checked_at = time.monotonic()  # noqa: SLF001
        with_disabled_checked = (await client.get("/ui/api/overview")).json()["providers"]
        assert with_disabled_checked["checked"] == 0
        assert with_disabled_checked["healthy"] == 0
        assert with_disabled_checked["unchecked"] == 2
        assert with_disabled_checked["auth_required"] == 2

        checked = await client.post(
            "/ui/api/providers/qwen/check",
            headers={"X-CSRF-Token": csrf},
        )
        assert checked.status_code == 200
        after = (await client.get("/ui/api/overview")).json()["providers"]
        assert after["enabled"] == 2
        assert after["checked"] == 1
        assert after["unchecked"] == 1
        assert after["healthy"] == 1


@pytest.mark.asyncio
async def test_ui_readiness_reports_ready_and_hides_secrets() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"healthy": True, "mode": "detail-sentinel"})

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        await _loopback_csrf(client)
        response = await client.get("/ui/api/readiness")

    assert response.status_code == 200
    body = response.json()
    assert body["ready"] is True
    assert body["health"]["status"] == "ok"
    assert body["health"]["paused"] is False
    assert body["readyz"]["status"] == "ready"
    assert body["readyz"]["status_code"] == 200
    assert body["readyz"]["rate_limit_profile"]
    assert body["readyz"]["providers"] == {
        "glm": {"ok": True},
        "qwen": {"ok": True},
        "deepseek": {"ok": True},
    }
    for sentinel in (
        "glm-upstream-key",
        "deepseek-upstream-key",
        "test-key-0123456789abcdef",
        "detail-sentinel",
    ):
        assert sentinel not in response.text


@pytest.mark.asyncio
async def test_ui_readiness_reports_not_ready_and_hides_probe_error() -> None:
    secret = "probe-error-sentinel-0123456789"

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"ok": False})

    async def failing_check(*, force: bool = False) -> HealthResult:
        raise RuntimeError(secret)

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        app.state.runtimes["glm"].check_health = failing_check  # type: ignore[method-assign]
        await _loopback_csrf(client)
        response = await client.get("/ui/api/readiness")

    assert response.status_code == 200
    body = response.json()
    assert body["ready"] is False
    assert body["readyz"]["status"] == "not_ready"
    assert body["readyz"]["status_code"] == 503
    assert body["readyz"]["providers"] == {
        "glm": {"ok": False},
        "qwen": {"ok": False},
        "deepseek": {"ok": False},
    }
    assert secret not in response.text
    assert "RuntimeError" not in response.text


@pytest.mark.asyncio
async def test_ui_readiness_reports_paused_without_probing_upstreams() -> None:
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"healthy": True})

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        await _loopback_csrf(client)
        app.state.gateway_paused = True
        response = await client.get("/ui/api/readiness")

    assert response.status_code == 200
    body = response.json()
    assert body["ready"] is False
    assert body["health"]["status"] == "ok"
    assert body["health"]["paused"] is True
    assert body["readyz"]["status"] == "paused"
    assert body["readyz"]["paused"] is True
    assert body["readyz"]["status_code"] == 503
    assert body["readyz"]["rate_limit_profile"]
    assert "providers" not in body["readyz"]
    assert calls == []


@pytest.mark.asyncio
async def test_ui_readiness_force_flag_reaches_runtime_probe() -> None:
    seen: list[bool] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("runtime probe is mocked")

    async def probe(*, force: bool = False) -> HealthResult:
        seen.append(force)
        return HealthResult(ok=True, status_code=200, latency_ms=1.0)

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        for runtime in app.state.runtimes.values():
            runtime.check_health = probe  # type: ignore[method-assign]
        await _loopback_csrf(client)
        seen.clear()
        cached = await client.get("/ui/api/readiness")
        assert cached.status_code == 200
        assert seen == [False, False, False]
        seen.clear()
        forced = await client.get("/ui/api/readiness?force=1")
        assert forced.status_code == 200
        assert seen == [True, True, True]


@pytest.mark.asyncio
async def test_ui_readiness_force_single_flight_cooldown_and_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(payloads, "_UI_READINESS_FORCE_COOLDOWN_SECONDS", 3600.0)
    cooldown = payloads._UI_READINESS_FORCE_COOLDOWN_SECONDS
    calls: list[str] = []
    delay = {"seconds": 0.0}

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if delay["seconds"]:
            await asyncio.sleep(delay["seconds"])
        return httpx.Response(200, json={"healthy": True})

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        await _loopback_csrf(client)
        cold = await client.get("/ui/api/readiness")
        assert cold.status_code == 200
        assert cold.json()["ready"] is True
        assert sorted(calls) == ["deepseek.test", "glm.test", "qwen.test"]

        calls.clear()
        cached = await client.get("/ui/api/readiness")
        assert cached.status_code == 200
        assert calls == []
        not_forced = await client.get("/ui/api/readiness?force=0")
        assert not_forced.status_code == 200
        assert calls == []

        delay["seconds"] = 0.05
        calls.clear()
        forced = await asyncio.gather(*(client.get("/ui/api/readiness?force=1") for _ in range(4)))
        assert [response.status_code for response in forced] == [200, 200, 200, 200]
        assert all(response.json()["ready"] is True for response in forced)
        assert sorted(calls) == ["deepseek.test", "glm.test", "qwen.test"]

        calls.clear()
        app.state.ui_readiness_force["at"] = time.monotonic() + cooldown
        rapid = await client.get("/ui/api/readiness?force=1")
        assert rapid.status_code == 200
        assert calls == []

        app.state.ui_readiness_force["at"] = time.monotonic() - cooldown - 1.0
        delay["seconds"] = 0.0
        calls.clear()
        after_cooldown = await client.get("/ui/api/readiness?force=1")
        assert after_cooldown.status_code == 200
        assert sorted(calls) == ["deepseek.test", "glm.test", "qwen.test"]

        calls.clear()
        not_forced_again = await client.get("/ui/api/readiness?force=0")
        assert not_forced_again.status_code == 200
        assert calls == []

        app.state.gateway_paused = True
        calls.clear()
        paused = await client.get("/ui/api/readiness?force=1")
        assert paused.status_code == 200
        assert paused.json()["readyz"]["status"] == "paused"
        assert calls == []


@pytest.mark.asyncio
async def test_ui_readiness_force_caches_round_when_probe_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(payloads, "_UI_READINESS_FORCE_COOLDOWN_SECONDS", 3600.0)
    cooldown = payloads._UI_READINESS_FORCE_COOLDOWN_SECONDS
    upstream_calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        upstream_calls.append(request.url.host)
        return httpx.Response(200, json={"healthy": True})

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        await _loopback_csrf(client)
        runtime = app.state.runtimes["glm"]
        original = runtime.check_health
        probe_calls: list[bool] = []

        async def probe(*, force: bool = False) -> HealthResult:
            probe_calls.append(force)
            if force:
                raise RuntimeError("forced probe sentinel")
            return await original(force=force)

        runtime.check_health = probe  # type: ignore[method-assign]
        first = await client.get("/ui/api/readiness?force=1")
        assert first.status_code == 200
        readyz = first.json()["readyz"]
        assert readyz["providers"]["glm"] == {"ok": False}
        assert readyz["status"] == "ready"
        assert probe_calls == [True]
        assert sorted(upstream_calls) == ["deepseek.test", "qwen.test"]

        upstream_calls.clear()
        probe_calls.clear()
        app.state.ui_readiness_force["at"] = time.monotonic() + cooldown
        rapid = await client.get("/ui/api/readiness?force=1")
        assert rapid.status_code == 200
        assert rapid.json()["readyz"] == readyz
        assert probe_calls == []
        assert upstream_calls == []

        concurrent = await asyncio.gather(
            *(client.get("/ui/api/readiness?force=1") for _ in range(3))
        )
        assert all(response.status_code == 200 for response in concurrent)
        assert all(response.json()["readyz"] == readyz for response in concurrent)
        assert probe_calls == []
        assert upstream_calls == []

        app.state.ui_readiness_force["at"] = time.monotonic() - cooldown - 1.0
        later = await client.get("/ui/api/readiness?force=1")
        assert later.status_code == 200
        assert probe_calls == [True]
        assert sorted(upstream_calls) == ["deepseek.test", "qwen.test"]

        app.state.gateway_paused = True
        upstream_calls.clear()
        probe_calls.clear()
        paused = await client.get("/ui/api/readiness?force=1")
        assert paused.status_code == 200
        assert paused.json()["readyz"]["status"] == "paused"
        assert probe_calls == []
        assert upstream_calls == []


@pytest.mark.asyncio
async def test_ui_readiness_force_rechecks_pause_while_waiting_lock() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"healthy": True})

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        await _loopback_csrf(client)
        runtime = app.state.runtimes["glm"]
        original = runtime.check_health

        async def blocking_probe(*, force: bool = False) -> HealthResult:
            if force:
                started.set()
                await release.wait()
            return await original(force=force)

        runtime.check_health = blocking_probe  # type: ignore[method-assign]
        first_task = asyncio.create_task(client.get("/ui/api/readiness?force=1"))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        second_task = asyncio.create_task(client.get("/ui/api/readiness?force=1"))
        await asyncio.sleep(0.05)
        app.state.gateway_paused = True
        release.set()
        first_response, second_response = await asyncio.gather(first_task, second_task)

    assert first_response.status_code == 200
    assert first_response.json()["readyz"]["status"] == "ready"
    assert second_response.status_code == 200
    assert second_response.json()["ready"] is False
    assert second_response.json()["readyz"]["status"] == "paused"


@pytest.mark.asyncio
async def test_readyz_payload_force_is_pure_probe_without_ui_cache() -> None:
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(200, json={"healthy": True})

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        pristine = {"lock": None, "at": 0.0, "result": None}
        assert app.state.ui_readiness_force == pristine
        first = await readyz_payload(app.state, force=True)
        second = await readyz_payload(app.state, force=True)
        assert first[0] == 200
        assert second[0] == 200
        assert len(calls) == 6
        assert app.state.ui_readiness_force == pristine

        await _loopback_csrf(client)
        calls.clear()
        ui = await client.get("/ui/api/readiness?force=1")
        assert ui.status_code == 200
        assert len(calls) == 3
        holder = app.state.ui_readiness_force
        assert isinstance(holder["lock"], asyncio.Lock)
        assert holder["at"] > 0.0
        assert holder["result"] is not None
        lock_ref = holder["lock"]
        at_ref = holder["at"]
        result_ref = holder["result"]

        calls.clear()
        for runtime in app.state.runtimes.values():
            runtime._health_checked_at = 0.0  # noqa: SLF001 - expire provider health cache
        readyz = await client.get("/readyz")
        assert readyz.status_code == 200
        assert len(calls) == 3
        assert app.state.ui_readiness_force["lock"] is lock_ref
        assert app.state.ui_readiness_force["at"] == at_ref
        assert app.state.ui_readiness_force["result"] is result_ref


@pytest.mark.asyncio
async def test_ui_readiness_rejects_invalid_force_with_422() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        await _loopback_csrf(client)
        response = await client.get("/ui/api/readiness?force=notabool")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.asyncio
async def test_ui_readiness_with_zero_enabled_providers_is_not_ready() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    base = make_config()
    disabled = tuple(provider.model_copy(update={"enabled": False}) for provider in base.providers)
    config = ProxyConfig(providers=disabled, aliases=base.aliases)
    async with gateway(make_settings(admin_api_key=""), config, handler) as (_app, client):
        await _loopback_csrf(client)
        response = await client.get("/ui/api/readiness")

    assert response.status_code == 200
    body = response.json()
    assert body["ready"] is False
    assert body["readyz"]["status"] == "not_ready"
    assert body["readyz"]["providers"] == {}
    assert body["readyz"]["status_code"] == 503


@pytest.mark.asyncio
async def test_ui_readiness_requires_auth() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.get("/ui/api/readiness")
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "session_required"

        page = await client.get("/ui")
        assert page.status_code == 200
        admin = await client.get("/ui/api/readiness")
        assert admin.status_code == 401
        assert admin.json()["error"]["code"] == "not_authenticated"


@pytest.mark.asyncio
async def test_ui_overview_provider_auth_required_counts_enabled_non_none() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    pollinations = make_provider(
        "pollinations",
        base_url="https://text.pollinations.ai",
        prefix="pollinations",
        models=["openai-fast"],
        default_model="openai-fast",
        auth_mode="none",
        demo=True,
        health_url="https://text.pollinations.ai/models",
    )
    custom = make_provider(
        "custom",
        base_url="https://custom.test/v1",
        prefix="custom",
        models=["custom-1"],
        default_model="custom-1",
        auth_required=False,
    )
    only_no_auth = ProxyConfig(
        providers=[pollinations, custom],
        aliases={"auto": ["pollinations/openai-fast", "custom/custom-1"]},
    )
    async with gateway(make_settings(admin_api_key=""), only_no_auth, handler) as (
        _app,
        client,
    ):
        await _loopback_csrf(client)
        fresh = (await client.get("/ui/api/overview")).json()["providers"]
        assert fresh["enabled"] == 2
        assert fresh["auth_required"] == 0
        assert fresh["unchecked"] == 2

    base = make_config()
    disabled_store = base.providers[0].model_copy(update={"enabled": False})
    giga = make_provider(
        "giga",
        base_url="http://giga.native",
        prefix="giga",
        models=["GigaChat-3-Ultra"],
        default_model="GigaChat-3-Ultra",
        auth_mode="none",
        health_url="http://giga.native/health",
    )
    disabled_arena = make_provider(
        "arena",
        base_url="https://arena.test/v1",
        prefix="arena",
        models=["arena-chat"],
        default_model="arena-chat",
        auth_mode="none",
    ).model_copy(update={"enabled": False})
    mixed = ProxyConfig(
        providers=[
            disabled_store,
            *base.providers[1:],
            giga,
            disabled_arena,
            pollinations,
            custom,
        ],
        aliases={"auto": ["qwen/qwen3.7-max", "deepseek/deepseek-chat"]},
    )
    async with gateway(make_settings(admin_api_key=""), mixed, handler) as (_app, client):
        await _loopback_csrf(client)
        summary = (await client.get("/ui/api/overview")).json()["providers"]
        assert summary["total"] == 7
        assert summary["enabled"] == 5  # qwen, deepseek, giga, pollinations, custom
        assert summary["auth_required"] == 3  # qwen, deepseek, giga


@pytest.mark.asyncio
async def test_ui_providers_auth_kind_for_store_giga_and_custom() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    base = make_config()
    extras = [
        make_provider(
            "giga",
            base_url="http://giga.native",
            prefix="giga",
            models=["GigaChat-3-Ultra"],
            default_model="GigaChat-3-Ultra",
            auth_mode="none",
            health_url="http://giga.native/health",
        ).model_copy(update={"enabled": False}),
        make_provider(
            "arena",
            base_url="https://arena.test/v1",
            prefix="arena",
            models=["arena-chat"],
            default_model="arena-chat",
            auth_mode="none",
        ).model_copy(update={"enabled": False}),
        make_provider(
            "yandex",
            base_url="https://yandex.test/v1",
            prefix="yandex",
            models=["yandexgpt-5.1"],
            default_model="yandexgpt-5.1",
            auth_mode="api-key",
            auth_required=False,
        ).model_copy(update={"enabled": False}),
        make_provider(
            "pollinations",
            base_url="https://text.pollinations.ai",
            prefix="pollinations",
            models=["openai-fast"],
            default_model="openai-fast",
            auth_mode="none",
            demo=True,
            health_url="https://text.pollinations.ai/models",
        ).model_copy(update={"enabled": False}),
        make_provider(
            "custom",
            base_url="https://custom.test/v1",
            prefix="custom",
            models=["custom-1"],
            default_model="custom-1",
            auth_required=False,
        ).model_copy(update={"enabled": False}),
    ]
    config = ProxyConfig(providers=[*base.providers, *extras], aliases=base.aliases)
    async with gateway(make_settings(admin_api_key=""), config, handler) as (_app, client):
        await _loopback_csrf(client)
        data = (await client.get("/ui/api/providers")).json()

    by_id = {item["id"]: item for item in data["providers"]}
    for provider_id in ("deepseek", "qwen", "glm", "arena", "yandex"):
        assert by_id[provider_id]["auth_kind"] == "store", provider_id
    assert by_id["giga"]["auth_kind"] == "giga"
    assert by_id["pollinations"]["auth_kind"] == "none"
    assert by_id["custom"]["auth_kind"] == "none"
    assert "auth_kind" in by_id["pollinations"]
    assert "auth_kind" in by_id["custom"]


@pytest.mark.asyncio
async def test_ui_provider_check_force_refreshes_and_sanitizes_health() -> None:
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"healthy": True, "mode": "detail-sentinel"})

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        csrf = await _loopback_csrf(client)
        runtime = app.state.runtimes["glm"]
        runtime._health = HealthResult(  # noqa: SLF001 - deterministic cache fixture
            ok=False,
            status_code=500,
            latency_ms=9.5,
            detail="cached-detail-sentinel",
        )
        runtime._health_checked_at = time.monotonic()  # noqa: SLF001

        response = await client.post(
            "/ui/api/providers/glm/check",
            headers={"X-CSRF-Token": csrf},
        )
        assert response.status_code == 200
        assert len(calls) == 1
        body = response.json()
        assert body["ok"] is True
        assert body["provider"] == "glm"
        assert set(body["health"]) == {"ok", "status_code", "latency_ms", "checked"}
        assert body["health"]["ok"] is True
        assert body["health"]["status_code"] == 200
        assert body["health"]["checked"] is True
        assert "detail" not in body["health"]
        assert "detail-sentinel" not in response.text
        assert "cached-detail-sentinel" not in response.text

        # A disabled provider returns its cached health and never probes upstream.
        calls.clear()
        runtime.config = runtime.config.model_copy(update={"enabled": False})
        runtime._health = HealthResult(  # noqa: SLF001
            ok=True,
            status_code=204,
            latency_ms=1.25,
            detail="disabled-detail-sentinel",
        )
        disabled = await client.post(
            "/ui/api/providers/glm/check",
            headers={"X-CSRF-Token": csrf},
        )
        assert disabled.status_code == 200
        assert calls == []
        assert disabled.json() == {
            "ok": True,
            "provider": "glm",
            "health": {
                "ok": True,
                "status_code": 204,
                "latency_ms": 1.25,
                "checked": True,
            },
        }
        assert "disabled-detail-sentinel" not in disabled.text

        missing = await client.post(
            "/ui/api/providers/nope/check",
            headers={"X-CSRF-Token": csrf},
        )
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "provider_not_found"

        no_csrf = await client.post("/ui/api/providers/glm/check")
        assert no_csrf.status_code == 403
        assert no_csrf.json()["error"]["code"] == "csrf_failed"


@pytest.mark.asyncio
async def test_ui_providers_health_checked_flag_defaults_false_and_true_after_check() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"healthy": True})

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        csrf = await _loopback_csrf(client)
        before = (await client.get("/ui/api/providers")).json()
        for provider in before["providers"]:
            assert provider["health"]["checked"] is False
            assert provider["health"]["ok"] is False
            assert provider["health"]["status_code"] is None
            assert provider["health"]["latency_ms"] == 0

        checked = await client.post(
            "/ui/api/providers/glm/check",
            headers={"X-CSRF-Token": csrf},
        )
        assert checked.status_code == 200
        assert checked.json()["health"]["checked"] is True

        after = (await client.get("/ui/api/providers")).json()
        by_id = {item["id"]: item for item in after["providers"]}
        assert by_id["glm"]["health"]["checked"] is True
        assert by_id["glm"]["health"]["ok"] is True
        assert by_id["qwen"]["health"]["checked"] is False


@pytest.mark.asyncio
async def test_ui_provider_check_failed_network_health_reports_checked() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network down", request=request)

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        csrf = await _loopback_csrf(client)
        response = await client.post(
            "/ui/api/providers/glm/check",
            headers={"X-CSRF-Token": csrf},
        )
        assert response.status_code == 200
        health = response.json()["health"]
        assert set(health) == {"ok", "status_code", "latency_ms", "checked"}
        assert health["ok"] is False
        assert health["status_code"] is None
        assert health["latency_ms"] > 0
        assert health["checked"] is True

        providers = (await client.get("/ui/api/providers")).json()
        glm = next(item for item in providers["providers"] if item["id"] == "glm")
        assert glm["health"]["ok"] is False
        assert glm["health"]["status_code"] is None
        assert glm["health"]["latency_ms"] > 0
        assert glm["health"]["checked"] is True


def test_health_summary_preserves_checked_for_dict_and_health_result() -> None:
    unchecked = {"ok": False, "status_code": None, "latency_ms": 0, "checked": False}
    assert admin_ops._health_summary(unchecked) == {  # noqa: SLF001
        "ok": False,
        "status_code": None,
        "latency_ms": 0,
        "checked": False,
    }
    failed = {"ok": False, "status_code": None, "latency_ms": 235, "checked": True}
    assert admin_ops._health_summary(failed)["checked"] is True  # noqa: SLF001
    result = admin_ops._health_summary(  # noqa: SLF001
        HealthResult(ok=False, status_code=None, latency_ms=235, detail="ConnectError")
    )
    assert result == {
        "ok": False,
        "status_code": None,
        "latency_ms": 235,
        "checked": True,
    }


def test_provider_view_health_checked_falls_back_to_detail() -> None:
    def runtime_with_health(health: dict[str, Any]) -> SimpleNamespace:
        return SimpleNamespace(
            config=SimpleNamespace(
                native=None,
                chat_reuse=False,
                egress_proxy=False,
                egress_browser=False,
                verification=False,
            ),
            status=lambda: {
                "id": "demo",
                "name": "Demo",
                "prefix": "demo",
                "enabled": True,
                "default_model": "demo-1",
                "models": ["demo-1"],
                "base_url": "https://demo.test/v1",
                "health": health,
                "breaker": {},
                "verification": {},
            },
        )

    unchecked = payloads._provider_view(  # noqa: SLF001
        runtime_with_health(
            {"ok": False, "status_code": None, "latency_ms": 0, "detail": "not checked"}
        ),
        verification_enabled=False,
    )
    assert unchecked["health"]["checked"] is False

    failed = payloads._provider_view(  # noqa: SLF001
        runtime_with_health(
            {"ok": False, "status_code": None, "latency_ms": 235, "detail": "ConnectError"}
        ),
        verification_enabled=False,
    )
    assert failed["health"]["checked"] is True


@pytest.mark.asyncio
async def test_ui_opencode_status_reports_safe_paths_without_spawning_or_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    secret = "opencode-client-key-sentinel-0123456789"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", secret)
    monkeypatch.setenv("FP_ALLOW_ANONYMOUS", "false")
    monkeypatch.setenv("FP_HOST", "127.0.0.1")
    monkeypatch.setenv("FP_PORT", "8123")
    monkeypatch.setattr(shutil, "which", lambda name, *args, **kwargs: "/usr/local/bin/opencode")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not spawn")),
    )
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not spawn")),
    )

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        await client.get("/ui")
        response = await client.get("/ui/api/opencode/status")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "found",
        "binary",
        "version",
        "config",
        "plugin",
        "base_url",
        "client_key_configured",
        "anonymous",
        "settings_error",
    }
    assert body["found"] is True
    assert body["binary"] == "opencode"
    assert body["version"] is None
    assert body["config"] == {"path": "opencode.jsonc", "exists": False}
    assert body["plugin"] == {
        "path": ".opencode/plugins/freeproxy-sticky/index.ts",
        "exists": False,
    }
    assert body["base_url"] == "http://127.0.0.1:8123/v1"
    assert body["client_key_configured"] is True
    assert body["anonymous"] is False
    assert body["settings_error"] is None
    assert secret not in response.text
    assert str(tmp_path) not in response.text
    assert "/usr/local/bin/opencode" not in response.text
    assert not (tmp_path / "opencode.jsonc").exists()
    assert not (tmp_path / ".opencode").exists()

    # Existing files are reported as present without being modified.
    (tmp_path / "opencode.jsonc").write_text("{}", encoding="utf-8")
    plugin = tmp_path / ".opencode" / "plugins" / "freeproxy-sticky" / "index.ts"
    plugin.parent.mkdir(parents=True)
    plugin.write_text("export default {}\n", encoding="utf-8")
    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        await client.get("/ui")
        present = (await client.get("/ui/api/opencode/status")).json()
    assert present["config"]["exists"] is True
    assert present["plugin"]["exists"] is True
    assert secret not in str(present)


@pytest.mark.asyncio
async def test_ui_opencode_status_uses_state_settings_not_cwd_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    # A malformed .env in the workspace must not leak into the UI payload: the
    # status endpoint reads app.state.settings instead of loading .env again.
    sentinel = "env-port-sentinel"
    (tmp_path / ".env").write_text(f"FP_PORT={sentinel}\nFP_API_KEYS=env-key-sentinel\n", "utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", "")
    monkeypatch.setenv("FP_ALLOW_ANONYMOUS", "false")
    monkeypatch.setattr(shutil, "which", lambda name, *args, **kwargs: None)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not spawn")),
    )
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not spawn")),
    )
    settings = make_settings(
        admin_api_key="",
        port=8124,
        api_keys="state-key-sentinel-0123456789abcdef",
    )

    async with gateway(settings, make_config(), handler) as (_app, client):
        await client.get("/ui")
        response = await client.get("/ui/api/opencode/status")

    assert response.status_code == 200
    body = response.json()
    assert body["found"] is False
    assert body["binary"] is None
    assert body["version"] is None
    assert body["base_url"] == "http://127.0.0.1:8124/v1"
    assert body["client_key_configured"] is True
    assert body["anonymous"] is False
    assert body["settings_error"] is None
    assert sentinel not in response.text
    assert "env-key-sentinel" not in response.text
    assert "state-key-sentinel" not in response.text
    assert str(tmp_path) not in response.text


@pytest.mark.asyncio
async def test_ui_opencode_status_reports_basename_for_home_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", "opencode-client-key-sentinel-0123456789")
    monkeypatch.setenv("FP_ALLOW_ANONYMOUS", "false")
    fake_binary = Path.home() / "tools" / ("opencode.cmd" if os.name == "nt" else "opencode")
    monkeypatch.setattr(shutil, "which", lambda name, *args, **kwargs: str(fake_binary))
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not spawn")),
    )
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not spawn")),
    )

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        await client.get("/ui")
        response = await client.get("/ui/api/opencode/status")

    assert response.status_code == 200
    body = response.json()
    assert body["found"] is True
    assert body["binary"] == fake_binary.name
    assert body["binary"] in {"opencode", "opencode.cmd"}
    assert str(fake_binary) not in response.text
    assert str(Path.home()) not in response.text


def test_ui_opencode_status_maps_settings_error_to_generic_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel = "bad-settings-sentinel-0123456789"
    monkeypatch.setattr(
        payloads.opencode,
        "status_snapshot",
        lambda **kwargs: {
            "binary": None,
            "version": None,
            "config": {"path": "opencode.jsonc", "exists": False},
            "plugin": {"path": ".opencode/plugins/freeproxy-sticky/index.ts", "exists": False},
            "base_url": None,
            "client_key_configured": False,
            "anonymous": False,
            "settings_error": f"FP_PORT: {sentinel}",
        },
    )
    status = payloads._opencode_status_sync(SimpleNamespace(settings=make_settings()))  # noqa: SLF001
    assert status["settings_error"] == payloads.OPENCODE_SETTINGS_ERROR
    assert sentinel not in str(status)


@pytest.mark.asyncio
async def test_ui_verification_list_is_safe_and_read_only(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    paths = AuthPaths(store=tmp_path / "tokens.json", browser_dir=tmp_path / "browser")
    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        app.state.auth_paths_loader = lambda: paths
        await _loopback_csrf(client)
        first = await _make_verification_session(app, provider="glm", request_id="req-ui-1")
        listed = await client.get("/ui/api/verifications")
        assert listed.status_code == 200
        body = listed.json()
        assert set(body) == {"sessions"}
        assert [item["id"] for item in body["sessions"]] == [first.id]
        session = body["sessions"][0]
        assert session["provider"] == "glm"
        assert session["status"] == "pending"
        assert session["command"].startswith("uv run freeproxy-verify")
        assert session["instruction"]
        for forbidden in ("profile_dir", "store_path", "token", "cookie"):
            assert forbidden not in listed.text
        assert str(tmp_path) not in listed.text

        # The Settings verification section is read-only: no UI mutation routes.
        for suffix in ("complete", "cancel"):
            response = await client.post(f"/ui/api/verifications/{first.id}/{suffix}")
            assert response.status_code in {404, 405}


@pytest.mark.asyncio
async def test_ui_opencode_status_and_verifications_require_auth() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        assert (await client.get("/ui/api/opencode/status")).status_code == 401
        assert (await client.get("/ui/api/verifications")).status_code == 401


def _executable_file(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o755)
    return path


def _clear_browser_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "FP_AUTH_BROWSER_CHANNEL",
        "FP_AUTH_CHROME_PATH",
        "CHROME_PATH",
        "PLAYWRIGHT_BROWSERS_PATH",
        "PATH",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.asyncio
async def test_ui_overview_reports_available_browser_without_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    _clear_browser_env(monkeypatch)
    chrome = _executable_file(
        tmp_path / ("custom-chrome.exe" if os.name == "nt" else "custom-chrome")
    )
    monkeypatch.setenv("FP_AUTH_CHROME_PATH", str(chrome))
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: tmp_path / "pw-cache")
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [chrome])
    monkeypatch.setattr(
        doctor.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("must not spawn a browser"),
    )

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        await client.get("/ui")
        response = await client.get("/ui/api/overview")

    assert response.status_code == 200
    assert response.json()["browser"] == {"available": True, "channel": "chrome"}
    assert str(tmp_path) not in response.text
    assert str(chrome) not in response.text


@pytest.mark.asyncio
async def test_ui_overview_reports_bundled_browser_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    _clear_browser_env(monkeypatch)
    monkeypatch.setenv("FP_AUTH_BROWSER_CHANNEL", "chromium")
    cache = tmp_path / "pw-cache"
    exe = (
        _executable_file(cache / "chromium-1" / "chrome-win" / "chrome.exe")
        if os.name == "nt"
        else _executable_file(cache / "chromium-1" / "chrome-linux" / "chrome")
    )
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: cache)
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [])

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        await client.get("/ui")
        response = await client.get("/ui/api/overview")

    assert response.status_code == 200
    assert response.json()["browser"] == {"available": True, "channel": "chromium"}
    assert str(tmp_path) not in response.text
    assert str(exe) not in response.text


@pytest.mark.asyncio
async def test_ui_overview_reports_browser_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    _clear_browser_env(monkeypatch)
    monkeypatch.setattr(
        doctor, "_playwright_cache_dir", lambda *, env=None: tmp_path / "empty-pw-cache"
    )
    monkeypatch.setattr(
        doctor, "_chrome_candidates", lambda *, env=None: [tmp_path / "missing-chrome"]
    )

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        await client.get("/ui")
        response = await client.get("/ui/api/overview")

    assert response.status_code == 200
    assert response.json()["browser"] == {"available": False, "channel": None}
    assert str(tmp_path) not in response.text


@pytest.mark.asyncio
async def test_ui_provider_check_cooldown_single_flight() -> None:
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        await asyncio.sleep(0.2)
        return httpx.Response(200, json={"healthy": True})

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        csrf = await _loopback_csrf(client)
        headers = {"X-CSRF-Token": csrf}
        first, second = await asyncio.gather(
            client.post("/ui/api/providers/glm/check", headers=headers),
            client.post("/ui/api/providers/glm/check", headers=headers),
        )
        assert first.status_code == 200
        assert second.status_code == 200
        assert len(calls) == 1
        assert first.json()["health"]["ok"] is True
        assert second.json()["health"]["ok"] is True

        third = await client.post("/ui/api/providers/glm/check", headers=headers)
        assert third.status_code == 200
        assert len(calls) == 1


@pytest.mark.asyncio
async def test_ui_verifications_lists_active_sessions_with_many_terminal() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        await _loopback_csrf(client)
        broker = app.state.verification_broker
        active = await _make_verification_session(app, provider="glm", request_id="req-old-active")
        active.created_at = time.time() - 1000
        for index in range(120):
            session = await broker.request(
                provider="qwen",
                signal=SIGNAL,
                request_id=f"req-terminal-{index}",
                model="qwen3.7-max",
                route="qwen/qwen3.7-max",
            )
            await broker.cancel(session.id)

        listed = await client.get("/ui/api/verifications")
        assert listed.status_code == 200
        sessions = listed.json()["sessions"]
        assert [item["id"] for item in sessions] == [active.id]
        assert sessions[0]["status"] == "pending"
        assert all(
            item["status"] in {"pending", "awaiting_human", "verifying"} for item in sessions
        )


def test_verification_payload_sanitizes_last_error(tmp_path: Path) -> None:
    secret = "token=verification-secret-" + "a" * 40
    path = "/home/alice/private/profile/token.txt"
    session = VerificationSession(
        provider="glm",
        reason=VerificationReason.CAPTCHA,
        action=VerificationAction.BROWSER_CAPTCHA,
        last_error=f"{path} {secret}",
    )
    payload = admin_ops.verification_session_payload(session)
    assert "/home/alice" not in payload["last_error"]
    assert "verification-secret" not in payload["last_error"]
    assert len(payload["last_error"]) <= 200

    empty = VerificationSession(
        provider="glm",
        reason=VerificationReason.CAPTCHA,
        action=VerificationAction.BROWSER_CAPTCHA,
        last_error="",
    )
    assert admin_ops.verification_session_payload(empty)["last_error"] is None


@pytest.mark.asyncio
async def test_ui_provider_check_audit_and_invalid_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"healthy": True})

    captured = io.StringIO()
    text_handler = logging.StreamHandler(captured)
    text_handler.setFormatter(TextFormatter())
    audit = logging.getLogger("freeproxy.audit")
    audit.addHandler(text_handler)
    try:
        async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (
            _app,
            client,
        ):
            csrf = await _loopback_csrf(client)
            headers = {"X-CSRF-Token": csrf}

            ok = await client.post("/ui/api/providers/glm/check", headers=headers)
            assert ok.status_code == 200
            output = captured.getvalue()
            assert "ui.provider_check" in output
            assert "provider=glm" in output
            assert "127.0.0.1" not in output
            assert "test-key-0123456789abcdef" not in output

            captured.seek(0)
            captured.truncate(0)
            missing = await client.post("/ui/api/providers/nope/check", headers=headers)
            assert missing.status_code == 404
            assert missing.json()["error"]["code"] == "provider_not_found"
            output = captured.getvalue()
            assert "ui.provider_check" in output
            assert "provider=nope" in output
            assert "127.0.0.1" not in output

            captured.seek(0)
            captured.truncate(0)
            for bad_id in ("bad!id", "glm%0Aforged"):
                invalid = await client.post(
                    f"/ui/api/providers/{bad_id}/check",
                    headers=headers,
                )
                assert invalid.status_code == 404
                assert invalid.json()["error"]["code"] == "provider_not_found"
                assert "bad!id" not in invalid.text
                assert "forged" not in invalid.text
                output = captured.getvalue()
                assert "ui.provider_check" in output
                assert "provider=invalid" in output
                assert "bad!id" not in output
                assert "forged" not in output
                captured.seek(0)
                captured.truncate(0)
    finally:
        audit.removeHandler(text_handler)


@pytest.mark.asyncio
async def test_ui_provider_check_csrf_and_origin_rejections() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"healthy": True})

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        csrf = await _loopback_csrf(client)

        wrong_csrf = await client.post(
            "/ui/api/providers/glm/check",
            headers={"X-CSRF-Token": "wrong-token"},
        )
        assert wrong_csrf.status_code == 403
        assert wrong_csrf.json()["error"]["code"] == "csrf_failed"

        foreign_origin = await client.post(
            "/ui/api/providers/glm/check",
            headers={"X-CSRF-Token": csrf, "Origin": "https://evil.example"},
        )
        assert foreign_origin.status_code == 403
        assert foreign_origin.json()["error"]["code"] == "origin_rejected"

        cross_site = await client.post(
            "/ui/api/providers/glm/check",
            headers={"X-CSRF-Token": csrf, "Sec-Fetch-Site": "cross-site"},
        )
        assert cross_site.status_code == 403
        assert cross_site.json()["error"]["code"] == "origin_rejected"


@pytest.mark.asyncio
async def test_ui_provider_check_requires_login_in_admin_key_mode() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        page = await client.get("/ui")
        assert page.status_code == 200
        response = await client.post(
            "/ui/api/providers/glm/check",
            headers={"X-CSRF-Token": _input_csrf(page.text)},
        )
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "not_authenticated"


def test_browser_readiness_is_total_on_home_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [])

    def no_home(cls: type[Path]) -> Path:
        raise RuntimeError("no home directory")

    monkeypatch.setattr(Path, "home", classmethod(no_home))
    assert doctor.browser_readiness({"PATH": ""}) == {"available": False, "channel": None}


def test_browser_readiness_malformed_overrides_are_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        doctor, "_playwright_cache_dir", lambda *, env=None: tmp_path / "empty-cache"
    )
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [])
    for override in ("~nosuchuser", "bad\0path"):
        env = {
            "FP_AUTH_BROWSER_CHANNEL": "chrome",
            "FP_AUTH_CHROME_PATH": override,
            "PATH": "",
        }
        assert doctor.browser_readiness(env) == {"available": False, "channel": None}


def test_browser_readiness_chromium_finds_override_and_system(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        doctor, "_playwright_cache_dir", lambda *, env=None: tmp_path / "empty-cache"
    )
    chrome = _executable_file(tmp_path / ("chromium.exe" if os.name == "nt" else "chromium"))

    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [])
    env = {
        "FP_AUTH_BROWSER_CHANNEL": "chromium",
        "FP_AUTH_CHROME_PATH": str(chrome),
        "PATH": "",
    }
    assert doctor.browser_readiness(env) == {"available": True, "channel": "chromium"}

    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [chrome])
    assert doctor.browser_readiness({"FP_AUTH_BROWSER_CHANNEL": "chromium", "PATH": ""}) == {
        "available": True,
        "channel": "chromium",
    }


def test_browser_readiness_invalid_specific_override_falls_back_to_generic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        doctor, "_playwright_cache_dir", lambda *, env=None: tmp_path / "empty-cache"
    )
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [])
    chrome = _executable_file(tmp_path / ("custom.exe" if os.name == "nt" else "custom"))
    env = {
        "FP_AUTH_BROWSER_CHANNEL": "chrome",
        "FP_AUTH_CHROME_PATH": str(tmp_path / "missing"),
        "CHROME_PATH": str(chrome),
        "PATH": "",
    }
    assert doctor.browser_readiness(env) == {"available": True, "channel": "chrome"}


def test_browser_readiness_bundled_fallback_and_path_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "pw-cache"
    _executable_file(
        cache
        / "chromium-1"
        / ("chrome-win" if os.name == "nt" else "chrome-linux")
        / ("chrome.exe" if os.name == "nt" else "chrome")
    )
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: cache)
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [])

    assert doctor.browser_readiness({"FP_AUTH_BROWSER_CHANNEL": "chrome", "PATH": ""}) == {
        "available": True,
        "channel": "bundled",
    }
    assert doctor.browser_readiness({"FP_AUTH_BROWSER_CHANNEL": "playwright", "PATH": ""}) == {
        "available": True,
        "channel": "playwright",
    }

    on_path = _executable_file(
        tmp_path / "bin" / ("chromium.exe" if os.name == "nt" else "chromium")
    )
    monkeypatch.setattr(
        doctor.shutil,
        "which",
        lambda name, path=None: str(on_path) if name == "chromium" else None,
    )
    assert doctor.browser_readiness(
        {"FP_AUTH_BROWSER_CHANNEL": "chromium", "PATH": str(tmp_path / "bin")}
    ) == {"available": True, "channel": "chromium"}
