from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
from pathlib import Path

import httpx
import pytest

from freeproxy.auth.store import TokenStore
from freeproxy.config import ProxyConfig
from freeproxy.native.common import NativeError
from freeproxy.native.glm import (
    GlmHttpTransport,
    GlmService,
    GlmStreamParser,
    create_glm_app,
    generate_signature,
)

from .conftest import gateway, make_provider, make_settings


def _store(tmp_path: Path) -> Path:
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("glm", {"token": "glm-token", "user_id": "user-1"})
    return store.path


class FakeGlmCompletion:
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines
        self.parser = GlmStreamParser()
        self.closed = False

    async def deltas(self):
        for line in self.lines:
            content, reasoning = self.parser.handle_line(line)
            if content or reasoning:
                yield content, reasoning

    async def close_response(self) -> None:
        return None

    async def aclose(self) -> None:
        self.closed = True


class FakeGlmTransport:
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines
        self.closed = False

    async def open_completion(self, prompt, model, tools, **kwargs):
        assert "User: hi" in prompt
        return FakeGlmCompletion(self.lines)

    async def aclose(self) -> None:
        self.closed = True


class ExplodingGlmTransport:
    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.closed = False

    async def open_completion(self, prompt, model, tools, **kwargs):
        raise self.error

    async def aclose(self) -> None:
        self.closed = True


def _sse(payload: dict) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False)


def test_glm_signature_is_stable_and_well_formed():
    signature, query = generate_signature(
        "hello",
        "token",
        "user-1",
        now_ms=1_700_000_000_000,
        request_id="req-1",
    )
    # Independent reconstruction of the two-stage HMAC.
    bucket = 1_700_000_000_000 // 300_000
    w_key = hmac.new(
        b"key-@@@@)))()((9))-xxxx&&&%%%%%",
        str(bucket).encode(),
        hashlib.sha256,
    ).hexdigest()
    prompt_b64 = base64.b64encode(b"hello").decode()
    data = f"requestId,req-1,timestamp,1700000000000,user_id,user-1|{prompt_b64}|1700000000000"
    expected = hmac.new(w_key.encode(), data.encode(), hashlib.sha256).hexdigest()
    assert signature == expected
    assert "signature_timestamp=1700000000000" in query
    assert "token=token" in query


def test_glm_parser_edit_and_details():
    parser = GlmStreamParser()
    parser.handle_line(_sse({"data": {"delta_content": "hello"}}))
    parser.handle_line(_sse({"data": {"edit_content": "HELLO", "edit_index": 5}}))
    parser.handle_line(
        _sse(
            {"data": {"content": parser.raw + "<details><summary>x</summary>think</details>answer"}}
        )
    )
    parser.handle_line("data: [DONE]")
    assert parser.content == "helloHELLOanswer"
    assert parser.reasoning == "think"
    assert parser.finished


def test_glm_edit_stream_waits_for_final_payload():
    parser = GlmStreamParser()
    assert parser.handle_line(_sse({"data": {"delta_content": "hello"}})) == ("", "")
    assert parser.handle_line(_sse({"data": {"edit_content": "HELLO", "edit_index": 5}})) == (
        "",
        "",
    )
    content, reasoning = parser.handle_line("data: [DONE]")
    assert content == "helloHELLO"
    assert reasoning == ""
    assert parser.content == "helloHELLO"


def test_glm_parser_phase_done():
    parser = GlmStreamParser()
    parser.handle_line(_sse({"data": {"delta_content": "x" * 100}}))
    parser.handle_line(_sse({"data": {"phase": "done"}}))
    assert parser.content == "x" * 100
    assert parser.finished


def test_glm_parser_error():
    parser = GlmStreamParser()
    parser.handle_line(_sse({"error": {"detail": "blocked"}}))
    assert parser.error is not None
    assert parser.error.status_code == 502
    assert "blocked" in parser.error.message


def test_glm_parser_nested_data_error():
    parser = GlmStreamParser()
    parser.handle_line(_sse({"data": {"error": {"code": 500, "detail": "boom"}}}))
    assert parser.error is not None
    assert parser.error.status_code == 502
    assert "boom" in parser.error.message


def test_glm_parser_maps_auth_code_and_message():
    parser = GlmStreamParser()
    parser.handle_line(_sse({"code": 40003, "message": "session expired"}))
    assert parser.error is not None
    assert parser.error.status_code == 401
    assert parser.error.code == "upstream_auth_error"
    assert "session expired" in parser.error.message


def test_glm_parser_maps_nested_data_auth_code():
    parser = GlmStreamParser()
    parser.handle_line(_sse({"data": {"code": 40003, "message": "session expired"}}))
    assert parser.error is not None
    assert parser.error.status_code == 401
    assert parser.error.code == "upstream_auth_error"


def test_glm_parser_non_numeric_data_code_is_502_with_message():
    parser = GlmStreamParser()
    parser.handle_line(_sse({"data": {"code": "E42", "message": "upstream exploded"}}))
    assert parser.error is not None
    assert parser.error.status_code == 502
    assert parser.error.code == "upstream_error"
    assert "upstream exploded" in parser.error.message


def test_glm_parser_keeps_explicit_error_code_off_auth_heuristic():
    parser = GlmStreamParser()
    parser.handle_line(_sse({"error": {"code": 500, "message": "login expired"}}))
    assert parser.error is not None
    assert parser.error.status_code == 502
    assert parser.error.code == "upstream_error"


def test_glm_parser_rate_limit_keeps_retry_after():
    parser = GlmStreamParser(retry_after=12)
    parser.handle_line(_sse({"error": {"code": 429, "message": "rate limit exceeded"}}))
    assert parser.error is not None
    assert parser.error.status_code == 429
    assert parser.error.code == "upstream_rate_limited"
    assert parser.error.retry_after == 12


@pytest.mark.asyncio
async def test_glm_native_app_nonstream(tmp_path):
    lines = [
        _sse({"data": {"delta_content": "hello "}}),
        _sse({"data": {"delta_content": "world"}}),
        "data: [DONE]",
    ]
    transport = FakeGlmTransport(lines)
    app = create_glm_app(_store(tmp_path), transport=transport)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "glm-5.3",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "hello world"


@pytest.mark.asyncio
async def test_glm_native_app_unexpected_error_does_not_leak_exception(tmp_path, caplog):
    app = create_glm_app(
        _store(tmp_path),
        transport=ExplodingGlmTransport(RuntimeError("secret upstream path /secret/profile")),
    )
    with caplog.at_level(logging.WARNING, logger="freeproxy.native.glm"):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://native"
        ) as client:
            response = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "glm-5.3",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
    assert response.status_code == 502
    assert response.json()["error"] == {
        "message": "Native GLM error; check gateway logs",
        "type": "upstream_error",
        "code": "native_error",
        "param": None,
    }
    assert "secret" not in response.text
    assert "/secret/profile" not in response.text
    assert "secret" not in caplog.text
    assert "/secret/profile" not in caplog.text
    assert "Traceback" not in caplog.text
    assert "RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_glm_native_stream_tool_call(tmp_path):
    content = '{"tool_call":{"name":"read_file","arguments":{"path":"a.txt"}}}'
    lines = [_sse({"data": {"delta_content": content}}), "data: [DONE]"]
    app = create_glm_app(_store(tmp_path), transport=FakeGlmTransport(lines))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "glm-5.3",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "function", "function": {"name": "read_file"}}],
            },
        )
        body = b"".join([chunk async for chunk in response.aiter_bytes()])
    assert response.status_code == 200
    assert b'"tool_calls"' in body
    assert b'"read_file"' in body
    assert b"[DONE]" in body


@pytest.mark.asyncio
async def test_glm_stream_chat_closes_completion_on_early_close(tmp_path):
    completion = FakeGlmCompletion([_sse({"data": {"delta_content": "hello"}}), "data: [DONE]"])
    service = GlmService(tmp_path / "tokens.json", FakeGlmTransport([]))

    stream = service.stream_chat(
        {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]},
        completion,
    )
    first = await anext(stream)
    await stream.aclose()

    assert first.startswith(b"data: ")
    assert completion.closed is True


@pytest.mark.asyncio
async def test_glm_native_requires_auth(tmp_path):
    app = create_glm_app(tmp_path / "missing.json", transport=FakeGlmTransport([]))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        health = await client.get("/health")
        assert health.status_code == 503
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "glm-5.3",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code in {401, 503}


@pytest.mark.asyncio
async def test_gateway_routes_glm_native_in_process(tmp_path):
    transport = FakeGlmTransport([_sse({"data": {"delta_content": "glm native"}}), "data: [DONE]"])
    provider = make_provider(
        "glm",
        base_url="http://glm.native",
        prefix="glm",
        models=["glm-5.3"],
        default_model="glm-5.3",
        auth_mode="none",
        health_url="http://glm.native/health",
    ).model_copy(
        update={
            "native": "glm",
            "auth_required": False,
            "models_path": "/v1/models",
            "chat_path": "/v1/chat/completions",
        }
    )
    config = ProxyConfig(
        providers=[provider],
        aliases={"auto": ["glm/glm-5.3"]},
    )

    async def unused_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"outer transport must not be used: {request.url}")

    settings = make_settings(auth_store_path=_store(tmp_path))
    async with gateway(
        settings,
        config,
        unused_handler,
        native_transports={"glm": transport},
    ) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": "Bearer test-key-0123456789abcdef"},
        )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "glm native"
    assert response.headers["x-freeproxy-provider"] == "glm"


@pytest.mark.asyncio
async def test_glm_http_transport_builds_signed_request(tmp_path):
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=(b'data: {"data":{"delta_content":"native"}}\n\ndata: [DONE]\n\n'),
            )
        if request.url.path.startswith("/api/v1/chats/"):
            return httpx.Response(200, text="true")
        raise AssertionError(f"unexpected path: {request.url.path}")

    transport = GlmHttpTransport(
        _store(tmp_path),
        captcha_param="captcha-param",
        transport=httpx.MockTransport(handler),
    )
    completion = await transport.open_completion("hello", "glm-5.3", [])
    try:
        chunks = [chunk async for chunk in completion.deltas()]
    finally:
        await completion.aclose()
    assert "".join(content for content, _ in chunks) == "native"
    request = seen[0]
    assert request.headers["authorization"] == "Bearer glm-token"
    assert request.headers["x-signature"]
    assert "signature_timestamp" in request.url.query.decode()
    body = json.loads(request.content)
    assert body["signature_prompt"] == "hello"
    assert body["captcha_verify_param"] == "captcha-param"
    assert body["features"]["enable_thinking"] is True


@pytest.mark.asyncio
async def test_glm_http_transport_fails_closed_without_captcha_param(tmp_path):
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text="unexpected")

    transport = GlmHttpTransport(
        _store(tmp_path),
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(NativeError) as info:
        await transport.open_completion("hello", "glm-5.3", [])
    error = info.value
    assert error.status_code == 503
    assert error.code == "captcha_failed"
    assert error.verification_reason == "captcha"
    assert error.verification_action == "none"
    assert "automatic captcha solving is not supported" in error.message
    assert requests == []


@pytest.mark.asyncio
async def test_glm_http_transport_reports_auth_before_missing_captcha(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("glm", {"token": "not-a-jwt"})

    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    transport = GlmHttpTransport(store.path, transport=httpx.MockTransport(handler))
    with pytest.raises(NativeError) as info:
        await transport.open_completion("hello", "glm-5.3", [])
    error = info.value
    assert error.status_code == 401
    assert error.code == "upstream_auth_error"
    assert error.verification_reason == "auth"
    assert error.verification_action == "none"


@pytest.mark.asyncio
async def test_glm_http_transport_empty_captcha_param_fails_closed(tmp_path):
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text="unexpected")

    transport = GlmHttpTransport(
        _store(tmp_path),
        captcha_param="",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(NativeError) as info:
        await transport.open_completion("hello", "glm-5.3", [])
    error = info.value
    assert error.status_code == 503
    assert error.code == "captcha_failed"
    assert error.verification_reason == "captcha"
    assert error.verification_action == "none"
    assert requests == []


@pytest.mark.asyncio
async def test_glm_http_transport_whitespace_captcha_param_fails_closed(tmp_path):
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text="unexpected")

    transport = GlmHttpTransport(
        _store(tmp_path),
        captcha_param="   ",
        transport=httpx.MockTransport(handler),
    )
    assert transport.captcha_param == ""
    with pytest.raises(NativeError) as info:
        await transport.open_completion("hello", "glm-5.3", [])
    error = info.value
    assert error.status_code == 503
    assert error.code == "captcha_failed"
    assert error.verification_reason == "captcha"
    assert error.verification_action == "none"
    assert requests == []

    app = create_glm_app(_store(tmp_path), transport=transport)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        health = await client.get("/health")
    assert health.status_code == 503
    assert health.json()["chat_available"] is False


@pytest.mark.asyncio
async def test_glm_native_health_default_transport_is_not_chat_available(tmp_path):
    app = create_glm_app(_store(tmp_path))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.get("/health")
    assert response.status_code == 503
    assert response.json() == {
        "healthy": False,
        "mode": "native-glm",
        "chat_available": False,
    }


@pytest.mark.asyncio
async def test_glm_native_health_enabled_with_custom_transport(tmp_path):
    app = create_glm_app(_store(tmp_path), transport=FakeGlmTransport([]))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "healthy": True,
        "mode": "native-glm",
        "chat_available": True,
    }


@pytest.mark.asyncio
async def test_glm_native_health_explicit_failclosed_transport_not_available(tmp_path):
    transport = GlmHttpTransport(_store(tmp_path))
    app = create_glm_app(_store(tmp_path), transport=transport)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.get("/health")
    assert response.status_code == 503
    assert response.json() == {
        "healthy": False,
        "mode": "native-glm",
        "chat_available": False,
    }


@pytest.mark.asyncio
async def test_glm_native_health_explicit_transport_with_captcha_available(tmp_path):
    transport = GlmHttpTransport(_store(tmp_path), captcha_param="captcha-param")
    app = create_glm_app(_store(tmp_path), transport=transport)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "healthy": True,
        "mode": "native-glm",
        "chat_available": True,
    }


@pytest.mark.parametrize(
    ("body", "content_type", "headers", "status", "code", "needle", "retry_after"),
    [
        (
            b'{"code":40003,"message":"session expired"}',
            "application/json",
            {},
            401,
            "upstream_auth_error",
            "session expired",
            None,
        ),
        (
            b'{"error":{"code":429,"message":"rate limit exceeded"}}',
            "application/json",
            {"retry-after": "5"},
            429,
            "upstream_rate_limited",
            "rate limit exceeded",
            5,
        ),
        (
            b'{"data":{"error":{"detail":"blocked"}}}',
            "application/json",
            {},
            502,
            "upstream_error",
            "blocked",
            None,
        ),
        (
            b"<html><body>Access denied</body></html>",
            "text/html",
            {},
            502,
            "upstream_error",
            "Access denied",
            None,
        ),
    ],
)
@pytest.mark.asyncio
async def test_glm_non_sse_2xx_is_mapped(
    tmp_path,
    body,
    content_type,
    headers,
    status,
    code,
    needle,
    retry_after,
):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": content_type, **headers},
            content=body,
        )

    transport = GlmHttpTransport(
        _store(tmp_path),
        captcha_param="captcha-param",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(NativeError) as info:
        await transport.open_completion("hello", "glm-5.3", [])
    error = info.value
    assert error.status_code == status
    assert error.code == code
    assert needle in error.message
    assert error.retry_after == retry_after


@pytest.mark.asyncio
async def test_glm_empty_sse_200_is_502(tmp_path):
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b"<html><body>no sse frames</body></html>\n",
            )
        if request.url.path.startswith("/api/v1/chats/"):
            return httpx.Response(200, text="true")
        raise AssertionError(f"unexpected path: {request.url.path}")

    transport = GlmHttpTransport(
        _store(tmp_path),
        captcha_param="captcha-param",
        transport=httpx.MockTransport(handler),
    )
    app = create_glm_app(_store(tmp_path), transport=transport)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert response.status_code == 502
    error = response.json()["error"]
    assert error["code"] == "upstream_error"
    assert "empty upstream response" in error["message"]


@pytest.mark.asyncio
async def test_http_transport_aclose_without_captcha_is_safe(tmp_path):
    transport = GlmHttpTransport(tmp_path / "missing-tokens.json")

    await transport.aclose()


@pytest.mark.asyncio
async def test_app_exposes_verification_signal_fields(tmp_path):
    class FailingTransport:
        async def open_completion(self, prompt, model, tools, **kwargs):
            raise NativeError(
                503,
                "captcha",
                "captcha_failed",
                verification_reason="captcha",
                verification_action="browser_captcha",
            )

        async def aclose(self):
            return None

    app = create_glm_app(_store(tmp_path), transport=FailingTransport())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "glm-4.7", "messages": [{"role": "user", "content": "hi"}]},
        )
    body = response.json()["error"]
    assert response.status_code == 503
    assert body["code"] == "captcha_failed"
    assert body["verification_reason"] == "captcha"
    assert body["verification_action"] == "browser_captcha"


@pytest.mark.asyncio
async def test_missing_token_is_reported_as_auth_verification(tmp_path):
    app = create_glm_app(tmp_path / "missing.json")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "glm-4.7", "messages": [{"role": "user", "content": "hi"}]},
        )
    body = response.json()["error"]
    assert response.status_code == 503
    assert body["code"] == "provider_not_configured"
    assert body["verification_reason"] == "auth"
    assert body["verification_action"] == "none"
