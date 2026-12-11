"""CORS exposure for gateway-internal response headers."""

from __future__ import annotations

import httpx
import pytest

from .conftest import gateway, make_config, make_settings

SSE_BODY = (
    b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\n\n"
)


@pytest.mark.asyncio
async def test_chat_reused_header_is_exposed_to_allowed_origin(auth_headers) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(
            200,
            content=SSE_BODY,
            headers={"content-type": "text/event-stream"},
        )

    settings = make_settings(cors_origins="https://app.example")
    async with gateway(settings, make_config(), handler) as (_app, client):
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "messages": [{"role": "user", "content": "hello cors"}],
                "stream": True,
            },
            headers={**auth_headers, "Origin": "https://app.example"},
        )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://app.example"
    exposed = response.headers["access-control-expose-headers"]
    assert "X-FreeProxy-Chat-Reused" in exposed
