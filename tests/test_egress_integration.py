"""Integration tests for the opt-in egress proxy pool.

The fake pool uses ``httpx.MockTransport`` for its proxy endpoints, and the
default direct client is redirected to another ``MockTransport`` so no test
can touch a real network.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from asgi_lifespan import LifespanManager

import freeproxy.main as gateway_main
from freeproxy.config import ProviderConfig, ProxyConfig, Settings
from freeproxy.egress import (
    EgressProxyMode,
    ProxyPool,
    ProxyPoolTransport,
    parse_proxy_urls,
)
from freeproxy.errors import ConfigurationError
from freeproxy.main import create_app
from freeproxy.native.giga import GIGA_MODELS, create_giga_app

from .conftest import completion, make_provider, make_settings
from .test_doctor import TEST_CA_PEM

Handler = Callable[[httpx.Request], httpx.Response]
CHAT_PAYLOAD = {
    "model": "glm/glm-4.7",
    "messages": [{"role": "user", "content": "hello"}],
}
MODELS_PAYLOAD = {"object": "list", "data": [{"id": "glm-4.7", "object": "model"}]}


async def _healthy_probe(endpoint: Any) -> float:
    return 1.0


def _pool(
    mode: EgressProxyMode,
    handler: Handler,
    *,
    failure_threshold: int = 1,
    max_attempts: int = 2,
) -> ProxyPool:
    return ProxyPool(
        parse_proxy_urls("http://proxy.test:8080"),
        mode=mode,
        transport_factory=lambda endpoint, verify: httpx.MockTransport(handler),
        health_probe=_healthy_probe,
        health_interval_seconds=3600.0,
        failure_threshold=failure_threshold,
        max_attempts=max_attempts,
        allow_private=True,
    )


def _provider_config(*, egress_proxy: bool, base_url: str = "https://glm.test/v1") -> ProxyConfig:
    provider = make_provider(
        "glm",
        base_url=base_url,
        prefix="glm",
        models=["glm-4.7"],
        default_model="glm-4.7",
        api_key="glm-upstream-key",
    ).model_copy(update={"egress_proxy": egress_proxy})
    return ProxyConfig(providers=[provider], aliases={"auto": ["glm/glm-4.7"]})


def _giga_config() -> ProxyConfig:
    provider = ProviderConfig(
        id="giga",
        name="GigaChat",
        base_url="http://giga.native",
        api_key="",
        auth_mode="none",
        native="giga",
        prefix="giga",
        models=list(GIGA_MODELS),
        default_model="GigaChat-3-Ultra",
        models_path="/v1/models",
        chat_path="/v1/chat/completions",
        max_rpm=100,
        max_concurrency=4,
        timeout_seconds=30,
        egress_proxy=True,
    )
    return ProxyConfig(providers=[provider], aliases={"auto": ["giga/GigaChat-3-Ultra"]})


@asynccontextmanager
async def _gateway(
    monkeypatch: pytest.MonkeyPatch,
    *,
    pool: ProxyPool,
    config: ProxyConfig,
    direct_handler: Handler,
    settings: Settings | None = None,
) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    """Run the gateway with an injected pool and a fake direct transport.

    ``create_app`` only exposes one test transport for the direct path, so the
    builder is wrapped to substitute a ``MockTransport`` whenever no explicit
    transport was requested (the shared direct client and direct control
    clients). Proxy-backed clients keep their pool transport.
    """
    direct_transport = httpx.MockTransport(direct_handler)
    real_build_client = gateway_main._build_client

    def build_client(
        settings: Settings, transport: httpx.AsyncBaseTransport | None
    ) -> httpx.AsyncClient:
        return real_build_client(
            settings,
            direct_transport if transport is None else transport,
        )

    monkeypatch.setattr(gateway_main, "_build_client", build_client)
    app = create_app(
        settings or make_settings(),
        config,
        egress_pool=pool,
        start_discovery=False,
    )
    async with (
        LifespanManager(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
        ) as client,
    ):
        yield app, client


@pytest.mark.asyncio
async def test_egress_mode_routes_chat_through_proxy_and_control_direct(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    proxy_requests: list[httpx.Request] = []
    direct_requests: list[httpx.Request] = []

    def proxy_handler(request: httpx.Request) -> httpx.Response:
        proxy_requests.append(request)
        assert request.url.path == "/v1/chat/completions"
        return completion(model="glm-4.7", content="through proxy")

    def direct_handler(request: httpx.Request) -> httpx.Response:
        direct_requests.append(request)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json=MODELS_PAYLOAD)
        if request.url.path == "/health":
            return httpx.Response(200, json={"healthy": True, "mode": "direct"})
        raise AssertionError(f"unexpected direct request: {request.url}")

    pool = _pool(EgressProxyMode.EGRESS, proxy_handler)
    async with _gateway(
        monkeypatch,
        pool=pool,
        config=_provider_config(egress_proxy=True),
        direct_handler=direct_handler,
    ) as (app, client):
        response = await client.post(
            "/v1/chat/completions", json=CHAT_PAYLOAD, headers=auth_headers
        )
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "through proxy"
        assert len(proxy_requests) == 1
        assert app.state.runtimes["glm"].status()["egress_proxy"] is True
        assert app.state.egress_pool is pool

        assert (await client.get("/v1/models", headers=auth_headers)).status_code == 200
        assert (await client.get("/health")).status_code == 200

        runtime = app.state.runtimes["glm"]
        assert await runtime.refresh_models(1.0) == ["glm-4.7"]
        health = await runtime.check_health(force=True)
        assert health.ok is True

    assert len(proxy_requests) == 1
    assert proxy_requests[0].url.path == "/v1/chat/completions"
    assert [request.url.path for request in direct_requests] == ["/v1/models", "/health"]


@pytest.mark.asyncio
async def test_all_mode_routes_chat_and_control_through_proxy(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    proxy_requests: list[httpx.Request] = []
    direct_requests: list[httpx.Request] = []

    def proxy_handler(request: httpx.Request) -> httpx.Response:
        proxy_requests.append(request)
        if request.url.path == "/v1/chat/completions":
            return completion(model="glm-4.7", content="all through proxy")
        if request.url.path == "/v1/models":
            return httpx.Response(200, json=MODELS_PAYLOAD)
        if request.url.path == "/health":
            return httpx.Response(200, json={"healthy": True})
        raise AssertionError(f"unexpected proxy request: {request.url}")

    def direct_handler(request: httpx.Request) -> httpx.Response:
        direct_requests.append(request)
        raise AssertionError(f"direct transport must not be used: {request.url}")

    pool = _pool(EgressProxyMode.ALL, proxy_handler)
    async with _gateway(
        monkeypatch,
        pool=pool,
        config=_provider_config(egress_proxy=True),
        direct_handler=direct_handler,
    ) as (app, client):
        response = await client.post(
            "/v1/chat/completions", json=CHAT_PAYLOAD, headers=auth_headers
        )
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "all through proxy"
        assert (await client.get("/v1/models", headers=auth_headers)).status_code == 200
        assert (await client.get("/health")).status_code == 200

        runtime = app.state.runtimes["glm"]
        assert await runtime.refresh_models(1.0) == ["glm-4.7"]
        assert (await runtime.check_health(force=True)).ok is True

    assert direct_requests == []
    assert {request.url.path for request in proxy_requests} == {
        "/v1/chat/completions",
        "/v1/models",
        "/health",
    }


@pytest.mark.asyncio
async def test_provider_without_opt_in_stays_direct_in_all_mode(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    proxy_requests: list[httpx.Request] = []
    direct_requests: list[httpx.Request] = []

    def proxy_handler(request: httpx.Request) -> httpx.Response:
        proxy_requests.append(request)
        raise AssertionError(f"unexpected proxy request: {request.url}")

    def direct_handler(request: httpx.Request) -> httpx.Response:
        direct_requests.append(request)
        if request.url.path == "/v1/chat/completions":
            return completion(model="glm-4.7", content="direct only")
        if request.url.path == "/v1/models":
            return httpx.Response(200, json=MODELS_PAYLOAD)
        if request.url.path == "/health":
            return httpx.Response(200, json={"healthy": True})
        raise AssertionError(f"unexpected direct request: {request.url}")

    pool = _pool(EgressProxyMode.ALL, proxy_handler)
    async with _gateway(
        monkeypatch,
        pool=pool,
        config=_provider_config(egress_proxy=False),
        direct_handler=direct_handler,
    ) as (app, client):
        response = await client.post(
            "/v1/chat/completions", json=CHAT_PAYLOAD, headers=auth_headers
        )
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "direct only"
        assert app.state.runtimes["glm"].status()["egress_proxy"] is False

        runtime = app.state.runtimes["glm"]
        assert await runtime.refresh_models(1.0) == ["glm-4.7"]
        assert (await runtime.check_health(force=True)).ok is True

    assert proxy_requests == []
    assert {request.url.path for request in direct_requests} == {
        "/v1/chat/completions",
        "/v1/models",
        "/health",
    }


@pytest.mark.asyncio
async def test_fail_closed_when_all_proxies_fail(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    proxy_requests: list[httpx.Request] = []
    direct_requests: list[httpx.Request] = []

    def failing_proxy(request: httpx.Request) -> httpx.Response:
        proxy_requests.append(request)
        raise httpx.ConnectError("proxy unavailable", request=request)

    def direct_handler(request: httpx.Request) -> httpx.Response:
        direct_requests.append(request)
        raise AssertionError("direct fallback is forbidden for an opt-in provider")

    pool = _pool(EgressProxyMode.EGRESS, failing_proxy)
    async with _gateway(
        monkeypatch,
        pool=pool,
        config=_provider_config(egress_proxy=True),
        direct_handler=direct_handler,
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions", json=CHAT_PAYLOAD, headers=auth_headers
        )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "provider_unavailable"
    assert proxy_requests
    assert all(request.url.path == "/v1/chat/completions" for request in proxy_requests)
    assert direct_requests == []


@pytest.mark.asyncio
async def test_generic_http_upstream_is_rejected_with_egress_proxy() -> None:
    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _pool(EgressProxyMode.EGRESS, unused_proxy)
    app = create_app(
        make_settings(),
        _provider_config(egress_proxy=True, base_url="http://glm.test/v1"),
        egress_pool=pool,
        start_discovery=False,
    )

    with pytest.raises(ConfigurationError, match="HTTPS"):
        async with LifespanManager(app):
            pass


@pytest.mark.asyncio
async def test_generic_https_upstream_is_allowed_with_egress_proxy(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    def proxy_handler(request: httpx.Request) -> httpx.Response:
        return completion(model="glm-4.7", content="secure")

    def direct_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json=MODELS_PAYLOAD)
        raise AssertionError(f"unexpected direct request: {request.url}")

    pool = _pool(EgressProxyMode.EGRESS, proxy_handler)
    async with _gateway(
        monkeypatch,
        pool=pool,
        config=_provider_config(egress_proxy=True, base_url="https://glm.test/v1"),
        direct_handler=direct_handler,
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions", json=CHAT_PAYLOAD, headers=auth_headers
        )

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "secure"


@pytest.mark.asyncio
async def test_native_deepseek_and_glm_chat_use_proxy_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class DummyNativeApp:
        def __init__(self) -> None:
            self.state = SimpleNamespace()

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            raise AssertionError("native app must not be called")

    captured: dict[str, dict[str, Any]] = {}

    def fake_create_deepseek_app(*args: Any, **kwargs: Any) -> DummyNativeApp:
        captured["deepseek"] = kwargs
        return DummyNativeApp()

    def fake_create_glm_app(*args: Any, **kwargs: Any) -> DummyNativeApp:
        captured["glm"] = kwargs
        return DummyNativeApp()

    monkeypatch.setattr(gateway_main, "create_deepseek_app", fake_create_deepseek_app)
    monkeypatch.setattr(gateway_main, "create_glm_app", fake_create_glm_app)

    deepseek = make_provider(
        "deepseek",
        base_url="http://deepseek.native/v1",
        prefix="deepseek",
        models=["deepseek-chat"],
        default_model="deepseek-chat",
        api_key="unused-upstream-key",
    ).model_copy(update={"native": "deepseek", "egress_proxy": True})
    glm = make_provider(
        "glm",
        base_url="http://glm.native/v1",
        prefix="glm",
        models=["glm-4.7"],
        default_model="glm-4.7",
        api_key="unused-upstream-key",
    ).model_copy(update={"native": "glm", "egress_proxy": True})
    config = ProxyConfig(
        providers=[deepseek, glm],
        aliases={"auto": ["deepseek/deepseek-chat", "glm/glm-4.7"]},
    )

    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _pool(EgressProxyMode.EGRESS, unused_proxy)
    app = create_app(make_settings(), config, egress_pool=pool, start_discovery=False)
    async with LifespanManager(app):
        assert app.state.egress_pool is pool

    assert isinstance(captured["deepseek"]["transport"], ProxyPoolTransport)
    assert isinstance(captured["glm"]["http_transport"], ProxyPoolTransport)
    assert captured["glm"]["transport"] is None


@pytest.mark.asyncio
async def test_giga_separates_oauth_and_chat_transports() -> None:
    token_requests: list[httpx.Request] = []
    chat_requests: list[httpx.Request] = []

    def token_handler(request: httpx.Request) -> httpx.Response:
        token_requests.append(request)
        return httpx.Response(
            200,
            json={"access_token": "token-1", "expires_at": int((1000.0 + 1800.0) * 1000)},
        )

    def chat_handler(request: httpx.Request) -> httpx.Response:
        chat_requests.append(request)
        return completion(model="GigaChat-3-Ultra", content="giga via chat transport")

    app = create_giga_app(
        auth_key="auth-key",
        transport=httpx.MockTransport(chat_handler),
        token_transport=httpx.MockTransport(token_handler),
        clock=lambda: 1000.0,
        timeout_seconds=5,
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://native"
        ) as client:
            response = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "GigaChat-3-Ultra",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
    finally:
        await app.state.close()

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "giga via chat transport"
    assert len(token_requests) == 1
    assert token_requests[0].url.path.endswith("/oauth")
    assert len(chat_requests) == 1
    assert chat_requests[0].url.path == "/v1/chat/completions"
    assert all("/oauth" not in request.url.path for request in chat_requests)


@pytest.mark.asyncio
async def test_create_app_gives_giga_proxy_chat_and_direct_token_transport(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    captured: dict[str, Any] = {}
    real_create_giga_app = gateway_main.create_giga_app

    def capture_create_giga_app(**kwargs: Any):
        captured.update(kwargs)
        return real_create_giga_app(**kwargs)

    monkeypatch.setattr(gateway_main, "create_giga_app", capture_create_giga_app)

    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    ca_bundle = tmp_path / "giga-ca.pem"
    ca_bundle.write_text(TEST_CA_PEM)

    pool = _pool(EgressProxyMode.EGRESS, unused_proxy)
    app = create_app(
        make_settings(giga_auth_key="auth-key", giga_ca_bundle=str(ca_bundle)),
        _giga_config(),
        egress_pool=pool,
        start_discovery=False,
    )
    async with LifespanManager(app):
        assert app.state.egress_pool is pool

    assert isinstance(captured["transport"], ProxyPoolTransport)
    # The CA path must reach the proxy transport: httpx ignores a custom
    # transport's client-level ``verify``.
    assert captured["transport"]._verify == str(ca_bundle)
    # OAuth keeps the injected/direct transport; the pool must never carry it.
    assert captured["token_transport"] is None


@pytest.mark.asyncio
async def test_giga_egress_proxy_requires_tls_verification() -> None:
    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _pool(EgressProxyMode.EGRESS, unused_proxy)
    app = create_app(
        make_settings(giga_auth_key="auth-key", giga_verify_ssl=False),
        _giga_config(),
        egress_pool=pool,
        start_discovery=False,
    )

    with pytest.raises(ConfigurationError, match="TLS verification"):
        async with LifespanManager(app):
            pass


@pytest.mark.asyncio
async def test_giga_egress_proxy_requires_https_base_url() -> None:
    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _pool(EgressProxyMode.EGRESS, unused_proxy)
    app = create_app(
        make_settings(
            giga_auth_key="auth-key",
            giga_base_url="http://api.giga.test/v1",
        ),
        _giga_config(),
        egress_pool=pool,
        start_discovery=False,
    )

    with pytest.raises(ConfigurationError, match="HTTPS GIGA_BASE_URL"):
        async with LifespanManager(app):
            pass


class _StubNativeApp:
    def __init__(self) -> None:
        self.state = SimpleNamespace()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        raise AssertionError("native app must not be called")


def _native_browser_config(
    provider_id: str,
    *,
    egress_proxy: bool,
    model: str,
    egress_browser: bool = False,
) -> ProxyConfig:
    provider = make_provider(
        provider_id,
        base_url=f"http://{provider_id}.native",
        prefix=provider_id,
        models=[model],
        default_model=model,
        auth_mode="none",
        supports_tools=False,
        health_url=f"http://{provider_id}.native/health",
    ).model_copy(
        update={
            "native": provider_id,
            "egress_proxy": egress_proxy,
            "egress_browser": egress_browser,
            "auth_required": False,
            "models_path": "/v1/models",
            "chat_path": "/v1/chat/completions",
        }
    )
    return ProxyConfig(
        providers=[provider],
        aliases={"auto": [f"{provider_id}/{model}"]},
    )


@pytest.mark.asyncio
async def test_create_app_passes_egress_browser_to_qwen_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_create_qwen_app(*args: Any, **kwargs: Any) -> _StubNativeApp:
        captured.update(kwargs)
        return _StubNativeApp()

    monkeypatch.setattr(gateway_main, "create_qwen_app", fake_create_qwen_app)

    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _pool(EgressProxyMode.EGRESS, unused_proxy)
    app = create_app(
        make_settings(),
        _native_browser_config(
            "qwen",
            egress_proxy=True,
            egress_browser=True,
            model="qwen3.7-max",
        ),
        egress_pool=pool,
        start_discovery=False,
    )
    async with LifespanManager(app):
        provider = captured["proxy_provider"]
        assert callable(provider)
        assert provider() == (0, {"server": "http://proxy.test:8080"})
        assert captured["proxy_failure"] == pool.mark_failure
        assert captured["transport"] is None
        status = app.state.runtimes["qwen"].status()
        assert status["egress_proxy"] is True
        assert status["egress_browser"] is True


@pytest.mark.asyncio
async def test_create_app_keeps_qwen_browser_direct_without_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_create_qwen_app(*args: Any, **kwargs: Any) -> _StubNativeApp:
        captured.update(kwargs)
        return _StubNativeApp()

    monkeypatch.setattr(gateway_main, "create_qwen_app", fake_create_qwen_app)

    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _pool(EgressProxyMode.EGRESS, unused_proxy)
    app = create_app(
        make_settings(),
        _native_browser_config("qwen", egress_proxy=False, model="qwen3.7-max"),
        egress_pool=pool,
        start_discovery=False,
    )
    async with LifespanManager(app):
        assert captured["proxy_provider"] is None
        assert captured["proxy_failure"] is None


@pytest.mark.asyncio
async def test_create_app_keeps_qwen_browser_direct_with_http_only_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_create_qwen_app(*args: Any, **kwargs: Any) -> _StubNativeApp:
        captured.update(kwargs)
        return _StubNativeApp()

    monkeypatch.setattr(gateway_main, "create_qwen_app", fake_create_qwen_app)

    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _pool(EgressProxyMode.EGRESS, unused_proxy)
    app = create_app(
        make_settings(),
        _native_browser_config(
            "qwen",
            egress_proxy=True,
            egress_browser=False,
            model="qwen3.7-max",
        ),
        egress_pool=pool,
        start_discovery=False,
    )
    async with LifespanManager(app):
        assert captured["proxy_provider"] is None
        assert captured["proxy_failure"] is None
        status = app.state.runtimes["qwen"].status()
        assert status["egress_proxy"] is True
        assert status["egress_browser"] is False


@pytest.mark.asyncio
async def test_create_app_browser_egress_fails_closed_without_healthy_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_create_qwen_app(*args: Any, **kwargs: Any) -> _StubNativeApp:
        captured.update(kwargs)
        return _StubNativeApp()

    monkeypatch.setattr(gateway_main, "create_qwen_app", fake_create_qwen_app)

    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _pool(EgressProxyMode.EGRESS, unused_proxy)
    app = create_app(
        make_settings(),
        _native_browser_config(
            "qwen",
            egress_proxy=True,
            egress_browser=True,
            model="qwen3.7-max",
        ),
        egress_pool=pool,
        start_discovery=False,
    )
    async with LifespanManager(app):
        provider = captured["proxy_provider"]
        assert callable(provider)
        pool.mark_failure(0, "test failure")
        # The native browser converts this ``None`` into ``proxy_unavailable``
        # instead of starting a direct browser.
        assert provider() is None


@pytest.mark.asyncio
async def test_create_app_arena_catalog_stays_direct_in_egress_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_create_arena_app(*args: Any, **kwargs: Any) -> _StubNativeApp:
        captured.update(kwargs)
        return _StubNativeApp()

    monkeypatch.setattr(gateway_main, "create_arena_app", fake_create_arena_app)

    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _pool(EgressProxyMode.EGRESS, unused_proxy)
    app = create_app(
        make_settings(),
        _native_browser_config(
            "arena",
            egress_proxy=True,
            egress_browser=True,
            model="model-one",
        ),
        egress_pool=pool,
        start_discovery=False,
    )
    async with LifespanManager(app):
        assert captured["http_transport"] is None
        assert captured["transport"] is None
        provider = captured["proxy_provider"]
        assert callable(provider)
        assert provider() == (0, {"server": "http://proxy.test:8080"})
        assert captured["proxy_failure"] == pool.mark_failure


@pytest.mark.asyncio
async def test_create_app_arena_catalog_uses_pool_in_all_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_create_arena_app(*args: Any, **kwargs: Any) -> _StubNativeApp:
        captured.update(kwargs)
        return _StubNativeApp()

    monkeypatch.setattr(gateway_main, "create_arena_app", fake_create_arena_app)

    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _pool(EgressProxyMode.ALL, unused_proxy)
    app = create_app(
        make_settings(),
        _native_browser_config(
            "arena",
            egress_proxy=True,
            egress_browser=True,
            model="model-one",
        ),
        egress_pool=pool,
        start_discovery=False,
    )
    async with LifespanManager(app):
        assert isinstance(captured["http_transport"], ProxyPoolTransport)
        assert callable(captured["proxy_provider"])


@pytest.mark.asyncio
async def test_create_app_arena_catalog_uses_pool_with_browser_opt_in_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_create_arena_app(*args: Any, **kwargs: Any) -> _StubNativeApp:
        captured.update(kwargs)
        return _StubNativeApp()

    monkeypatch.setattr(gateway_main, "create_arena_app", fake_create_arena_app)

    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _pool(EgressProxyMode.ALL, unused_proxy)
    app = create_app(
        make_settings(),
        _native_browser_config(
            "arena",
            egress_proxy=True,
            egress_browser=False,
            model="model-one",
        ),
        egress_pool=pool,
        start_discovery=False,
    )
    async with LifespanManager(app):
        assert isinstance(captured["http_transport"], ProxyPoolTransport)
        assert captured["proxy_provider"] is None
        assert captured["proxy_failure"] is None
