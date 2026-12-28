"""Operator gateway pause switch and static font MIME tests."""

from __future__ import annotations

import json
import logging
import re
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.responses import JSONResponse

from freeproxy.middleware import GatewayPauseMiddleware, RequestContextMiddleware

from .conftest import gateway, make_config, make_settings

ADMIN_KEY = "admin-key-0123456789abcdef"
CLIENT_KEY = "test-key-0123456789abcdef"
CSRF_META = re.compile(r'name="csrf-token" content="([^"]+)"')
CSRF_INPUT = re.compile(r'name="csrf_token" value="([^"]+)"')

PAUSED_ERROR = {
    "error": {
        "message": "Gateway is paused by the operator",
        "type": "service_unavailable_error",
        "code": "gateway_paused",
        "param": None,
    }
}


def _meta_csrf(html: str) -> str:
    match = CSRF_META.search(html)
    assert match is not None
    return match.group(1)


def _input_csrf(html: str) -> str:
    match = CSRF_INPUT.search(html)
    assert match is not None
    return match.group(1)


async def _login(client: httpx.AsyncClient) -> str:
    page = await client.get("/ui")
    assert page.status_code == 200
    response = await client.post(
        "/ui/login",
        data={"admin_key": ADMIN_KEY, "csrf_token": _input_csrf(page.text)},
    )
    assert response.status_code == 303
    dashboard = await client.get("/ui")
    assert dashboard.status_code == 200
    return _meta_csrf(dashboard.text)


async def _pause(client: httpx.AsyncClient, csrf: str, paused: bool = True) -> Any:
    return await client.post(
        "/ui/api/gateway-pause",
        json={"paused": paused},
        headers={"X-CSRF-Token": csrf},
    )


async def _no_upstream(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected upstream call: {request.url}")


async def _empty_receive() -> dict[str, Any]:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _run_middleware(middleware: GatewayPauseMiddleware, scope: dict[str, Any]) -> int:
    messages: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    await middleware(scope, _empty_receive, send)
    return next(m["status"] for m in messages if m["type"] == "http.response.start")


@pytest.mark.asyncio
async def test_gateway_is_unpaused_by_default(auth_headers: dict[str, str]) -> None:
    async with gateway(make_settings(), make_config(), _no_upstream) as (_app, client):
        models = await client.get("/v1/models", headers=auth_headers)
        assert models.status_code == 200
        health = await client.get("/health")
        assert health.json()["paused"] is False


@pytest.mark.asyncio
async def test_pause_blocks_v1_but_keeps_ui_and_health(
    auth_headers: dict[str, str],
) -> None:
    async with gateway(make_settings(), make_config(), _no_upstream) as (app, client):
        csrf = await _login(client)

        paused = await _pause(client, csrf)
        assert paused.status_code == 200
        assert paused.json() == {"paused": True}
        assert app.state.gateway_paused is True

        blocked = await client.get("/v1/models", headers=auth_headers)
        assert blocked.status_code == 503
        assert blocked.headers["retry-after"] == "30"
        assert blocked.headers["cache-control"] == "no-store"
        assert blocked.json() == PAUSED_ERROR

        overview = await client.get("/ui/api/overview")
        assert overview.status_code == 200
        assert overview.json()["gateway_paused"] is True

        dashboard = await client.get("/ui")
        assert dashboard.status_code == 200
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json()["paused"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/models"),
        ("GET", "/v1/"),
        ("GET", "/models"),
        ("POST", "/chat/completions"),
        ("POST", "/responses"),
    ],
)
async def test_paused_blocks_every_client_alias(method: str, path: str) -> None:
    async with gateway(make_settings(), make_config(), _no_upstream) as (_app, client):
        csrf = await _login(client)
        await _pause(client, csrf)
        kwargs: dict[str, Any] = {}
        if method == "POST":
            kwargs["json"] = {
                "model": "glm/glm-4.7",
                "messages": [{"role": "user", "content": "hi"}],
            }
        response = await client.request(method, path, **kwargs)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "gateway_paused"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v10", "/v1alpha"])
async def test_similar_prefixes_are_not_paused(path: str) -> None:
    async with gateway(make_settings(), make_config(), _no_upstream) as (_app, client):
        csrf = await _login(client)
        await _pause(client, csrf)
        response = await client.get(path)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


@pytest.mark.asyncio
async def test_paused_chat_completions_with_body_makes_no_upstream_call(
    auth_headers: dict[str, str],
) -> None:
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"status": "ok"})

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        csrf = await _login(client)
        await _pause(client, csrf)
        blocked = await client.post(
            "/v1/chat/completions",
            headers=auth_headers,
            json={
                "model": "glm/glm-4.7",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )

    assert blocked.status_code == 503
    assert blocked.json() == PAUSED_ERROR
    assert calls == []


@pytest.mark.asyncio
async def test_readyz_running_reports_exact_keys_without_cache_control() -> None:
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(200, json={"status": "ok", "healthy": True})

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        ready = await client.get("/readyz")

    assert ready.status_code == 200
    assert "cache-control" not in ready.headers
    assert ready.json() == {
        "status": "ready",
        "rate_limit_profile": "balanced",
        "providers": {
            "glm": {"ok": True},
            "qwen": {"ok": True},
            "deepseek": {"ok": True},
        },
    }
    assert sorted(calls) == ["deepseek.test", "glm.test", "qwen.test"]


@pytest.mark.asyncio
async def test_readyz_reports_paused_without_probing_upstreams() -> None:
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"status": "ok"})

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        csrf = await _login(client)
        await _pause(client, csrf)
        ready = await client.get("/readyz")
        health = await client.get("/health")

    assert ready.status_code == 503
    body = ready.json()
    assert ready.headers["cache-control"] == "no-store"
    assert body["status"] == "paused"
    assert body["paused"] is True
    assert body["rate_limit_profile"]
    assert health.status_code == 200
    assert health.json()["paused"] is True
    assert calls == []


@pytest.mark.asyncio
async def test_paused_v1_keeps_request_context_and_access_log(
    auth_headers: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with gateway(make_settings(log_level="INFO"), make_config(), _no_upstream) as (
        app,
        client,
    ):
        order = [middleware.cls for middleware in app.user_middleware]
        assert order.index(RequestContextMiddleware) < order.index(GatewayPauseMiddleware)
        root = logging.getLogger()
        caplog.handler.setLevel(logging.INFO)
        root.addHandler(caplog.handler)
        caplog.set_level(logging.INFO, logger="freeproxy.request")
        try:
            csrf = await _login(client)
            await _pause(client, csrf)
            blocked = await client.get("/v1/models", headers=auth_headers)
        finally:
            root.removeHandler(caplog.handler)

    assert blocked.status_code == 503
    assert blocked.headers["retry-after"] == "30"
    assert blocked.headers["cache-control"] == "no-store"
    assert blocked.headers["x-request-id"]
    assert blocked.headers["x-content-type-options"] == "nosniff"
    assert blocked.json() == PAUSED_ERROR

    access = [
        record
        for record in caplog.records
        if record.name == "freeproxy.request"
        and record.getMessage() == "request"
        and getattr(record, "path", None) == "/v1/models"
        and getattr(record, "status_code", None) == 503
    ]
    assert access, "expected one access-log record for the paused request"
    assert access[0].request_id == blocked.headers["x-request-id"]


@pytest.mark.asyncio
async def test_unpause_restores_v1(auth_headers: dict[str, str]) -> None:
    async with gateway(make_settings(), make_config(), _no_upstream) as (app, client):
        csrf = await _login(client)
        await _pause(client, csrf)
        assert (await client.get("/v1/models", headers=auth_headers)).status_code == 503

        resumed = await _pause(client, csrf, paused=False)
        assert resumed.status_code == 200
        assert resumed.json() == {"paused": False}
        assert app.state.gateway_paused is False

        models = await client.get("/v1/models", headers=auth_headers)
        assert models.status_code == 200
        health = await client.get("/health")
        assert health.json()["paused"] is False


@pytest.mark.asyncio
async def test_pause_requires_csrf_valid_body_and_authentication() -> None:
    async with gateway(make_settings(), make_config(), _no_upstream) as (_app, client):
        # A pre-auth session exists, but the switch still needs a real login.
        await client.get("/ui")
        unauthenticated = await client.post(
            "/ui/api/gateway-pause",
            json={"paused": True},
            headers={"X-CSRF-Token": "bogus"},
        )
        assert unauthenticated.status_code == 401
        assert unauthenticated.json()["error"]["code"] == "not_authenticated"

        csrf = await _login(client)
        missing_csrf = await client.post("/ui/api/gateway-pause", json={"paused": True})
        assert missing_csrf.status_code == 403
        assert missing_csrf.json()["error"]["code"] == "csrf_failed"

        bogus_csrf = await client.post(
            "/ui/api/gateway-pause",
            json={"paused": True},
            headers={"X-CSRF-Token": "bogus"},
        )
        assert bogus_csrf.status_code == 403
        assert bogus_csrf.json()["error"]["code"] == "csrf_failed"

        invalid = await client.post(
            "/ui/api/gateway-pause",
            json={"unexpected": True},
            headers={"X-CSRF-Token": csrf},
        )
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "validation_error"

        for bad in ({"paused": "yes"}, {"paused": 1}):
            response = await client.post(
                "/ui/api/gateway-pause",
                json=bad,
                headers={"X-CSRF-Token": csrf},
            )
            assert response.status_code == 422, bad
            assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.asyncio
async def test_loopback_mode_can_toggle_pause_with_session_csrf() -> None:
    async with gateway(make_settings(admin_api_key=""), make_config(), _no_upstream) as (
        app,
        client,
    ):
        page = await client.get("/ui")
        assert page.status_code == 200
        csrf = _meta_csrf(page.text)

        paused = await _pause(client, csrf)
        assert paused.status_code == 200
        assert paused.json() == {"paused": True}
        assert app.state.gateway_paused is True
        assert (await client.get("/v1/models")).status_code == 503

        resumed = await _pause(client, csrf, paused=False)
        assert resumed.status_code == 200
        assert resumed.json() == {"paused": False}


@pytest.mark.asyncio
async def test_pause_matches_paths_under_root_path_and_tolerates_missing_state() -> None:
    seen: list[str] = []

    async def inner(scope: dict[str, Any], receive: Any, send: Any) -> None:
        seen.append(scope["path"])
        await JSONResponse({"ok": True})(scope, receive, send)

    middleware = GatewayPauseMiddleware(inner)
    app = SimpleNamespace(state=SimpleNamespace(gateway_paused=True))

    assert (
        await _run_middleware(
            middleware,
            {"type": "http", "path": "/gw/v1/models", "root_path": "/gw", "app": app},
        )
        == 503
    )
    assert (
        await _run_middleware(
            middleware,
            {"type": "http", "path": "/gw/models", "root_path": "/gw", "app": app},
        )
        == 503
    )

    seen.clear()
    assert (
        await _run_middleware(
            middleware,
            {"type": "http", "path": "/gw/v10", "root_path": "/gw", "app": app},
        )
        == 200
    )
    assert seen == ["/gw/v10"]

    # A scope without an app or app.state must pass through instead of raising.
    assert await _run_middleware(middleware, {"type": "http", "path": "/v1/models"}) == 200
    assert (
        await _run_middleware(
            middleware,
            {"type": "http", "path": "/v1/models", "app": SimpleNamespace()},
        )
        == 200
    )


@pytest.mark.asyncio
async def test_gateway_pause_audit_has_no_secret_or_peer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with gateway(make_settings(), make_config(), _no_upstream) as (_app, client):
        root = logging.getLogger()
        caplog.handler.setLevel(logging.INFO)
        root.addHandler(caplog.handler)
        try:
            csrf = await _login(client)
            await _pause(client, csrf)
            await _pause(client, csrf, paused=False)
        finally:
            root.removeHandler(caplog.handler)

    records = [
        record
        for record in caplog.records
        if record.name == "freeproxy.audit" and getattr(record, "event", None) == "ui.gateway_pause"
    ]
    assert {record.status for record in records} == {"success"}
    assert {record.state for record in records} == {"paused", "resumed"}
    assert all(record.actor == "ui" for record in records)
    assert all(record.request_id for record in records)
    rendered = "\n".join(record.getMessage() for record in records)
    serialized = json.dumps(
        [{key: str(value) for key, value in r.__dict__.items()} for r in records]
    )
    for secret in (ADMIN_KEY, CLIENT_KEY, "127.0.0.1", "10.0.0.5"):
        assert secret not in rendered
        assert secret not in serialized


@pytest.mark.asyncio
async def test_woff2_static_asset_is_served_as_font() -> None:
    async with gateway(make_settings(admin_api_key=""), make_config(), _no_upstream) as (
        _app,
        client,
    ):
        response = await client.get("/ui/static/fonts/IBMPlexSans-Variable-cyrillic.woff2")
    assert response.status_code == 200
    assert response.headers["content-type"] == "font/woff2"
    assert response.content[:4] == b"wOF2"
