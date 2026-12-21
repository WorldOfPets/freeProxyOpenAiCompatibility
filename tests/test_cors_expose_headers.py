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


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/responses"])
@pytest.mark.asyncio
async def test_cors_preflight_allows_stateless_header(path: str) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(cors_origins="https://app.example")
    async with gateway(settings, make_config(), handler) as (_app, client):
        response = await client.options(
            path,
            headers={
                "Origin": "https://app.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "X-FreeProxy-Stateless",
            },
        )

    assert response.status_code == 200
    allowed = response.headers["access-control-allow-headers"].lower()
    assert "x-freeproxy-stateless" in allowed


@pytest.mark.asyncio
async def test_cors_is_not_applied_to_admin_or_ui_paths(auth_headers) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        raise AssertionError("no upstream call expected")

    settings = make_settings(
        cors_origins="http://other.test",
        admin_api_key="admin-key-0123456789abcdef",
    )
    origin = {"Origin": "http://other.test"}
    async with gateway(settings, make_config(), handler) as (_app, client):
        v1 = await client.get("/v1/models", headers={**auth_headers, **origin})
        assert v1.status_code == 200
        assert v1.headers["access-control-allow-origin"] == "http://other.test"

        admin = await client.get(
            "/admin/status",
            headers={**origin, "X-Admin-Key": settings.admin_key},
        )
        assert admin.status_code == 200
        assert "access-control-allow-origin" not in admin.headers

        ui = await client.get("/ui", headers=origin)
        assert ui.status_code == 200
        assert "access-control-allow-origin" not in ui.headers

        ui_api = await client.get("/ui/api/overview", headers=origin)
        assert "access-control-allow-origin" not in ui_api.headers

        for path in ("/admin/status", "/ui", "/ui/api/overview"):
            preflight = await client.options(
                path,
                headers={
                    **origin,
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert "access-control-allow-origin" not in preflight.headers
            assert "access-control-allow-methods" not in preflight.headers


@pytest.mark.asyncio
async def test_cors_is_not_applied_to_keyless_admin() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(cors_origins="http://other.test", admin_api_key="")
    async with gateway(settings, make_config(), handler) as (_app, client):
        response = await client.get(
            "/admin/status",
            headers={"Origin": "http://other.test"},
        )
        assert response.status_code == 403
        assert "access-control-allow-origin" not in response.headers

        allowed = await client.get("/admin/status")
        assert allowed.status_code == 200
        assert "access-control-allow-origin" not in allowed.headers
