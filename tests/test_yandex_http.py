from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from freeproxy.config import ProxyConfig, load_proxy_config
from freeproxy.providers.http import build_auth_headers

from .conftest import (
    completion,
    gateway,
    json_body,
    make_provider,
    make_settings,
)

YANDEX_MODELS = [
    "yandexgpt-5.1",
    "yandexgpt-5-pro",
    "aliceai-llm",
    "aliceai-llm-flash",
]
FOLDER_ID = "folder-1"
UPSTREAM_MODEL = "gpt://folder-1/yandexgpt-5.1"


def yandex_provider(**overrides):
    values = {
        "base_url": "https://yandex.test/v1",
        "prefix": "yandex",
        "models": YANDEX_MODELS,
        "default_model": "yandexgpt-5.1",
        "api_key": "test-yandex-key",
        "auth_mode": "api-key",
        "folder_id": FOLDER_ID,
        "model_template": "gpt://{folder}/{model}",
        "health_url": "https://yandex.test/v1/models",
        "max_tokens_field": "max_completion_tokens",
        "discover_models": False,
        "supports_vision": False,
        "rewrite_response_model": True,
        "extra_headers": {
            "OpenAI-Project": FOLDER_ID,
            "x-project": FOLDER_ID,
        },
    }
    values.update(overrides)
    return make_provider("yandex", **values)


def yandex_config(*, providers=None, aliases=None) -> ProxyConfig:
    return ProxyConfig(
        providers=providers or [yandex_provider()],
        aliases=aliases or {"auto": ["yandex/yandexgpt-5.1"]},
    )


def assert_yandex_upstream(request: httpx.Request, model: str = "yandexgpt-5.1") -> None:
    assert request.url.host == "yandex.test"
    assert request.url.path == "/v1/chat/completions"
    assert request.headers["authorization"] == "Api-Key test-yandex-key"
    assert request.headers["authorization"] != "Bearer test-key-0123456789abcdef"
    assert "x-api-key" not in request.headers
    assert request.headers["openai-project"] == FOLDER_ID
    assert request.headers["x-project"] == FOLDER_ID
    assert json_body(request)["model"] == f"gpt://{FOLDER_ID}/{model}"


@pytest.mark.asyncio
async def test_yandex_uses_api_key_auth_project_headers_and_model_uri(auth_headers):
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert_yandex_upstream(request)
        return completion(model=UPSTREAM_MODEL, content="hello from yandex")

    payload = {
        "model": "yandex/yandexgpt-5.1",
        "messages": [{"role": "user", "content": "hi"}],
    }
    async with gateway(make_settings(), yandex_config(), handler) as (app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
        status = app.state.runtimes["yandex"].status()

    assert response.status_code == 200
    assert response.headers["x-freeproxy-provider"] == "yandex"
    assert response.headers["x-freeproxy-model"] == "yandexgpt-5.1"
    assert response.json()["model"] == "yandexgpt-5.1"
    assert FOLDER_ID not in response.text
    assert len(seen) == 1
    assert status["max_tokens_field"] == "max_completion_tokens"
    assert status["supports_vision"] is False
    assert status["discover_models"] is False
    assert status["rewrite_response_model"] is True
    assert "folder_id" not in status
    assert "extra_headers" not in status
    assert FOLDER_ID not in json.dumps(status)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({}, 4096),
        ({"max_tokens": 128}, 128),
        ({"max_completion_tokens": 77}, 77),
        ({"max_tokens": 128, "max_completion_tokens": 77}, 77),
    ],
)
async def test_yandex_uses_max_completion_tokens(auth_headers, extra, expected):
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json_body(request)
        assert body["max_completion_tokens"] == expected
        assert "max_tokens" not in body
        return completion(model=UPSTREAM_MODEL)

    payload = {
        "model": "yandex/yandexgpt-5.1",
        "messages": [{"role": "user", "content": "hi"}],
        **extra,
    }
    async with gateway(make_settings(), yandex_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_yandex_json_response_model_is_rewritten(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        response = completion(model=UPSTREAM_MODEL, content=f"requested {UPSTREAM_MODEL}")
        payload = response.json()
        payload["root"] = UPSTREAM_MODEL
        return httpx.Response(200, json=payload)

    payload = {
        "model": "yandex/yandexgpt-5.1",
        "messages": [{"role": "user", "content": "hi"}],
    }
    async with gateway(make_settings(), yandex_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    body = response.json()
    assert body["model"] == "yandexgpt-5.1"
    assert body["root"] == "yandexgpt-5.1"
    assert body["choices"][0]["message"]["content"] == "requested yandexgpt-5.1"
    assert "gpt://" not in response.text
    assert FOLDER_ID not in response.text


class ChunkedSSE(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


@pytest.mark.asyncio
async def test_yandex_sse_model_is_rewritten_across_chunks(auth_headers):
    chunks = [
        b'data: {"id":"chatcmpl-1","model":"gpt://folder-1/yandex',
        b'gpt-5.1","choices":[{"index":0,"delta":{"content":"Hel"}}]}\n\n',
        b'data: {"id":"chatcmpl-1","model":"gpt://folder-1/yandexgpt-5.1",'
        b'"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
        b"data: [DONE]\n\n",
    ]

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=ChunkedSSE(chunks),
            headers={"content-type": "text/event-stream; charset=utf-8"},
        )

    payload = {
        "model": "yandex/yandexgpt-5.1",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }
    async with gateway(make_settings(), yandex_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert response.headers["x-freeproxy-model"] == "yandexgpt-5.1"
    assert "gpt://" not in response.text
    assert FOLDER_ID not in response.text
    assert "[DONE]" in response.text
    data_lines = [
        line.removeprefix("data: ")
        for line in response.text.splitlines()
        if line.startswith("data: ") and "[DONE]" not in line
    ]
    assert len(data_lines) == 2
    for line in data_lines:
        parsed = json.loads(line)
        assert parsed["model"] == "yandexgpt-5.1"


@pytest.mark.asyncio
async def test_yandex_sse_error_event_and_done_are_preserved(auth_headers):
    chunks = [
        b'event: error\ndata: {"error":{"message":"gpt://folder-1/yandexgpt-5.1 failed",'
        b'"code":"upstream_error"}}\n\n',
        b"data: [DONE]\n\n",
    ]

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=ChunkedSSE(chunks),
            headers={"content-type": "text/event-stream; charset=utf-8"},
        )

    payload = {
        "model": "yandex/yandexgpt-5.1",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }
    async with gateway(make_settings(), yandex_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert "event: error" in response.text
    assert "[DONE]" in response.text
    assert "gpt://" not in response.text
    assert FOLDER_ID not in response.text


@pytest.mark.asyncio
async def test_yandex_tools_and_tool_calls_pass_through(auth_headers):
    tool_calls = [
        {
            "id": "call-1",
            "type": "function",
            "function": {"name": "get_weather", "arguments": '{"city":"Moscow"}'},
        }
    ]

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json_body(request)
        assert body["tools"][0]["function"]["name"] == "get_weather"
        assert body["messages"][1]["role"] == "tool"
        assert_yandex_upstream(request)
        response = completion(model=UPSTREAM_MODEL)
        payload = response.json()
        payload["choices"][0]["message"]["tool_calls"] = tool_calls
        payload["choices"][0]["finish_reason"] = "tool_calls"
        return httpx.Response(200, json=payload)

    payload = {
        "model": "yandex/yandexgpt-5.1",
        "messages": [
            {"role": "user", "content": "weather?"},
            {"role": "tool", "tool_call_id": "call-1", "content": "sunny"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Weather lookup",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
    }
    async with gateway(make_settings(), yandex_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["tool_calls"] == tool_calls


@pytest.mark.asyncio
async def test_yandex_400_openai_error_body_is_rewritten(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": f"model {UPSTREAM_MODEL} is invalid",
                    "type": "invalid_request_error",
                    "code": "bad_request",
                }
            },
        )

    payload = {
        "model": "yandex/yandexgpt-5.1",
        "messages": [{"role": "user", "content": "hi"}],
    }
    async with gateway(make_settings(), yandex_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "bad_request"
    assert "yandexgpt-5.1" in error["message"]
    assert "gpt://" not in response.text
    assert FOLDER_ID not in response.text


@pytest.mark.asyncio
async def test_yandex_400_flat_error_body_is_wrapped_without_folder(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"message": f"{UPSTREAM_MODEL} is not allowed", "type": "bad_request"},
        )

    payload = {
        "model": "yandex/yandexgpt-5.1",
        "messages": [{"role": "user", "content": "hi"}],
    }
    async with gateway(make_settings(), yandex_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "upstream_http_400"
    assert "yandexgpt-5.1" in error["message"]
    assert "gpt://" not in response.text
    assert FOLDER_ID not in response.text


@pytest.mark.asyncio
async def test_yandex_429_preserves_retry_after(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        assert "retry-after" not in request.headers
        return httpx.Response(
            429,
            json={"error": {"message": "slow down"}},
            headers={"Retry-After": "7"},
        )

    payload = {
        "model": "yandex/yandexgpt-5.1",
        "messages": [{"role": "user", "content": "hi"}],
    }
    async with gateway(make_settings(), yandex_config(), handler) as (app, client):
        response = await client.post(
            "/v1/chat/completions",
            json=payload,
            headers={**auth_headers, "Retry-After": "1"},
        )

    # The client header is not forwarded; the upstream value wins.
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "7"
    assert response.json()["error"]["code"] == "rate_limit_exceeded"
    assert app.state.runtimes["yandex"].breaker.status()["open"] is True


@pytest.mark.asyncio
async def test_yandex_401_falls_back_before_first_byte(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "yandex.test":
            return httpx.Response(401, json={"error": {"message": "bad key"}})
        assert request.url.host == "glm.test"
        return completion(model="glm-4.7", content="fallback")

    providers = [
        yandex_provider(),
        make_provider(
            "glm",
            base_url="http://glm.test/v1",
            prefix="glm",
            models=["glm-4.7"],
            default_model="glm-4.7",
            api_key="glm-upstream-key",
        ),
    ]
    config = yandex_config(
        providers=providers,
        aliases={"auto": ["yandex/yandexgpt-5.1", "glm/glm-4.7"]},
    )
    payload = {
        "model": "auto",
        "messages": [{"role": "user", "content": "hi"}],
    }
    async with gateway(make_settings(), config, handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert response.headers["x-freeproxy-provider"] == "glm"
    assert response.headers["x-freeproxy-fallback"] == "true"
    assert calls == ["yandex.test", "glm.test"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403])
async def test_yandex_auth_errors_become_provider_unavailable(auth_headers, status_code):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": {"message": "denied"}})

    payload = {
        "model": "yandex/yandexgpt-5.1",
        "messages": [{"role": "user", "content": "hi"}],
    }
    async with gateway(make_settings(), yandex_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "provider_unavailable"


@pytest.mark.asyncio
async def test_yandex_5xx_trips_the_breaker(auth_headers):
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500, text="exploded")

    payload = {
        "model": "yandex/yandexgpt-5.1",
        "messages": [{"role": "user", "content": "hi"}],
    }
    async with gateway(make_settings(), yandex_config(), handler) as (_app, client):
        for _ in range(3):
            response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)
            assert response.status_code == 503
        fourth = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert fourth.status_code == 503
    assert calls == 3


@pytest.mark.asyncio
async def test_yandex_discovery_is_disabled_and_models_are_public(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        raise AssertionError(f"unexpected upstream call: {request.url}")

    async with gateway(
        make_settings(),
        yandex_config(),
        handler,
        start_discovery=True,
    ) as (_app, client):
        await asyncio.sleep(0.05)
        response = await client.get("/v1/models", headers=auth_headers)

    assert calls == []
    assert response.status_code == 200
    data = response.json()["data"]
    yandex_models = [item["id"] for item in data if item["id"].startswith("yandex/")]
    assert yandex_models == [f"yandex/{model}" for model in sorted(YANDEX_MODELS)]
    assert all("gpt://" not in item["id"] for item in data)
    assert FOLDER_ID not in response.text


@pytest.mark.asyncio
async def test_yandex_is_skipped_for_vision_and_glm_serves(auth_headers):
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        assert request.url.host == "glm.test"
        return completion(model="glm-4.7", content="vision fallback")

    providers = [
        yandex_provider(),
        make_provider(
            "glm",
            base_url="http://glm.test/v1",
            prefix="glm",
            models=["glm-4.7"],
            default_model="glm-4.7",
            api_key="glm-upstream-key",
        ),
    ]
    config = yandex_config(
        providers=providers,
        aliases={"auto": ["yandex/yandexgpt-5.1", "glm/glm-4.7"]},
    )
    payload = {
        "model": "auto",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "what is this?"},
                    {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}},
                ],
            }
        ],
    }
    async with gateway(make_settings(), config, handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert response.headers["x-freeproxy-provider"] == "glm"
    assert calls == ["glm.test"]


@pytest.mark.asyncio
async def test_yandex_explicit_vision_request_is_rejected(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call: {request.url}")

    payload = {
        "model": "yandex/yandexgpt-5.1",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "input_image", "image_url": "https://example.test/a.png"},
                ],
            }
        ],
    }
    async with gateway(make_settings(), yandex_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unsupported_image_input"


@pytest.mark.asyncio
async def test_yandex_text_request_still_works(auth_headers):
    async def handler(request: httpx.Request) -> httpx.Response:
        assert_yandex_upstream(request)
        return completion(model=UPSTREAM_MODEL, content="text ok")

    payload = {
        "model": "yandex/yandexgpt-5.1",
        "messages": [{"role": "user", "content": "hello"}],
    }
    async with gateway(make_settings(), yandex_config(), handler) as (_app, client):
        response = await client.post("/v1/chat/completions", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "text ok"


@pytest.mark.asyncio
async def test_yandex_readyz_probes_models_with_auth_and_project_headers(auth_headers):
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.method == "GET"
        assert request.url.path == "/v1/models"
        assert request.headers["authorization"] == "Api-Key test-yandex-key"
        assert request.headers["openai-project"] == FOLDER_ID
        assert request.headers["x-project"] == FOLDER_ID
        return httpx.Response(
            200,
            json={"data": [{"id": UPSTREAM_MODEL}]},
        )

    async with gateway(make_settings(), yandex_config(), handler) as (_app, client):
        response = await client.get("/readyz")

    assert response.status_code == 200
    assert response.json()["providers"]["yandex"]["ok"] is True
    assert len(seen) == 1
    assert FOLDER_ID not in response.text


def test_build_auth_headers_supports_api_key_scheme():
    provider = yandex_provider()
    assert build_auth_headers(provider) == {"Authorization": "Api-Key test-yandex-key"}
    assert build_auth_headers(yandex_provider(api_key="", auth_required=False)) == {}


def test_yandex_is_not_part_of_shipped_aliases():
    config = load_proxy_config("config/providers.json", env={})
    assert all("yandex" not in targets for targets in config.aliases.values())
