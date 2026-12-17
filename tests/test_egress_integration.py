"""Integration tests for the opt-in egress proxy pool.

The fake pool uses ``httpx.MockTransport`` for its proxy endpoints, and the
default direct client is redirected to another ``MockTransport`` so no test
can touch a real network.
"""

from __future__ import annotations

import json
import ssl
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
from freeproxy.errors import ConfigurationError, EgressDestinationDenied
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


def _regional_pool(
    mode: EgressProxyMode,
    handlers: dict[str, Handler],
    regions: dict[str, str],
    *,
    failure_threshold: int = 1,
    max_attempts: int = 2,
) -> ProxyPool:
    """Pool with one endpoint per host, each bound to its own MockTransport."""

    raw = ",".join(f"http://{host}:8080" for host in handlers)

    def factory(endpoint: Any, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        return httpx.MockTransport(handlers[endpoint.host])

    return ProxyPool(
        parse_proxy_urls(raw),
        mode=mode,
        regions=regions,
        transport_factory=factory,
        health_probe=_healthy_probe,
        health_interval_seconds=3600.0,
        failure_threshold=failure_threshold,
        max_attempts=max_attempts,
        allow_private=True,
    )


def _mixed_pool(
    mode: EgressProxyMode,
    handlers: dict[str, Handler],
    *,
    regions: dict[str, str] | None = None,
    failure_threshold: int = 1,
    max_attempts: int = 2,
) -> ProxyPool:
    """Pool keyed by full proxy URL, so HTTP(S) and SOCKS5 can be mixed."""

    raw = ",".join(handlers)
    endpoints = parse_proxy_urls(raw)
    by_safe_url = {
        endpoint.safe_url: handler
        for endpoint, handler in zip(endpoints, handlers.values(), strict=True)
    }

    def factory(endpoint: Any, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        return httpx.MockTransport(by_safe_url[endpoint.safe_url])

    return ProxyPool(
        endpoints,
        mode=mode,
        regions=regions,
        transport_factory=factory,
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
    # The CA context must reach the proxy transport: httpx ignores a custom
    # transport's client-level ``verify``, and a path string is deprecated.
    proxy_verify = captured["transport"]._verify
    assert isinstance(proxy_verify, ssl.SSLContext)
    expected_der = ssl.PEM_cert_to_DER_cert(TEST_CA_PEM.strip())
    assert expected_der in proxy_verify.get_ca_certs(binary_form=True)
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
            giga_allow_insecure_http=True,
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
    egress_allow_hosts: list[str] | None = None,
    egress_region: str | None = None,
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
            "egress_allow_hosts": egress_allow_hosts,
            "egress_region": egress_region,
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


# --- destination allowlist ---------------------------------------------------


def _allowlist_provider(
    provider_id: str,
    *,
    base_url: str,
    allow_hosts: list[str] | None,
    region: str | None = None,
) -> Any:
    return make_provider(
        provider_id,
        base_url=base_url,
        prefix=provider_id,
        models=["glm-4.7"],
        default_model="glm-4.7",
        api_key="glm-upstream-key",
    ).model_copy(
        update={
            "egress_proxy": True,
            "egress_allow_hosts": allow_hosts,
            "egress_region": region,
        }
    )


def _allowlist_config(
    providers: list[Any],
    *,
    alias_targets: list[str] | None = None,
) -> ProxyConfig:
    return ProxyConfig(
        providers=providers,
        aliases={"auto": alias_targets or [f"{providers[0].id}/glm-4.7"]},
    )


@pytest.mark.asyncio
async def test_allowlist_covering_generic_upstream_uses_proxy(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    proxy_requests: list[httpx.Request] = []

    def proxy_handler(request: httpx.Request) -> httpx.Response:
        proxy_requests.append(request)
        return completion(model="glm-4.7", content="allowed")

    def direct_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"direct transport must not be used: {request.url}")

    pool = _pool(EgressProxyMode.EGRESS, proxy_handler)
    config = _allowlist_config(
        [_allowlist_provider("glm", base_url="https://glm.test/v1", allow_hosts=["glm.test"])]
    )
    async with _gateway(monkeypatch, pool=pool, config=config, direct_handler=direct_handler) as (
        app,
        client,
    ):
        response = await client.post(
            "/v1/chat/completions", json=CHAT_PAYLOAD, headers=auth_headers
        )
        status = app.state.runtimes["glm"].status()

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "allowed"
    assert [request.url.host for request in proxy_requests] == ["glm.test"]
    assert status["egress_allow_hosts"] == ["glm.test"]


@pytest.mark.asyncio
async def test_allowlist_denies_generic_upstream_without_provider_penalty(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    proxy_requests: list[httpx.Request] = []

    def proxy_handler(request: httpx.Request) -> httpx.Response:
        proxy_requests.append(request)
        raise AssertionError(f"proxy must not be used: {request.url}")

    def direct_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"direct fallback is forbidden: {request.url}")

    pool = _pool(EgressProxyMode.EGRESS, proxy_handler)
    config = _allowlist_config(
        [
            _allowlist_provider(
                "glm",
                base_url="https://glm.test/v1",
                allow_hosts=["other.test"],
            )
        ]
    )
    async with _gateway(monkeypatch, pool=pool, config=config, direct_handler=direct_handler) as (
        app,
        client,
    ):
        response = await client.post(
            "/v1/chat/completions", json=CHAT_PAYLOAD, headers=auth_headers
        )
        provider_metrics = app.state.metrics.for_provider("glm")
        breaker = app.state.runtimes["glm"].breaker.status()
        verification = app.state.runtimes["glm"].status()["verification"]

    assert response.status_code == 403
    error = response.json()["error"]
    assert error["code"] == "egress_destination_denied"
    assert error["type"] == "permission_error"
    assert "glm.test" in error["message"]
    assert "egress_allow_hosts" in error["hint"]
    assert proxy_requests == []
    assert provider_metrics.attempts == 0
    assert provider_metrics.errors == 0
    assert breaker["consecutive_failures"] == 0
    assert breaker["open"] is False
    assert verification["pending"] is False


@pytest.mark.asyncio
async def test_alias_falls_back_past_a_denied_target(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    proxy_requests: list[httpx.Request] = []

    def proxy_handler(request: httpx.Request) -> httpx.Response:
        proxy_requests.append(request)
        return completion(model="glm-4.7", content="from allowed target")

    def direct_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"direct transport must not be used: {request.url}")

    blocked = _allowlist_provider(
        "blocked", base_url="https://blocked.test/v1", allow_hosts=["allowed.test"]
    )
    allowed = _allowlist_provider(
        "allowed", base_url="https://allowed.test/v1", allow_hosts=["allowed.test"]
    )
    config = _allowlist_config(
        [blocked, allowed],
        alias_targets=["blocked/glm-4.7", "allowed/glm-4.7"],
    )
    pool = _pool(EgressProxyMode.EGRESS, proxy_handler)
    alias_payload = {**CHAT_PAYLOAD, "model": "auto"}
    async with _gateway(monkeypatch, pool=pool, config=config, direct_handler=direct_handler) as (
        app,
        client,
    ):
        response = await client.post(
            "/v1/chat/completions", json=alias_payload, headers=auth_headers
        )
        blocked_metrics = app.state.metrics.for_provider("blocked")
        blocked_breaker = app.state.runtimes["blocked"].breaker.status()

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "from allowed target"
    assert response.headers["X-FreeProxy-Provider"] == "allowed"
    assert response.headers["X-FreeProxy-Fallback"] == "true"
    assert [request.url.host for request in proxy_requests] == ["allowed.test"]
    assert blocked_metrics.attempts == 0
    assert blocked_metrics.errors == 0
    assert blocked_breaker["consecutive_failures"] == 0


@pytest.mark.asyncio
async def test_alias_returns_403_when_every_target_is_denied(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    def proxy_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"proxy must not be used: {request.url}")

    def direct_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"direct fallback is forbidden: {request.url}")

    first = _allowlist_provider(
        "first", base_url="https://first.test/v1", allow_hosts=["other.test"]
    )
    second = _allowlist_provider(
        "second", base_url="https://second.test/v1", allow_hosts=["other.test"]
    )
    config = _allowlist_config(
        [first, second],
        alias_targets=["first/glm-4.7", "second/glm-4.7"],
    )
    pool = _pool(EgressProxyMode.EGRESS, proxy_handler)
    alias_payload = {**CHAT_PAYLOAD, "model": "auto"}
    async with _gateway(monkeypatch, pool=pool, config=config, direct_handler=direct_handler) as (
        app,
        client,
    ):
        response = await client.post(
            "/v1/chat/completions", json=alias_payload, headers=auth_headers
        )
        first_metrics = app.state.metrics.for_provider("first")
        second_metrics = app.state.metrics.for_provider("second")

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "egress_destination_denied"
    assert first_metrics.attempts == 0
    assert second_metrics.attempts == 0


@pytest.mark.asyncio
async def test_alias_keeps_provider_unavailable_when_a_denial_is_mixed_with_other_errors(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    def proxy_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("proxy unavailable", request=request)

    def direct_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"direct fallback is forbidden: {request.url}")

    denied = _allowlist_provider(
        "denied", base_url="https://denied.test/v1", allow_hosts=["other.test"]
    )
    failing = _allowlist_provider(
        "failing", base_url="https://failing.test/v1", allow_hosts=["failing.test"]
    )
    config = _allowlist_config(
        [denied, failing],
        alias_targets=["denied/glm-4.7", "failing/glm-4.7"],
    )
    pool = _pool(EgressProxyMode.EGRESS, proxy_handler)
    alias_payload = {**CHAT_PAYLOAD, "model": "auto"}
    async with _gateway(monkeypatch, pool=pool, config=config, direct_handler=direct_handler) as (
        _app,
        client,
    ):
        response = await client.post(
            "/v1/chat/completions", json=alias_payload, headers=auth_headers
        )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "provider_unavailable"


class _DenyingNativeApp:
    """Minimal native app that returns the mapped allowlist denial."""

    def __init__(self) -> None:
        self.state = SimpleNamespace()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        body = json.dumps(
            {
                "error": {
                    "message": "Egress destination 'chat.deepseek.com' is not allowed",
                    "type": "upstream_error",
                    "code": "egress_destination_denied",
                    "param": None,
                }
            }
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": body})


class _StreamDenyingNativeApp:
    """Native app that starts a 200 SSE stream and then reports a denial."""

    def __init__(self) -> None:
        self.state = SimpleNamespace()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        body = (
            b'data: {"error": {"message": "blocked", "code": '
            b'"egress_destination_denied"}}\n\n'
            b"data: [DONE]\n\n"
        )
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send({"type": "http.response.body", "body": body})


@pytest.mark.asyncio
async def test_native_stream_policy_denial_does_not_penalize_provider(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    monkeypatch.setattr(
        gateway_main,
        "create_deepseek_app",
        lambda *args, **kwargs: _StreamDenyingNativeApp(),
    )
    provider = make_provider(
        "deepseek",
        base_url="http://deepseek.native/v1",
        prefix="deepseek",
        models=["deepseek-chat"],
        default_model="deepseek-chat",
        api_key="unused-upstream-key",
    ).model_copy(update={"native": "deepseek"})
    config = ProxyConfig(
        providers=[provider],
        aliases={"auto": ["deepseek/deepseek-chat"]},
    )
    app = create_app(make_settings(), config, start_discovery=False)
    async with (
        LifespanManager(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
        ) as client,
    ):
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "deepseek/deepseek-chat",
                "stream": True,
                "messages": [{"role": "user", "content": "hello"}],
            },
            headers=auth_headers,
        )
        provider_metrics = app.state.metrics.for_provider("deepseek")
        breaker = app.state.runtimes["deepseek"].breaker.status()

    assert response.status_code == 200
    assert "egress_destination_denied" in response.text
    assert provider_metrics.errors == 0
    assert breaker["consecutive_failures"] == 0
    assert breaker["open"] is False


@pytest.mark.asyncio
async def test_native_policy_denial_is_a_403_without_breaker_penalty(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    monkeypatch.setattr(
        gateway_main,
        "create_deepseek_app",
        lambda *args, **kwargs: _DenyingNativeApp(),
    )
    provider = make_provider(
        "deepseek",
        base_url="http://deepseek.native/v1",
        prefix="deepseek",
        models=["deepseek-chat"],
        default_model="deepseek-chat",
        api_key="unused-upstream-key",
    ).model_copy(update={"native": "deepseek"})
    config = ProxyConfig(
        providers=[provider],
        aliases={"auto": ["deepseek/deepseek-chat"]},
    )
    app = create_app(make_settings(), config, start_discovery=False)
    async with (
        LifespanManager(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
        ) as client,
    ):
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "deepseek/deepseek-chat",
                "messages": [{"role": "user", "content": "hello"}],
            },
            headers=auth_headers,
        )
        provider_metrics = app.state.metrics.for_provider("deepseek")
        breaker = app.state.runtimes["deepseek"].breaker.status()
        verification = app.state.runtimes["deepseek"].status()["verification"]

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "egress_destination_denied"
    assert provider_metrics.errors == 0
    assert breaker["consecutive_failures"] == 0
    assert breaker["open"] is False
    assert verification["pending"] is False


@pytest.mark.asyncio
async def test_arena_catalog_allowlist_applies_without_browser_egress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_create_arena_app(*args: Any, **kwargs: Any) -> _StubNativeApp:
        captured.update(kwargs)
        return _StubNativeApp()

    monkeypatch.setattr(gateway_main, "create_arena_app", fake_create_arena_app)

    proxy_requests: list[httpx.Request] = []

    def proxy_handler(request: httpx.Request) -> httpx.Response:
        proxy_requests.append(request)
        return httpx.Response(200, json={"models": []})

    pool = _pool(EgressProxyMode.ALL, proxy_handler)
    app = create_app(
        make_settings(),
        _native_browser_config(
            "arena",
            egress_proxy=True,
            egress_browser=False,
            egress_allow_hosts=["arena.ai"],
            model="model-one",
        ),
        egress_pool=pool,
        start_discovery=False,
    )
    async with LifespanManager(app):
        assert captured["proxy_provider"] is None
        transport = captured["http_transport"]
        assert isinstance(transport, ProxyPoolTransport)

        allowed = await transport.handle_async_request(
            httpx.Request("GET", "https://arena.ai/nextjs-api/model-catalog")
        )
        assert allowed.status_code == 200
        assert [request.url.host for request in proxy_requests] == ["arena.ai"]

        with pytest.raises(EgressDestinationDenied):
            await transport.handle_async_request(
                httpx.Request("GET", "https://other.test/nextjs-api/model-catalog")
            )
    assert len(proxy_requests) == 1


# --- operator regions -------------------------------------------------------


@pytest.mark.asyncio
async def test_provider_region_uses_only_the_matching_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    eu_requests: list[httpx.Request] = []

    async def eu_handler(request: httpx.Request) -> httpx.Response:
        eu_requests.append(request)
        return completion(model="glm-4.7", content="from eu")

    def us_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected us proxy request: {request.url}")

    pool = _regional_pool(
        EgressProxyMode.EGRESS,
        {"eu.proxy": eu_handler, "us.proxy": us_handler},
        {"http://eu.proxy:8080": "eu", "http://us.proxy:8080": "us"},
    )
    provider = _allowlist_provider(
        "glm",
        base_url="https://glm.test/v1",
        allow_hosts=None,
        region="eu",
    )
    config = _allowlist_config([provider])

    def direct_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"direct transport must not be used: {request.url}")

    async with _gateway(
        monkeypatch,
        pool=pool,
        config=config,
        direct_handler=direct_handler,
    ) as (app, client):
        response = await client.post(
            "/v1/chat/completions", json=CHAT_PAYLOAD, headers=auth_headers
        )
        status = app.state.runtimes["glm"].status()

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "from eu"
    assert [request.url.host for request in eu_requests] == ["glm.test"]
    assert status["egress_region"] == "eu"
    assert pool.regions == {"http://eu.proxy:8080": "eu", "http://us.proxy:8080": "us"}


@pytest.mark.asyncio
async def test_missing_provider_region_fails_startup() -> None:
    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _regional_pool(
        EgressProxyMode.EGRESS,
        {"us.proxy": unused_proxy},
        {"http://us.proxy:8080": "us"},
    )
    provider = _allowlist_provider(
        "glm",
        base_url="https://glm.test/v1",
        allow_hosts=None,
        region="eu",
    )
    app = create_app(
        make_settings(),
        _allowlist_config([provider]),
        egress_pool=pool,
        start_discovery=False,
    )

    with pytest.raises(ConfigurationError, match="requires egress region 'eu'"):
        async with LifespanManager(app):
            pass


@pytest.mark.asyncio
async def test_disabled_provider_with_stale_region_does_not_block_startup() -> None:
    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _regional_pool(
        EgressProxyMode.EGRESS,
        {"us.proxy": unused_proxy},
        {"http://us.proxy:8080": "us"},
    )
    provider = _allowlist_provider(
        "glm",
        base_url="https://glm.test/v1",
        allow_hosts=None,
        region="eu",
    ).model_copy(update={"enabled": False})
    app = create_app(
        make_settings(),
        _allowlist_config([provider]),
        egress_pool=pool,
        start_discovery=False,
    )

    async with LifespanManager(app):
        assert app.state.runtimes["glm"].config.enabled is False


@pytest.mark.asyncio
async def test_missing_provider_region_does_not_fail_startup_when_pool_is_off() -> None:
    provider = _allowlist_provider(
        "glm",
        base_url="https://glm.test/v1",
        allow_hosts=None,
        region="eu",
    )
    app = create_app(
        make_settings(proxy_mode="off"),
        _allowlist_config([provider]),
        start_discovery=False,
    )

    async with LifespanManager(app):
        assert app.state.egress_pool is None


@pytest.mark.asyncio
async def test_qwen_browser_provider_is_region_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_create_qwen_app(*args: Any, **kwargs: Any) -> _StubNativeApp:
        captured.update(kwargs)
        return _StubNativeApp()

    monkeypatch.setattr(gateway_main, "create_qwen_app", fake_create_qwen_app)

    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _regional_pool(
        EgressProxyMode.EGRESS,
        {"eu.proxy": unused_proxy, "us.proxy": unused_proxy},
        {"http://eu.proxy:8080": "eu", "http://us.proxy:8080": "us"},
    )
    app = create_app(
        make_settings(),
        _native_browser_config(
            "qwen",
            egress_proxy=True,
            egress_browser=True,
            egress_region="eu",
            model="qwen3.7-max",
        ),
        egress_pool=pool,
        start_discovery=False,
    )
    async with LifespanManager(app):
        # Qwen chat is browser-only: there is no HTTP chat transport, but the
        # Playwright selector must be region-bound.
        assert captured["transport"] is None
        provider = captured["proxy_provider"]
        assert callable(provider)
        assert provider() == (0, {"server": "http://eu.proxy:8080"})


@pytest.mark.asyncio
async def test_arena_catalog_transport_is_region_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    eu_requests: list[httpx.Request] = []

    def fake_create_arena_app(*args: Any, **kwargs: Any) -> _StubNativeApp:
        captured.update(kwargs)
        return _StubNativeApp()

    monkeypatch.setattr(gateway_main, "create_arena_app", fake_create_arena_app)

    def eu_handler(request: httpx.Request) -> httpx.Response:
        eu_requests.append(request)
        return httpx.Response(200, json={"models": []})

    def us_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected us proxy request: {request.url}")

    pool = _regional_pool(
        EgressProxyMode.ALL,
        {"eu.proxy": eu_handler, "us.proxy": us_handler},
        {"http://eu.proxy:8080": "eu", "http://us.proxy:8080": "us"},
    )
    app = create_app(
        make_settings(),
        _native_browser_config(
            "arena",
            egress_proxy=True,
            egress_browser=False,
            egress_region="eu",
            model="model-one",
        ),
        egress_pool=pool,
        start_discovery=False,
    )
    async with LifespanManager(app):
        assert captured["proxy_provider"] is None
        transport = captured["http_transport"]
        assert isinstance(transport, ProxyPoolTransport)
        assert transport._region == "eu"

        response = await transport.handle_async_request(
            httpx.Request("GET", "https://arena.ai/nextjs-api/model-catalog")
        )
        assert response.status_code == 200
        assert [request.url.host for request in eu_requests] == ["arena.ai"]


# --- SOCKS5 for HTTP transports only ----------------------------------------


@pytest.mark.asyncio
async def test_generic_http_transport_can_use_socks_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    socks_requests: list[httpx.Request] = []

    def socks_handler(request: httpx.Request) -> httpx.Response:
        socks_requests.append(request)
        return completion(model="glm-4.7", content="through socks")

    def direct_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"direct transport must not be used: {request.url}")

    pool = _mixed_pool(
        EgressProxyMode.EGRESS,
        {"socks5://socks.proxy:1080": socks_handler},
    )
    async with _gateway(
        monkeypatch,
        pool=pool,
        config=_provider_config(egress_proxy=True),
        direct_handler=direct_handler,
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions", json=CHAT_PAYLOAD, headers=auth_headers
        )

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "through socks"
    assert [request.url.host for request in socks_requests] == ["glm.test"]


@pytest.mark.asyncio
async def test_browser_egress_rejects_socks_only_pool() -> None:
    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _mixed_pool(
        EgressProxyMode.EGRESS,
        {"socks5://socks.proxy:1080": unused_proxy},
    )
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

    with pytest.raises(ConfigurationError, match=r"no http\(s\) proxy"):
        async with LifespanManager(app):
            pass


@pytest.mark.asyncio
async def test_browser_provider_skips_socks_in_mixed_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_create_qwen_app(*args: Any, **kwargs: Any) -> _StubNativeApp:
        captured.update(kwargs)
        return _StubNativeApp()

    monkeypatch.setattr(gateway_main, "create_qwen_app", fake_create_qwen_app)

    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _mixed_pool(
        EgressProxyMode.EGRESS,
        {
            "socks5://socks.proxy:1080": unused_proxy,
            "http://http.proxy:8080": unused_proxy,
        },
    )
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
        assert provider() == (1, {"server": "http://http.proxy:8080"})


@pytest.mark.asyncio
async def test_browser_egress_requires_http_proxy_in_provider_region() -> None:
    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _mixed_pool(
        EgressProxyMode.EGRESS,
        {
            "http://http-eu.proxy:8080": unused_proxy,
            "socks5://socks-us.proxy:1080": unused_proxy,
        },
        regions={
            "http://http-eu.proxy:8080": "eu",
            "socks5://socks-us.proxy:1080": "us",
        },
    )
    app = create_app(
        make_settings(),
        _native_browser_config(
            "qwen",
            egress_proxy=True,
            egress_browser=True,
            egress_region="us",
            model="qwen3.7-max",
        ),
        egress_pool=pool,
        start_discovery=False,
    )

    with pytest.raises(ConfigurationError, match=r"no http\(s\) proxy") as exc_info:
        async with LifespanManager(app):
            pass

    assert "'us'" in str(exc_info.value)


@pytest.mark.asyncio
async def test_disabled_generic_http_egress_does_not_block_startup() -> None:
    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _pool(EgressProxyMode.EGRESS, unused_proxy)
    provider = _allowlist_provider(
        "glm",
        base_url="http://glm.test/v1",
        allow_hosts=None,
    ).model_copy(update={"enabled": False})
    app = create_app(
        make_settings(),
        _allowlist_config([provider]),
        egress_pool=pool,
        start_discovery=False,
    )

    async with LifespanManager(app):
        assert app.state.runtimes["glm"].config.enabled is False


@pytest.mark.asyncio
async def test_disabled_giga_insecure_egress_does_not_block_startup() -> None:
    def unused_proxy(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected proxy request: {request.url}")

    pool = _pool(EgressProxyMode.EGRESS, unused_proxy)
    provider = _giga_config().providers[0].model_copy(update={"enabled": False})
    config = ProxyConfig(
        providers=[provider],
        aliases={"auto": ["giga/GigaChat-3-Ultra"]},
    )
    app = create_app(
        make_settings(giga_auth_key="auth-key", giga_verify_ssl=False),
        config,
        egress_pool=pool,
        start_discovery=False,
    )

    async with LifespanManager(app):
        assert app.state.runtimes["giga"].config.enabled is False
