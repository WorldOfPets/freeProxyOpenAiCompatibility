from __future__ import annotations

import os
import socket
import ssl

import httpx
import pytest
from pydantic import ValidationError

from freeproxy.config import ProviderConfig, ProxyConfig, Settings
from freeproxy.egress import (
    EgressProxyMode,
    EgressProxyUnavailable,
    ProxyEndpoint,
    ProxyPool,
    ProxyPoolTransport,
    host_matches_allowlist,
    normalize_host_pattern,
    normalize_region_tag,
    parse_proxy_regions,
    parse_proxy_urls,
)
from freeproxy.errors import ConfigurationError, EgressDestinationDenied

from .conftest import make_provider

API_KEY = "test-key-0123456789abcdef"


class FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def monotonic(self) -> float:
        return self.now


class FakeTransport(httpx.AsyncBaseTransport):
    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls = 0
        self.closed = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        return await self.handler(request)

    async def aclose(self) -> None:
        self.closed += 1


class OneShotStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.consumed = False

    async def __aiter__(self):
        if self.consumed:
            raise AssertionError("streaming request body was replayed")
        self.consumed = True
        yield b"payload"


class FailingBodyStream(httpx.AsyncByteStream):
    def __init__(self, exc: Exception | None = None) -> None:
        self.exc = exc or httpx.ReadError("read failed")

    async def __aiter__(self):
        raise self.exc
        yield b""  # pragma: no cover


class TrackingBodyStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.closed = 0

    async def __aiter__(self):
        yield b"body"

    async def aclose(self) -> None:
        self.closed += 1


class FailingCloseBodyStream(httpx.AsyncByteStream):
    def __init__(self, exc: Exception | None = None) -> None:
        self.exc = exc or httpx.ReadError("close failed")
        self.closed = 0

    async def __aiter__(self):
        yield b"body"

    async def aclose(self) -> None:
        self.closed += 1
        raise self.exc


async def _ok_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"ok", request=request)


async def _failing_handler(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


def _pool(
    raw: str,
    *,
    transport_factory=None,
    health_probe=None,
    max_attempts: int = 2,
    failure_threshold: int = 2,
    clock=None,
    allow_private: bool = True,
    regions=None,
) -> ProxyPool:
    return ProxyPool(
        parse_proxy_urls(raw),
        regions=regions,
        transport_factory=transport_factory,
        health_probe=health_probe,
        max_attempts=max_attempts,
        failure_threshold=failure_threshold,
        clock=clock.monotonic if clock else FakeClock().monotonic,
        allow_private=allow_private,
    )


# --- configuration defaults -------------------------------------------------


def test_egress_proxy_is_disabled_by_default() -> None:
    settings = Settings(_env_file=None, api_keys=API_KEY)

    assert settings.proxy_mode is EgressProxyMode.OFF
    assert settings.proxy_urls.get_secret_value() == ""
    assert settings.proxy_allow_private is False
    assert settings.proxy_max_attempts == 2

    provider = make_provider(
        "glm",
        base_url="http://glm.test/v1",
        prefix="glm",
        models=["glm-4.7"],
        default_model="glm-4.7",
        api_key="upstream-key",
    )
    assert provider.egress_proxy is False


def test_egress_browser_is_disabled_by_default() -> None:
    provider = make_provider(
        "glm",
        base_url="http://glm.test/v1",
        prefix="glm",
        models=["glm-4.7"],
        default_model="glm-4.7",
        api_key="upstream-key",
    )

    assert provider.egress_browser is False


def _browser_provider(
    *,
    native: str | None = "qwen",
    egress_proxy: bool = False,
    egress_browser: bool = False,
) -> ProviderConfig:
    return ProviderConfig(
        id="browser",
        name="Browser",
        base_url="http://browser.native",
        api_key="",
        auth_mode="none",
        auth_required=False,
        native=native,
        prefix="browser",
        models=["browser-model"],
        default_model="browser-model",
        egress_proxy=egress_proxy,
        egress_browser=egress_browser,
    )


def test_egress_browser_requires_egress_proxy() -> None:
    with pytest.raises(ValidationError, match="egress_browser=true requires egress_proxy=true"):
        _browser_provider(native="qwen", egress_proxy=False, egress_browser=True)


@pytest.mark.parametrize("native", [None, "deepseek", "glm", "giga"])
def test_egress_browser_is_rejected_for_non_browser_natives(native: str | None) -> None:
    with pytest.raises(ValidationError, match="only supported for native qwen or arena"):
        _browser_provider(native=native, egress_proxy=True, egress_browser=True)


@pytest.mark.parametrize("native", ["qwen", "arena"])
def test_egress_browser_is_valid_for_qwen_and_arena(native: str) -> None:
    provider = _browser_provider(native=native, egress_proxy=True, egress_browser=True)

    assert provider.egress_proxy is True
    assert provider.egress_browser is True


@pytest.mark.parametrize("native", ["qwen", "arena"])
def test_http_egress_without_browser_opt_in_is_valid(native: str) -> None:
    provider = _browser_provider(native=native, egress_proxy=True, egress_browser=False)

    assert provider.egress_proxy is True
    assert provider.egress_browser is False


def _allowlist_provider(**kwargs) -> ProviderConfig:
    values = {
        "id": "allow",
        "name": "Allow",
        "base_url": "https://glm.test/v1",
        "api_key": "upstream-key",
        "prefix": "allow",
        "models": ["glm-4.7"],
        "default_model": "glm-4.7",
        "egress_proxy": True,
    }
    values.update(kwargs)
    return ProviderConfig(**values)


def test_egress_allow_hosts_defaults_to_none() -> None:
    provider = make_provider(
        "glm",
        base_url="http://glm.test/v1",
        prefix="glm",
        models=["glm-4.7"],
        default_model="glm-4.7",
        api_key="upstream-key",
    )

    assert provider.egress_allow_hosts is None


def test_egress_allow_hosts_are_normalized_and_deduplicated() -> None:
    provider = _allowlist_provider(
        egress_allow_hosts=[
            "Chat.Example.COM.",
            "chat.example.com",
            "*.Sub.Example.com",
            "[2001:DB8::1]",
            "192.168.0.1",
            "münchen.de",
        ]
    )

    assert provider.egress_allow_hosts == [
        "chat.example.com",
        "*.sub.example.com",
        "2001:db8::1",
        "192.168.0.1",
        "xn--mnchen-3ya.de",
    ]


def test_egress_allow_hosts_none_allows_every_destination() -> None:
    provider = _allowlist_provider(egress_allow_hosts=None)

    assert provider.egress_allow_hosts is None
    assert host_matches_allowlist("anything.example", provider.egress_allow_hosts) is True


def test_egress_allow_hosts_empty_list_is_rejected() -> None:
    with pytest.raises(ValidationError, match="must not be empty"):
        _allowlist_provider(egress_allow_hosts=[])


@pytest.mark.parametrize(
    "entry",
    [
        "",
        "   ",
        "*",
        "*.",
        "a.*.example.com",
        "foo.*.com",
        "https://chat.example.com",
        "chat.example.com/v1",
        "chat.example.com?x=1",
        "chat.example.com#fragment",
        "user@chat.example.com",
        "user:pass@chat.example.com",
        "chat.example.com:443",
        "[2001:db8::1]:443",
        "cha\t.example.com",
        "cha t.example.com",
        "foo_bar.example.com",
        "-foo.example.com",
        "foo-.example.com",
        "*.example.com:443",
        "*.1.2.3.4",
    ],
)
def test_invalid_egress_allow_hosts_are_rejected(entry: str) -> None:
    with pytest.raises(ValidationError, match="egress_allow_hosts entry 1"):
        _allowlist_provider(egress_allow_hosts=[entry])


def test_egress_allow_hosts_error_does_not_echo_credentials() -> None:
    with pytest.raises(ValidationError) as exc_info:
        _allowlist_provider(egress_allow_hosts=["https://alice:topsecret@chat.example.com"])

    message = str(exc_info.value)
    assert "topsecret" not in message
    assert "alice" not in message
    assert "https://alice" not in message
    assert "chat.example.com" not in message


def test_proxy_config_validation_error_hides_allowlist_input() -> None:
    data = {
        "providers": [
            {
                "id": "glm",
                "name": "GLM",
                "base_url": "https://glm.test/v1",
                "api_key": "upstream-key",
                "prefix": "glm",
                "models": ["glm-4.7"],
                "default_model": "glm-4.7",
                "egress_proxy": True,
                "egress_allow_hosts": ["https://alice:topsecret@glm.test"],
            }
        ],
        "aliases": {"auto": ["glm/glm-4.7"]},
    }

    with pytest.raises(ValidationError) as exc_info:
        ProxyConfig.model_validate(data)

    message = str(exc_info.value)
    assert "egress_allow_hosts" in message
    assert "alice" not in message
    assert "topsecret" not in message
    assert "https://alice" not in message


def test_egress_allow_hosts_requires_egress_proxy() -> None:
    with pytest.raises(ValidationError, match="requires egress_proxy=true"):
        _allowlist_provider(egress_proxy=False, egress_allow_hosts=["chat.example.com"])


@pytest.mark.parametrize("native", ["qwen", "arena"])
def test_egress_allow_hosts_is_rejected_with_egress_browser(native: str) -> None:
    with pytest.raises(ValidationError, match="egress_browser=false or enforce"):
        _allowlist_provider(
            native=native,
            base_url="http://browser.native",
            auth_mode="none",
            auth_required=False,
            api_key="",
            egress_browser=True,
            egress_allow_hosts=["chat.example.com"],
        )


def test_egress_allow_hosts_is_rejected_for_qwen() -> None:
    with pytest.raises(ValidationError, match="not supported for native qwen"):
        _allowlist_provider(
            native="qwen",
            base_url="http://browser.native",
            auth_mode="none",
            auth_required=False,
            api_key="",
            egress_browser=False,
            egress_allow_hosts=["*.native"],
        )


def test_egress_allow_hosts_is_valid_for_arena_without_browser_opt_in() -> None:
    provider = _allowlist_provider(
        native="arena",
        base_url="http://browser.native",
        auth_mode="none",
        auth_required=False,
        api_key="",
        egress_browser=False,
        egress_allow_hosts=["*.native"],
    )

    assert provider.egress_proxy is True
    assert provider.egress_browser is False
    assert provider.egress_allow_hosts == ["*.native"]


def test_egress_proxy_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FP_PROXY_MODE", "egress")
    monkeypatch.setenv("FP_PROXY_URLS", "http://proxy.example:8080")

    settings = Settings(_env_file=None, api_keys=API_KEY)

    assert settings.proxy_mode is EgressProxyMode.EGRESS
    assert settings.proxy_urls.get_secret_value() == "http://proxy.example:8080"


def test_mode_requires_at_least_one_proxy_url() -> None:
    with pytest.raises(ValidationError, match="FP_PROXY_MODE=egress"):
        Settings(_env_file=None, api_keys=API_KEY, proxy_mode="egress")


def test_mode_off_allows_configured_proxy_urls() -> None:
    settings = Settings(
        _env_file=None,
        api_keys=API_KEY,
        proxy_mode="off",
        proxy_urls="http://proxy.example:8080",
    )

    assert settings.proxy_mode is EgressProxyMode.OFF
    assert "proxy.example" not in str(settings.proxy_urls)


@pytest.mark.parametrize(
    "url",
    [
        "proxy.example",
        "ftp://proxy.example/health",
        "https://user:pass@proxy.example/health",
        "https://proxy.example/health?check=1",
        "https://proxy.example/health#fragment",
    ],
)
def test_invalid_health_url_is_rejected(url: str) -> None:
    with pytest.raises(ValidationError, match="proxy_health_url"):
        Settings(_env_file=None, api_keys=API_KEY, proxy_health_url=url)


def test_invalid_proxy_url_does_not_leak_credentials() -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(
            _env_file=None,
            api_keys=API_KEY,
            proxy_mode="egress",
            proxy_urls="http://user:hunter2@proxy.example:8080/path",
        )

    assert "hunter2" not in str(exc_info.value)


def test_unknown_proxy_mode_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, api_keys=API_KEY, proxy_mode="socks5")


def test_from_settings_returns_none_when_disabled() -> None:
    settings = Settings(
        _env_file=None,
        api_keys=API_KEY,
        proxy_urls="http://proxy.example:8080",
    )

    assert ProxyPool.from_settings(settings) is None


def test_from_settings_builds_enabled_pool() -> None:
    settings = Settings(
        _env_file=None,
        api_keys=API_KEY,
        proxy_mode="all",
        proxy_urls="http://proxy.example:8080",
    )

    pool = ProxyPool.from_settings(settings)

    assert pool is not None
    assert pool.enabled is True
    assert pool.mode is EgressProxyMode.ALL


# --- parsing ----------------------------------------------------------------


def test_parse_multiple_urls_and_deduplicate() -> None:
    endpoints = parse_proxy_urls(
        " http://proxy-a:8080 ,\n https://user:p%40ss@proxy-b:8443/ \n\nhttp://proxy-a:8080\n"
    )

    assert [endpoint.safe_url for endpoint in endpoints] == [
        "http://proxy-a:8080",
        "https://proxy-b:8443",
    ]
    assert endpoints[1].username == "user"
    assert endpoints[1].password == "p@ss"
    assert endpoints[1].httpx_proxy == "https://user:p%40ss@proxy-b:8443"


def test_parse_default_ports_and_ipv6() -> None:
    assert parse_proxy_urls("http://proxy.example")[0].port == 80
    assert parse_proxy_urls("https://proxy.example")[0].port == 443

    endpoint = parse_proxy_urls("http://[::1]:8080", allow_private=True)[0]
    assert endpoint.safe_url == "http://[::1]:8080"


def test_parse_empty_input() -> None:
    assert parse_proxy_urls("") == []
    assert parse_proxy_urls(" , \n ") == []


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("ftp://proxy.example:8080", "unsupported scheme"),
        ("http://", "host is required"),
        ("http://proxy.example:notaport", "invalid port"),
        ("http://proxy.example:70000", "invalid port"),
        ("http://proxy.example:8080/path", "path is not allowed"),
        ("http://proxy.example:8080?query=1", "query and fragment"),
        ("http://proxy.example:8080#fragment", "query and fragment"),
    ],
)
def test_invalid_proxy_urls(url: str, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        parse_proxy_urls(url)


def test_parse_errors_never_include_the_url_or_credentials() -> None:
    with pytest.raises(ValueError) as exc_info:
        parse_proxy_urls("http://user:topsecret@proxy.example:8080/path")

    message = str(exc_info.value)
    assert "topsecret" not in message
    assert "http://" not in message
    assert "@" not in message


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080",
        "http://localhost:8080",
        "http://10.0.0.1:8080",
        "http://192.168.1.10:8080",
        "http://169.254.1.1:8080",
        "http://0.0.0.0:8080",
        "http://224.0.0.1:8080",
        "http://240.0.0.1:8080",
        "http://100.64.0.1:8080",
        "http://192.0.2.10:8080",
        "http://[::1]:8080",
        "http://[fc00::1]:8080",
        "http://[2001:db8::1]:8080",
    ],
)
def test_private_addresses_are_rejected_when_disallowed(url: str) -> None:
    with pytest.raises(ValueError, match="private or local"):
        parse_proxy_urls(url, allow_private=False)


def test_public_literal_is_allowed_when_private_disallowed() -> None:
    endpoint = parse_proxy_urls("http://8.8.8.8:8080", allow_private=False)[0]
    assert endpoint.host == "8.8.8.8"


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080",
        "http://localhost:8080",
        "http://10.0.0.1:8080",
        "http://[::1]:8080",
    ],
)
def test_private_addresses_are_allowed_when_opted_in(url: str) -> None:
    endpoint = parse_proxy_urls(url, allow_private=True)[0]
    assert endpoint.host


# --- credentials and redaction ---------------------------------------------


def test_credentials_are_redacted_everywhere_except_httpx_url() -> None:
    endpoint = parse_proxy_urls("https://alice:s3cr3t@proxy.example:8443")[0]

    assert endpoint.safe_url == "https://proxy.example:8443"
    assert endpoint.httpx_proxy == "https://alice:s3cr3t@proxy.example:8443"
    assert endpoint.playwright_proxy == {
        "server": "https://proxy.example:8443",
        "username": "alice",
        "password": "s3cr3t",
    }
    assert "s3cr3t" not in str(endpoint)
    assert "s3cr3t" not in repr(endpoint)

    pool = ProxyPool([endpoint], allow_private=True)
    snapshot = pool.snapshot()
    assert "s3cr3t" not in repr(snapshot)
    assert snapshot[0]["safe_url"] == "https://proxy.example:8443"


def test_playwright_proxy_without_credentials_includes_server_only() -> None:
    endpoint: ProxyEndpoint = parse_proxy_urls("http://proxy.example:8080")[0]

    assert endpoint.httpx_proxy == endpoint.safe_url
    assert endpoint.playwright_proxy == {"server": "http://proxy.example:8080"}
    assert "username" not in endpoint.playwright_proxy
    assert "password" not in endpoint.playwright_proxy


def test_mark_failure_redacts_url_userinfo() -> None:
    pool = _pool("http://proxy.example:8080")

    pool.mark_failure(0, "http://user:hunter2@proxy.example:8080 failed")

    last_error = pool.snapshot()[0]["last_error"]
    assert last_error is not None
    assert "hunter2" not in last_error
    assert "user:" not in last_error
    assert "[redacted]@" in last_error


def test_mark_failure_redacts_raw_at_sign_inside_password() -> None:
    pool = _pool("http://proxy.example:8080")

    pool.mark_failure(0, "https://user:p@ss@proxy.example:8080 failed")

    last_error = pool.snapshot()[0]["last_error"]
    assert last_error == "https://[redacted]@proxy.example:8080 failed"
    assert "p@ss" not in (last_error or "")
    assert "ss@proxy" not in (last_error or "")


def test_mark_failure_keeps_reason_without_url_unchanged() -> None:
    pool = _pool("http://proxy.example:8080")

    pool.mark_failure(0, "connect error")

    assert pool.snapshot()[0]["last_error"] == "connect error"


# --- sticky selection -------------------------------------------------------


def test_sticky_selection_and_failure_shift() -> None:
    pool = _pool(
        "http://a.example:8080,http://b.example:8080,http://c.example:8080",
        failure_threshold=1,
    )

    first = pool.select("alpha")
    assert first is not None and first.index == 0
    again = pool.select("alpha")
    assert again is not None and again.index == 0

    other = pool.select("beta")
    assert other is not None and other.index == 1

    pool.mark_failure(0, "ConnectError")
    shifted = pool.select("alpha")
    assert shifted is not None and shifted.index == 1

    excluded = pool.select("alpha", exclude={1})
    assert excluded is not None and excluded.index == 2
    assert pool.select("alpha", exclude={0, 1, 2}) is None


def test_selection_returns_none_when_every_proxy_is_unhealthy() -> None:
    pool = _pool("http://a.example:8080,http://b.example:8080", failure_threshold=1)
    pool.mark_failure(0, "ConnectError")
    pool.mark_failure(1, "timeout")

    assert pool.select("alpha") is None


# --- transport failover -----------------------------------------------------


async def test_transport_fails_over_to_the_next_proxy() -> None:
    calls: list[str] = []

    async def first_handler(request: httpx.Request) -> httpx.Response:
        calls.append("a")
        raise httpx.ConnectError("connection refused", request=request)

    async def second_handler(request: httpx.Request) -> httpx.Response:
        calls.append("b")
        return httpx.Response(200, content=b"ok", request=request)

    fake = {
        "a.example": FakeTransport(first_handler),
        "b.example": FakeTransport(second_handler),
    }

    def factory(endpoint: ProxyEndpoint, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        return fake[endpoint.host]

    pool = _pool(
        "http://a.example:8080,http://b.example:8080",
        transport_factory=factory,
        failure_threshold=1,
        max_attempts=2,
    )
    transport = pool.transport("provider")
    assert transport is not None

    response = await transport.handle_async_request(
        httpx.Request("GET", "https://upstream.test/v1/chat")
    )

    assert response.status_code == 200
    assert calls == ["a", "b"]
    assert fake["a.example"].calls == 1
    assert fake["b.example"].calls == 1


async def test_transport_fails_closed_when_all_proxies_fail() -> None:
    fake = {
        "a.example": FakeTransport(_failing_handler),
        "b.example": FakeTransport(_failing_handler),
    }

    def factory(endpoint: ProxyEndpoint, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        return fake[endpoint.host]

    pool = _pool(
        "http://a.example:8080,http://b.example:8080",
        transport_factory=factory,
        failure_threshold=1,
        max_attempts=3,
    )
    transport = pool.transport("provider")
    assert transport is not None

    with pytest.raises(EgressProxyUnavailable):
        await transport.handle_async_request(httpx.Request("GET", "https://upstream.test/v1/chat"))

    assert fake["a.example"].calls == 1
    assert fake["b.example"].calls == 1


async def test_transport_does_not_retry_after_a_response() -> None:
    first = FakeTransport(
        lambda request: _response_with_stream(request),
    )
    second = FakeTransport(_ok_handler)

    def factory(endpoint: ProxyEndpoint, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        return first if endpoint.host == "a.example" else second

    pool = _pool(
        "http://a.example:8080,http://b.example:8080",
        transport_factory=factory,
    )
    transport = pool.transport("provider")
    assert transport is not None

    response = await transport.handle_async_request(
        httpx.Request("GET", "https://upstream.test/v1/chat")
    )

    assert response.status_code == 200
    assert first.calls == 1
    assert second.calls == 0


async def _response_with_stream(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, stream=httpx.ByteStream(b"ok"), request=request)


async def test_body_failure_after_headers_marks_proxy_unhealthy() -> None:
    async def failing_body(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=FailingBodyStream(), request=request)

    fake = FakeTransport(failing_body)
    pool = _pool(
        "http://a.example:8080",
        transport_factory=lambda endpoint, verify: fake,
        failure_threshold=1,
    )
    transport = pool.transport("provider")
    assert transport is not None

    response = await transport.handle_async_request(
        httpx.Request("GET", "https://upstream.test/v1/chat")
    )
    with pytest.raises(httpx.ReadError):
        await response.aread()

    snapshot = pool.snapshot()[0]
    assert snapshot["healthy"] is False
    assert snapshot["failures"] == 1
    assert snapshot["last_error"] == "read error"

    # Closing after a failed body must not count the same failure twice.
    await response.aclose()
    assert pool.snapshot()[0]["failures"] == 1


async def test_successful_body_does_not_mark_failure() -> None:
    async def streaming_body(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=httpx.ByteStream(b"hello"), request=request)

    fake = FakeTransport(streaming_body)
    pool = _pool("http://a.example:8080", transport_factory=lambda endpoint, verify: fake)
    transport = pool.transport("provider")
    assert transport is not None

    response = await transport.handle_async_request(
        httpx.Request("GET", "https://upstream.test/v1/chat")
    )

    assert await response.aread() == b"hello"
    await response.aclose()
    snapshot = pool.snapshot()[0]
    assert snapshot["failures"] == 0
    assert snapshot["last_error"] is None
    assert snapshot["healthy"] is True


async def test_two_body_failures_at_threshold_two_mark_proxy_unhealthy() -> None:
    async def failing_body(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=FailingBodyStream(), request=request)

    fake = FakeTransport(failing_body)
    pool = _pool(
        "http://a.example:8080",
        transport_factory=lambda endpoint, verify: fake,
        failure_threshold=2,
    )
    transport = pool.transport("provider")
    assert transport is not None

    for _ in range(2):
        response = await transport.handle_async_request(
            httpx.Request("GET", "https://upstream.test/v1/chat")
        )
        with pytest.raises(httpx.ReadError):
            await response.aread()

    snapshot = pool.snapshot()[0]
    assert snapshot["healthy"] is False
    assert snapshot["failures"] == 2
    assert snapshot["cooldown_remaining"] == 60.0
    assert snapshot["last_error"] == "read error"
    assert pool.select("provider") is None


def test_headers_success_keeps_failure_history() -> None:
    pool = _pool("http://a.example:8080", failure_threshold=2)

    pool.mark_failure(0, "read error")
    pool.mark_headers_success(0, 12.5)

    snapshot = pool.snapshot()[0]
    assert snapshot["healthy"] is True
    assert snapshot["failures"] == 1
    assert snapshot["last_error"] == "read error"
    assert snapshot["latency_ms"] == 12.5
    assert snapshot["cooldown_remaining"] == 0.0


def test_body_success_clears_failure_history() -> None:
    pool = _pool("http://a.example:8080", failure_threshold=2)

    pool.mark_failure(0, "read error")
    pool.mark_headers_success(0, 12.5)
    pool.mark_body_success(0)

    snapshot = pool.snapshot()[0]
    assert snapshot["healthy"] is True
    assert snapshot["failures"] == 0
    assert snapshot["last_error"] is None
    assert snapshot["cooldown_remaining"] == 0.0


async def test_body_stream_aclose_without_reading_is_safe() -> None:
    stream = TrackingBodyStream()

    async def streaming_body(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream, request=request)

    fake = FakeTransport(streaming_body)
    pool = _pool("http://a.example:8080", transport_factory=lambda endpoint, verify: fake)
    transport = pool.transport("provider")
    assert transport is not None

    response = await transport.handle_async_request(
        httpx.Request("GET", "https://upstream.test/v1/chat")
    )
    await response.aclose()

    assert stream.closed == 1
    assert response.is_closed is True
    snapshot = pool.snapshot()[0]
    assert snapshot["failures"] == 0
    assert snapshot["last_error"] is None


async def test_body_stream_aclose_failure_is_recorded_without_raising() -> None:
    stream = FailingCloseBodyStream()

    async def streaming_body(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream, request=request)

    fake = FakeTransport(streaming_body)
    pool = _pool(
        "http://a.example:8080",
        transport_factory=lambda endpoint, verify: fake,
        failure_threshold=1,
    )
    transport = pool.transport("provider")
    assert transport is not None

    response = await transport.handle_async_request(
        httpx.Request("GET", "https://upstream.test/v1/chat")
    )

    # Cleanup paths must not see a 500 just because closing a dead proxy
    # connection failed after the body/headers were handled.
    await response.aclose()

    assert stream.closed == 1
    snapshot = pool.snapshot()[0]
    assert snapshot["healthy"] is False
    assert snapshot["failures"] == 1
    assert snapshot["last_error"] == "read error"

    # A repeated close is swallowed and does not count the failure twice.
    await response.stream.aclose()
    assert stream.closed == 2
    assert pool.snapshot()[0]["failures"] == 1


async def test_streaming_request_body_is_not_replayed() -> None:
    first = FakeTransport(_failing_handler)
    second = FakeTransport(_ok_handler)

    def factory(endpoint: ProxyEndpoint, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        return first if endpoint.host == "a.example" else second

    pool = _pool(
        "http://a.example:8080,http://b.example:8080",
        transport_factory=factory,
        failure_threshold=1,
    )
    transport = pool.transport("provider")
    assert transport is not None
    request = httpx.Request(
        "POST",
        "https://upstream.test/v1/chat",
        stream=OneShotStream(),
    )

    with pytest.raises(httpx.ConnectError):
        await transport.handle_async_request(request)

    assert first.calls == 1
    assert second.calls == 0


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda request: httpx.ReadTimeout("read timed out", request=request),
        lambda request: httpx.WriteTimeout("write timed out", request=request),
        lambda request: httpx.ReadError("read failed", request=request),
        lambda request: httpx.WriteError("write failed", request=request),
        lambda request: httpx.RemoteProtocolError("protocol failed", request=request),
    ],
)
async def test_passive_errors_mark_failure_without_retry(error_factory) -> None:
    calls: list[str] = []

    async def failing(request: httpx.Request) -> httpx.Response:
        calls.append("a")
        raise error_factory(request)

    async def other(request: httpx.Request) -> httpx.Response:
        calls.append("b")
        return httpx.Response(200, content=b"ok", request=request)

    fake = {
        "a.example": FakeTransport(failing),
        "b.example": FakeTransport(other),
    }

    def factory(endpoint: ProxyEndpoint, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        return fake[endpoint.host]

    pool = _pool(
        "http://a.example:8080,http://b.example:8080",
        transport_factory=factory,
        failure_threshold=1,
        max_attempts=2,
    )
    transport = pool.transport("provider")
    assert transport is not None
    expected = type(error_factory(httpx.Request("GET", "https://upstream.test/")))

    with pytest.raises(expected):
        await transport.handle_async_request(httpx.Request("GET", "https://upstream.test/v1/chat"))

    assert calls == ["a"]
    assert fake["b.example"].calls == 0
    snapshot = pool.snapshot()[0]
    assert snapshot["failures"] == 1
    assert snapshot["healthy"] is False


async def test_http_407_fails_over_to_the_next_proxy() -> None:
    calls: list[str] = []

    async def unauthorized(request: httpx.Request) -> httpx.Response:
        calls.append("a")
        return httpx.Response(407, content=b"proxy auth required", request=request)

    async def other(request: httpx.Request) -> httpx.Response:
        calls.append("b")
        return httpx.Response(200, content=b"ok", request=request)

    fake = {
        "a.example": FakeTransport(unauthorized),
        "b.example": FakeTransport(other),
    }

    def factory(endpoint: ProxyEndpoint, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        return fake[endpoint.host]

    pool = _pool(
        "http://a.example:8080,http://b.example:8080",
        transport_factory=factory,
        failure_threshold=1,
        max_attempts=2,
    )
    transport = pool.transport("provider")
    assert transport is not None

    response = await transport.handle_async_request(
        httpx.Request("GET", "https://upstream.test/v1/chat")
    )

    assert response.status_code == 200
    assert calls == ["a", "b"]
    snapshot = pool.snapshot()[0]
    assert snapshot["last_error"] == "HTTP 407"
    assert snapshot["failures"] == 1


async def test_http_407_fails_over_and_replays_post_body() -> None:
    calls: list[str] = []
    bodies: list[bytes] = []
    payload = b'{"model":"glm-4.7","messages":[{"role":"user","content":"hi"}]}'

    async def unauthorized(request: httpx.Request) -> httpx.Response:
        calls.append("a")
        return httpx.Response(407, content=b"proxy auth required", request=request)

    async def other(request: httpx.Request) -> httpx.Response:
        calls.append("b")
        bodies.append(request.content)
        return httpx.Response(200, content=b"ok", request=request)

    fake = {
        "a.example": FakeTransport(unauthorized),
        "b.example": FakeTransport(other),
    }

    def factory(endpoint: ProxyEndpoint, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        return fake[endpoint.host]

    pool = _pool(
        "http://a.example:8080,http://b.example:8080",
        transport_factory=factory,
        failure_threshold=1,
        max_attempts=2,
    )
    transport = pool.transport("provider")
    assert transport is not None

    response = await transport.handle_async_request(
        httpx.Request("POST", "https://upstream.test/v1/chat", content=payload)
    )

    assert response.status_code == 200
    assert calls == ["a", "b"]
    assert bodies == [payload]
    assert fake["a.example"].calls == 1
    assert fake["b.example"].calls == 1


async def test_https_connect_proxy_error_fails_over() -> None:
    calls: list[str] = []

    async def proxy_rejected(request: httpx.Request) -> httpx.Response:
        calls.append("a")
        raise httpx.ProxyError("407 Proxy Authentication Required", request=request)

    async def other(request: httpx.Request) -> httpx.Response:
        calls.append("b")
        return httpx.Response(200, content=b"ok", request=request)

    fake = {
        "a.example": FakeTransport(proxy_rejected),
        "b.example": FakeTransport(other),
    }

    def factory(endpoint: ProxyEndpoint, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        return fake[endpoint.host]

    pool = _pool(
        "http://a.example:8080,http://b.example:8080",
        transport_factory=factory,
        failure_threshold=1,
        max_attempts=2,
    )
    transport = pool.transport("provider")
    assert transport is not None

    response = await transport.handle_async_request(
        httpx.Request("GET", "https://upstream.test/v1/chat")
    )

    assert response.status_code == 200
    assert calls == ["a", "b"]
    snapshot = pool.snapshot()[0]
    assert snapshot["last_error"] == "proxy error"
    assert snapshot["failures"] == 1


async def test_http_407_everywhere_fails_closed() -> None:
    async def unauthorized(request: httpx.Request) -> httpx.Response:
        return httpx.Response(407, content=b"proxy auth required", request=request)

    fake = {
        "a.example": FakeTransport(unauthorized),
        "b.example": FakeTransport(unauthorized),
    }

    def factory(endpoint: ProxyEndpoint, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        return fake[endpoint.host]

    pool = _pool(
        "http://a.example:8080,http://b.example:8080",
        transport_factory=factory,
        failure_threshold=1,
        max_attempts=3,
    )
    transport = pool.transport("provider")
    assert transport is not None

    with pytest.raises(EgressProxyUnavailable):
        await transport.handle_async_request(httpx.Request("GET", "https://upstream.test/v1/chat"))

    assert fake["a.example"].calls == 1
    assert fake["b.example"].calls == 1


async def test_http_407_for_streaming_body_fails_closed_without_retry() -> None:
    async def unauthorized(request: httpx.Request) -> httpx.Response:
        return httpx.Response(407, content=b"proxy auth required", request=request)

    first = FakeTransport(unauthorized)
    second = FakeTransport(_ok_handler)

    def factory(endpoint: ProxyEndpoint, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        return first if endpoint.host == "a.example" else second

    pool = _pool(
        "http://a.example:8080,http://b.example:8080",
        transport_factory=factory,
        failure_threshold=1,
    )
    transport = pool.transport("provider")
    assert transport is not None
    request = httpx.Request(
        "POST",
        "https://upstream.test/v1/chat",
        stream=OneShotStream(),
    )

    with pytest.raises(EgressProxyUnavailable, match="407"):
        await transport.handle_async_request(request)

    assert first.calls == 1
    assert second.calls == 0


async def test_wrapper_aclose_does_not_close_pool_transports() -> None:
    fake = FakeTransport(_ok_handler)
    pool = _pool(
        "http://a.example:8080",
        transport_factory=lambda endpoint, verify: fake,
    )
    transport = pool.transport("provider")
    assert transport is not None
    await transport.handle_async_request(httpx.Request("GET", "https://upstream.test/"))

    wrapper: ProxyPoolTransport = transport
    await wrapper.aclose()

    assert fake.closed == 0
    await pool.aclose()
    assert fake.closed == 1


async def test_transport_passes_verify_to_factory_and_caches_per_variant() -> None:
    seen: list[tuple[str, bool | ssl.SSLContext]] = []
    fake = FakeTransport(_ok_handler)

    def factory(endpoint: ProxyEndpoint, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        seen.append((endpoint.host, verify))
        return fake

    pool = _pool("http://a.example:8080", transport_factory=factory)
    ca_context = ssl.create_default_context()

    ca_transport = pool.transport("provider", verify=ca_context)
    assert ca_transport is not None
    await ca_transport.handle_async_request(httpx.Request("GET", "https://upstream.test/"))
    await ca_transport.handle_async_request(httpx.Request("GET", "https://upstream.test/"))

    default_transport = pool.transport("provider")
    assert default_transport is not None
    await default_transport.handle_async_request(httpx.Request("GET", "https://upstream.test/"))

    no_verify_transport = pool.transport("provider", verify=False)
    assert no_verify_transport is not None
    await no_verify_transport.handle_async_request(httpx.Request("GET", "https://upstream.test/"))

    # ``ca_context`` compares by identity, so this also pins the cached value:
    # one transport per distinct verify value, not one per request.
    assert seen == [
        ("a.example", ca_context),
        ("a.example", True),
        ("a.example", False),
    ]


def test_default_transport_factory_passes_verify_to_httpx(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_transport(**kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", fake_transport)
    pool = _pool("http://a.example:8080")
    context = ssl.create_default_context()

    pool._default_transport_factory(pool._states[0].endpoint, context)

    assert captured["verify"] is context
    assert captured["proxy"] == pool._states[0].endpoint.httpx_proxy
    assert captured["trust_env"] is False


async def test_aclose_closes_every_verify_variant() -> None:
    transports: dict[bool | ssl.SSLContext, FakeTransport] = {}

    def factory(endpoint: ProxyEndpoint, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        transport = FakeTransport(_ok_handler)
        transports[verify] = transport
        return transport

    pool = _pool("http://a.example:8080", transport_factory=factory)
    ca_context = ssl.create_default_context()
    for verify in (ca_context, True):
        transport = pool.transport("provider", verify=verify)
        assert transport is not None
        await transport.handle_async_request(httpx.Request("GET", "https://upstream.test/"))

    await pool.aclose()

    assert set(transports) == {ca_context, True}
    assert all(transport.closed == 1 for transport in transports.values())


async def test_pool_timeout_does_not_punish_the_proxy() -> None:
    async def pool_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.PoolTimeout("pool exhausted", request=request)

    fake = FakeTransport(pool_timeout)
    pool = _pool(
        "http://a.example:8080",
        transport_factory=lambda endpoint, verify: fake,
        failure_threshold=1,
    )
    transport = pool.transport("provider")
    assert transport is not None

    with pytest.raises(httpx.PoolTimeout):
        await transport.handle_async_request(httpx.Request("GET", "https://upstream.test/"))

    snapshot = pool.snapshot()[0]
    assert snapshot["failures"] == 0
    assert snapshot["healthy"] is None
    assert snapshot["last_error"] is None


@pytest.mark.parametrize("error_type", [httpx.InvalidURL, ImportError, ValueError])
async def test_invalid_transport_factory_fails_closed_without_500(error_type) -> None:
    def factory(endpoint: ProxyEndpoint, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        raise error_type("invalid proxy configuration")

    pool = _pool(
        "http://a.example:8080",
        transport_factory=factory,
        failure_threshold=1,
    )
    transport = pool.transport("provider")
    assert transport is not None

    with pytest.raises(EgressProxyUnavailable):
        await transport.handle_async_request(httpx.Request("GET", "https://upstream.test/"))

    snapshot = pool.snapshot()[0]
    assert snapshot["healthy"] is False
    assert snapshot["failures"] == 1
    assert snapshot["last_error"] == error_type.__name__


# --- health checks ----------------------------------------------------------


async def test_health_check_transitions_and_cooldown() -> None:
    clock = FakeClock()
    outcomes: list[float | BaseException] = [
        12.5,
        RuntimeError("http://user:hunter2@proxy.example"),
        RuntimeError("boom"),
    ]

    async def probe(endpoint: ProxyEndpoint) -> float:
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    pool = _pool(
        "http://proxy.example:8080",
        health_probe=probe,
        failure_threshold=2,
        clock=clock,
    )

    await pool.check_all()
    snapshot = pool.snapshot()[0]
    assert snapshot["healthy"] is True
    assert snapshot["latency_ms"] == 12.5
    assert snapshot["failures"] == 0

    await pool.check_all()
    snapshot = pool.snapshot()[0]
    assert snapshot["healthy"] is True
    assert snapshot["failures"] == 1
    assert snapshot["last_error"] == "RuntimeError"
    assert "hunter2" not in repr(snapshot)

    await pool.check_all()
    snapshot = pool.snapshot()[0]
    assert snapshot["healthy"] is False
    assert snapshot["failures"] == 2
    assert snapshot["cooldown_remaining"] == 60.0

    clock.now += 15
    assert pool.snapshot()[0]["cooldown_remaining"] == 45.0


async def test_start_rejects_literal_private_proxy_when_not_allowed() -> None:
    async def probe(endpoint: ProxyEndpoint) -> float:
        raise AssertionError("health probe must not run for a rejected endpoint")

    pool = _pool(
        "http://127.0.0.1:8080",
        health_probe=probe,
        allow_private=False,
    )

    with pytest.raises(ConfigurationError, match="private or local"):
        await pool.start()


async def test_start_rejects_private_dns_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_getaddrinfo(host, port, **kwargs):
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("10.0.0.7", 8080),
            )
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    async def probe(endpoint: ProxyEndpoint) -> float:
        raise AssertionError("health probe must not run for a rejected endpoint")

    pool = _pool(
        "http://proxy.example:8080",
        health_probe=probe,
        allow_private=False,
    )

    with pytest.raises(ConfigurationError, match="resolves to a private"):
        await pool.start()


async def test_aclose_closes_transports_once_and_cancels_health_loop() -> None:
    fake = FakeTransport(_ok_handler)

    async def probe(endpoint: ProxyEndpoint) -> float:
        return 1.0

    pool = ProxyPool(
        parse_proxy_urls("http://proxy.example:8080"),
        health_probe=probe,
        transport_factory=lambda endpoint, verify: fake,
        health_interval_seconds=3600,
        allow_private=True,
    )
    await pool.start()

    transport = pool.transport("provider")
    assert transport is not None
    await transport.handle_async_request(httpx.Request("GET", "https://upstream.test/"))

    await pool.aclose()
    assert fake.closed == 1
    assert pool._health_task is None

    await pool.aclose()
    assert fake.closed == 1


# --- startup diagnostics ----------------------------------------------------


def _clear_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("FP_", "GIGA_")):
            monkeypatch.delenv(name, raising=False)


def test_main_validation_error_hides_health_url_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from freeproxy.main import main

    _clear_settings_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", API_KEY)
    monkeypatch.setenv("FP_PROXY_MODE", "egress")
    monkeypatch.setenv("FP_PROXY_URLS", "http://proxy.example:8080")
    monkeypatch.setenv("FP_PROXY_HEALTH_URL", "http://user:secret@health.example/check")

    with pytest.raises(SystemExit) as exc_info:
        main()

    message = str(exc_info.value)
    assert "proxy_health_url" in message
    assert "must not contain credentials" in message
    assert "secret" not in message
    assert "user@" not in message
    assert "input_value" not in message


def test_validation_error_summary_hides_health_url_credentials() -> None:
    from freeproxy.main import _validation_error_summary

    with pytest.raises(ValidationError) as exc_info:
        Settings(
            _env_file=None,
            api_keys=API_KEY,
            proxy_health_url="http://user:secret@health.example/check",
        )

    summary = _validation_error_summary(exc_info.value)
    assert "proxy_health_url" in summary
    assert "must not contain credentials" in summary
    assert "secret" not in summary
    assert "user@" not in summary
    assert "input_value" not in summary


def test_main_validation_error_remains_readable(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from freeproxy.main import main

    _clear_settings_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", API_KEY)
    monkeypatch.setenv("FP_PROXY_MODE", "socks5")

    with pytest.raises(SystemExit) as exc_info:
        main()

    message = str(exc_info.value)
    assert "proxy_mode" in message
    assert "off" in message and "egress" in message and "all" in message


# --- destination allowlist matching -----------------------------------------


@pytest.mark.parametrize(
    ("host", "pattern"),
    [
        ("chat.example.com", "chat.example.com"),
        ("CHAT.Example.COM.", "chat.example.com"),
        ("a.example.com", "*.example.com"),
        ("b.a.example.com", "*.example.com"),
        ("xn--e1afmkfd.xn--p1ai", "пример.рф"),
        ("192.0.2.10", "192.0.2.10"),
        ("2001:db8::1", "[2001:db8::1]"),
        ("2001:db8::1", "2001:db8::1"),
    ],
)
def test_host_matches_allowlist(host: str, pattern: str) -> None:
    assert host_matches_allowlist(host, [normalize_host_pattern(pattern)]) is True


@pytest.mark.parametrize(
    ("host", "pattern"),
    [
        ("example.com", "*.example.com"),
        ("notexample.com", "*.example.com"),
        ("example.com", "other.example.com"),
        ("example.com", "example.org"),
        ("2001:db8::2", "[2001:db8::1]"),
        ("192.0.2.11", "192.0.2.10"),
    ],
)
def test_host_does_not_match_allowlist(host: str, pattern: str) -> None:
    assert host_matches_allowlist(host, [normalize_host_pattern(pattern)]) is False


@pytest.mark.parametrize(
    "host",
    [
        ".example.com",
        "..example.com",
        "example.com..",
        "evil%2f.example.com",
        "evil%5c.example.com",
        "evil\\example.com",
        "*.example.com",
        "*",
    ],
)
def test_host_matches_allowlist_rejects_malformed_request_hosts(host: str) -> None:
    assert host_matches_allowlist(host, [normalize_host_pattern("*.example.com")]) is False
    assert host_matches_allowlist(host, [normalize_host_pattern("example.com")]) is False


def test_host_matches_allowlist_strips_exactly_one_trailing_dot() -> None:
    assert host_matches_allowlist("example.com.", ["example.com"]) is True
    assert host_matches_allowlist("example.com..", ["example.com"]) is False


def test_host_matches_allowlist_accepts_bracketed_ipv6_request_host() -> None:
    assert host_matches_allowlist("[2001:db8::1]", ["2001:db8::1"]) is True


def test_host_matches_allowlist_rejects_ipv6_scope_id() -> None:
    assert host_matches_allowlist("fe80::1%eth0", ["fe80::1"]) is False


def test_host_matches_allowlist_none_allows_everything() -> None:
    assert host_matches_allowlist("anything.example", None) is True
    assert host_matches_allowlist("", None) is True


def test_host_matches_allowlist_empty_sequence_denies_everything() -> None:
    assert host_matches_allowlist("chat.example.com", ()) is False
    assert host_matches_allowlist("chat.example.com", []) is False


def test_host_matches_allowlist_ignores_invalid_patterns() -> None:
    assert host_matches_allowlist("chat.example.com", ["", "*.", "chat.example.com"]) is True


# --- destination allowlist enforcement --------------------------------------


def _allowlist_pool() -> tuple[ProxyPool, FakeTransport, list[tuple[int, str]]]:
    calls: list[tuple[int, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append((len(calls), str(request.url.host)))
        return httpx.Response(200, content=b"ok", request=request)

    fake = FakeTransport(handler)
    pool = ProxyPool(
        parse_proxy_urls("http://proxy.example:8080"),
        transport_factory=lambda endpoint, verify: fake,
        health_probe=lambda endpoint: _healthy_probe(endpoint),
        clock=FakeClock().monotonic,
        allow_private=True,
    )
    return pool, fake, calls


async def _healthy_probe(endpoint: ProxyEndpoint) -> float:
    return 1.0


async def test_transport_uses_proxy_when_destination_is_allowed() -> None:
    pool, fake, calls = _allowlist_pool()
    transport = pool.transport("provider", allow_hosts=["allowed.test"])
    assert isinstance(transport, ProxyPoolTransport)

    response = await transport.handle_async_request(
        httpx.Request("POST", "https://allowed.test/v1/chat")
    )

    assert response.status_code == 200
    assert fake.calls == 1
    assert calls == [(0, "allowed.test")]


async def test_transport_denies_destination_before_selecting_a_proxy() -> None:
    pool, fake, _calls = _allowlist_pool()
    mark_failure = []
    mark_success = []
    original_failure = pool.mark_failure
    original_success = pool.mark_success

    def track_failure(index: int, reason: str) -> None:
        mark_failure.append((index, reason))
        original_failure(index, reason)

    def track_success(index: int, latency_ms: float) -> None:
        mark_success.append((index, latency_ms))
        original_success(index, latency_ms)

    pool.mark_failure = track_failure  # type: ignore[method-assign]
    pool.mark_success = track_success  # type: ignore[method-assign]
    transport = pool.transport("provider", allow_hosts=["allowed.test"])
    assert isinstance(transport, ProxyPoolTransport)

    with pytest.raises(EgressDestinationDenied) as exc_info:
        await transport.handle_async_request(
            httpx.Request("POST", "https://user:topsecret@denied.test/v1/chat?q=1")
        )

    message = str(exc_info.value)
    assert "denied.test" in message
    assert "topsecret" not in message
    assert "user" not in message
    assert "?" not in message
    assert fake.calls == 0
    assert mark_failure == []
    assert mark_success == []
    assert pool.snapshot()[0]["failures"] == 0


async def test_transport_allowlist_wildcard_covers_subdomains_only() -> None:
    pool, fake, _calls = _allowlist_pool()
    transport = pool.transport("provider", allow_hosts=["*.example.com"])
    assert isinstance(transport, ProxyPoolTransport)

    response = await transport.handle_async_request(
        httpx.Request("GET", "https://api.example.com/v1/models")
    )
    assert response.status_code == 200
    assert fake.calls == 1

    with pytest.raises(EgressDestinationDenied):
        await transport.handle_async_request(httpx.Request("GET", "https://example.com/v1/models"))


async def test_transport_allowlist_none_allows_every_host() -> None:
    pool, fake, _calls = _allowlist_pool()
    transport = pool.transport("provider")
    assert isinstance(transport, ProxyPoolTransport)

    response = await transport.handle_async_request(
        httpx.Request("GET", "https://anywhere.example/health")
    )

    assert response.status_code == 200
    assert fake.calls == 1


async def test_transport_empty_allowlist_denies_everything() -> None:
    pool, fake, _calls = _allowlist_pool()
    transport = pool.transport("provider", allow_hosts=([]))
    assert isinstance(transport, ProxyPoolTransport)

    with pytest.raises(EgressDestinationDenied):
        await transport.handle_async_request(httpx.Request("GET", "https://anywhere.example/"))

    assert fake.calls == 0


async def test_policy_denial_is_not_reported_as_proxy_unavailable() -> None:
    pool, fake, _calls = _allowlist_pool()
    pool.mark_failure(0, "connection refused")
    pool.mark_failure(0, "connection refused")
    assert pool.snapshot()[0]["healthy"] is False
    transport = pool.transport("provider", allow_hosts=["allowed.test"])
    assert isinstance(transport, ProxyPoolTransport)

    with pytest.raises(EgressDestinationDenied):
        await transport.handle_async_request(httpx.Request("GET", "https://denied.test/"))

    assert fake.calls == 0


# --- operator regions -------------------------------------------------------

_REGION_URLS = "http://proxy-a.example:8080,http://proxy-b.example:3128"


def _region_endpoints(raw: str = _REGION_URLS):
    return parse_proxy_urls(raw)


def test_normalize_region_tag() -> None:
    assert normalize_region_tag("EU") == "eu"
    assert normalize_region_tag("  College_1 ") == "college_1"
    assert normalize_region_tag("warp") == "warp"


@pytest.mark.parametrize("value", ["", "   ", "-eu", "eu west", "eu!", "ä", "x" * 33])
def test_invalid_region_tags_are_rejected(value: str) -> None:
    with pytest.raises(ValueError, match="region"):
        normalize_region_tag(value)


def test_parse_proxy_regions_valid_json_and_default_port() -> None:
    endpoints = _region_endpoints("http://proxy-a.example,http://proxy-b.example:3128")

    regions = parse_proxy_regions(
        '{"http://proxy-a.example": "EU", "http://proxy-b.example:3128": "us"}',
        endpoints,
    )

    assert regions == {
        "http://proxy-a.example:80": "eu",
        "http://proxy-b.example:3128": "us",
    }


def test_parse_proxy_regions_accepts_mapping_input() -> None:
    regions = parse_proxy_regions(
        {"http://proxy-b.example:3128": "US", "http://proxy-a.example:8080": "eu"},
        _region_endpoints(),
    )

    assert regions == {
        "http://proxy-b.example:3128": "us",
        "http://proxy-a.example:8080": "eu",
    }


@pytest.mark.parametrize("raw", [None, "", "   ", {}])
def test_parse_proxy_regions_empty_inputs(raw) -> None:
    assert parse_proxy_regions(raw, _region_endpoints()) == {}


def test_parse_proxy_regions_invalid_json_does_not_echo_input() -> None:
    with pytest.raises(ValueError) as exc_info:
        parse_proxy_regions('{"proxy": "topsecret"', _region_endpoints())

    message = str(exc_info.value)
    assert "topsecret" not in message
    assert '{"' not in message
    assert "JSON object" in message


@pytest.mark.parametrize("raw", ["[]", '"eu"', "1", "[{}]"])
def test_parse_proxy_regions_non_object_is_rejected(raw: str) -> None:
    with pytest.raises(ValueError, match="JSON object"):
        parse_proxy_regions(raw, _region_endpoints())


def test_parse_proxy_regions_rejects_exact_duplicate_json_keys() -> None:
    with pytest.raises(ValueError, match="unique keys") as exc_info:
        parse_proxy_regions(
            '{"http://proxy-a.example:8080": "eu", "http://proxy-a.example:8080": "us"}',
            _region_endpoints(),
        )

    message = str(exc_info.value)
    assert "proxy-a.example" not in message
    assert "credentials" not in message


def test_parse_proxy_regions_unknown_key_reports_safe_url_only() -> None:
    with pytest.raises(ValueError) as exc_info:
        parse_proxy_regions(
            '{"http://user:secret@other.example:8080": "eu"}',
            _region_endpoints(),
        )

    message = str(exc_info.value)
    assert "must not contain credentials" in message
    assert "secret" not in message


def test_parse_proxy_regions_unknown_key_is_rejected() -> None:
    with pytest.raises(ValueError) as exc_info:
        parse_proxy_regions({"http://other.example:8080": "eu"}, _region_endpoints())

    message = str(exc_info.value)
    assert "unknown proxy 'http://other.example:8080'" in message
    assert "secret" not in message


def test_parse_proxy_regions_invalid_key_is_rejected_without_raw() -> None:
    with pytest.raises(ValueError) as exc_info:
        parse_proxy_regions({"ftp://user:secret@proxy.example": "eu"}, _region_endpoints())

    message = str(exc_info.value)
    assert "proxy regions entry 1" in message
    assert "secret" not in message


def test_parse_proxy_regions_invalid_tag_is_rejected_without_value() -> None:
    with pytest.raises(ValueError, match="proxy regions entry 1"):
        parse_proxy_regions({"http://proxy-a.example:8080": "eu west"}, _region_endpoints())


def test_parse_proxy_regions_duplicate_canonical_key_same_region_is_deduped() -> None:
    regions = parse_proxy_regions(
        {
            "http://proxy-a.example:80": "eu",
            "http://proxy-a.example": "EU",
        },
        _region_endpoints("http://proxy-a.example"),
    )

    assert regions == {"http://proxy-a.example:80": "eu"}


def test_parse_proxy_regions_duplicate_canonical_key_conflict_is_rejected() -> None:
    with pytest.raises(ValueError, match="conflicting regions"):
        parse_proxy_regions(
            {
                "http://proxy-a.example:80": "eu",
                "http://proxy-a.example": "us",
            },
            _region_endpoints("http://proxy-a.example"),
        )


# --- provider and settings region config ------------------------------------


def test_egress_region_defaults_to_none_and_is_normalized() -> None:
    provider = _allowlist_provider(egress_allow_hosts=None)
    assert provider.egress_region is None

    provider = _allowlist_provider(egress_region=" EU ")
    assert provider.egress_region == "eu"


@pytest.mark.parametrize("region", ["", "   ", "-eu", "eu west", "eu!"])
def test_invalid_egress_region_is_rejected(region: str) -> None:
    with pytest.raises(ValidationError, match="egress_region"):
        _allowlist_provider(egress_region=region)


def test_egress_region_requires_egress_proxy() -> None:
    with pytest.raises(ValidationError, match="egress_region requires egress_proxy=true"):
        _allowlist_provider(egress_proxy=False, egress_region="eu")


def test_egress_region_is_rejected_for_qwen_without_browser_egress() -> None:
    with pytest.raises(ValidationError, match="egress_region has no effect for native qwen"):
        _allowlist_provider(
            native="qwen",
            base_url="http://browser.native",
            auth_mode="none",
            auth_required=False,
            api_key="",
            egress_browser=False,
            egress_region="eu",
        )


def test_egress_region_is_valid_for_qwen_with_browser_egress() -> None:
    provider = _allowlist_provider(
        native="qwen",
        base_url="http://browser.native",
        auth_mode="none",
        auth_required=False,
        api_key="",
        egress_browser=True,
        egress_region="eu",
    )

    assert provider.egress_region == "eu"
    assert provider.egress_browser is True


def test_egress_region_can_be_combined_with_browser_and_allowlist() -> None:
    browser = _allowlist_provider(
        native="arena",
        base_url="http://browser.native",
        auth_mode="none",
        auth_required=False,
        api_key="",
        egress_browser=True,
        egress_region="eu",
    )
    allowed = _allowlist_provider(
        egress_allow_hosts=["glm.test"],
        egress_region="us",
    )

    assert browser.egress_region == "eu"
    assert browser.egress_browser is True
    assert browser.egress_allow_hosts is None
    assert allowed.egress_region == "us"
    assert allowed.egress_allow_hosts == ["glm.test"]


def test_proxy_regions_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FP_PROXY_URLS", "http://proxy.example:8080")
    monkeypatch.setenv(
        "FP_PROXY_REGIONS",
        '{"http://proxy.example:8080": "EU"}',
    )

    settings = Settings(_env_file=None, api_keys=API_KEY)

    assert settings.proxy_regions == {"http://proxy.example:8080": "eu"}


def test_proxy_regions_env_var_empty_means_no_regions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FP_PROXY_URLS", "http://proxy.example:8080")
    monkeypatch.setenv("FP_PROXY_REGIONS", "")

    settings = Settings(_env_file=None, api_keys=API_KEY)

    assert settings.proxy_regions == {}


@pytest.mark.parametrize("raw", ["{bad", "[]", '{"http://other.example:8080": "eu"}'])
def test_proxy_regions_env_var_invalid_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    raw: str,
) -> None:
    monkeypatch.setenv("FP_PROXY_URLS", "http://proxy.example:8080")
    monkeypatch.setenv("FP_PROXY_REGIONS", raw)

    with pytest.raises(ValidationError, match="proxy_regions|FP_PROXY_REGIONS"):
        Settings(_env_file=None, api_keys=API_KEY)


def test_proxy_regions_env_var_exact_duplicate_keys_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FP_PROXY_URLS", "http://proxy.example:8080")
    monkeypatch.setenv(
        "FP_PROXY_REGIONS",
        '{"http://proxy.example:8080": "eu", "http://proxy.example:8080": "us"}',
    )

    with pytest.raises(ValidationError, match="unique keys") as exc_info:
        Settings(_env_file=None, api_keys=API_KEY)

    assert "proxy.example" not in str(exc_info.value)


def test_proxy_regions_are_validated_even_when_mode_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FP_PROXY_MODE", "off")
    monkeypatch.setenv("FP_PROXY_URLS", "http://proxy.example:8080")
    monkeypatch.setenv("FP_PROXY_REGIONS", '{"http://other.example:8080": "eu"}')

    with pytest.raises(ValidationError, match="FP_PROXY_REGIONS"):
        Settings(_env_file=None, api_keys=API_KEY)


# --- pool region selection --------------------------------------------------


def test_pool_assigns_regions_and_snapshot() -> None:
    pool = _pool(
        "http://a.example:8080,http://b.example:8080",
        regions={
            "http://a.example:8080": "eu",
            "http://b.example:8080": "us",
        },
    )

    assert pool.regions == {
        "http://a.example:8080": "eu",
        "http://b.example:8080": "us",
    }
    assert pool.has_region("EU") is True
    assert pool.has_region("college") is False
    assert [item["region"] for item in pool.snapshot()] == ["eu", "us"]


def test_region_applies_to_endpoints_with_the_same_safe_url() -> None:
    pool = _pool(
        "http://user1:pass1@proxy.example:8080,http://user2:pass2@proxy.example:8080",
        regions={"http://proxy.example:8080": "eu"},
    )

    assert [item["region"] for item in pool.snapshot()] == ["eu", "eu"]
    assert pool.has_region("eu") is True


def test_pool_rejects_unknown_region_key_without_credentials() -> None:
    with pytest.raises(ValueError) as exc_info:
        _pool(
            "http://a.example:8080",
            regions={"http://user:secret@other.example:8080": "eu"},
        )

    message = str(exc_info.value)
    assert "secret" not in message
    assert "credentials" in message


def test_select_filters_by_region_and_excludes_unassigned_endpoints() -> None:
    pool = _pool(
        "http://a.example:8080,http://b.example:8080,http://c.example:8080",
        regions={"http://b.example:8080": "eu", "http://c.example:8080": "us"},
    )

    assert pool.select("provider", region="eu") is not None
    assert pool.select("provider", region="eu").endpoint.safe_url == "http://b.example:8080"
    assert pool.select("provider", region="us").endpoint.safe_url == "http://c.example:8080"


def test_select_normalizes_region_tag_and_rejects_invalid_tags() -> None:
    pool = _pool(
        "http://a.example:8080",
        regions={"http://a.example:8080": "eu"},
    )

    assert pool.select("provider", region=" EU ").endpoint.safe_url == "http://a.example:8080"
    assert pool.select("provider", region="eu west") is None


def test_provider_without_region_can_use_any_endpoint() -> None:
    pool = _pool(
        "http://a.example:8080,http://b.example:8080",
        regions={"http://b.example:8080": "eu"},
    )

    selected = pool.select("provider")
    assert selected is not None
    assert selected.endpoint.safe_url in {"http://a.example:8080", "http://b.example:8080"}


def test_no_cross_region_fallback_when_region_has_no_healthy_endpoint() -> None:
    pool = _pool(
        "http://a.example:8080,http://b.example:8080",
        failure_threshold=1,
        regions={"http://a.example:8080": "eu", "http://b.example:8080": "us"},
    )

    assert pool.select("provider", region="eu").index == 0
    pool.mark_failure(0, "connection refused")

    assert pool.select("provider", region="eu") is None
    # The endpoint in another region remains available for unbound providers...
    assert pool.select("other").endpoint.safe_url == "http://b.example:8080"
    # ...and for its own region.
    assert pool.select("provider", region="us").endpoint.safe_url == "http://b.example:8080"


def test_sticky_selection_is_scoped_per_provider_and_region() -> None:
    pool = _pool(
        "http://a.example:8080,http://b.example:8080,http://c.example:8080",
        regions={
            "http://a.example:8080": "eu",
            "http://b.example:8080": "eu",
            "http://c.example:8080": "us",
        },
    )

    eu_first = pool.select("provider", region="eu")
    us = pool.select("provider", region="us")
    eu_again = pool.select("provider", region="eu")

    assert eu_first is not None and us is not None
    assert eu_again is not None
    assert eu_first.index == eu_again.index
    assert us.endpoint.safe_url == "http://c.example:8080"
    assert set(pool._sticky) == {
        ("provider", "eu", False),
        ("provider", "us", False),
    }


def test_pool_region_requires_regions_to_reference_known_endpoint() -> None:
    with pytest.raises(ValueError, match="unknown proxy"):
        _pool("http://a.example:8080", regions={"http://b.example:8080": "eu"})


async def test_transport_selects_only_endpoints_from_its_region() -> None:
    calls: dict[str, int] = {"eu": 0, "us": 0}
    fake = {
        "eu.example": FakeTransport(_ok_handler),
        "us.example": FakeTransport(_ok_handler),
    }

    async def eu_handler(request: httpx.Request) -> httpx.Response:
        calls["eu"] += 1
        return httpx.Response(200, content=b"eu", request=request)

    async def us_handler(request: httpx.Request) -> httpx.Response:
        calls["us"] += 1
        return httpx.Response(200, content=b"us", request=request)

    fake["eu.example"].handler = eu_handler
    fake["us.example"].handler = us_handler

    def factory(endpoint: ProxyEndpoint, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        return fake[endpoint.host]

    pool = _pool(
        "http://eu.example:8080,http://us.example:8080",
        transport_factory=factory,
        regions={"http://eu.example:8080": "eu", "http://us.example:8080": "us"},
    )
    transport = pool.transport("provider", region="eu")
    assert isinstance(transport, ProxyPoolTransport)

    response = await transport.handle_async_request(
        httpx.Request("GET", "https://upstream.test/v1/chat")
    )

    assert response.status_code == 200
    assert response.content == b"eu"
    assert calls == {"eu": 1, "us": 0}


async def test_transport_region_with_no_endpoint_fails_closed() -> None:
    fake = FakeTransport(_ok_handler)
    pool = _pool(
        "http://proxy.example:8080",
        transport_factory=lambda endpoint, verify: fake,
        health_probe=_healthy_probe,
        regions={"http://proxy.example:8080": "us"},
    )
    transport = pool.transport("provider", region="eu")
    assert isinstance(transport, ProxyPoolTransport)

    with pytest.raises(EgressProxyUnavailable):
        await transport.handle_async_request(httpx.Request("GET", "https://upstream.test/"))

    assert fake.calls == 0


async def test_transport_region_and_allowlist_are_both_enforced() -> None:
    fake = FakeTransport(_ok_handler)
    pool = _pool(
        "http://proxy.example:8080",
        transport_factory=lambda endpoint, verify: fake,
        health_probe=_healthy_probe,
        regions={"http://proxy.example:8080": "eu"},
    )
    transport = pool.transport(
        "provider",
        allow_hosts=["allowed.test"],
        region="eu",
    )
    assert isinstance(transport, ProxyPoolTransport)

    with pytest.raises(EgressDestinationDenied):
        await transport.handle_async_request(httpx.Request("GET", "https://denied.test/"))

    assert fake.calls == 0

    response = await transport.handle_async_request(httpx.Request("GET", "https://allowed.test/"))
    assert response.status_code == 200
    assert fake.calls == 1


# --- SOCKS5 HTTP transports -------------------------------------------------


def test_parse_socks5_schemes_default_ports_and_credentials() -> None:
    plain = parse_proxy_urls("socks5://proxy.example", allow_private=True)[0]
    assert plain.scheme == "socks5"
    assert plain.port == 1080
    assert plain.safe_url == "socks5://proxy.example:1080"
    assert plain.httpx_proxy == "socks5://proxy.example:1080"

    remote_dns = parse_proxy_urls(
        "socks5h://alice:p%40ss@proxy.example:9999",
        allow_private=True,
    )[0]
    assert remote_dns.scheme == "socks5h"
    assert remote_dns.port == 9999
    assert remote_dns.username == "alice"
    assert remote_dns.password == "p@ss"
    assert remote_dns.safe_url == "socks5h://proxy.example:9999"
    assert remote_dns.httpx_proxy == "socks5h://alice:p%40ss@proxy.example:9999"

    ipv6 = parse_proxy_urls("socks5://[2001:db8::1]", allow_private=True)[0]
    assert ipv6.safe_url == "socks5://[2001:db8::1]:1080"


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("socks4://proxy.example:1080", "expected http, https, socks5 or socks5h"),
        ("socks5://proxy.example:1080/path", "path is not allowed"),
        ("socks5h://proxy.example:1080?x=1", "query and fragment"),
        ("socks5://proxy.example:1080#frag", "query and fragment"),
    ],
)
def test_invalid_socks_urls(url: str, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        parse_proxy_urls(url)


def test_socks_endpoint_rejects_playwright_proxy() -> None:
    endpoint = parse_proxy_urls("socks5://proxy.example:1080", allow_private=True)[0]

    with pytest.raises(ValueError, match=r"HTTP\(S\)"):
        _ = endpoint.playwright_proxy


def test_socks_userinfo_is_redacted_from_failure_reasons() -> None:
    pool = _pool("socks5://alice:topsecret@proxy.example:1080")
    pool.mark_failure(0, "socks5://alice:topsecret@proxy.example:1080 failed")

    reason = pool.snapshot()[0]["last_error"]
    assert reason is not None
    assert "alice" not in reason
    assert "topsecret" not in reason
    assert "socks5://[redacted]@proxy.example:1080" in reason


def test_browser_selection_never_picks_socks() -> None:
    pool = _pool("socks5://socks.example:1080,http://http.example:8080")

    browser = pool.select("provider", browser_only=True)
    assert browser is not None
    assert browser.endpoint.safe_url == "http://http.example:8080"

    socks_only = _pool("socks5://socks.example:1080")
    assert socks_only.select("provider", browser_only=True) is None
    assert socks_only.select("provider").endpoint.scheme == "socks5"


def test_mixed_pool_browser_and_http_sticky_are_separate() -> None:
    pool = _pool("socks5://socks.example:1080,http://http.example:8080")

    assert pool.select("provider") is not None
    assert pool.select("provider", browser_only=True).endpoint.is_http is True

    assert {key[2] for key in pool._sticky} == {False, True}
    browser_index = pool._sticky[("provider", "", True)]
    assert pool.snapshot()[browser_index]["scheme"] in {"http", "https"}


def test_has_http_endpoint_respects_scheme_and_region() -> None:
    pool = _pool(
        "http://http-eu.example:8080,socks5://socks-us.example:1080",
        regions={
            "http://http-eu.example:8080": "eu",
            "socks5://socks-us.example:1080": "us",
        },
    )

    assert pool.has_http_endpoint() is True
    assert pool.has_http_endpoint("eu") is True
    assert pool.has_http_endpoint("us") is False
    assert pool.has_http_endpoint("EU") is True
    assert pool.has_http_endpoint("invalid tag") is False

    socks_only = _pool("socks5://socks.example:1080")
    assert socks_only.has_http_endpoint() is False


async def test_socks_transport_uses_fake_factory_and_region_allowlist() -> None:
    fake = FakeTransport(_ok_handler)
    pool = _pool(
        "socks5://socks.example:1080",
        transport_factory=lambda endpoint, verify: fake,
        regions={"socks5://socks.example:1080": "eu"},
    )
    transport = pool.transport(
        "provider",
        region="eu",
        allow_hosts=["allowed.test"],
    )
    assert isinstance(transport, ProxyPoolTransport)

    with pytest.raises(EgressDestinationDenied):
        await transport.handle_async_request(httpx.Request("GET", "https://denied.test/"))
    assert fake.calls == 0

    response = await transport.handle_async_request(httpx.Request("GET", "https://allowed.test/"))
    assert response.status_code == 200
    assert fake.calls == 1
    assert pool.snapshot()[0]["scheme"] == "socks5"


async def test_socks_upstream_407_is_not_treated_as_proxy_auth() -> None:
    stream = TrackingBodyStream()

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(407, stream=stream, request=request)

    fake = FakeTransport(handler)
    pool = _pool(
        "socks5://socks.example:1080",
        transport_factory=lambda endpoint, verify: fake,
        failure_threshold=1,
    )
    transport = pool.transport("provider")
    assert isinstance(transport, ProxyPoolTransport)

    response = await transport.handle_async_request(
        httpx.Request("GET", "https://upstream.test/v1/chat")
    )

    assert response.status_code == 407
    assert stream.closed == 0
    assert fake.calls == 1
    snapshot = pool.snapshot()[0]
    assert snapshot["failures"] == 0
    assert snapshot["healthy"] is not False
    assert snapshot["cooldown_remaining"] == 0.0
    assert snapshot["last_error"] is None

    await response.aclose()
    assert stream.closed == 1


async def test_http_proxy_407_is_still_a_proxy_failure() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(407, request=request)

    fake = FakeTransport(handler)
    pool = _pool(
        "http://proxy.example:8080",
        transport_factory=lambda endpoint, verify: fake,
        failure_threshold=1,
        max_attempts=1,
    )
    transport = pool.transport("provider")
    assert isinstance(transport, ProxyPoolTransport)

    with pytest.raises(EgressProxyUnavailable):
        await transport.handle_async_request(httpx.Request("GET", "https://upstream.test/"))

    snapshot = pool.snapshot()[0]
    assert snapshot["failures"] == 1
    assert snapshot["healthy"] is False
    assert snapshot["last_error"] == "HTTP 407"


async def test_health_probe_import_error_marks_endpoint_unhealthy() -> None:
    async def failing_probe(endpoint: ProxyEndpoint) -> float:
        raise ImportError("socksio is not installed")

    pool = _pool(
        "socks5://socks.example:1080",
        health_probe=failing_probe,
        failure_threshold=1,
    )

    await pool.check_all()

    snapshot = pool.snapshot()[0]
    assert snapshot["failures"] == 1
    assert snapshot["healthy"] is False
    assert snapshot["last_error"] == "ImportError"


async def test_transport_import_error_fails_over_to_http_endpoint() -> None:
    fake = FakeTransport(_ok_handler)

    def factory(endpoint: ProxyEndpoint, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        if endpoint.scheme in {"socks5", "socks5h"}:
            raise ImportError("socksio is not installed")
        return fake

    pool = _pool(
        "socks5://socks.example:1080,http://http.example:8080",
        transport_factory=factory,
        failure_threshold=1,
    )
    transport = pool.transport("provider")
    assert isinstance(transport, ProxyPoolTransport)

    response = await transport.handle_async_request(httpx.Request("GET", "https://upstream.test/"))

    assert response.status_code == 200
    assert fake.calls == 1
    snapshot = pool.snapshot()
    assert snapshot[0]["failures"] == 1
    assert snapshot[0]["last_error"] == "ImportError"
    assert snapshot[1]["failures"] == 0
    assert snapshot[1]["healthy"] is True


@pytest.mark.parametrize(
    "reason",
    [
        "socks5h://user:pa@ss@proxy.example:1080 failed",
        "socks5h://user:p%40ss@proxy.example:1080 failed",
        ("socks5h://u1:pa@ss@a.example:1080 failed; socks5://u2:p%40ss@b.example:1080 failed"),
    ],
)
def test_mark_failure_redacts_socks_userinfo(reason: str) -> None:
    pool = _pool("socks5://proxy.example:1080")

    pool.mark_failure(0, reason)

    last_error = pool.snapshot()[0]["last_error"] or ""
    for secret in ("pa@ss", "p%40ss", "u1", "u2", "user"):
        assert secret not in last_error
    assert last_error.count("[redacted]@") >= 1
