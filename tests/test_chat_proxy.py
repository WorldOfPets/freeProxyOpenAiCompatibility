from __future__ import annotations

import json

import httpx
import pytest

from freeproxy.api.utils import parse_json_object
from freeproxy.config import ProxyConfig
from freeproxy.errors import InvalidRequest

from .conftest import (
    completion,
    gateway,
    json_body,
    make_config,
    make_provider,
    make_settings,
)


@pytest.mark.asyncio
async def test_namespaced_model_is_forwarded_correctly(auth_headers):
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.host == "glm.test"
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer glm-upstream-key"
        body = json_body(request)
        assert body["model"] == "glm-4.7"
        assert body["max_tokens"] == 128
        return completion(model="glm-4.7", content="routed")

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 128,
    }
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "routed"
        assert response.headers["x-freeproxy-provider"] == "glm"
        assert response.headers["x-freeproxy-model"] == "glm-4.7"
        assert response.headers["x-request-id"]
        assert len(seen) == 1


@pytest.mark.asyncio
async def test_default_max_tokens_and_client_auth_are_not_forwarded(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json_body(request)
        assert body["max_tokens"] == 4096
        assert request.headers["authorization"] == "Bearer glm-upstream-key"
        assert request.headers["authorization"] != "Bearer test-key-0123456789abcdef"
        return completion()

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        assert response.status_code == 200


@pytest.mark.asyncio
async def test_max_tokens_above_gateway_limit_is_rejected(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call: {request.url}")

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 99999,
    }
    async with gateway(make_settings(max_output_tokens=8192), make_config(), handler) as (
        _app,
        client,
    ):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "max_tokens_too_large"


@pytest.mark.asyncio
async def test_forced_provider_header(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "qwen.test"
        assert request.url.path == "/api/chat/completions"
        return completion(model="qwen3.7-max")

    payload = {
        "model": "auto",
        "messages": [{"role": "user", "content": "hello"}],
    }
    headers = {**auth_headers, "X-FreeProxy-Provider": "qwen"}
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=headers)
        assert response.status_code == 200
        assert response.headers["x-freeproxy-provider"] == "qwen"


@pytest.mark.asyncio
async def test_alias_falls_back_to_next_provider(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "glm.test":
            return httpx.Response(500, text="upstream exploded")
        assert request.url.host == "qwen.test"
        return completion(model="qwen3.7-max", content="fallback")

    payload = {
        "model": "auto",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), make_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "fallback"
        assert response.headers["x-freeproxy-provider"] == "qwen"
        assert response.headers["x-freeproxy-fallback"] == "true"
        assert calls == ["glm.test", "qwen.test"]
        assert app.state.metrics.providers["glm"].errors == 1
        assert app.state.metrics.providers["qwen"].successes == 1


@pytest.mark.asyncio
async def test_deepseek_gets_derived_agent_session(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "deepseek.test"
        assert request.headers["x-agent-session"].startswith("fp-")
        assert json_body(request)["model"] == "deepseek-chat"
        return completion(model="deepseek-chat")

    payload = {
        "model": "deepseek/deepseek-chat",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        assert response.status_code == 200


@pytest.mark.asyncio
async def test_upstream_client_error_is_preserved(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "bad request from upstream",
                    "type": "invalid_request_error",
                    "code": "bad_request",
                }
            },
        )

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "bad_request"
        assert response.headers["x-freeproxy-provider"] == "glm"
        assert response.headers["x-freeproxy-upstream-status"] == "400"


@pytest.mark.asyncio
async def test_strict_models_rejects_unknown_bare_model(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call: {request.url}")

    payload = {
        "model": "not-a-real-model",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(strict_models=True), make_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "model_not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["not-a-real-model", "qwen/not-a-real-model"])
async def test_strict_models_rejects_unknown_forced_or_prefixed_model(auth_headers, model):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call: {request.url}")

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "hello"}],
    }
    headers = {**auth_headers, "X-FreeProxy-Provider": "qwen"}
    async with gateway(make_settings(strict_models=True), make_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=headers)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "model_not_found"


@pytest.mark.asyncio
async def test_non_json_upstream_success_is_an_error(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not json")

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "upstream_error"


@pytest.mark.asyncio
async def test_non_ascii_model_is_rejected(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call: {request.url}")

    payload = {
        "model": "glm/модель",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_request_error"


@pytest.mark.asyncio
async def test_garbage_200_trips_the_provider_breaker(auth_headers):
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, text="not json")

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        for _ in range(3):
            response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
            assert response.status_code == 502
        fourth = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        assert fourth.status_code == 503
        assert calls == 3


@pytest.mark.asyncio
async def test_content_type_must_be_json(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call: {request.url}")

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            content=json.dumps(payload).encode(),
            headers={**auth_headers, "Content-Type": "text/plain"},
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_request_error"


@pytest.mark.asyncio
async def test_upstream_string_error_is_wrapped(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "plain upstream error"})

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        assert response.status_code == 400
        assert isinstance(response.json()["error"], dict)
        assert "plain upstream error" in response.json()["error"]["message"]


@pytest.mark.asyncio
async def test_oversized_upstream_response_is_rejected(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": "x" * 2000})

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(max_upstream_bytes=1024), make_config(), handler) as (
        _app,
        client,
    ):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "upstream_response_too_large"


@pytest.mark.asyncio
async def test_deeply_nested_json_is_rejected_not_500(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call: {request.url}")

    body = b'{"messages":' + b"[" * 3000 + b"]" * 3000 + b"}"
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            content=body,
            headers={**auth_headers, "Content-Type": "application/json"},
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_request_error"


@pytest.mark.asyncio
async def test_200_inline_error_is_not_a_success(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"error": {"message": "not logged in", "code": "upstream_error"}},
        )

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), make_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "provider_unavailable"
    assert app.state.metrics.providers["glm"].successes == 0


@pytest.mark.asyncio
async def test_empty_choices_with_error_code_is_inline_error(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [], "code": "captcha_required"})

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), make_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 503
    assert app.state.metrics.providers["glm"].successes == 0


@pytest.mark.asyncio
async def test_non_sse_200_stream_is_not_a_success(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text="<html>login</html>",
        )

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
    }
    async with gateway(make_settings(), make_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 503
    assert app.state.metrics.providers["glm"].successes == 0


@pytest.mark.asyncio
async def test_empty_sse_stream_emits_terminal_error(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b"",
        )

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
    }
    async with gateway(make_settings(), make_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert "event: error" in response.text
    assert "stream_empty" in response.text
    assert app.state.metrics.providers["glm"].successes == 0


@pytest.mark.asyncio
async def test_partial_sse_clean_eof_emits_terminal_error(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n',
        )

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
    }
    async with gateway(make_settings(), make_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert "stream_incomplete" in response.text
    assert app.state.metrics.providers["glm"].successes == 0


@pytest.mark.asyncio
async def test_sse_inline_error_frame_emits_terminal_error(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"error":{"message":"not logged in","code":"upstream_error"}}\n\n',
        )

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
    }
    async with gateway(make_settings(), make_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert "event: error" in response.text
    assert app.state.metrics.providers["glm"].successes == 0


@pytest.mark.asyncio
async def test_sse_upstream_rate_limit_maps_to_429(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                b'data: {"error":{"message":"slow down",'
                b'"code":"upstream_rate_limited"}}\n\n'
                b"data: [DONE]\n\n"
            ),
        )

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
    }
    async with gateway(make_settings(), make_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert "stream_error" in response.text
    breaker = app.state.runtimes["glm"].breaker.status()
    assert breaker["last_status"] == 429
    assert breaker["open"] is True


@pytest.mark.asyncio
async def test_sse_malformed_tool_call_does_not_open_breaker(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                b'data: {"error":{"message":"bad tool call",'
                b'"code":"malformed_tool_call"}}\n\n'
                b"data: [DONE]\n\n"
            ),
        )

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
    }
    async with gateway(make_settings(), make_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert "stream_error" in response.text
    assert app.state.metrics.providers["glm"].successes == 0
    assert app.state.runtimes["glm"].breaker.status()["consecutive_failures"] == 0


@pytest.mark.asyncio
async def test_sse_error_frame_followed_by_done_is_not_success(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(b'data: {"error":{"message":"not logged in"}}\n\ndata: [DONE]\n\n'),
        )

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
    }
    async with gateway(make_settings(), make_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert "stream_error" in response.text
    assert app.state.metrics.providers["glm"].successes == 0


@pytest.mark.asyncio
async def test_sse_finish_reason_without_done_is_a_success(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\n',
        )

    payload = {
        "model": "glm/glm-4.7",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
    }
    async with gateway(make_settings(), make_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert "hi" in response.text
    assert "event: error" not in response.text
    assert app.state.metrics.providers["glm"].successes == 1


def _tools_config() -> ProxyConfig:
    """GLM (tools) plus an Arena-like provider without tool support."""

    base = make_config()
    arena = make_provider(
        "arena",
        base_url="http://arena.test/v1",
        prefix="arena",
        models=["arena-model"],
        default_model="arena-model",
        auth_mode="none",
        supports_tools=False,
    )
    return ProxyConfig(
        providers=[*base.providers, arena],
        aliases={
            "auto": ["glm/glm-4.7", "arena/arena-model"],
            "arena-ai": ["arena/arena-model"],
        },
    )


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup",
            "description": "Look something up",
            "parameters": {"type": "object", "properties": {}},
        },
    }
]


@pytest.mark.asyncio
async def test_tools_skip_provider_without_tool_support(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "glm.test":
            return httpx.Response(500, text="glm exploded")
        raise AssertionError("Arena must not be called for a request with tools")

    payload = {
        "model": "auto",
        "messages": [{"role": "user", "content": "hello"}],
        "tools": TOOLS,
    }
    async with gateway(make_settings(), _tools_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "provider_unavailable"
    assert calls == ["glm.test"]


@pytest.mark.asyncio
async def test_tools_skip_non_tool_provider_and_fail_without_candidates(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call: {request.url}")

    payload = {
        "model": "arena-ai",
        "messages": [{"role": "user", "content": "hello"}],
        "tools": TOOLS,
    }
    async with gateway(make_settings(), _tools_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "provider_unavailable"
    assert error["message"] == "No tool-capable provider is available for this request"


@pytest.mark.asyncio
async def test_without_tools_arena_still_serves_requests(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "arena.test"
        return completion(model="arena-model", content="from arena")

    payload = {
        "model": "arena-ai",
        "messages": [{"role": "user", "content": "hello"}],
        # tool_choice alone is not a reason to filter providers.
        "tool_choice": "auto",
    }
    async with gateway(make_settings(), _tools_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "from arena"
    assert response.headers["x-freeproxy-provider"] == "arena"


@pytest.mark.asyncio
async def test_empty_tools_list_does_not_filter_providers(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "glm.test":
            return httpx.Response(500, text="glm exploded")
        assert request.url.host == "arena.test"
        return completion(model="arena-model", content="fallback")

    payload = {
        "model": "auto",
        "messages": [{"role": "user", "content": "hello"}],
        "tools": [],
    }
    async with gateway(make_settings(), _tools_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert response.headers["x-freeproxy-provider"] == "arena"
    assert response.headers["x-freeproxy-fallback"] == "true"
    assert calls == ["glm.test", "arena.test"]


def _demo_tools_config() -> ProxyConfig:
    """A demo provider (no tools) plus an Arena-like provider (no tools)."""

    demo = make_provider(
        "pollinations",
        base_url="http://pollinations.test/v1",
        prefix="pollinations",
        models=["openai-fast"],
        default_model="openai-fast",
        auth_mode="none",
        supports_tools=False,
        demo=True,
    )
    arena = make_provider(
        "arena",
        base_url="http://arena.test/v1",
        prefix="arena",
        models=["arena-model"],
        default_model="arena-model",
        auth_mode="none",
        supports_tools=False,
    )
    return ProxyConfig(
        providers=[demo, arena],
        aliases={"auto": ["pollinations/openai-fast", "arena/arena-model"]},
    )


@pytest.mark.asyncio
async def test_tools_are_stripped_and_demo_provider_still_serves(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "pollinations.test":
            body = json_body(request)
            assert "tools" not in body
            assert "tool_choice" not in body
            return completion(model="openai-fast", content="demo answer")
        raise AssertionError("Arena must not be called for a request with tools")

    payload = {
        "model": "auto",
        "messages": [{"role": "user", "content": "hello"}],
        "tools": TOOLS,
        "tool_choice": "auto",
    }
    async with gateway(make_settings(), _demo_tools_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "demo answer"
    assert response.headers["x-freeproxy-provider"] == "pollinations"
    assert calls == ["pollinations.test"]


def _fallback_config() -> ProxyConfig:
    arena = make_provider(
        "arena",
        base_url="http://arena.test/v1",
        prefix="arena",
        models=["arena-model"],
        default_model="arena-model",
        auth_mode="none",
        supports_tools=False,
    )
    qwen = make_provider(
        "qwen",
        base_url="http://qwen.test/api",
        prefix="qwen",
        models=["qwen3.7-max"],
        default_model="qwen3.7-max",
        auth_mode="none",
    )
    return ProxyConfig(
        providers=[arena, qwen],
        aliases={
            "auto": ["arena/arena-model", "qwen/qwen3.7-max"],
            "arena-ai": ["arena/arena-model", "qwen/qwen3.7-max"],
        },
    )


def _verification_config() -> ProxyConfig:
    glm = make_provider(
        "glm",
        base_url="http://glm.test/v1",
        prefix="glm",
        models=["glm-4.7"],
        default_model="glm-4.7",
        api_key="glm-upstream-key",
        verification=True,
    )
    return ProxyConfig(providers=[glm], aliases={"auto": ["glm/glm-4.7"]})


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["model_not_found", "invalid_model"])
async def test_404_model_not_found_falls_back_to_next_target(auth_headers, code):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "arena.test":
            return httpx.Response(
                404,
                json={"error": {"message": "model is gone", "code": code}},
            )
        assert request.url.host == "qwen.test"
        return completion(model="qwen3.7-max", content="fallback")

    payload = {
        "model": "arena-ai",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), _fallback_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "fallback"
    assert response.headers["x-freeproxy-provider"] == "qwen"
    assert response.headers["x-freeproxy-fallback"] == "true"
    assert calls == ["arena.test", "qwen.test"]
    assert app.state.metrics.providers["arena"].errors == 1
    assert app.state.metrics.providers["qwen"].successes == 1


@pytest.mark.asyncio
async def test_invalid_json_200_falls_back_to_next_target(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "arena.test":
            return httpx.Response(
                200,
                content=b"this is not json",
                headers={"content-type": "application/json"},
            )
        assert request.url.host == "qwen.test"
        return completion(model="qwen3.7-max", content="fallback")

    payload = {
        "model": "arena-ai",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), _fallback_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "fallback"
    assert response.headers["x-freeproxy-provider"] == "qwen"
    assert response.headers["x-freeproxy-fallback"] == "true"
    assert calls == ["arena.test", "qwen.test"]
    assert app.state.metrics.providers["arena"].errors == 1
    assert app.state.runtimes["arena"].breaker.status()["consecutive_failures"] == 1
    assert app.state.metrics.providers["qwen"].successes == 1


@pytest.mark.asyncio
async def test_non_object_json_200_falls_back_to_next_target(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "arena.test":
            return httpx.Response(
                200,
                content=b"[1, 2, 3]",
                headers={"content-type": "application/json"},
            )
        assert request.url.host == "qwen.test"
        return completion(model="qwen3.7-max", content="fallback")

    payload = {
        "model": "arena-ai",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), _fallback_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "fallback"
    assert response.headers["x-freeproxy-provider"] == "qwen"
    assert response.headers["x-freeproxy-fallback"] == "true"
    assert calls == ["arena.test", "qwen.test"]
    assert app.state.metrics.providers["arena"].errors == 1
    assert app.state.runtimes["arena"].breaker.status()["consecutive_failures"] == 1
    assert app.state.metrics.providers["qwen"].successes == 1


@pytest.mark.asyncio
async def test_oversized_200_falls_back_to_next_target(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "arena.test":
            return httpx.Response(
                200,
                content=b'{"data":"' + b"x" * 2000 + b'"}',
                headers={"content-type": "application/json"},
            )
        assert request.url.host == "qwen.test"
        return completion(model="qwen3.7-max", content="fallback")

    payload = {
        "model": "arena-ai",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(max_upstream_bytes=1024), _fallback_config(), handler) as (
        app,
        client,
    ):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "fallback"
    assert response.headers["x-freeproxy-provider"] == "qwen"
    assert response.headers["x-freeproxy-fallback"] == "true"
    assert calls == ["arena.test", "qwen.test"]
    assert app.state.metrics.providers["arena"].errors == 1
    assert app.state.runtimes["arena"].breaker.status()["consecutive_failures"] == 1
    assert app.state.metrics.providers["qwen"].successes == 1


@pytest.mark.asyncio
async def test_invalid_json_200_on_every_target_returns_502(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(
            200,
            content=b"this is not json",
            headers={"content-type": "application/json"},
        )

    payload = {
        "model": "arena-ai",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), _fallback_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 502
    error = response.json()["error"]
    assert error["type"] == "upstream_error"
    assert error["code"] == "upstream_error"
    assert error["message"] == "Upstream returned a non-JSON response"
    assert calls == ["arena.test", "qwen.test"]
    # One failed attempt per target, counted once by _forward.
    assert app.state.metrics.providers["arena"].errors == 1
    assert app.state.metrics.providers["qwen"].errors == 1
    assert app.state.runtimes["arena"].breaker.status()["consecutive_failures"] == 1
    assert app.state.runtimes["qwen"].breaker.status()["consecutive_failures"] == 1


@pytest.mark.asyncio
async def test_invalid_json_200_with_captcha_marker_requests_verification(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "glm.test"
        return httpx.Response(
            200,
            content=b"<html><body>Please complete the captcha to continue</body></html>",
            headers={"content-type": "text/html"},
        )

    payload = {
        "model": "auto",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), _verification_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    # The challenge marker wins over the protocol 502: the client is told a
    # human step is needed (glm is non-parkable, so no session is opened).
    assert response.status_code == 503
    error = response.json()["error"]
    assert error["type"] == "verification_required"
    assert error["code"] == "captcha_required"
    assert error["provider"] == "glm"
    assert error["verification"]["status"] == "failed"
    assert response.headers["x-freeproxy-verification-reason"] == "captcha"


@pytest.mark.asyncio
async def test_non_object_json_200_on_every_target_returns_502(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(
            200,
            content=b"[1, 2, 3]",
            headers={"content-type": "application/json"},
        )

    payload = {
        "model": "arena-ai",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), _fallback_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 502
    error = response.json()["error"]
    assert error["type"] == "upstream_error"
    assert error["code"] == "upstream_error"
    assert error["message"] == "Upstream returned an unexpected JSON payload"
    assert calls == ["arena.test", "qwen.test"]
    # One failed attempt per target, counted once by _forward.
    assert app.state.metrics.providers["arena"].errors == 1
    assert app.state.metrics.providers["qwen"].errors == 1
    assert app.state.runtimes["arena"].breaker.status()["consecutive_failures"] == 1
    assert app.state.runtimes["qwen"].breaker.status()["consecutive_failures"] == 1


@pytest.mark.asyncio
async def test_oversized_200_on_every_target_returns_502(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(
            200,
            content=b'{"data":"' + b"x" * 2000 + b'"}',
            headers={"content-type": "application/json"},
        )

    payload = {
        "model": "arena-ai",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(max_upstream_bytes=1024), _fallback_config(), handler) as (
        app,
        client,
    ):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 502
    error = response.json()["error"]
    assert error["type"] == "upstream_error"
    assert error["code"] == "upstream_response_too_large"
    assert error["message"] == "Upstream response exceeds the 1024 byte limit"
    assert calls == ["arena.test", "qwen.test"]
    # One failed attempt per target, counted once by _forward.
    assert app.state.metrics.providers["arena"].errors == 1
    assert app.state.metrics.providers["qwen"].errors == 1
    assert app.state.runtimes["arena"].breaker.status()["consecutive_failures"] == 1
    assert app.state.runtimes["qwen"].breaker.status()["consecutive_failures"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        b'{"choices":[{"message":{"content":"bad"},"finish_reason":"stop","score":NaN}]}',
        b'{"choices":[{"message":{"content":"bad"},"finish_reason":"stop","score":Infinity}]}',
        b'{"choices":[{"message":{"content":"bad"},"finish_reason":"stop","score":1e400}]}',
        b'{"choices":[{"message":{"content":"bad\\ud800"},"finish_reason":"stop"}]}',
    ],
)
async def test_unrenderable_json_200_falls_back_to_next_target(auth_headers, content):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "arena.test":
            return httpx.Response(
                200,
                content=content,
                headers={"content-type": "application/json"},
            )
        assert request.url.host == "qwen.test"
        return completion(model="qwen3.7-max", content="fallback")

    payload = {
        "model": "arena-ai",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), _fallback_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "fallback"
    assert response.headers["x-freeproxy-provider"] == "qwen"
    assert response.headers["x-freeproxy-fallback"] == "true"
    assert calls == ["arena.test", "qwen.test"]
    assert app.state.metrics.providers["arena"].errors == 1
    assert app.state.metrics.providers["arena"].successes == 0
    assert app.state.runtimes["arena"].breaker.status()["consecutive_failures"] == 1
    assert app.state.metrics.providers["qwen"].successes == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        b'{"choices":[{"message":{"content":"bad"},"finish_reason":"stop","score":NaN}]}',
        b'{"choices":[{"message":{"content":"bad"},"finish_reason":"stop","score":Infinity}]}',
        b'{"choices":[{"message":{"content":"bad"},"finish_reason":"stop","score":1e400}]}',
        b'{"choices":[{"message":{"content":"bad\\ud800"},"finish_reason":"stop"}]}',
    ],
)
async def test_unrenderable_json_200_on_every_target_returns_502(auth_headers, content):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(
            200,
            content=content,
            headers={"content-type": "application/json"},
        )

    payload = {
        "model": "arena-ai",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), _fallback_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 502
    error = response.json()["error"]
    assert error["type"] == "upstream_error"
    assert error["code"] == "upstream_error"
    assert error["message"] == "Upstream returned a non-JSON response"
    assert calls == ["arena.test", "qwen.test"]
    for provider in ("arena", "qwen"):
        assert app.state.metrics.providers[provider].errors == 1
        assert app.state.metrics.providers[provider].successes == 0
        assert app.state.runtimes[provider].breaker.status()["consecutive_failures"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [b'{"status":"ok"}', b'{"choices":[]}'])
async def test_missing_completion_200_falls_back_to_next_target(auth_headers, content):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "arena.test":
            return httpx.Response(
                200,
                content=content,
                headers={"content-type": "application/json"},
            )
        assert request.url.host == "qwen.test"
        return completion(model="qwen3.7-max", content="fallback")

    payload = {
        "model": "arena-ai",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), _fallback_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "fallback"
    assert response.headers["x-freeproxy-provider"] == "qwen"
    assert response.headers["x-freeproxy-fallback"] == "true"
    assert calls == ["arena.test", "qwen.test"]
    assert app.state.metrics.providers["arena"].errors == 1
    assert app.state.metrics.providers["arena"].successes == 0
    assert app.state.runtimes["arena"].breaker.status()["consecutive_failures"] == 1
    assert app.state.metrics.providers["qwen"].successes == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [b'{"status":"ok"}', b'{"choices":[]}'])
async def test_missing_completion_200_on_every_target_returns_502(auth_headers, content):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(
            200,
            content=content,
            headers={"content-type": "application/json"},
        )

    payload = {
        "model": "arena-ai",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), _fallback_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 502
    error = response.json()["error"]
    assert error["type"] == "upstream_error"
    assert error["code"] == "upstream_error"
    assert error["message"] == "Upstream returned a response without a completion"
    assert calls == ["arena.test", "qwen.test"]
    for provider in ("arena", "qwen"):
        assert app.state.metrics.providers[provider].errors == 1
        assert app.state.metrics.providers[provider].successes == 0
        assert app.state.runtimes[provider].breaker.status()["consecutive_failures"] == 1


@pytest.mark.asyncio
async def test_valid_200_completion_stays_successful(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        assert request.url.host == "arena.test"
        return completion(model="arena-model", content="valid")

    payload = {
        "model": "arena-ai",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), _fallback_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "valid"
    assert response.headers["x-freeproxy-provider"] == "arena"
    assert response.headers["x-freeproxy-fallback"] == "false"
    assert calls == ["arena.test"]
    assert app.state.metrics.providers["arena"].successes == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        b'{"error":{"message":"bad request","score":NaN}}',
        b'{"error":{"message":"bad request","text":"bad\\ud800"}}',
    ],
)
async def test_4xx_error_body_with_unrenderable_json_returns_generic_error(auth_headers, content):
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "arena.test"
        return httpx.Response(
            400,
            content=content,
            headers={"content-type": "application/json"},
        )

    payload = {
        "model": "arena-ai",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), _fallback_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["message"] == "Upstream rejected the request"
    assert error["type"] == "invalid_request_error"
    assert error["code"] == "upstream_http_400"
    assert error["provider"] == "arena"
    assert response.headers["x-freeproxy-upstream-status"] == "400"


@pytest.mark.asyncio
async def test_404_model_not_found_on_last_target_is_returned(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "arena.test"
        return httpx.Response(
            404,
            json={"error": {"message": "model is gone", "code": "model_not_found"}},
        )

    payload = {
        "model": "arena/arena-model",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), _fallback_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"
    assert response.headers["x-freeproxy-provider"] == "arena"
    assert response.headers["x-freeproxy-fallback"] == "false"
    assert response.headers["x-freeproxy-upstream-status"] == "404"


@pytest.mark.asyncio
async def test_400_invalid_model_does_not_fall_back(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(
            400,
            json={"error": {"message": "model is invalid", "code": "invalid_model"}},
        )

    payload = {
        "model": "arena-ai",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), _fallback_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_model"
    assert response.headers["x-freeproxy-provider"] == "arena"
    assert response.headers["x-freeproxy-fallback"] == "false"
    assert calls == ["arena.test"]


@pytest.mark.asyncio
async def test_non_model_404_does_not_fall_back(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(
            404,
            json={"error": {"message": "route not found", "code": "not_found"}},
        )

    payload = {
        "model": "arena-ai",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), _fallback_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert calls == ["arena.test"]


@pytest.mark.asyncio
async def test_invalid_payload_is_rejected(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call: {request.url}")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            content=json.dumps({"messages": []}).encode(),
            headers={**auth_headers, "Content-Type": "application/json"},
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_request_error"


# ---------------------------------------------------------------------------
# JSON values that parse but cannot be proxied must be 400, never 500
# ---------------------------------------------------------------------------

_HUGE_INT = b"9" * 5000


@pytest.mark.parametrize(
    "body",
    [
        b'{"model":"glm/glm-4.7","messages":[{"role":"user","content":"hi"}],"temperature":NaN}',
        b'{"model":"glm/glm-4.7","messages":[{"role":"user","content":"hi"}],"temperature":Infinity}',
        b'{"model":"glm/glm-4.7","messages":[{"role":"user","content":"hi"}],"temperature":-Infinity}',
        b'{"model":"glm/glm-4.7","messages":[{"role":"user","content":"hi"}],"max_tokens":'
        + _HUGE_INT
        + b"}",
        b'{"model":"glm/glm-4.7","messages":[{"role":"user","content":"\\ud800"}]}',
        b'{"model":"glm/glm-4.7","messages":[{"role":"user","content":"hi"},'
        b'{"role":"tool","tool_call_id":"call_1","content":"\\ud800"}]}',
    ],
    ids=[
        "nan",
        "infinity",
        "negative-infinity",
        "huge-int",
        "lone-surrogate",
        "nested-lone-surrogate",
    ],
)
@pytest.mark.asyncio
async def test_unrepresentable_json_is_rejected_not_500(auth_headers, body):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call: {request.url}")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            content=body,
            headers={**auth_headers, "Content-Type": "application/json"},
        )
        assert response.status_code == 400
        payload = response.json()
        assert payload["error"]["code"] == "invalid_request_error"
        assert "Traceback" not in response.text


@pytest.mark.parametrize(
    "raw",
    [
        b'{"value":NaN}',
        b'{"value":Infinity}',
        b'{"value":-Infinity}',
        b'{"value":' + _HUGE_INT + b"}",
        b'{"value":1e400}',
        b'{"value":"\\ud800"}',
        b'{"value":{"nested":"\\ud800"}}',
        b'{"value":["ok","\\ud800"]}',
    ],
    ids=[
        "nan",
        "infinity",
        "negative-infinity",
        "huge-int",
        "overflowing-float",
        "lone-surrogate",
        "nested-surrogate",
        "surrogate-in-list",
    ],
)
def test_parse_json_object_rejects_unrepresentable_values(raw):
    with pytest.raises(InvalidRequest) as excinfo:
        parse_json_object(raw)
    assert excinfo.value.status_code == 400
    assert excinfo.value.code == "invalid_request_error"


def test_parse_json_object_accepts_unicode_and_large_integers():
    big = int("9" * 4000)
    raw = json.dumps({"text": "Привет 🌍", "big": big, "ratio": 0.5}).encode("utf-8")
    payload = parse_json_object(raw)
    assert payload == {"text": "Привет 🌍", "big": big, "ratio": 0.5}
