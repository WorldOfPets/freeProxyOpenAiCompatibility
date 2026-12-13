from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import ssl
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from freeproxy.config import ProviderConfig, ProxyConfig
from freeproxy.main import _giga_provider_config
from freeproxy.native.common import MAX_SSE_LINE_BYTES, NativeError
from freeproxy.native.giga import (
    DEFAULT_TOKEN_URL,
    GIGA_MODELS,
    GigaService,
    create_giga_app,
    resolve_giga_verify,
)
from scripts.check_upstreams import giga_status

from ._platform import requires_posix
from .conftest import gateway, make_provider, make_settings
from .test_doctor import TEST_CA_PEM


class RecordingStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def _oauth(token: str = "token-1", *, clock: float = 1000.0, ttl: float = 1800.0) -> httpx.Response:
    return httpx.Response(
        200,
        json={"access_token": token, "expires_at": int((clock + ttl) * 1000)},
    )


def _chat_ok(content: str = "hello") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-giga",
            "object": "chat.completion",
            "created": 0,
            "model": "GigaChat-3-Ultra",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        },
    )


async def _post_chat(app, payload: dict[str, Any] | None = None) -> httpx.Response:
    body = payload or {
        "model": "GigaChat-3-Ultra",
        "messages": [{"role": "user", "content": "hi"}],
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        return await client.post("/v1/chat/completions", json=body)


def _giga_provider(
    *,
    models: list[str] | None = None,
    default_model: str = "GigaChat-3-Ultra",
) -> ProviderConfig:
    return ProviderConfig(
        id="giga",
        name="GigaChat",
        base_url="http://giga.native",
        api_key="",
        auth_mode="none",
        native="giga",
        prefix="giga",
        models=models or list(GIGA_MODELS),
        default_model=default_model,
        models_path="/v1/models",
        chat_path="/v1/chat/completions",
        max_rpm=100,
        max_concurrency=4,
        timeout_seconds=30,
    )


@pytest.mark.asyncio
async def test_giga_oauth_bearer_auth_key():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _oauth()

    service = GigaService(
        auth_key="auth-key",
        token_transport=httpx.MockTransport(handler),
        clock=lambda: 1000.0,
        timeout_seconds=5,
    )
    try:
        assert await service.tokens.access_token() == "token-1"
    finally:
        await service.aclose()

    request = seen[0]
    assert str(request.url) == DEFAULT_TOKEN_URL
    assert request.headers["authorization"] == "Bearer auth-key"
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    uuid.UUID(request.headers["rquid"])
    assert request.content == b"scope=GIGACHAT_API_PERS"


@pytest.mark.asyncio
async def test_giga_oauth_basic_client_credentials_and_bearer_precedence():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _oauth()

    service = GigaService(
        client_id="client-id",
        client_secret="client-secret",
        token_transport=httpx.MockTransport(handler),
        timeout_seconds=5,
    )
    try:
        await service.tokens.access_token()
    finally:
        await service.aclose()
    expected = base64.b64encode(b"client-id:client-secret").decode()
    assert seen[0].headers["authorization"] == f"Basic {expected}"

    seen.clear()
    service = GigaService(
        auth_key="auth-key",
        client_id="client-id",
        client_secret="client-secret",
        token_transport=httpx.MockTransport(handler),
        timeout_seconds=5,
    )
    try:
        await service.tokens.access_token()
    finally:
        await service.aclose()
    assert seen[0].headers["authorization"] == "Bearer auth-key"


@pytest.mark.asyncio
async def test_giga_token_cache_and_refresh_near_expiry():
    clock = {"now": 1000.0}
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _oauth(f"token-{len(calls)}", clock=clock["now"])

    service = GigaService(
        auth_key="auth-key",
        token_transport=httpx.MockTransport(handler),
        clock=lambda: clock["now"],
        timeout_seconds=5,
    )
    try:
        assert await service.tokens.access_token() == "token-1"
        clock["now"] = 1700.0
        assert await service.tokens.access_token() == "token-1"
        assert len(calls) == 1
        clock["now"] = 2741.0  # expires_at is 2800, so this is inside the 60s margin
        assert await service.tokens.access_token() == "token-2"
        assert len(calls) == 2
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_giga_concurrent_callers_share_one_refresh():
    calls = 0
    started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        started.set()
        return _oauth(f"token-{calls}", clock=1000.0)

    service = GigaService(
        auth_key="auth-key",
        token_transport=httpx.MockTransport(handler),
        clock=lambda: 1000.0,
        timeout_seconds=5,
    )
    try:
        tokens = await asyncio.gather(*(service.tokens.access_token() for _ in range(6)))
    finally:
        await service.aclose()
    assert started.is_set()
    assert calls == 1
    assert set(tokens) == {"token-1"}


@pytest.mark.asyncio
async def test_giga_401_refreshes_and_retries_once():
    oauth_calls = 0
    chat_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal oauth_calls
        if request.url.path.endswith("/oauth"):
            oauth_calls += 1
            return _oauth(f"token-{oauth_calls}", clock=1000.0)
        chat_auth.append(request.headers["authorization"])
        if request.headers["authorization"] == "Bearer token-1":
            return httpx.Response(401, json={"message": "token expired"})
        return _chat_ok()

    app = create_giga_app(
        auth_key="auth-key",
        transport=httpx.MockTransport(handler),
        token_transport=httpx.MockTransport(handler),
        clock=lambda: 1000.0,
        timeout_seconds=5,
    )
    try:
        response = await _post_chat(app)
    finally:
        await app.state.close()

    assert response.status_code == 200
    assert oauth_calls == 2
    assert chat_auth == ["Bearer token-1", "Bearer token-2"]


@pytest.mark.asyncio
async def test_giga_repeated_401_returns_upstream_auth_error():
    oauth_calls = 0
    chat_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal oauth_calls, chat_calls
        if request.url.path.endswith("/oauth"):
            oauth_calls += 1
            return _oauth(f"token-{oauth_calls}", clock=1000.0)
        chat_calls += 1
        return httpx.Response(401, json={"message": "still unauthorized"})

    app = create_giga_app(
        auth_key="auth-key",
        transport=httpx.MockTransport(handler),
        token_transport=httpx.MockTransport(handler),
        clock=lambda: 1000.0,
        timeout_seconds=5,
    )
    try:
        response = await _post_chat(app)
    finally:
        await app.state.close()

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "upstream_auth_error"
    assert oauth_calls == 2
    assert chat_calls == 2


@pytest.mark.asyncio
async def test_giga_concurrent_401_requests_share_one_forced_refresh():
    total = 5
    oauth_calls = 0
    initial_requests = 0
    all_initial_sent = asyncio.Event()
    chat_tokens: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal oauth_calls, initial_requests
        if request.url.path.endswith("/oauth"):
            oauth_calls += 1
            current = oauth_calls
            await asyncio.sleep(0.01)
            return _oauth(f"token-{current}", clock=1000.0)
        authorization = request.headers["authorization"]
        chat_tokens.append(authorization)
        if authorization == "Bearer token-1":
            initial_requests += 1
            if initial_requests == total:
                all_initial_sent.set()
            await asyncio.wait_for(all_initial_sent.wait(), timeout=5)
            return httpx.Response(401, json={"message": "token expired"})
        return _chat_ok()

    app = create_giga_app(
        auth_key="auth-key",
        transport=httpx.MockTransport(handler),
        token_transport=httpx.MockTransport(handler),
        clock=lambda: 1000.0,
        timeout_seconds=5,
    )
    try:
        responses = await asyncio.gather(*(_post_chat(app) for _ in range(total)))
    finally:
        await app.state.close()

    assert [response.status_code for response in responses] == [200] * total
    assert oauth_calls == 2
    assert chat_tokens.count("Bearer token-1") == total
    assert chat_tokens.count("Bearer token-2") == total


@pytest.mark.asyncio
async def test_giga_429_preserves_retry_after():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth"):
            return _oauth()
        return httpx.Response(
            429,
            json={"message": "rate limited"},
            headers={"Retry-After": "7"},
        )

    app = create_giga_app(
        auth_key="auth-key",
        transport=httpx.MockTransport(handler),
        token_transport=httpx.MockTransport(handler),
        clock=lambda: 1000.0,
        timeout_seconds=5,
    )
    try:
        response = await _post_chat(app)
    finally:
        await app.state.close()

    assert response.status_code == 429
    assert response.headers["retry-after"] == "7"
    assert response.json()["error"]["code"] == "upstream_rate_limited"


@pytest.mark.asyncio
async def test_giga_5xx_is_mapped_and_html_is_not_dumped():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth"):
            return _oauth()
        return httpx.Response(
            500,
            text="<html><body>Internal upstream failure</body></html>",
            headers={"content-type": "text/html"},
        )

    app = create_giga_app(
        auth_key="auth-key",
        transport=httpx.MockTransport(handler),
        token_transport=httpx.MockTransport(handler),
        clock=lambda: 1000.0,
        timeout_seconds=5,
    )
    try:
        response = await _post_chat(app)
    finally:
        await app.state.close()

    message = response.json()["error"]["message"]
    assert response.status_code == 502
    assert "HTTP 500" in message
    assert "<html" not in message
    assert "Internal upstream failure" in message


@pytest.mark.asyncio
async def test_giga_sse_passthrough_and_stream_closed():
    stream = RecordingStream(
        [
            b'data: {"choices":[{"index":0,"delta":{"content":"Hel"}}]}\n\n',
            b'data: {"choices":[{"index":0,"delta":{"content":"lo"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth"):
            return _oauth()
        return httpx.Response(
            200,
            stream=stream,
            headers={"content-type": "text/event-stream"},
        )

    app = create_giga_app(
        auth_key="auth-key",
        transport=httpx.MockTransport(handler),
        token_transport=httpx.MockTransport(handler),
        clock=lambda: 1000.0,
        timeout_seconds=5,
    )
    try:
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://native"
            ) as client,
            client.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": "GigaChat-3-Ultra",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                },
            ) as response,
        ):
            body = b"".join([chunk async for chunk in response.aiter_bytes()])
    finally:
        await app.state.close()

    assert response.status_code == 200
    assert b"Hel" in body and b"lo" in body and b"[DONE]" in body
    assert stream.closed


@pytest.mark.asyncio
async def test_giga_stream_oversize_emits_error_event():
    stream = RecordingStream(
        [
            b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n',
            b"x" * (MAX_SSE_LINE_BYTES + 1),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth"):
            return _oauth()
        return httpx.Response(
            200,
            stream=stream,
            headers={"content-type": "text/event-stream"},
        )

    service = GigaService(
        auth_key="auth-key",
        transport=httpx.MockTransport(handler),
        token_transport=httpx.MockTransport(handler),
        clock=lambda: 1000.0,
        timeout_seconds=5,
    )
    try:
        completion = await service.open_stream(
            {
                "model": "GigaChat-3-Ultra",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            }
        )
        generator = service.stream_chat(completion)
        first = await anext(generator)
        assert b'"content":"a"' in first
        rest = [chunk async for chunk in generator]
    finally:
        await service.aclose()

    body = b"".join([first, *rest])
    assert b"upstream_error" in body
    assert body.endswith(b"data: [DONE]\n\n")


@pytest.mark.asyncio
async def test_giga_stream_disconnect_closes_upstream():
    stream = RecordingStream([b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'] * 4)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth"):
            return _oauth()
        return httpx.Response(
            200,
            stream=stream,
            headers={"content-type": "text/event-stream"},
        )

    service = GigaService(
        auth_key="auth-key",
        transport=httpx.MockTransport(handler),
        token_transport=httpx.MockTransport(handler),
        clock=lambda: 1000.0,
        timeout_seconds=5,
    )
    try:
        completion = await service.open_stream(
            {
                "model": "GigaChat-3-Ultra",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            }
        )
        generator = service.stream_chat(completion)
        first = await anext(generator)
        assert b'"content":"a"' in first
        await generator.aclose()
    finally:
        await service.aclose()

    assert completion.response.is_closed
    assert stream.closed


@pytest.mark.asyncio
async def test_giga_models_and_health_without_network():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected network call: {request.url}")

    app = create_giga_app(
        auth_key="auth-key",
        transport=httpx.MockTransport(handler),
        timeout_seconds=5,
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://native"
        ) as client:
            models = await client.get("/v1/models")
            health = await client.get("/health")
    finally:
        await app.state.close()

    assert models.status_code == 200
    assert [item["id"] for item in models.json()["data"]] == list(GIGA_MODELS)
    assert all(item["owned_by"] == "giga" for item in models.json()["data"])
    assert health.status_code == 200
    assert health.json() == {"healthy": True, "mode": "native-giga"}


@pytest.mark.asyncio
async def test_giga_unconfigured_health_and_chat():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected network call: {request.url}")

    app = create_giga_app(transport=httpx.MockTransport(handler), timeout_seconds=5)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://native"
        ) as client:
            health = await client.get("/health")
            response = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "GigaChat-3-Ultra",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
    finally:
        await app.state.close()

    assert health.status_code == 503
    assert health.json()["healthy"] is False
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "provider_not_configured"


def test_resolve_giga_verify_variants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert resolve_giga_verify(False, None) == (False, None)
    assert resolve_giga_verify(True, None) == (True, None)

    expected_der = ssl.PEM_cert_to_DER_cert(TEST_CA_PEM.strip())
    ca_bundle = tmp_path / "giga-ca.pem"
    ca_bundle.write_text(TEST_CA_PEM)
    context, error = resolve_giga_verify(True, ca_bundle)
    assert error is None
    assert isinstance(context, ssl.SSLContext)
    assert context.check_hostname is True
    assert context.verify_mode is ssl.CERT_REQUIRED
    assert expected_der in context.get_ca_certs(binary_form=True)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    context, error = resolve_giga_verify(True, Path("~/giga-ca.pem"))
    assert error is None
    assert isinstance(context, ssl.SSLContext)
    assert context.check_hostname is True
    assert context.verify_mode is ssl.CERT_REQUIRED
    assert expected_der in context.get_ca_certs(binary_form=True)

    missing = tmp_path / "missing-ca.pem"
    verify, error = resolve_giga_verify(True, missing)
    assert verify is True
    assert error is not None
    assert "not found" in error


@pytest.mark.parametrize("content", ["not a certificate", ""])
def test_resolve_giga_verify_rejects_unloadable_pem(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    content: str,
) -> None:
    ca_bundle = tmp_path / "giga-ca.pem"
    ca_bundle.write_text(content)

    with caplog.at_level(logging.WARNING, logger="freeproxy.native.giga"):
        verify, error = resolve_giga_verify(True, ca_bundle)

    assert verify is True
    assert error is not None
    assert "not a loadable PEM bundle" in error
    messages = [record.getMessage() for record in caplog.records]
    assert messages, "an unloadable CA bundle must be logged"
    if content:
        assert content not in error
        assert all(content not in message for message in messages)


@requires_posix
def test_resolve_giga_verify_rejects_unreadable_bundle(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root can read chmod 000 files")
    bundle = tmp_path / "giga-ca.pem"
    bundle.write_text(TEST_CA_PEM)
    bundle.chmod(0o000)
    try:
        verify, error = resolve_giga_verify(True, bundle)
    finally:
        bundle.chmod(0o600)
    assert verify is True
    assert error is not None
    assert "not readable" in error


@pytest.mark.asyncio
async def test_giga_tls_ca_bundle_is_passed_to_client(tmp_path: Path):
    ca_bundle = tmp_path / "giga-ca.pem"
    ca_bundle.write_text(TEST_CA_PEM)
    expected_der = ssl.PEM_cert_to_DER_cert(TEST_CA_PEM.strip())
    captured: list[dict[str, Any]] = []

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        captured.append(kwargs)
        return httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200)),
            timeout=1.0,
        )

    service = GigaService(
        auth_key="auth-key",
        ca_bundle=ca_bundle,
        client_factory=factory,
    )
    try:
        verifies = [item["verify"] for item in captured]
        assert len(verifies) == 2
        assert all(isinstance(verify, ssl.SSLContext) for verify in verifies)
        # The service resolves the bundle once and shares the context.
        assert verifies[0] is verifies[1]
        assert expected_der in verifies[0].get_ca_certs(binary_form=True)
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_giga_tls_verification_disabled_warns(caplog: pytest.LogCaptureFixture):
    captured: list[dict[str, Any]] = []

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        captured.append(kwargs)
        return httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200)),
            timeout=1.0,
        )

    with caplog.at_level(logging.WARNING, logger="freeproxy.native.giga"):
        service = GigaService(
            auth_key="auth-key",
            verify_ssl=False,
            client_factory=factory,
        )
    try:
        assert [item["verify"] for item in captured] == [False, False]
        assert any("verification is disabled" in record.message for record in caplog.records)
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_giga_oauth_error_does_not_leak_secrets(caplog: pytest.LogCaptureFixture):
    secret = "super-secret-auth-key"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"message": f"invalid credentials: {secret}"},
        )

    with caplog.at_level(logging.DEBUG, logger="freeproxy.native.giga"):
        app = create_giga_app(
            auth_key=secret,
            transport=httpx.MockTransport(handler),
            token_transport=httpx.MockTransport(handler),
            timeout_seconds=5,
        )
        try:
            response = await _post_chat(app)
        finally:
            await app.state.close()

    assert secret not in response.text
    assert "[redacted]" in response.text
    assert all(secret not in record.getMessage() for record in caplog.records)


def test_giga_settings_accept_giga_and_fp_giga_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GIGA_AUTH_KEY", "  auth-key  ")
    monkeypatch.setenv("FP_GIGA_CLIENT_ID", "client-id")
    monkeypatch.setenv("GIGA_VERIFY_SSL", "NO")
    monkeypatch.setenv("GIGA_CA_BUNDLE", "")
    monkeypatch.setenv("GIGA_SCOPE", "")
    settings = make_settings()

    assert settings.giga_auth_key.get_secret_value() == "auth-key"
    assert settings.giga_client_id.get_secret_value() == "client-id"
    assert settings.giga_verify_ssl is False
    assert settings.giga_ca_bundle is None
    assert settings.giga_scope == "GIGACHAT_API_PERS"


def test_giga_settings_reject_invalid_verify_ssl(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GIGA_VERIFY_SSL", "maybe")
    with pytest.raises(ValidationError):
        make_settings()


@pytest.mark.asyncio
async def test_giga_gateway_routing_and_header_boundary():
    chat_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth"):
            return _oauth()
        chat_requests.append(request)
        return _chat_ok("from giga")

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
    )
    config = ProxyConfig(
        providers=[provider],
        aliases={"auto": ["giga/GigaChat-3-Ultra"]},
    )
    settings = make_settings(giga_auth_key="auth-key", default_alias="auto")
    assert settings.giga_auth_key.get_secret_value() == "auth-key"

    async with gateway(
        settings,
        config,
        handler,
        native_http_transports={"giga": httpx.MockTransport(handler)},
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key-0123456789abcdef"},
            json={
                "model": "GigaChat-3-Ultra",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "from giga"
    assert len(chat_requests) == 1
    assert chat_requests[0].headers["authorization"] == "Bearer token-1"
    assert chat_requests[0].headers["authorization"] != "Bearer test-key-0123456789abcdef"
    assert "x-api-key" not in chat_requests[0].headers
    assert json.loads(chat_requests[0].content)["messages"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing", "invalid"])
async def test_giga_unusable_ca_bundle_fails_closed(tmp_path: Path, case: str):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _oauth()

    if case == "missing":
        ca_bundle = tmp_path / "missing" / "ca.pem"
    else:
        # Readable but not a loadable PEM bundle.
        ca_bundle = tmp_path / "giga-ca.pem"
        ca_bundle.write_text("not a certificate")
    # A broken bundle must never stop the gateway from starting.
    app = create_giga_app(
        auth_key="auth-key",
        ca_bundle=ca_bundle,
        verify_ssl=True,
        transport=httpx.MockTransport(handler),
        clock=lambda: 1000.0,
        timeout_seconds=5,
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://native"
        ) as client:
            health = await client.get("/health")
            chat = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "GigaChat-3-Ultra",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
        with pytest.raises(NativeError) as excinfo:
            await app.state.service.tokens.access_token()
    finally:
        await app.state.close()

    assert health.status_code == 503
    assert health.json()["healthy"] is False
    assert "GIGA_CA_BUNDLE" in health.json()["detail"]
    assert chat.status_code == 503
    assert chat.json()["error"]["code"] == "provider_not_configured"
    assert excinfo.value.code == "provider_not_configured"
    if case == "invalid":
        assert "not a loadable PEM bundle" in health.json()["detail"]
    assert calls == []


@pytest.mark.asyncio
async def test_giga_verify_ssl_false_with_missing_ca_stays_healthy(tmp_path: Path):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.endswith("/oauth"):
            return _oauth()
        return _chat_ok()

    missing = tmp_path / "missing" / "ca.pem"
    app = create_giga_app(
        auth_key="auth-key",
        ca_bundle=missing,
        verify_ssl=False,
        transport=httpx.MockTransport(handler),
        token_transport=httpx.MockTransport(handler),
        clock=lambda: 1000.0,
        timeout_seconds=5,
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://native"
        ) as client:
            health = await client.get("/health")
            chat = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "GigaChat-3-Ultra",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
    finally:
        await app.state.close()

    assert health.status_code == 200
    assert health.json() == {"healthy": True, "mode": "native-giga"}
    assert chat.status_code == 200
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_giga_oauth_error_redacts_basic_credentials(
    caplog: pytest.LogCaptureFixture,
):
    client_id = "client-id-abc"
    client_secret = "client-secret-xyz"
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"message": f"invalid {basic} {client_id} {client_secret}"},
        )

    service = GigaService(
        client_id=client_id,
        client_secret=client_secret,
        token_transport=httpx.MockTransport(handler),
        timeout_seconds=5,
    )
    try:
        with (
            caplog.at_level(logging.DEBUG, logger="freeproxy.native.giga"),
            pytest.raises(NativeError) as excinfo,
        ):
            await service.tokens.access_token()
    finally:
        await service.aclose()

    assert excinfo.value.code == "upstream_auth_error"
    assert "[redacted]" in excinfo.value.message
    for raw in (basic, client_id, client_secret):
        assert raw not in excinfo.value.message
        assert all(raw not in record.getMessage() for record in caplog.records)


def test_giga_model_helper_applies_listed_model():
    provider = _giga_provider(
        models=["GigaChat-3-Ultra", "GigaChat-3-Pro"],
        default_model="GigaChat-3-Ultra",
    )
    settings = make_settings(giga_model="GigaChat-3-Pro")

    result = _giga_provider_config(provider, settings)

    assert result is not provider
    assert result.default_model == "GigaChat-3-Pro"
    assert provider.default_model == "GigaChat-3-Ultra"


def test_giga_model_helper_keeps_default_for_unknown_model(
    caplog: pytest.LogCaptureFixture,
):
    provider = _giga_provider(models=["GigaChat-3-Ultra"])
    settings = make_settings(giga_model="GigaChat-9-Imaginary")

    with caplog.at_level(logging.WARNING, logger="freeproxy.lifecycle"):
        result = _giga_provider_config(provider, settings)

    assert result is provider
    assert result.default_model == "GigaChat-3-Ultra"
    assert any(
        "GIGA_MODEL 'GigaChat-9-Imaginary' is not listed" in record.getMessage()
        for record in caplog.records
    )


def test_giga_model_helper_ignores_other_providers():
    provider = make_provider(
        "glm",
        base_url="http://glm.test/v1",
        prefix="glm",
        models=["glm-4.7"],
        default_model="glm-4.7",
        api_key="glm-upstream-key",
    )
    settings = make_settings(giga_model="GigaChat-3-Pro")

    assert _giga_provider_config(provider, settings) is provider


def test_giga_status_requires_ca_bundle_when_verifying(tmp_path: Path):
    ok, detail = giga_status(make_settings(giga_auth_key="auth-key"))
    assert ok is False
    assert "GIGA_CA_BUNDLE" in detail

    missing = tmp_path / "missing.pem"
    ok, detail = giga_status(make_settings(giga_auth_key="auth-key", giga_ca_bundle=str(missing)))
    assert ok is False
    assert "GIGA_CA_BUNDLE" in detail

    valid = tmp_path / "ca.pem"
    valid.write_text(TEST_CA_PEM)
    ok, detail = giga_status(make_settings(giga_auth_key="auth-key", giga_ca_bundle=str(valid)))
    assert ok is True
    assert "missing" not in detail

    invalid = tmp_path / "invalid.pem"
    invalid.write_text("not a certificate")
    ok, detail = giga_status(make_settings(giga_auth_key="auth-key", giga_ca_bundle=str(invalid)))
    assert ok is False
    assert "not a loadable PEM bundle" in detail


def test_giga_status_ok_when_verification_disabled():
    ok, detail = giga_status(make_settings(giga_auth_key="auth-key", giga_verify_ssl=False))
    assert ok is True
    assert "TLS verification disabled" in detail


WEATHER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Current weather",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}


def _tool_app(handler: Any):
    return create_giga_app(
        auth_key="auth-key",
        transport=httpx.MockTransport(handler),
        token_transport=httpx.MockTransport(handler),
        clock=lambda: 1000.0,
        timeout_seconds=5,
    )


def _capture_chat(seen: list[dict[str, Any]], response: httpx.Response | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth"):
            return _oauth()
        seen.append(json.loads(request.content))
        return response or _chat_ok()

    return handler


@pytest.mark.asyncio
async def test_giga_tools_translate_to_legacy_functions():
    seen: list[dict[str, Any]] = []
    app = _tool_app(_capture_chat(seen))
    try:
        response = await _post_chat(
            app,
            {
                "model": "GigaChat-3-Ultra",
                "messages": [{"role": "user", "content": "weather in Moscow?"}],
                "tools": [WEATHER_TOOL],
                "tool_choice": "auto",
            },
        )
    finally:
        await app.state.close()

    assert response.status_code == 200
    upstream = seen[0]
    assert "tools" not in upstream
    assert "tool_choice" not in upstream
    assert upstream["function_call"] == "auto"
    assert upstream["functions"] == [
        {
            "name": "get_weather",
            "description": "Current weather",
            "parameters": WEATHER_TOOL["function"]["parameters"],
        }
    ]
    assert upstream["messages"] == [{"role": "user", "content": "weather in Moscow?"}]


@pytest.mark.asyncio
async def test_giga_forced_tool_choice_becomes_named_function_call():
    seen: list[dict[str, Any]] = []
    app = _tool_app(_capture_chat(seen))
    try:
        response = await _post_chat(
            app,
            {
                "model": "GigaChat-3-Ultra",
                "messages": [{"role": "user", "content": "weather"}],
                "tools": [WEATHER_TOOL],
                "tool_choice": {"type": "function", "function": {"name": "get_weather"}},
            },
        )
    finally:
        await app.state.close()

    assert response.status_code == 200
    assert seen[0]["function_call"] == {"name": "get_weather"}
    assert "tool_choice" not in seen[0]


@pytest.mark.asyncio
async def test_giga_required_tool_choice_maps_to_single_function_or_auto(
    caplog: pytest.LogCaptureFixture,
):
    seen: list[dict[str, Any]] = []
    app = _tool_app(_capture_chat(seen))
    try:
        with caplog.at_level(logging.WARNING, logger="freeproxy.native.giga"):
            response = await _post_chat(
                app,
                {
                    "model": "GigaChat-3-Ultra",
                    "messages": [{"role": "user", "content": "weather"}],
                    "tools": [WEATHER_TOOL],
                    "tool_choice": "required",
                },
            )
        assert response.status_code == 200
        assert seen[0]["function_call"] == {"name": "get_weather"}

        seen.clear()
        second = {
            "type": "function",
            "function": {"name": "get_time", "parameters": {"type": "object"}},
        }
        with caplog.at_level(logging.WARNING, logger="freeproxy.native.giga"):
            response = await _post_chat(
                app,
                {
                    "model": "GigaChat-3-Ultra",
                    "messages": [{"role": "user", "content": "weather"}],
                    "tools": [WEATHER_TOOL, second],
                    "tool_choice": "required",
                },
            )
    finally:
        await app.state.close()

    assert response.status_code == 200
    assert seen[0]["function_call"] == "auto"
    assert any("no 'required' mode" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_giga_assistant_tool_calls_and_tool_result_translate():
    seen: list[dict[str, Any]] = []
    app = _tool_app(_capture_chat(seen))
    try:
        response = await _post_chat(
            app,
            {
                "model": "GigaChat-3-Ultra",
                "messages": [
                    {"role": "user", "content": "weather in Moscow?"},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city": "Москва"}',
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_1",
                        "content": '{"temp": 20}',
                    },
                ],
            },
        )
    finally:
        await app.state.close()

    assert response.status_code == 200
    messages = seen[0]["messages"]
    assert messages[0] == {"role": "user", "content": "weather in Moscow?"}
    assert messages[1]["function_call"] == {
        "name": "get_weather",
        "arguments": {"city": "Москва"},
    }
    assert "tool_calls" not in messages[1]
    assert messages[2] == {
        "role": "function",
        "name": "get_weather",
        "content": '{"temp": 20}',
    }
    assert "tool_call_id" not in messages[2]


@pytest.mark.asyncio
async def test_giga_plain_text_tool_result_is_json_encoded():
    seen: list[dict[str, Any]] = []
    app = _tool_app(_capture_chat(seen))
    try:
        response = await _post_chat(
            app,
            {
                "model": "GigaChat-3-Ultra",
                "messages": [
                    {"role": "user", "content": "read code_test"},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "read", "arguments": '{"path": "code_test"}'},
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_1",
                        "content": "# code_test\nhello",
                    },
                ],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "read",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
            },
        )
    finally:
        await app.state.close()

    assert response.status_code == 200
    messages = seen[0]["messages"]
    assert messages[1]["function_call"]["name"] == "read"
    assert messages[2]["role"] == "function"
    assert messages[2]["name"] == "read"
    assert messages[2]["content"] == json.dumps("# code_test\nhello", ensure_ascii=False)
    assert json.loads(messages[2]["content"]) == "# code_test\nhello"
    assert "tool_call_id" not in messages[2]


@pytest.mark.asyncio
async def test_giga_valid_json_tool_result_is_forwarded_unchanged():
    seen: list[dict[str, Any]] = []
    app = _tool_app(_capture_chat(seen))
    try:
        response = await _post_chat(
            app,
            {
                "model": "GigaChat-3-Ultra",
                "messages": [
                    {"role": "user", "content": "weather"},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "get_weather", "arguments": '{"city": "MSK"}'},
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_1",
                        "content": '{"temp": 5}',
                    },
                ],
            },
        )
    finally:
        await app.state.close()

    assert response.status_code == 200
    assert seen[0]["messages"][2]["content"] == '{"temp": 5}'


@pytest.mark.asyncio
async def test_giga_legacy_function_message_plain_text_is_json_encoded():
    seen: list[dict[str, Any]] = []
    app = _tool_app(_capture_chat(seen))
    try:
        response = await _post_chat(
            app,
            {
                "model": "GigaChat-3-Ultra",
                "messages": [
                    {"role": "user", "content": "read code_test"},
                    {"role": "function", "name": "read", "content": "# code_test\nhello"},
                ],
            },
        )
    finally:
        await app.state.close()

    assert response.status_code == 200
    message = seen[0]["messages"][1]
    assert message["role"] == "function"
    assert message["name"] == "read"
    assert message["content"] == json.dumps("# code_test\nhello", ensure_ascii=False)
    assert json.loads(message["content"]) == "# code_test\nhello"


@pytest.mark.asyncio
async def test_giga_tool_result_null_content_becomes_empty_json_string():
    seen: list[dict[str, Any]] = []
    app = _tool_app(_capture_chat(seen))
    try:
        response = await _post_chat(
            app,
            {
                "model": "GigaChat-3-Ultra",
                "messages": [
                    {"role": "user", "content": "weather"},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "get_weather", "arguments": "{}"},
                            }
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call_1", "content": None},
                ],
            },
        )
    finally:
        await app.state.close()

    assert response.status_code == 200
    content = seen[0]["messages"][2]["content"]
    assert content == '""'
    assert json.loads(content) == ""


@pytest.mark.asyncio
async def test_giga_structured_tool_result_is_serialized():
    seen: list[dict[str, Any]] = []
    app = _tool_app(_capture_chat(seen))
    try:
        for structured in ({"ok": True, "value": "привет"}, [1, 2, "три"]):
            seen.clear()
            response = await _post_chat(
                app,
                {
                    "model": "GigaChat-3-Ultra",
                    "messages": [
                        {"role": "user", "content": "run"},
                        {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "run", "arguments": "{}"},
                                }
                            ],
                        },
                        {"role": "tool", "tool_call_id": "call_1", "content": structured},
                    ],
                },
            )
            assert response.status_code == 200
            content = seen[0]["messages"][2]["content"]
            assert isinstance(content, str)
            assert json.loads(content) == structured
    finally:
        await app.state.close()


@pytest.mark.asyncio
async def test_giga_function_call_response_becomes_tool_calls():
    upstream = httpx.Response(
        200,
        json={
            "id": "chatcmpl-giga",
            "object": "chat.completion",
            "created": 1,
            "model": "GigaChat-3-Ultra",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "function_call": {
                            "id": "fc-123",
                            "name": "get_weather",
                            "arguments": {"city": "Москва"},
                        },
                        "functions_state_id": "state-1",
                    },
                    "finish_reason": "function_call",
                }
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
        },
    )
    app = _tool_app(_capture_chat([], upstream))
    try:
        response = await _post_chat(app)
    finally:
        await app.state.close()

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == "chatcmpl-giga"
    assert body["usage"]["total_tokens"] == 5
    choice = body["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    message = choice["message"]
    assert "function_call" not in message
    assert "functions_state_id" not in message
    [tool_call] = message["tool_calls"]
    assert tool_call["id"] == "fc-123"
    assert tool_call["type"] == "function"
    assert tool_call["function"]["name"] == "get_weather"
    assert json.loads(tool_call["function"]["arguments"]) == {"city": "Москва"}


@pytest.mark.asyncio
async def test_giga_streaming_function_call_becomes_tool_calls():
    chunk = {
        "id": "chunk-1",
        "choices": [
            {
                "index": 0,
                "delta": {
                    "content": "",
                    "role": "assistant",
                    "function_call": {
                        "id": "fc-9",
                        "name": "get_weather",
                        "arguments": {"city": "Москва"},
                    },
                    "functions_state_id": "state-1",
                },
                "finish_reason": "function_call",
            }
        ],
    }
    stream = RecordingStream(
        [
            b"data: " + json.dumps(chunk, ensure_ascii=False).encode() + b"\n\n",
            b"data: [DONE]\n\n",
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth"):
            return _oauth()
        return httpx.Response(
            200,
            stream=stream,
            headers={"content-type": "text/event-stream"},
        )

    app = _tool_app(handler)
    try:
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://native"
            ) as client,
            client.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": "GigaChat-3-Ultra",
                    "messages": [{"role": "user", "content": "weather"}],
                    "tools": [WEATHER_TOOL],
                    "stream": True,
                },
            ) as response,
        ):
            body = b"".join([chunk async for chunk in response.aiter_bytes()])
    finally:
        await app.state.close()

    assert response.status_code == 200
    assert b"[DONE]" in body
    assert b"function_call" not in body
    assert b"functions_state_id" not in body
    payloads = [
        json.loads(line[len("data: ") :])
        for line in body.splitlines()
        if line.startswith(b"data: ") and b"[DONE]" not in line
    ]
    assert len(payloads) == 1
    chunk = payloads[0]
    assert chunk["id"] == "chunk-1"
    assert chunk["choices"][0]["finish_reason"] == "tool_calls"
    delta = chunk["choices"][0]["delta"]
    [tool_call] = delta["tool_calls"]
    assert tool_call["index"] == 0
    assert tool_call["id"] == "fc-9"
    assert tool_call["function"]["name"] == "get_weather"
    assert json.loads(tool_call["function"]["arguments"]) == {"city": "Москва"}
    assert stream.closed


@pytest.mark.asyncio
async def test_giga_streaming_function_call_split_across_network_chunks():
    payload = {
        "choices": [
            {
                "index": 0,
                "delta": {
                    "function_call": {
                        "id": "fc-1",
                        "name": "get_weather",
                        "arguments": {"city": "Москва"},
                    }
                },
                "finish_reason": "function_call",
            }
        ]
    }
    line = b"data: " + json.dumps(payload, ensure_ascii=False).encode() + b"\n\n"
    split = len(line) // 2
    stream = RecordingStream([line[:split], line[split:], b"data: [DONE]\n\n"])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth"):
            return _oauth()
        return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})

    app = _tool_app(handler)
    try:
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://native"
            ) as client,
            client.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": "GigaChat-3-Ultra",
                    "messages": [{"role": "user", "content": "weather"}],
                    "stream": True,
                },
            ) as response,
        ):
            body = b"".join([chunk async for chunk in response.aiter_bytes()])
    finally:
        await app.state.close()

    assert response.status_code == 200
    assert b'"tool_calls"' in body
    assert b'"finish_reason":"tool_calls"' in body
    assert b"[DONE]" in body


@pytest.mark.asyncio
async def test_giga_request_without_tools_is_forwarded_unchanged():
    seen: list[dict[str, Any]] = []
    payload = {
        "model": "GigaChat-3-Ultra",
        "messages": [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "привет"},
        ],
        "temperature": 0.2,
    }
    original = json.loads(json.dumps(payload))
    app = _tool_app(_capture_chat(seen))
    try:
        response = await _post_chat(app, payload)
    finally:
        await app.state.close()

    assert response.status_code == 200
    assert seen[0] == original
    assert payload == original


@pytest.mark.asyncio
async def test_giga_empty_tools_are_not_forwarded():
    seen: list[dict[str, Any]] = []
    app = _tool_app(_capture_chat(seen))
    try:
        response = await _post_chat(
            app,
            {
                "model": "GigaChat-3-Ultra",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [],
            },
        )
    finally:
        await app.state.close()

    assert response.status_code == 200
    upstream = seen[0]
    assert "tools" not in upstream
    assert "functions" not in upstream
    assert upstream["messages"] == [{"role": "user", "content": "hi"}]


@pytest.mark.asyncio
async def test_giga_invalid_tools_are_filtered_and_dropped_when_empty():
    seen: list[dict[str, Any]] = []
    app = _tool_app(_capture_chat(seen))
    try:
        response = await _post_chat(
            app,
            {
                "model": "GigaChat-3-Ultra",
                "messages": [{"role": "user", "content": "weather"}],
                "tools": [
                    "not-a-dict",
                    {"type": "function"},
                    {"type": "function", "function": {"name": ""}},
                    WEATHER_TOOL,
                ],
            },
        )
        assert response.status_code == 200
        assert [item["name"] for item in seen[0]["functions"]] == ["get_weather"]
        assert "tools" not in seen[0]

        seen.clear()
        response = await _post_chat(
            app,
            {
                "model": "GigaChat-3-Ultra",
                "messages": [{"role": "user", "content": "weather"}],
                "tools": [{"type": "function"}, {"type": "function", "function": {}}],
            },
        )
    finally:
        await app.state.close()

    assert response.status_code == 200
    assert "tools" not in seen[0]
    assert "functions" not in seen[0]


@pytest.mark.asyncio
async def test_giga_empty_assistant_tool_calls_are_removed():
    seen: list[dict[str, Any]] = []
    app = _tool_app(_capture_chat(seen))
    try:
        response = await _post_chat(
            app,
            {
                "model": "GigaChat-3-Ultra",
                "messages": [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "partial", "tool_calls": []},
                ],
            },
        )
    finally:
        await app.state.close()

    assert response.status_code == 200
    assistant = seen[0]["messages"][1]
    assert assistant == {"role": "assistant", "content": "partial"}
    assert "tool_calls" not in assistant
    assert "function_call" not in assistant


@pytest.mark.asyncio
async def test_giga_nameless_function_call_response_is_502():
    upstream = httpx.Response(
        200,
        json={
            "id": "chatcmpl-giga",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "function_call": {"arguments": {"city": "Moscow"}},
                        "functions_state_id": "state-1",
                    },
                    "finish_reason": "function_call",
                }
            ],
        },
    )
    app = _tool_app(_capture_chat([], upstream))
    try:
        response = await _post_chat(app)
    finally:
        await app.state.close()

    assert response.status_code == 502
    error = response.json()["error"]
    assert error["code"] == "upstream_error"
    assert "function_call without a name" in error["message"]
    assert "functions_state_id" not in response.text
    assert "tool_calls" not in response.text


@pytest.mark.asyncio
async def test_giga_multiple_and_malformed_tool_calls_are_safe(
    caplog: pytest.LogCaptureFixture,
):
    seen: list[dict[str, Any]] = []
    app = _tool_app(_capture_chat(seen))
    messages = [
        {"role": "user", "content": "weather"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_a",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": "not-json"},
                },
                {
                    "id": "call_b",
                    "type": "function",
                    "function": {"name": "get_time", "arguments": '{"tz": "MSK"}'},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "call_a", "content": "20C"},
        {"role": "tool", "tool_call_id": "call_unknown", "content": "??"},
    ]
    try:
        with caplog.at_level(logging.WARNING, logger="freeproxy.native.giga"):
            response = await _post_chat(
                app,
                {
                    "model": "GigaChat-3-Ultra",
                    "messages": messages,
                    "tools": [WEATHER_TOOL],
                },
            )
    finally:
        await app.state.close()

    assert response.status_code == 200
    upstream_messages = seen[0]["messages"]
    assert upstream_messages[1]["function_call"] == {
        "name": "get_weather",
        "arguments": "not-json",
    }
    assert upstream_messages[2]["role"] == "function"
    assert upstream_messages[2]["name"] == "get_weather"
    assert "name" not in upstream_messages[3]
    assert "tool_call_id" not in upstream_messages[3]
    warnings = [record.getMessage() for record in caplog.records]
    assert any("one call per assistant message" in message for message in warnings)
    assert any("not valid JSON" in message for message in warnings)
    assert any("no resolvable function name" in message for message in warnings)


@pytest.mark.asyncio
async def test_giga_function_call_response_malformed_arguments_pass_through():
    def upstream(arguments: Any) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-giga",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "function_call": {"name": "get_weather", "arguments": arguments},
                        },
                        "finish_reason": "function_call",
                    }
                ],
            },
        )

    for raw, expected in [
        ("not-json", "not-json"),
        ('{"city": "Москва"}', {"city": "Москва"}),
    ]:
        app = _tool_app(_capture_chat([], upstream(raw)))
        try:
            response = await _post_chat(app)
        finally:
            await app.state.close()
        arguments = response.json()["choices"][0]["message"]["tool_calls"][0]["function"][
            "arguments"
        ]
        if isinstance(expected, dict):
            assert json.loads(arguments) == expected
        else:
            assert arguments == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected_status", "expected_code", "auth_verification"),
    [
        (401, 502, "upstream_auth_error", True),
        (403, 502, "upstream_auth_error", True),
        (429, 429, "upstream_rate_limited", False),
        (500, 503, "upstream_unavailable", False),
        (503, 503, "upstream_unavailable", False),
    ],
)
async def test_giga_oauth_status_mapping(status, expected_status, expected_code, auth_verification):
    def handler(request: httpx.Request) -> httpx.Response:
        headers = {"Retry-After": "7"} if status == 429 else {}
        return httpx.Response(status, json={"message": "oauth failed"}, headers=headers)

    service = GigaService(
        auth_key="auth-key",
        token_transport=httpx.MockTransport(handler),
        clock=lambda: 1000.0,
        timeout_seconds=5,
    )
    try:
        with pytest.raises(NativeError) as info:
            await service.tokens.access_token()
    finally:
        await service.aclose()

    error = info.value
    assert error.status_code == expected_status
    assert error.code == expected_code
    if auth_verification:
        assert error.verification_reason == "auth"
        assert error.verification_action == "env_config"
    else:
        assert error.verification_reason is None
        assert error.verification_action is None
    if status == 429:
        assert error.retry_after == 7


def _fixed_chat_handler(response: httpx.Response):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth"):
            return _oauth()
        return response

    return handler


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected_status", "expected_code"),
    [
        ({"error": {"message": "upstream broke", "code": 500}}, 502, "upstream_error"),
        ({"error": {"message": "expired token", "code": 401}}, 401, "upstream_auth_error"),
        ({"error": {"message": "forbidden token", "code": 403}}, 403, "upstream_auth_error"),
        ({"error": {"message": "bad credentials", "code": 40003}}, 401, "upstream_auth_error"),
        ({"error": {"message": "slow down", "code": 429}}, 429, "upstream_rate_limited"),
        ({"message": "error-only shape"}, 502, "upstream_error"),
        ({"code": 40003}, 401, "upstream_auth_error"),
        ({"status": 429}, 429, "upstream_rate_limited"),
        ({"error": {"code": 40003}}, 401, "upstream_auth_error"),
    ],
)
async def test_giga_non_stream_inline_error_is_not_success(
    payload: dict[str, Any],
    expected_status: int,
    expected_code: str,
):
    app = _tool_app(_fixed_chat_handler(httpx.Response(200, json=payload)))
    try:
        response = await _post_chat(app)
    finally:
        await app.state.close()

    assert response.status_code == expected_status
    error = response.json()["error"]
    assert error["code"] == expected_code
    if expected_code == "upstream_auth_error":
        assert error["verification_reason"] == "auth"
        assert error["verification_action"] == "env_config"
    assert "choices" not in response.text


@pytest.mark.asyncio
async def test_giga_non_stream_html_2xx_is_rejected_without_dumping_markup():
    app = _tool_app(
        _fixed_chat_handler(
            httpx.Response(
                200,
                text="<html><body>WAF blocked this request</body></html>",
                headers={"content-type": "text/html"},
            )
        )
    )
    try:
        response = await _post_chat(app)
    finally:
        await app.state.close()

    assert response.status_code == 502
    error = response.json()["error"]
    assert error["code"] == "upstream_error"
    assert "WAF blocked this request" in error["message"]
    assert "<html" not in response.text
    assert "<body" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "upstream",
    [
        httpx.Response(200, content=b""),
        httpx.Response(204),
    ],
)
async def test_giga_non_stream_empty_and_204_are_rejected(upstream: httpx.Response):
    app = _tool_app(_fixed_chat_handler(upstream))
    try:
        response = await _post_chat(app)
    finally:
        await app.state.close()

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_error"
    assert upstream.is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        (b'{"error": {"message": "not sse", "code": 500}}', "application/json"),
        (b"<html><body>WAF</body></html>", "text/html"),
        (b"plain text error", "text/plain"),
    ],
)
async def test_giga_stream_non_sse_2xx_is_rejected_before_streaming(
    body: bytes,
    content_type: str,
):
    recording = RecordingStream([body])
    upstream = httpx.Response(
        200,
        stream=recording,
        headers={"content-type": content_type},
    )
    app = _tool_app(_fixed_chat_handler(upstream))
    try:
        response = await _post_chat(
            app,
            {
                "model": "GigaChat-3-Ultra",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
        )
    finally:
        await app.state.close()

    assert response.status_code == 502
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"]["code"] == "upstream_error"
    assert "<html" not in response.text
    assert recording.closed


@pytest.mark.asyncio
async def test_giga_empty_sse_stream_emits_error_event_and_done():
    recording = RecordingStream([b": keepalive\n\n"])
    upstream = httpx.Response(
        200,
        stream=recording,
        headers={"content-type": "text/event-stream"},
    )
    app = _tool_app(_fixed_chat_handler(upstream))
    try:
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://native"
            ) as client,
            client.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": "GigaChat-3-Ultra",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                },
            ) as response,
        ):
            body = b"".join([chunk async for chunk in response.aiter_bytes()])
    finally:
        await app.state.close()

    assert response.status_code == 200
    events = [
        json.loads(line[len(b"data: ") :])
        for line in body.splitlines()
        if line.startswith(b"data: ") and b"[DONE]" not in line
    ]
    assert events and events[-1]["error"]["code"] == "upstream_error"
    assert b"data: [DONE]\n\n" in body
    assert recording.closed
