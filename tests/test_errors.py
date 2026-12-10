from __future__ import annotations

import httpx
import pytest

from freeproxy.errors import (
    ADMIN_HINT,
    AUTHENTICATION_HINT,
    MODEL_NOT_FOUND_HINT,
    PAYLOAD_TOO_LARGE_HINT,
    PROVIDER_NOT_FOUND_HINT,
    PROVIDER_UNAVAILABLE_HINT,
    RATE_LIMIT_HINT,
    AdminAuthorizationError,
    AuthenticationError,
    InvalidRequest,
    ModelNotFound,
    PayloadTooLarge,
    ProviderBusy,
    ProviderNotFound,
    ProviderUnavailable,
    ProxyError,
    RateLimitExceeded,
    TooManyChunks,
)

from .conftest import completion, gateway, make_config, make_settings


def _error(exc: ProxyError) -> dict[str, object]:
    return exc.payload()["error"]


def test_authentication_error_hint_is_actionable_and_secret_free():
    error = _error(AuthenticationError())

    assert error["code"] == "invalid_api_key"
    assert error["hint"] == AUTHENTICATION_HINT
    assert "FP_API_KEYS" in AUTHENTICATION_HINT
    assert "freeproxy-doctor" in AUTHENTICATION_HINT
    assert "test-key" not in AUTHENTICATION_HINT


def test_admin_hint_and_loopback_message():
    error = _error(AdminAuthorizationError("loopback only"))

    assert error["code"] == "admin_forbidden"
    assert error["message"] == "loopback only"
    assert error["hint"] == ADMIN_HINT


def test_model_and_provider_not_found_hints():
    model = _error(ModelNotFound("glm/unknown"))
    provider = _error(ProviderNotFound("unknown"))

    assert model["hint"] == MODEL_NOT_FOUND_HINT
    assert provider["hint"] == PROVIDER_NOT_FOUND_HINT


def test_rate_limit_hint_uses_retry_after_or_generic_fallback():
    timed_exc = RateLimitExceeded("slow down", retry_after=7, scope="client_rpm")
    generic_exc = RateLimitExceeded("slow down", retry_after=None, scope="client_rpm")
    timed = _error(timed_exc)
    generic = _error(generic_exc)

    assert timed["hint"] == ("Retry after 7s; reduce concurrency or use a lower request rate.")
    assert timed_exc.headers["Retry-After"] == "7"
    assert generic["hint"] == RATE_LIMIT_HINT
    assert "Retry-After" not in generic_exc.headers


def test_provider_unavailable_and_busy_share_auth_hint():
    unavailable = _error(ProviderUnavailable("down", provider="glm", retry_after=5))
    busy = _error(ProviderBusy("glm"))

    assert unavailable["hint"] == PROVIDER_UNAVAILABLE_HINT
    assert busy["hint"] == PROVIDER_UNAVAILABLE_HINT


def test_payload_too_large_keeps_message_and_adds_hint():
    error = _error(PayloadTooLarge(1024))

    assert error["message"] == "Request body exceeds the 1024 byte limit"
    assert error["hint"] == PAYLOAD_TOO_LARGE_HINT


def test_too_many_chunks_is_a_body_limit_error():
    exc = TooManyChunks()
    error = _error(exc)

    assert exc.status_code == 413
    assert error["code"] == "request_too_many_chunks"
    assert "10000" in error["message"]
    assert error["hint"] == PAYLOAD_TOO_LARGE_HINT


def test_invalid_request_and_empty_hint_do_not_emit_hint_key():
    assert "hint" not in _error(InvalidRequest("bad input"))
    assert "hint" not in _error(ProxyError("plain error", hint="   "))


@pytest.mark.asyncio
async def test_api_401_includes_hint_and_www_authenticate():
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call: {request.url}")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.get("/v1/models")

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json()["error"]["hint"] == AUTHENTICATION_HINT


@pytest.mark.asyncio
async def test_api_404_model_includes_hint(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call: {request.url}")

    payload = {
        "model": "not-a-real-model",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(strict_models=True), make_config(), handler) as (
        _app,
        client,
    ):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 404
    assert response.json()["error"]["hint"] == MODEL_NOT_FOUND_HINT


@pytest.mark.asyncio
async def test_upstream_404_model_error_keeps_shape_and_gains_hint(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={
                "error": {
                    "message": "Model 'glm-4.7' is not available",
                    "type": "invalid_request_error",
                    "code": "model_not_found",
                    "param": None,
                }
            },
        )

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    error = response.json()["error"]
    assert response.status_code == 404
    assert error["code"] == "model_not_found"
    assert error["message"] == "Model 'glm-4.7' is not available"
    assert error["hint"] == MODEL_NOT_FOUND_HINT


@pytest.mark.asyncio
async def test_api_429_hint_uses_actual_retry_after(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return completion()

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
    }
    settings = make_settings(client_rpm=1)
    async with gateway(settings, make_config(), handler) as (_app, client):
        first = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        second = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert first.status_code == 200
    assert second.status_code == 429
    retry_after = second.headers["retry-after"]
    assert second.json()["error"]["hint"] == (
        f"Retry after {max(1, int(retry_after))}s; reduce concurrency or use a lower request rate."
    )


@pytest.mark.asyncio
async def test_api_503_provider_unavailable_includes_hint(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "provider_unavailable"
    assert response.json()["error"]["hint"] == PROVIDER_UNAVAILABLE_HINT


@pytest.mark.asyncio
async def test_api_413_body_limit_keeps_message_and_adds_hint(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call: {request.url}")

    settings = make_settings(max_body_bytes=1024)
    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "x" * 2000}],
    }
    async with gateway(settings, make_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    error = response.json()["error"]
    assert response.status_code == 413
    assert error["message"] == "Request body exceeds the 1024 byte limit"
    assert error["hint"] == PAYLOAD_TOO_LARGE_HINT


@pytest.mark.asyncio
async def test_api_400_validation_error_has_no_hint(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call: {request.url}")

    payload = {"model": "glm/glm-4.7", "messages": []}
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request_error"
    assert "hint" not in response.json()["error"]


@pytest.mark.asyncio
async def test_api_403_admin_includes_hint():
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call: {request.url}")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.get("/admin/status")

    assert response.status_code == 403
    assert response.json()["error"]["hint"] == ADMIN_HINT
