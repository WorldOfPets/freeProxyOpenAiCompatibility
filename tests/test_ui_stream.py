"""SSE tests for the UI playground test-chat endpoint."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest

from freeproxy.config import ProxyConfig

from .conftest import gateway, make_config, make_provider, make_settings, sse_response

CSRF_META = re.compile(r'name="csrf-token" content="([^"]+)"')


async def _csrf(client: httpx.AsyncClient) -> str:
    page = await client.get("/ui")
    assert page.status_code == 200
    match = CSRF_META.search(page.text)
    assert match is not None
    return match.group(1)


def parse_events(text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].lstrip())
        if not data_lines:
            continue
        events.append((event, json.loads("\n".join(data_lines))))
    return events


def terminal_events(events: list[tuple[str, dict[str, Any]]]) -> list[str]:
    return [event for event, _data in events if event in {"done", "error"}]


@pytest.mark.asyncio
async def test_test_chat_streams_meta_delta_and_done() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        return sse_response()

    settings = make_settings(
        admin_api_key="",
        api_keys="client-key-sentinel-000000000000",
    )
    async with gateway(settings, make_config(), handler) as (_app, client):
        csrf = await _csrf(client)
        response = await client.post(
            "/ui/api/test-chat",
            json={"model": "auto", "prompt": "Привет", "max_tokens": 7},
            headers={"X-CSRF-Token": csrf},
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-accel-buffering"] == "no"
    assert "client-key-sentinel-000000000000" not in response.text

    events = parse_events(response.text)
    assert [name for name, _data in events] == ["meta", "delta", "delta", "done"]
    assert terminal_events(events) == ["done"]
    meta = events[0][1]
    assert meta["provider"] == "glm"
    assert meta["model"] == "glm-4.7"
    assert meta["max_tokens"] == 7
    assert isinstance(meta["request_id"], str) and meta["request_id"]
    assert "".join(data["content"] for name, data in events if name == "delta") == "Hello"
    assert events[-1][1] == {"finish_reason": "stop"}


@pytest.mark.asyncio
async def test_test_chat_routes_yandex_model() -> None:
    seen: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        seen.update(json.loads(request.content))
        return sse_response()

    base = make_config()
    yandex = make_provider(
        "yandex",
        base_url="https://yandex.test/v1",
        prefix="yandex",
        models=["yandexgpt-5.1"],
        default_model="yandexgpt-5.1",
        api_key="test-yandex-key",
        auth_mode="api-key",
        folder_id="folder-1",
        model_template="gpt://{folder}/{model}",
        discover_models=False,
        rewrite_response_model=True,
        health_url="https://yandex.test/v1/models",
    )
    config = ProxyConfig(providers=[*base.providers, yandex], aliases=base.aliases)

    async with gateway(make_settings(admin_api_key=""), config, handler) as (_app, client):
        csrf = await _csrf(client)
        response = await client.post(
            "/ui/api/test-chat",
            json={"model": "yandex/yandexgpt-5.1", "prompt": "hi"},
            headers={"X-CSRF-Token": csrf},
        )

    events = parse_events(response.text)
    meta = events[0][1]
    assert meta["provider"] == "yandex"
    assert meta["model"] == "yandexgpt-5.1"
    assert seen["model"] == "gpt://folder-1/yandexgpt-5.1"
    assert "client-key" not in response.text


@pytest.mark.asyncio
async def test_test_chat_reasoning_and_usage() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        chunks = [
            b'data: {"choices":[{"delta":{"reasoning_content":"think"}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"answer"},"finish_reason":"stop"}],'
            b'"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}\n\n',
            b"data: [DONE]\n\n",
        ]
        return httpx.Response(
            200,
            content=b"".join(chunks),
            headers={"content-type": "text/event-stream"},
        )

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        csrf = await _csrf(client)
        response = await client.post(
            "/ui/api/test-chat",
            json={"model": "auto", "prompt": "hi"},
            headers={"X-CSRF-Token": csrf},
        )

    events = parse_events(response.text)
    names = [name for name, _data in events]
    assert names == ["meta", "reasoning", "delta", "usage", "done"]
    assert events[1][1] == {"content": "think"}
    assert events[2][1] == {"content": "answer"}
    assert events[3][1]["total_tokens"] == 5
    assert terminal_events(events) == ["done"]


@pytest.mark.asyncio
async def test_test_chat_upstream_error_is_sanitized() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(
            429,
            json={
                "error": {"message": "upstream says token=leak-me", "code": "rate_limit_exceeded"}
            },
        )

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        csrf = await _csrf(client)
        response = await client.post(
            "/ui/api/test-chat",
            json={"model": "auto", "prompt": "hi"},
            headers={"X-CSRF-Token": csrf},
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = parse_events(response.text)
    assert terminal_events(events) == ["error"]
    error = events[-1][1]
    assert error["code"] == "rate_limit_exceeded"
    assert "leak-me" not in response.text
    assert "429" in error["message"]


@pytest.mark.asyncio
async def test_test_chat_empty_sse_stream_reports_error() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(
            200,
            content=b"",
            headers={"content-type": "text/event-stream"},
        )

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        csrf = await _csrf(client)
        response = await client.post(
            "/ui/api/test-chat",
            json={"model": "auto", "prompt": "hi"},
            headers={"X-CSRF-Token": csrf},
        )

    events = parse_events(response.text)
    assert [name for name, _data in events] == ["meta", "error"]
    assert events[-1][1]["code"] == "upstream_stream_empty"
    assert terminal_events(events) == ["error"]


@pytest.mark.asyncio
async def test_test_chat_validates_model_prompt_and_tokens() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        csrf = await _csrf(client)
        bad_model = await client.post(
            "/ui/api/test-chat",
            json={"model": "not-a-model", "prompt": "hi"},
            headers={"X-CSRF-Token": csrf},
        )
        assert bad_model.status_code == 400
        assert bad_model.json()["error"]["code"] == "invalid_model"

        empty = await client.post(
            "/ui/api/test-chat",
            json={"model": "auto", "prompt": "   "},
            headers={"X-CSRF-Token": csrf},
        )
        assert empty.status_code == 422
        assert empty.json()["error"]["code"] == "invalid_prompt"

        too_long = await client.post(
            "/ui/api/test-chat",
            json={"model": "auto", "prompt": "x" * 32_001},
            headers={"X-CSRF-Token": csrf},
        )
        assert too_long.status_code == 422
        assert too_long.json()["error"]["code"] == "prompt_too_long"

        too_many = await client.post(
            "/ui/api/test-chat",
            json={"model": "auto", "prompt": "hi", "max_tokens": 1025},
            headers={"X-CSRF-Token": csrf},
        )
        assert too_many.status_code == 422
        assert too_many.json()["error"]["code"] == "invalid_max_tokens"


@pytest.mark.asyncio
async def test_test_chat_requires_csrf() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        await _csrf(client)
        response = await client.post(
            "/ui/api/test-chat",
            json={"model": "auto", "prompt": "hi"},
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "csrf_failed"


@pytest.mark.asyncio
async def test_omitted_max_tokens_uses_low_cap_default() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        return sse_response()

    settings = make_settings(
        admin_api_key="",
        max_output_tokens=100,
        default_max_tokens=100,
    )
    async with gateway(settings, make_config(), handler) as (_app, client):
        csrf = await _csrf(client)
        response = await client.post(
            "/ui/api/test-chat",
            json={"model": "auto", "prompt": "hi"},
            headers={"X-CSRF-Token": csrf},
        )
        assert response.status_code == 200
        meta = parse_events(response.text)[0][1]
        assert meta["max_tokens"] == 100

        too_many = await client.post(
            "/ui/api/test-chat",
            json={"model": "auto", "prompt": "hi", "max_tokens": 256},
            headers={"X-CSRF-Token": csrf},
        )
        assert too_many.status_code == 422
        assert too_many.json()["error"]["code"] == "invalid_max_tokens"


@pytest.mark.asyncio
async def test_test_chat_rejects_boolean_max_tokens() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        csrf = await _csrf(client)
        response = await client.post(
            "/ui/api/test-chat",
            json={"model": "auto", "prompt": "hi", "max_tokens": True},
            headers={"X-CSRF-Token": csrf},
        )

    # Pydantic's lax mode would coerce ``true`` to 1; the public gateway rejects
    # a boolean max_tokens, so the UI must reject it too.
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.asyncio
async def test_test_chat_still_accepts_numeric_string_max_tokens() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        return sse_response()

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        csrf = await _csrf(client)
        response = await client.post(
            "/ui/api/test-chat",
            json={"model": "auto", "prompt": "hi", "max_tokens": "5"},
            headers={"X-CSRF-Token": csrf},
        )

    assert response.status_code == 200
    assert parse_events(response.text)[0][1]["max_tokens"] == 5
