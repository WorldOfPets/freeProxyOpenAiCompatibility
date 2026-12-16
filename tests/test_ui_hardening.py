"""Backend hardening coverage for the local UI (PR review P2/P3)."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.requests import Request

from freeproxy.api.body_limit import BodyLimitMiddleware, connection_close_headers
from freeproxy.auth_throttle import (
    is_trusted_proxy,
    parse_trusted_proxies,
    throttle_peer,
)
from freeproxy.config import Settings
from freeproxy.egress import EgressProxyMode, ProxyPool, parse_proxy_urls
from freeproxy.logging import LogBuffer
from freeproxy.sanitize import redact_text, safe_url
from freeproxy.ui.errors import UIError
from freeproxy.ui.router import _read_form
from freeproxy.ui.security import (
    CSP_POLICY,
    LoginThrottle,
    UISessionCapacityError,
    UISessionStore,
)
from freeproxy.ui.stream import UITestChatResponse, UITestChatStream, _error_from_body

from .conftest import gateway, make_config, make_settings

ADMIN_KEY = "admin-key-0123456789abcdef"
CSRF_META = r'name="csrf-token" content="([^"]+)"'
SESSION_COOKIE = "fp_ui_session"


def _meta_csrf(html: str) -> str:
    import re

    match = re.search(CSRF_META, html)
    assert match is not None
    return match.group(1)


def _input_csrf(html: str) -> str:
    import re

    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match is not None
    return match.group(1)


async def _loopback_csrf(client: httpx.AsyncClient) -> str:
    page = await client.get("/ui")
    assert page.status_code == 200
    return _meta_csrf(page.text)


async def _login(client: httpx.AsyncClient) -> str:
    page = await client.get("/ui")
    response = await client.post(
        "/ui/login",
        data={"admin_key": ADMIN_KEY, "csrf_token": _input_csrf(page.text)},
    )
    assert response.status_code == 303
    dashboard = await client.get("/ui")
    return _meta_csrf(dashboard.text)


def _http_scope(path: str, headers: list[tuple[bytes, bytes]] | None = None) -> dict[str, Any]:
    return {
        "type": "http",
        "method": "POST",
        "path": path,
        "headers": headers or [],
        "query_string": b"",
    }


async def _run_body_limit(
    middleware: BodyLimitMiddleware,
    *,
    path: str = "/ui/api/rate-limit",
    headers: list[tuple[bytes, bytes]] | None = None,
    messages: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[bytes]]:
    sent: list[dict[str, Any]] = []
    called: list[bytes] = []

    async def receive() -> dict[str, Any]:
        if messages:
            return messages.pop(0)
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def app(scope: dict[str, Any], app_receive: Any, app_send: Any) -> None:
        message = await app_receive()
        called.append(message.get("body", b""))
        await app_send(
            {"type": "http.response.start", "status": 200, "headers": [(b"x-call", b"1")]}
        )
        await app_send({"type": "http.response.body", "body": b"ok", "more_body": False})

    middleware.app = app  # type: ignore[method-assign]
    await middleware(_http_scope(path, headers), receive, send)
    return sent, called


def _sent_status(sent: list[dict[str, Any]]) -> int:
    return int(sent[0]["status"])


def _sent_json(sent: list[dict[str, Any]]) -> dict[str, Any]:
    body = b"".join(message.get("body", b"") for message in sent)
    return json.loads(body)


def test_body_limit_content_length_and_stream_limits() -> None:
    settings = make_settings(max_body_bytes=1024)
    middleware = BodyLimitMiddleware(
        lambda scope, receive, send: None, settings_getter=lambda: settings
    )

    sent, called = asyncio.run(
        _run_body_limit(
            middleware,
            headers=[(b"content-length", b"2048")],
        )
    )
    assert sent and _sent_status(sent) == 413
    assert _sent_json(sent)["error"]["code"] == "payload_too_large"
    assert called == []

    sent, called = asyncio.run(
        _run_body_limit(
            middleware,
            headers=[],
            messages=[
                {"type": "http.request", "body": b"a" * 700, "more_body": True},
                {"type": "http.request", "body": b"b" * 700, "more_body": False},
            ],
        )
    )
    assert _sent_status(sent) == 413
    assert called == []

    # One oversized ASGI chunk must not be extended into the buffer.
    sent, called = asyncio.run(
        _run_body_limit(
            middleware,
            headers=[],
            messages=[
                {"type": "http.request", "body": b"x" * 2048, "more_body": False},
            ],
        )
    )
    assert _sent_status(sent) == 413
    assert called == []


def test_body_limit_timeout_chunk_count_and_invalid_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(max_body_bytes=1024, body_read_timeout_seconds=0.01)
    middleware = BodyLimitMiddleware(
        lambda scope, receive, send: None, settings_getter=lambda: settings
    )

    sent = asyncio.run(_body_limit_timeout(middleware))
    assert _sent_status(sent) == 408
    assert _sent_json(sent)["error"]["code"] == "request_timeout"

    monkeypatch.setattr("freeproxy.api.body_limit._MAX_CHUNKS", 2)
    sent, called = asyncio.run(
        _run_body_limit(
            middleware,
            headers=[],
            messages=[
                {"type": "http.request", "body": b"a", "more_body": True},
                {"type": "http.request", "body": b"b", "more_body": True},
                {"type": "http.request", "body": b"c", "more_body": False},
            ],
        )
    )
    assert _sent_status(sent) == 413
    assert called == []

    sent, called = asyncio.run(
        _run_body_limit(
            middleware,
            headers=[(b"content-length", b"not-a-number")],
            messages=[{"type": "http.request", "body": b'{"x":1}', "more_body": False}],
        )
    )
    assert _sent_status(sent) == 200
    assert called == [b'{"x":1}']


async def _body_limit_timeout(middleware: BodyLimitMiddleware) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []
    blocker = asyncio.Event()

    async def receive() -> dict[str, Any]:
        await blocker.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await middleware(_http_scope("/ui/api/rate-limit"), receive, send)
    return sent


def test_body_limit_replays_normal_body_and_leaves_v1_alone() -> None:
    settings = make_settings(max_body_bytes=1024)
    middleware = BodyLimitMiddleware(
        lambda scope, receive, send: None, settings_getter=lambda: settings
    )
    body = b'{"profile":"safe"}'

    sent, called = asyncio.run(
        _run_body_limit(
            middleware,
            messages=[{"type": "http.request", "body": body, "more_body": False}],
        )
    )
    assert _sent_status(sent) == 200
    assert called == [body]

    sent, called = asyncio.run(
        _run_body_limit(
            middleware,
            path="/v1/chat/completions",
            headers=[(b"content-length", b"99999")],
        )
    )
    assert _sent_status(sent) == 200
    assert called == [b""]


@pytest.mark.asyncio
async def test_body_limit_413_for_ui_has_security_headers_and_admin_does_not() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(max_body_bytes=1024), make_config(), handler) as (
        _app,
        client,
    ):
        ui = await client.post(
            "/ui/api/rate-limit",
            content=b"x" * 2000,
            headers={"Content-Type": "application/json"},
        )
        assert ui.status_code == 413
        assert ui.json()["error"]["code"] == "payload_too_large"
        assert ui.headers["content-security-policy"] == CSP_POLICY
        assert ui.headers["x-frame-options"] == "DENY"
        assert ui.headers["cache-control"] == "no-store"

        admin = await client.post(
            "/admin/rate-limit-profile",
            content=b"x" * 2000,
            headers={"Content-Type": "application/json"},
        )
        assert admin.status_code == 413
        assert "content-security-policy" not in admin.headers


def test_redaction_covers_labels_json_keys_and_absolute_paths() -> None:
    cases = [
        ("cookie=abc123", "abc123"),
        ('{"token":"short-secret"}', "short-secret"),
        ('{"access_token": "short-secret"}', "short-secret"),
        ("refresh_token=short-refresh", "short-refresh"),
        ("id_token=short-id", "short-id"),
        ("client_key=short-client", "short-client"),
        ("authorization=short-auth", "short-auth"),
        ("api_key=short-api", "short-api"),
        ("authorization=Bearer supersecret", "supersecret"),
        ("Authorization=Bearer abc123", "abc123"),
        ("token: Bearer short-secret", "short-secret"),
        ('{"token": "short secret"}', "short secret"),
        ('{"access_token": "two words"}', "two words"),
        ("token='short", "short"),
        ('{"token": "short secret}', "short secret"),
    ]
    for text, secret in cases:
        redacted = redact_text(text)
        assert secret not in redacted, (text, redacted)
        assert "[redacted]" in redacted

    paths = [
        "/Users/alice/secret",
        "/Users/Alice Smith/secret",
        "/home/alice/secret",
        "/private/tmp/secret",
        "/tmp/secret",
        "/var/secret",
        "/opt/secret",
        "/Volumes/disk/secret",
        "/usr/local/secret",
        "/Library/secret",
        "/Applications/App.app",
        "/workspace/repo",
        "/app/main.py",
        "/data/db",
        r"C:\Users\alice\secret",
        r"\\server\share\secret",
    ]
    for path in paths:
        redacted = redact_text(f"failed at {path}")
        assert path not in redacted, (path, redacted)
        assert "[path]" in redacted

    # API routes and URLs must remain readable.
    for text in (
        "GET /v1/chat/completions",
        "GET /ui/api/logs",
        "GET /admin/status",
        "/health /readyz /docs /openapi.json /models",
        "https://example.test/Users/alice",
        "https://example.test/home/alice",
    ):
        assert redact_text(text) == text
    quoted_path = '"/Users/Alice Smith/secret"'
    assert quoted_path not in redact_text(quoted_path)
    trail = redact_text("failed at /Users/alice/secret request_id=abc123")
    assert "[path]" in trail
    assert "request_id=abc123" in trail
    assert redact_text("/tmpfoo") == "/tmpfoo"
    assert redact_text("/homepage") == "/homepage"
    assert "max_tokens=10" in redact_text("max_tokens=10")


def test_redaction_applies_to_the_ring_buffer() -> None:
    buffer = LogBuffer()
    record = logging.LogRecord(
        "freeproxy.test",
        logging.WARNING,
        __file__,
        1,
        'failed cookie=abc123 {"token":"short"} at /home/alice/secret',
        (),
        None,
    )
    entry = buffer.add(record)
    assert "abc123" not in entry["message"]
    assert "short" not in entry["message"]
    assert "/home/alice/secret" not in entry["message"]
    assert "[redacted]" in entry["message"]
    assert "[path]" in entry["message"]


def test_safe_url_allows_only_http_and_https() -> None:
    assert safe_url("https://example.test/v1") == "https://example.test/v1"
    assert safe_url("http://user:pass@example.test/v1") == "http://example.test/v1"
    assert safe_url("javascript://alert(1)") == ""
    assert safe_url("data://text/html,x") == ""
    assert safe_url("file:///tmp/x") == ""
    assert safe_url("not a url") == ""


def test_login_throttle_consumes_atomically_and_clears() -> None:
    now = [0.0]
    throttle = LoginThrottle(
        max_failures=5,
        window_seconds=60,
        clock=lambda: now[0],
    )
    assert [throttle.consume("peer") for _ in range(5)] == [True] * 5
    assert throttle.consume("peer") is False

    now[0] = 61.0
    assert throttle.consume("peer") is True

    throttle.clear("peer")
    assert throttle.consume("peer") is True


@pytest.mark.asyncio
async def test_login_throttle_parallel_attempts_cannot_exceed_budget() -> None:
    throttle = LoginThrottle(max_failures=5, window_seconds=60)
    results = await asyncio.gather(*(asyncio.to_thread(throttle.consume, "peer") for _ in range(6)))
    assert sum(1 for result in results if result) == 5


def test_login_throttle_cleans_expired_keys_and_bounds_the_map() -> None:
    now = [0.0]
    throttle = LoginThrottle(
        max_failures=5,
        window_seconds=60,
        max_peers=2,
        clock=lambda: now[0],
    )
    assert throttle.consume("a")
    assert throttle.consume("b")
    assert throttle.consume("c")
    assert len(throttle._failures) == 2  # noqa: SLF001 - bounded-map assertion

    now[0] = 100.0
    assert throttle.consume("d")
    assert list(throttle._failures) == ["d"]  # noqa: SLF001


@pytest.mark.asyncio
async def test_successful_login_clears_throttle() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        page = await client.get("/ui")
        csrf = _input_csrf(page.text)
        for _ in range(4):
            failed = await client.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
            )
            assert failed.status_code == 401

        success = await client.post(
            "/ui/login",
            data={"admin_key": ADMIN_KEY, "csrf_token": csrf},
        )
        assert success.status_code == 303
        refreshed = await client.get("/ui")
        csrf = _meta_csrf(refreshed.text)

        for _ in range(5):
            failed = await client.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
            )
            assert failed.status_code == 401
        blocked = await client.post(
            "/ui/login",
            data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
        )
        assert blocked.status_code == 429


def test_session_idle_ttl_and_absolute_ttl() -> None:
    now = [0.0]
    store = UISessionStore(
        ttl_seconds=100,
        idle_ttl_seconds=10,
        clock=lambda: now[0],
    )
    session = store.create(authenticated=True)
    now[0] = 5.0
    assert store.get(session.id) is session
    assert session.last_seen_at == 5.0

    now[0] = 9.0
    assert store.get(session.id) is session
    now[0] = 20.0
    assert store.get(session.id) is None

    absolute_store = UISessionStore(
        ttl_seconds=20,
        idle_ttl_seconds=1000,
        clock=lambda: now[0],
    )
    now[0] = 0.0
    after_session = absolute_store.create()
    now[0] = 19.0
    assert absolute_store.get(after_session.id) is after_session
    now[0] = 21.0
    assert absolute_store.get(after_session.id) is None


async def test_preauth_session_in_admin_key_mode_is_401_and_303() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        direct = await client.get("/ui/providers", follow_redirects=False)
        assert direct.status_code == 303
        assert direct.headers["location"] == "/ui/login"

        page = await client.get("/ui")
        assert page.status_code == 200
        assert "Ключ администратора" in page.text

        overview = await client.get("/ui/api/overview")
        assert overview.status_code == 401
        assert overview.json()["error"]["code"] == "not_authenticated"

        providers = await client.get("/ui/providers", follow_redirects=False)
        assert providers.status_code == 303
        assert providers.headers["location"] == "/ui/login"


async def test_non_loopback_peer_is_rejected_in_loopback_mode() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (
        app,
        _client,
    ):
        remote = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.0.0.5", 1234)),
            base_url="http://127.0.0.1",
        )
        async with remote:
            response = await remote.get("/ui")
        assert response.status_code == 403


@pytest.mark.parametrize(
    "header",
    ["X-Real-IP", "CF-Connecting-IP", "True-Client-IP", "X-Client-IP"],
)
def test_loopback_mode_rejects_proxy_marker_headers(header: str) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async def check() -> int:
        async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (
            _app,
            client,
        ):
            response = await client.get("/ui", headers={header: "203.0.113.10"})
            return response.status_code

    assert asyncio.run(check()) == 403


@pytest.mark.asyncio
async def test_x_forwarded_proto_ignored_without_opt_in_even_from_loopback() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (app, client):
        page = await client.get("/ui", headers={"X-Forwarded-Proto": "https"})
        assert page.status_code == 200
        assert "secure" not in page.headers["set-cookie"].lower()
        csrf = _input_csrf(page.text)
        loopback_login = await client.post(
            "/ui/login",
            data={"admin_key": ADMIN_KEY, "csrf_token": csrf},
            headers={"Origin": "https://127.0.0.1", "X-Forwarded-Proto": "https"},
        )
        assert loopback_login.status_code == 403
        assert "origin_rejected" in loopback_login.text

        remote = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.0.0.5", 1234)),
            base_url="http://127.0.0.1",
        )
        async with remote:
            remote_page = await remote.get("/ui", headers={"X-Forwarded-Proto": "https"})
            remote_csrf = _input_csrf(remote_page.text)
            remote_login = await remote.post(
                "/ui/login",
                data={"admin_key": ADMIN_KEY, "csrf_token": remote_csrf},
                headers={"Origin": "https://127.0.0.1", "X-Forwarded-Proto": "https"},
            )
        assert "secure" not in remote_page.headers["set-cookie"].lower()
        assert remote_login.status_code == 403
        assert "origin_rejected" in remote_login.text


@pytest.mark.asyncio
async def test_x_forwarded_proto_uses_rightmost_hop_for_trusted_proxy() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(trust_proxy_headers=True)
    async with gateway(settings, make_config(), handler) as (app, client):
        right_http = await client.get("/ui", headers={"X-Forwarded-Proto": "https, http"})
        assert right_http.status_code == 200
        assert "secure" not in right_http.headers["set-cookie"].lower()

        other = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
        )
        async with other:
            right_https = await other.get("/ui", headers={"X-Forwarded-Proto": "http, https"})
        assert right_https.status_code == 200
        assert "secure" in right_https.headers["set-cookie"].lower()


@pytest.mark.asyncio
async def test_overview_healthy_counts_only_enabled_providers() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    config = make_config()
    config.providers[0] = config.providers[0].model_copy(update={"enabled": False})
    async with gateway(make_settings(admin_api_key=""), config, handler) as (app, client):
        await _loopback_csrf(client)
        disabled = app.state.runtimes["glm"]
        disabled._health = SimpleNamespace(  # noqa: SLF001 - deterministic health fixture
            ok=True,
            status_code=200,
            latency_ms=1,
            detail="",
        )
        enabled = app.state.runtimes["qwen"]
        enabled._health = SimpleNamespace(  # noqa: SLF001
            ok=True,
            status_code=200,
            latency_ms=1,
            detail="",
        )
        body = (await client.get("/ui/api/overview")).json()

    assert body["providers"]["total"] == 3
    assert body["providers"]["enabled"] == 2
    assert body["providers"]["healthy"] == 1


def test_log_buffer_page_returns_one_consistent_view() -> None:
    buffer = LogBuffer()
    for message in ("one", "two", "three"):
        record = logging.LogRecord("freeproxy.test", logging.INFO, __file__, 1, message, (), None)
        buffer.add(record)

    entries, next_after, size = buffer.page(after=0, limit=2)
    assert [entry["message"] for entry in entries] == ["one", "two"]
    assert next_after == entries[-1]["seq"]
    assert size == 3

    entries, next_after, size = buffer.page(after=2, level="warning")
    assert entries == []
    assert next_after == 3
    assert size == 3


@pytest.mark.asyncio
async def test_ui_audit_events_have_no_secrets_or_ips(caplog: pytest.LogCaptureFixture) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        # configure_logging clears pytest's root handler during create_app;
        # attach the capture handler after startup for this audit assertion.
        root = logging.getLogger()
        caplog.handler.setLevel(logging.INFO)
        root.addHandler(caplog.handler)
        try:
            page = await client.get("/ui")
            csrf = _input_csrf(page.text)

            failed = await client.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
            )
            assert failed.status_code == 401
            success = await client.post(
                "/ui/login",
                data={"admin_key": ADMIN_KEY, "csrf_token": csrf},
            )
            assert success.status_code == 303
            dashboard = await client.get("/ui")
            dashboard_csrf = _meta_csrf(dashboard.text)

            await client.post(
                "/ui/api/rate-limit",
                json={"profile": "safe"},
                headers={"X-CSRF-Token": dashboard_csrf},
            )
            await client.post(
                "/ui/api/providers/glm/reset",
                headers={"X-CSRF-Token": dashboard_csrf},
            )
            await client.post(
                "/ui/api/auth/export",
                headers={"X-CSRF-Token": dashboard_csrf},
            )
            await client.post("/ui/logout", data={"csrf_token": dashboard_csrf})
        finally:
            root.removeHandler(caplog.handler)

    records = [record for record in caplog.records if record.name == "freeproxy.audit"]
    events = {record.event for record in records}
    assert {
        "ui.login",
        "ui.logout",
        "ui.rate_limit",
        "ui.provider_reset",
        "ui.auth_export",
    } <= events
    assert "success" in {record.status for record in records}
    assert "failure" in {record.status for record in records}
    assert all(record.actor == "ui" for record in records)
    assert all(record.request_id for record in records)
    rendered = "\n".join(record.getMessage() for record in records)
    assert ADMIN_KEY not in rendered
    assert "wrong-key" not in rendered
    assert "127.0.0.1" not in rendered
    assert "10.0.0.5" not in rendered
    serialized_records = json.dumps(
        [{key: str(value) for key, value in record.__dict__.items()} for record in records]
    )
    assert ADMIN_KEY not in serialized_records
    assert "wrong-key" not in serialized_records
    assert "127.0.0.1" not in serialized_records
    assert "10.0.0.5" not in serialized_records


@pytest.mark.asyncio
async def test_ui_xss_payloads_are_escaped_in_html() -> None:
    payload = '<script>alert(1)</script><img src=x onerror="alert(2)">'
    pool = ProxyPool(
        parse_proxy_urls("http://proxy.test:8080"),
        mode=EgressProxyMode.EGRESS,
        failure_threshold=1,
    )
    pool.mark_failure(0, payload)

    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        await _loopback_csrf(client)
        runtime = app.state.runtimes["glm"]
        runtime.config = runtime.config.model_copy(
            update={
                "name": payload,
                "egress_proxy": True,
                "egress_allow_hosts": [payload],
            }
        )
        app.state.egress_pool = pool
        app.state.proxy_config.aliases[payload] = ["glm/glm-4.7"]
        record = logging.LogRecord(
            "freeproxy.test", logging.WARNING, __file__, 1, payload, (), None
        )
        app.state.log_buffer.add(record)

        providers = await client.get("/ui/providers")
        models = await client.get("/ui/models")
        logs = await client.get("/ui/logs")
        api = await client.get("/ui/api/providers")

    for page in (providers, models, logs):
        assert page.status_code == 200
        assert "<script>alert(1)</script>" not in page.text
        assert "<img src=x onerror=" not in page.text
        assert "&lt;script&gt;" in page.text

    assert api.headers["content-type"].startswith("application/json")
    assert api.json()["providers"][0]["name"] == payload
    assert api.json()["providers"][0]["egress_browser"] is False
    assert api.json()["providers"][0]["egress_allow_hosts"] == [payload]
    assert api.json()["providers"][0]["egress_region"] is None


@pytest.mark.asyncio
async def test_ui_test_chat_stream_closes_client_and_upstream() -> None:
    cleaned = asyncio.Event()

    async def fake_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/event-stream")],
                }
            )
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    stream = UITestChatStream(
        fake_app,
        model="auto",
        prompt="hi",
        max_tokens=1,
        api_key=None,
    )
    iterator = stream.__aiter__()
    first = await anext(iterator)
    assert b"event: meta" in first
    upstream = stream._upstream  # noqa: SLF001
    assert upstream is not None

    await stream.aclose()
    await stream.aclose()

    assert stream.closed is True
    assert stream._client.is_closed  # noqa: SLF001
    assert upstream.is_closed
    await asyncio.wait_for(cleaned.wait(), timeout=1)


@pytest.mark.asyncio
async def test_ui_test_chat_response_closes_once_on_send_abort() -> None:
    class FakeStream:
        def __init__(self) -> None:
            self.closed = 0

        def __aiter__(self):
            return self._iterate()

        async def _iterate(self):
            yield b"data: x\n\n"

        async def aclose(self) -> None:
            self.closed += 1

    fake = FakeStream()
    response = UITestChatResponse(fake, media_type="text/event-stream")
    sent: list[dict[str, Any]] = []
    receive_block = asyncio.Event()

    async def receive() -> dict[str, Any]:
        await receive_block.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            raise RuntimeError("client disconnected")

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/ui/api/test-chat",
        "headers": [],
    }
    with pytest.raises(RuntimeError):
        await response(scope, receive, send)
    assert fake.closed == 1


@pytest.mark.asyncio
async def test_ui_test_chat_maps_read_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any):
        raise httpx.ReadTimeout("timeout", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)
    stream = UITestChatStream(
        lambda scope, receive, send: None,  # noqa: ARG005 - never called
        model="auto",
        prompt="hi",
        max_tokens=1,
        api_key=None,
    )
    events = [chunk async for chunk in stream]
    assert b"event: error" in events[0]
    assert b'"code":"upstream_timeout"' in events[0]


def test_sse_error_body_redacts_secrets_and_paths() -> None:
    message, code = _error_from_body(
        b'{"error":{"message":"cookie=abc123 at /home/alice/secret","code":"upstream_error"}}'
    )
    assert code == "upstream_error"
    assert "abc123" not in message
    assert "/home/alice/secret" not in message
    assert "[redacted]" in message
    assert "[path]" in message


@pytest.mark.asyncio
async def test_blocked_login_is_audited(caplog: pytest.LogCaptureFixture) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        root = logging.getLogger()
        caplog.handler.setLevel(logging.INFO)
        root.addHandler(caplog.handler)
        try:
            page = await client.get("/ui")
            csrf = _input_csrf(page.text)
            for _ in range(5):
                failed = await client.post(
                    "/ui/login",
                    data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                )
                assert failed.status_code == 401
            blocked = await client.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
            )
            assert blocked.status_code == 429
        finally:
            root.removeHandler(caplog.handler)

    records = [record for record in caplog.records if record.name == "freeproxy.audit"]
    statuses = {record.status for record in records if record.event == "ui.login"}
    assert {"failure", "blocked"} <= statuses
    assert ADMIN_KEY not in "\n".join(record.getMessage() for record in records)


@pytest.mark.asyncio
async def test_auth_export_failure_is_audited(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    def fail_export(paths: Any) -> dict[str, Any]:
        raise RuntimeError("sentinel-export-body")

    monkeypatch.setattr(
        "freeproxy.services.admin_ops.export_auth_payload",
        fail_export,
    )
    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (
        app,
        _client,
    ):
        root = logging.getLogger()
        caplog.handler.setLevel(logging.INFO)
        root.addHandler(caplog.handler)
        try:
            raw = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://127.0.0.1",
            )
            async with raw:
                csrf = await _loopback_csrf(raw)
                response = await raw.post(
                    "/ui/api/auth/export",
                    headers={"X-CSRF-Token": csrf},
                )
            assert response.status_code == 500
        finally:
            root.removeHandler(caplog.handler)

    records = [record for record in caplog.records if record.name == "freeproxy.audit"]
    assert any(
        record.event == "ui.auth_export" and record.status == "failure" for record in records
    )
    assert "sentinel-export-body" not in caplog.text


def test_control_body_limit_and_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    default = Settings(_env_file=None, api_keys="q" * 32)
    assert default.control_max_body_bytes == 512 * 1024
    assert default.trust_proxy_headers is False

    monkeypatch.setenv("FP_CONTROL_MAX_BODY_BYTES", "4096")
    monkeypatch.setenv("FP_TRUST_PROXY_HEADERS", "true")
    settings = Settings(_env_file=None, api_keys="q" * 32)
    assert settings.control_max_body_bytes == 4096
    assert settings.trust_proxy_headers is True

    limited = make_settings(max_body_bytes=8192, control_max_body_bytes=1024)
    middleware = BodyLimitMiddleware(
        lambda scope, receive, send: None, settings_getter=lambda: limited
    )
    body = b"x" * 2048
    sent, called = asyncio.run(
        _run_body_limit(
            middleware,
            messages=[{"type": "http.request", "body": body, "more_body": False}],
        )
    )
    assert _sent_status(sent) == 413
    assert called == []

    sent, called = asyncio.run(
        _run_body_limit(
            middleware,
            path="/v1/chat/completions",
            messages=[{"type": "http.request", "body": body, "more_body": False}],
        )
    )
    assert _sent_status(sent) == 200
    assert called == [body]


@pytest.mark.asyncio
async def test_control_body_limit_applies_to_ui_api() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(max_body_bytes=8192, control_max_body_bytes=1024)
    async with gateway(settings, make_config(), handler) as (_app, client):
        response = await client.post(
            "/ui/api/rate-limit",
            content=b"x" * 2048,
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 413
        assert response.json()["error"]["code"] == "payload_too_large"


def test_body_limit_route_override_for_test_chat() -> None:
    settings = make_settings(max_body_bytes=8_000_000, control_max_body_bytes=512 * 1024)
    middleware = BodyLimitMiddleware(
        lambda scope, receive, send: None, settings_getter=lambda: settings
    )

    # 1 MiB clears the route-specific 4 MiB budget but not the 512 KiB control
    # limit every other UI JSON route keeps.
    one_mib = b"x" * (1024 * 1024)
    sent, called = asyncio.run(
        _run_body_limit(
            middleware,
            path="/ui/api/test-chat",
            headers=[(b"content-length", b"1048576")],
            messages=[{"type": "http.request", "body": one_mib, "more_body": False}],
        )
    )
    assert _sent_status(sent) == 200
    assert called == [one_mib]

    sent, called = asyncio.run(
        _run_body_limit(
            middleware,
            path="/ui/api/rate-limit",
            headers=[(b"content-length", b"1048576")],
            messages=[{"type": "http.request", "body": one_mib, "more_body": False}],
        )
    )
    assert _sent_status(sent) == 413
    assert _sent_json(sent)["error"]["code"] == "payload_too_large"
    assert called == []

    # The route override is itself capped at 4 MiB, so 5 MiB is rejected.
    five_mib = b"x" * (5 * 1024 * 1024)
    sent, called = asyncio.run(
        _run_body_limit(
            middleware,
            path="/ui/api/test-chat",
            headers=[(b"content-length", b"5242880")],
            messages=[{"type": "http.request", "body": five_mib, "more_body": False}],
        )
    )
    assert _sent_status(sent) == 413
    assert _sent_json(sent)["error"]["code"] == "payload_too_large"
    assert called == []


def _form_scope(app: Any, headers: list[tuple[bytes, bytes]] | None = None) -> dict[str, Any]:
    return {
        "type": "http",
        "method": "POST",
        "path": "/ui/login",
        "headers": headers or [(b"content-type", b"application/x-www-form-urlencoded")],
        "app": app,
        "state": {},
        "client": ("127.0.0.1", 1),
        "query_string": b"",
    }


@pytest.mark.asyncio
async def test_read_form_rejects_oversize_and_timeout() -> None:
    from freeproxy.main import create_app

    app = create_app(
        make_settings(body_read_timeout_seconds=0.01),
        make_config(),
        start_discovery=False,
    )
    oversized = b"a" * (64 * 1024 + 1)
    oversized_messages = [
        {"type": "http.request", "body": oversized, "more_body": False},
    ]

    async def oversized_receive() -> dict[str, Any]:
        return oversized_messages.pop(0)

    with pytest.raises(UIError) as exc_info:
        await _read_form(Request(_form_scope(app), oversized_receive))
    assert exc_info.value.status_code == 413
    assert exc_info.value.code == "payload_too_large"

    blocker = asyncio.Event()

    async def slow_receive() -> dict[str, Any]:
        await blocker.wait()
        return {"type": "http.disconnect"}

    with pytest.raises(UIError) as timeout_info:
        await _read_form(Request(_form_scope(app), slow_receive))
    assert timeout_info.value.status_code == 408
    assert timeout_info.value.code == "request_timeout"


@pytest.mark.asyncio
async def test_trust_proxy_headers_allows_remote_tls_proxy() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(
        admin_api_key=ADMIN_KEY,
        trust_proxy_headers=True,
        trusted_proxies="10.0.0.0/8",
    )
    async with gateway(settings, make_config(), handler) as (app, _client):
        remote = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.0.0.7", 2345)),
            base_url="http://127.0.0.1",
        )
        async with remote:
            page = await remote.get("/ui", headers={"X-Forwarded-Proto": "https"})
            csrf = _input_csrf(page.text)
            session_cookie = page.headers["set-cookie"].split(";", 1)[0]
            login = await remote.post(
                "/ui/login",
                data={"admin_key": ADMIN_KEY, "csrf_token": csrf},
                headers={
                    "Origin": "https://127.0.0.1",
                    "X-Forwarded-Proto": "https",
                    "Cookie": session_cookie,
                },
            )
            assert login.status_code == 303
            assert "secure" in page.headers["set-cookie"].lower()
            assert "secure" in login.headers["set-cookie"].lower()


@pytest.mark.asyncio
async def test_trust_proxy_headers_without_admin_key_is_ignored() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(admin_api_key="", trust_proxy_headers=True)
    async with gateway(settings, make_config(), handler) as (_app, client):
        page = await client.get("/ui", headers={"X-Forwarded-Proto": "https"})
        assert "secure" not in page.headers["set-cookie"].lower()


@pytest.mark.asyncio
async def test_throttle_key_uses_forwarded_for_when_enabled() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(
        admin_api_key=ADMIN_KEY,
        trust_proxy_headers=True,
        trusted_proxies="10.0.0.0/8",
    )
    async with gateway(settings, make_config(), handler) as (app, _client):
        remote = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.0.0.8", 2346)),
            base_url="http://127.0.0.1",
        )
        async with remote:
            page = await remote.get("/ui", headers={"X-Forwarded-For": "203.0.113.9"})
            csrf = _input_csrf(page.text)
            for left in ("203.0.113.9", "203.0.113.10", "203.0.113.11"):
                failed = await remote.post(
                    "/ui/login",
                    data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                    headers={"X-Forwarded-For": f"{left}, 198.51.100.7"},
                )
                assert failed.status_code == 401
            for _ in range(2):
                failed = await remote.post(
                    "/ui/login",
                    data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                    headers={"X-Forwarded-For": "203.0.113.12, 198.51.100.7"},
                )
                assert failed.status_code == 401
            blocked = await remote.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                headers={"X-Forwarded-For": "203.0.113.9, 198.51.100.7"},
            )
            assert blocked.status_code == 429

            other_peer = await remote.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                headers={"X-Forwarded-For": "203.0.113.9, 198.51.100.8"},
            )
            assert other_peer.status_code == 401


@pytest.mark.asyncio
async def test_admin_key_throttle_is_atomic_and_clears_on_success() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        for _ in range(4):
            failed = await client.get(
                "/admin/status",
                headers={"X-Admin-Key": "wrong-key-000000000000"},
            )
            assert failed.status_code == 403

        allowed = await client.get(
            "/admin/status",
            headers={"X-Admin-Key": ADMIN_KEY},
        )
        assert allowed.status_code == 200

        for _ in range(5):
            failed = await client.get(
                "/admin/status",
                headers={"X-Admin-Key": "wrong-key-000000000000"},
            )
            assert failed.status_code == 403
        blocked = await client.get(
            "/admin/status",
            headers={"X-Admin-Key": "wrong-key-000000000000"},
        )
        assert blocked.status_code == 429
        assert blocked.json()["error"]["code"] == "rate_limit_exceeded"
        assert blocked.headers["x-ratelimit-scope"] == "admin"


@pytest.mark.asyncio
async def test_trust_proxy_disabled_ignores_forwarding_for_throttle_even_loopback() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        page = await client.get("/ui")
        csrf = _input_csrf(page.text)
        for index in range(5):
            failed = await client.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                headers={
                    "X-Forwarded-For": f"203.0.113.{index}",
                    "X-Real-IP": f"198.51.100.{index}",
                },
            )
            assert failed.status_code == 401
        blocked = await client.post(
            "/ui/login",
            data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
            headers={
                "X-Forwarded-For": "203.0.113.99",
                "X-Real-IP": "198.51.100.99",
            },
        )
        assert blocked.status_code == 429


@pytest.mark.asyncio
async def test_trust_proxy_enabled_ignores_forwarding_from_unlisted_peer() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(trust_proxy_headers=True)
    async with gateway(settings, make_config(), handler) as (app, _client):
        remote = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.0.0.5", 2348)),
            base_url="http://127.0.0.1",
        )
        async with remote:
            page = await remote.get("/ui", headers={"X-Forwarded-Proto": "https"})
            assert page.status_code == 200
            assert "secure" not in page.headers["set-cookie"].lower()
            csrf = _input_csrf(page.text)
            for index in range(5):
                failed = await remote.post(
                    "/ui/login",
                    data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                    headers={
                        "X-Forwarded-For": f"203.0.113.{index}",
                        "X-Real-IP": f"198.51.100.{index}",
                    },
                )
                assert failed.status_code == 401
            blocked = await remote.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                headers={"X-Forwarded-For": "203.0.113.99"},
            )
            assert blocked.status_code == 429

            for index in range(5):
                admin_failed = await remote.get(
                    "/admin/status",
                    headers={
                        "X-Admin-Key": "wrong-key-000000000000",
                        "X-Forwarded-For": f"203.0.113.{100 + index}",
                    },
                )
                assert admin_failed.status_code == 403
            admin_blocked = await remote.get(
                "/admin/status",
                headers={
                    "X-Admin-Key": "wrong-key-000000000000",
                    "X-Forwarded-For": "203.0.113.200",
                },
            )
            assert admin_blocked.status_code == 429


@pytest.mark.asyncio
async def test_trusted_proxy_invalid_xff_falls_back_to_direct_peer() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(
        admin_api_key=ADMIN_KEY,
        trust_proxy_headers=True,
        trusted_proxies="10.0.0.0/8",
    )
    async with gateway(settings, make_config(), handler) as (app, _client):
        remote = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.0.0.7", 2349)),
            base_url="http://127.0.0.1",
        )
        async with remote:
            page = await remote.get("/ui")
            csrf = _input_csrf(page.text)
            for index in range(5):
                failed = await remote.post(
                    "/ui/login",
                    data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                    headers={
                        "X-Forwarded-For": f"not-an-ip-{index}",
                        "X-Real-IP": f"198.51.100.{index}",
                    },
                )
                assert failed.status_code == 401
            blocked = await remote.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                headers={
                    "X-Forwarded-For": "not-an-ip-final",
                    "X-Real-IP": "203.0.113.200",
                },
            )
            assert blocked.status_code == 429


@pytest.mark.asyncio
async def test_trusted_proxy_x_real_ip_fallback_only_without_xff() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(
        admin_api_key=ADMIN_KEY,
        trust_proxy_headers=True,
        trusted_proxies="10.0.0.0/8",
    )
    async with gateway(settings, make_config(), handler) as (app, _client):
        remote = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.0.0.8", 2350)),
            base_url="http://127.0.0.1",
        )
        async with remote:
            page = await remote.get("/ui")
            csrf = _input_csrf(page.text)
            for _ in range(5):
                failed = await remote.post(
                    "/ui/login",
                    data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                    headers={"X-Real-IP": "198.51.100.30"},
                )
                assert failed.status_code == 401
            blocked = await remote.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                headers={"X-Real-IP": "198.51.100.30"},
            )
            assert blocked.status_code == 429

            other = await remote.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                headers={"X-Real-IP": "198.51.100.31"},
            )
            assert other.status_code == 401

            # A present XFF wins over X-Real-IP.
            xff_wins = await remote.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                headers={
                    "X-Forwarded-For": "198.51.100.40",
                    "X-Real-IP": "198.51.100.30",
                },
            )
            assert xff_wins.status_code == 401


@pytest.mark.asyncio
async def test_duplicate_xff_fields_use_last_field_as_rightmost_hop() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(
        admin_api_key=ADMIN_KEY,
        trust_proxy_headers=True,
        trusted_proxies="10.0.0.0/8",
    )
    async with gateway(settings, make_config(), handler) as (app, _client):
        remote = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.0.0.10", 2351)),
            base_url="http://127.0.0.1",
        )
        async with remote:
            page = await remote.get("/ui")
            csrf = _input_csrf(page.text)
            for index in range(5):
                failed = await remote.post(
                    "/ui/login",
                    data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                    headers=httpx.Headers(
                        [
                            ("X-Forwarded-For", f"203.0.113.{index}"),
                            ("X-Forwarded-For", "198.51.100.60"),
                        ]
                    ),
                )
                assert failed.status_code == 401
            blocked = await remote.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                headers=httpx.Headers(
                    [
                        ("X-Forwarded-For", "203.0.113.99"),
                        ("X-Forwarded-For", "198.51.100.60"),
                    ]
                ),
            )
            assert blocked.status_code == 429

            other = await remote.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                headers=httpx.Headers(
                    [
                        ("X-Forwarded-For", "203.0.113.99"),
                        ("X-Forwarded-For", "198.51.100.61"),
                    ]
                ),
            )
            assert other.status_code == 401


@pytest.mark.asyncio
async def test_duplicate_x_forwarded_proto_fields_use_last_field() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(trust_proxy_headers=True)
    async with gateway(settings, make_config(), handler) as (app, client):
        page = await client.get(
            "/ui",
            headers=httpx.Headers(
                [
                    ("X-Forwarded-Proto", "http"),
                    ("X-Forwarded-Proto", "https"),
                ]
            ),
        )
        assert page.status_code == 200
        assert "secure" in page.headers["set-cookie"].lower()

        other = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
        )
        async with other:
            reverse = await other.get(
                "/ui",
                headers=httpx.Headers(
                    [
                        ("X-Forwarded-Proto", "https"),
                        ("X-Forwarded-Proto", "http"),
                    ]
                ),
            )
        assert reverse.status_code == 200
        assert "secure" not in reverse.headers["set-cookie"].lower()


@pytest.mark.asyncio
async def test_duplicate_x_real_ip_fields_use_last_non_empty_field() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(
        admin_api_key=ADMIN_KEY,
        trust_proxy_headers=True,
        trusted_proxies="10.0.0.0/8",
    )
    async with gateway(settings, make_config(), handler) as (app, _client):
        remote = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.0.0.11", 2352)),
            base_url="http://127.0.0.1",
        )
        async with remote:
            page = await remote.get("/ui")
            csrf = _input_csrf(page.text)
            for _ in range(5):
                failed = await remote.post(
                    "/ui/login",
                    data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                    headers=httpx.Headers(
                        [
                            ("X-Real-IP", "203.0.113.70"),
                            ("X-Real-IP", "198.51.100.70"),
                        ]
                    ),
                )
                assert failed.status_code == 401
            blocked = await remote.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                headers=httpx.Headers(
                    [
                        ("X-Real-IP", "203.0.113.71"),
                        ("X-Real-IP", "198.51.100.70"),
                    ]
                ),
            )
            assert blocked.status_code == 429

            other = await remote.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                headers=httpx.Headers(
                    [
                        ("X-Real-IP", "203.0.113.71"),
                        ("X-Real-IP", "198.51.100.71"),
                    ]
                ),
            )
            assert other.status_code == 401

            trailing_empty = await remote.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                headers=httpx.Headers(
                    [
                        ("X-Real-IP", "198.51.100.71"),
                        ("X-Real-IP", "198.51.100.70"),
                        ("X-Real-IP", ""),
                    ]
                ),
            )
            assert trailing_empty.status_code == 429


@pytest.mark.asyncio
async def test_ipv4_mapped_ipv6_peer_and_xff_are_normalized() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(
        admin_api_key=ADMIN_KEY,
        trust_proxy_headers=True,
    )
    async with gateway(settings, make_config(), handler) as (app, _client):
        proto_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("::ffff:127.0.0.1", 2353)),
            base_url="http://127.0.0.1",
        )
        async with proto_client:
            page = await proto_client.get("/ui", headers={"X-Forwarded-Proto": "https"})
            assert page.status_code == 200
            assert "secure" in page.headers["set-cookie"].lower()

        mapped = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("::ffff:127.0.0.1", 2353)),
            base_url="http://127.0.0.1",
        )
        async with mapped:
            page = await mapped.get("/ui")
            assert page.status_code == 200
            csrf = _input_csrf(page.text)
            for _ in range(5):
                failed = await mapped.post(
                    "/ui/login",
                    data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                    headers={"X-Forwarded-For": "::ffff:203.0.113.9"},
                )
                assert failed.status_code == 401
            blocked = await mapped.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                headers={"X-Forwarded-For": "203.0.113.9"},
            )
            assert blocked.status_code == 429

            other = await mapped.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                headers={"X-Forwarded-For": "203.0.113.10"},
            )
            assert other.status_code == 401


def test_duplicate_forwarding_fields_from_raw_asgi_scope() -> None:
    scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": "/ui/login",
        "headers": [
            (b"x-forwarded-for", b"203.0.113.9"),
            (b"x-forwarded-for", b"198.51.100.7"),
            (b"x-real-ip", b"203.0.113.80"),
        ],
        "query_string": b"",
        "client": ("10.0.0.7", 1),
    }
    networks = parse_trusted_proxies("10.0.0.0/8")
    assert (
        throttle_peer(
            Request(scope),
            trust_proxy_headers=True,
            admin_key=ADMIN_KEY,
            trusted_proxies=networks,
        )
        == "198.51.100.7"
    )


def test_trusted_proxy_helpers_fail_closed_on_missing_or_invalid_peer() -> None:
    networks = parse_trusted_proxies("127.0.0.0/8,::1/128,10.0.0.0/8")
    default_networks = parse_trusted_proxies("127.0.0.0/8,::1/128")
    assert is_trusted_proxy("127.0.0.1", networks) is True
    assert is_trusted_proxy("::1", networks) is True
    assert is_trusted_proxy("10.0.0.7", networks) is True
    assert is_trusted_proxy("11.0.0.7", networks) is False
    assert is_trusted_proxy(None, networks) is False
    assert is_trusted_proxy("", networks) is False
    assert is_trusted_proxy("not-an-ip", networks) is False
    assert is_trusted_proxy("::ffff:127.0.0.1", default_networks) is True
    assert is_trusted_proxy("::ffff:10.0.0.7", networks) is True

    def request(headers: dict[str, str], client: tuple[str, int] | None) -> Request:
        scope: dict[str, Any] = {
            "type": "http",
            "method": "POST",
            "path": "/ui/login",
            "headers": [
                (name.lower().encode("latin-1"), value.encode("latin-1"))
                for name, value in headers.items()
            ],
            "query_string": b"",
        }
        if client is not None:
            scope["client"] = client
        return Request(scope)

    missing_peer = request({"X-Forwarded-For": "203.0.113.9"}, None)
    assert (
        throttle_peer(
            missing_peer,
            trust_proxy_headers=True,
            admin_key=ADMIN_KEY,
            trusted_proxies=networks,
        )
        == "unknown"
    )
    invalid_peer = request({"X-Forwarded-For": "203.0.113.9"}, ("not-an-ip", 1))
    assert (
        throttle_peer(
            invalid_peer,
            trust_proxy_headers=True,
            admin_key=ADMIN_KEY,
            trusted_proxies=networks,
        )
        == "not-an-ip"
    )
    mapped_xff = request(
        {"X-Forwarded-For": "::ffff:203.0.113.9"},
        ("127.0.0.1", 1),
    )
    assert (
        throttle_peer(
            mapped_xff,
            trust_proxy_headers=True,
            admin_key=ADMIN_KEY,
            trusted_proxies=default_networks,
        )
        == "203.0.113.9"
    )
    crlf_xff = request(
        {"X-Forwarded-For": "198.51.100.7\r\nX-Injected: 1"},
        ("127.0.0.1", 1),
    )
    assert (
        throttle_peer(
            crlf_xff,
            trust_proxy_headers=True,
            admin_key=ADMIN_KEY,
            trusted_proxies=default_networks,
        )
        == "127.0.0.1"
    )


def test_invalid_trusted_proxies_is_settings_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FP_TRUSTED_PROXIES", raising=False)
    default = Settings(_env_file=None, api_keys="q" * 32)
    assert default.trusted_proxies == "127.0.0.0/8,::1/128"

    for value in ("not-a-proxy", "127.0.0.0/8,10.0.0.0/33", "127.0.0.1/not-a-prefix"):
        with pytest.raises(ValueError):
            Settings(_env_file=None, api_keys="q" * 32, trusted_proxies=value)


@pytest.mark.asyncio
async def test_admin_throttle_uses_forwarded_for_when_enabled() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(
        admin_api_key=ADMIN_KEY,
        trust_proxy_headers=True,
        trusted_proxies="10.0.0.0/8",
    )
    async with gateway(settings, make_config(), handler) as (app, _client):
        remote = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.0.0.9", 2347)),
            base_url="http://127.0.0.1",
        )
        async with remote:
            for _ in range(5):
                failed = await remote.get(
                    "/admin/status",
                    headers={
                        "X-Admin-Key": "wrong-key-000000000000",
                        "X-Forwarded-For": "203.0.113.30, 198.51.100.20",
                    },
                )
                assert failed.status_code == 403
            blocked = await remote.get(
                "/admin/status",
                headers={
                    "X-Admin-Key": "wrong-key-000000000000",
                    "X-Forwarded-For": "203.0.113.31, 198.51.100.20",
                },
            )
            assert blocked.status_code == 429
            other = await remote.get(
                "/admin/status",
                headers={
                    "X-Admin-Key": "wrong-key-000000000000",
                    "X-Forwarded-For": "203.0.113.31, 198.51.100.21",
                },
            )
            assert other.status_code == 403


@pytest.mark.asyncio
async def test_admin_413_keeps_security_headers_without_cors() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(
        cors_origins="https://admin.example",
        max_body_bytes=8192,
        control_max_body_bytes=1024,
    )
    async with gateway(settings, make_config(), handler) as (_app, client):
        response = await client.post(
            "/admin/rate-limit-profile",
            content=b"x" * 2048,
            headers={
                "Origin": "https://admin.example",
                "Content-Type": "application/json",
            },
        )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "payload_too_large"
    assert response.headers["connection"] == "close"
    assert "access-control-allow-origin" not in response.headers
    assert "access-control-allow-methods" not in response.headers


@pytest.mark.asyncio
async def test_keyless_loopback_safe_get_rejects_foreign_origin(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    monkeypatch.setenv("FP_AUTH_STORE_PATH", str(tmp_path / "tokens.json"))
    monkeypatch.setenv("FP_DEEPSEEK_REPO", str(tmp_path / "deepseek-repo"))
    monkeypatch.setenv("FP_QWEN_REPO", str(tmp_path / "qwen-repo"))
    monkeypatch.setenv("FP_GLM_REPO", str(tmp_path / "glm-repo"))

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, _client):
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 43210)),
            base_url="http://127.0.0.1",
        )
        async with client:
            for path in ("/admin/auth", "/ui"):
                foreign = await client.get(path, headers={"Origin": "http://other.test"})
                assert foreign.status_code == 403
                null_origin = await client.get(path, headers={"Origin": "null"})
                assert null_origin.status_code == 403
                missing = await client.get(path)
                assert missing.status_code == 200
                same_origin = await client.get(path, headers={"Origin": "http://127.0.0.1"})
                assert same_origin.status_code == 200
                # Keyless loopback ignores X-Forwarded-Proto for the expected scheme.
                spoofed = await client.get(
                    path,
                    headers={"Origin": "https://127.0.0.1", "X-Forwarded-Proto": "https"},
                )
                assert spoofed.status_code == 403


@pytest.mark.asyncio
async def test_keyless_loopback_origin_uses_host_header(tmp_path, monkeypatch) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    monkeypatch.setenv("FP_AUTH_STORE_PATH", str(tmp_path / "tokens.json"))

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, _client):
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 43211)),
            base_url="http://localhost:8000",
        )
        async with client:
            same = await client.get("/ui", headers={"Origin": "http://localhost:8000"})
            assert same.status_code == 200
            wrong_port = await client.get("/ui", headers={"Origin": "http://localhost"})
            assert wrong_port.status_code == 403
            wrong_host = await client.get("/ui", headers={"Origin": "http://127.0.0.1:8000"})
            assert wrong_host.status_code == 403


@pytest.mark.asyncio
async def test_error_page_keeps_real_csrf_for_logout() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        await _login(client)
        page = await client.get("/ui/does-not-exist")
        assert page.status_code == 404
        csrf = _meta_csrf(page.text)
        logout = await client.post("/ui/logout", data={"csrf_token": csrf})
        assert logout.status_code == 303


@pytest.mark.asyncio
async def test_ui_test_chat_response_abort_closes_real_stream() -> None:
    cleaned = asyncio.Event()

    async def fake_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/event-stream")],
                }
            )
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    stream = UITestChatStream(
        fake_app,
        model="auto",
        prompt="hi",
        max_tokens=1,
        api_key=None,
    )
    response = UITestChatResponse(stream, media_type="text/event-stream")
    blocker = asyncio.Event()

    async def receive() -> dict[str, Any]:
        await blocker.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body" and message.get("body"):
            raise RuntimeError("client disconnected")

    scope = {"type": "http", "method": "GET", "path": "/ui/api/test-chat", "headers": []}
    with pytest.raises(RuntimeError):
        await response(scope, receive, send)

    assert stream.closed is True
    assert stream._client.is_closed  # noqa: SLF001
    assert stream._upstream is not None and stream._upstream.is_closed  # noqa: SLF001
    await asyncio.wait_for(cleaned.wait(), timeout=1)


@pytest.mark.asyncio
async def test_ui_test_chat_aclose_can_retry_after_cancellation() -> None:
    class FlakyUpstream:
        calls = 0

        async def aclose(self) -> None:
            self.calls += 1
            if self.calls == 1:
                raise asyncio.CancelledError

    class FakeClient:
        closed = False

        async def aclose(self) -> None:
            self.closed = True

    stream = UITestChatStream(
        lambda scope, receive, send: None,  # noqa: ARG005 - not iterated
        model="auto",
        prompt="hi",
        max_tokens=1,
        api_key=None,
    )
    await stream._client.aclose()  # noqa: SLF001 - replace with fakes below
    upstream = FlakyUpstream()
    client = FakeClient()
    stream._upstream = upstream  # noqa: SLF001
    stream._client = client  # type: ignore[assignment]  # noqa: SLF001

    with pytest.raises(asyncio.CancelledError):
        await stream.aclose()
    assert stream.closed is False
    # Both resources are closed even when the upstream closer raises.
    assert client.closed is True

    await stream.aclose()
    assert stream.closed is True
    assert client.closed is True
    assert upstream.calls == 2


def test_rotate_keeps_old_session_when_capacity_is_exhausted() -> None:
    store = UISessionStore(max_sessions=1)
    authenticated = store.create(authenticated=True)

    with pytest.raises(UISessionCapacityError):
        store.rotate(authenticated.id, authenticated=True)

    assert store.get(authenticated.id) is authenticated
    assert len(store) == 1


def test_connection_close_header_respects_http_version() -> None:
    assert connection_close_headers({"http_version": "2"}) == {}
    assert connection_close_headers({"http_version": "1.1"}) == {"Connection": "close"}
    assert connection_close_headers({}) == {"Connection": "close"}


@pytest.mark.asyncio
async def test_openapi_documents_body_read_timeout() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        spec = (await client.get("/openapi.json")).json()

    for path in ("/v1/chat/completions", "/v1/responses"):
        responses = spec["paths"][path]["post"]["responses"]
        assert responses["408"]["description"] == "Request body read timeout"


@pytest.mark.asyncio
async def test_ui_api_providers_reports_egress_allow_hosts() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        await _loopback_csrf(client)
        runtime = app.state.runtimes["glm"]
        runtime.config = runtime.config.model_copy(
            update={
                "egress_proxy": True,
                "egress_allow_hosts": ["glm.test", "*.glm.test"],
                "egress_region": "eu",
            }
        )
        response = await client.get("/ui/api/providers")

    assert response.status_code == 200
    provider = response.json()["providers"][0]
    assert provider["egress_proxy"] is True
    assert provider["egress_auth"] == "direct"
    assert provider["egress_allow_hosts"] == ["glm.test", "*.glm.test"]
    assert provider["egress_region"] == "eu"


@pytest.mark.asyncio
async def test_ui_api_providers_reports_egress_regions() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    pool = ProxyPool(
        parse_proxy_urls("http://eu.proxy:8080,https://us.proxy:8443,socks5://sg.proxy:1080"),
        mode=EgressProxyMode.EGRESS,
        regions={
            "http://eu.proxy:8080": "eu",
            "https://us.proxy:8443": "us",
        },
    )
    pool.mark_success(0, 42.5)
    pool.mark_failure(1, "HTTP 407 from http://sentinel-user:sentinel-pass@proxy:8080")
    pool.mark_failure(1, "HTTP 407 from http://sentinel-user:sentinel-pass@proxy:8080")
    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        await _loopback_csrf(client)
        app.state.egress_pool = pool
        response = await client.get("/ui/api/providers")

    assert response.status_code == 200
    egress = response.json()["egress"]
    assert egress["regions"] == {
        "http://eu.proxy:8080": "eu",
        "https://us.proxy:8443": "us",
    }
    assert egress["endpoints_count"] == 3
    assert egress["healthy_count"] == 1
    assert egress["cooldown_count"] == 1
    assert egress["unchecked_count"] == 1
    assert [endpoint["scheme"] for endpoint in egress["endpoints"]] == [
        "http",
        "https",
        "socks5",
    ]
    assert [endpoint["region"] for endpoint in egress["endpoints"]] == ["eu", "us", None]
    assert egress["endpoints"][0]["latency_ms"] == 42.5
    assert egress["endpoints"][1]["healthy"] is False
    assert egress["endpoints"][1]["cooldown_remaining"] > 0
    assert "[redacted]" in egress["endpoints"][1]["last_error"]
    assert egress["endpoints"][2]["healthy"] is None

    rendered = json.dumps(response.json())
    assert "sentinel-user" not in rendered
    assert "sentinel-pass" not in rendered
    assert "username" not in rendered
    assert "password" not in rendered


@pytest.mark.asyncio
async def test_ui_providers_page_renders_read_only_egress_card() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    pool = ProxyPool(
        parse_proxy_urls("http://eu.proxy:8080,https://us.proxy:8443,socks5://sg.proxy:1080"),
        mode=EgressProxyMode.EGRESS,
        regions={
            "http://eu.proxy:8080": "eu",
            "https://us.proxy:8443": "us",
        },
    )
    pool.mark_success(0, 25.0)

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        await _loopback_csrf(client)
        app.state.egress_pool = pool
        app.state.runtimes["glm"].config = app.state.runtimes["glm"].config.model_copy(
            update={
                "egress_proxy": True,
                "egress_allow_hosts": ["glm.test", "*.glm.test"],
                "egress_region": "eu",
            }
        )
        app.state.runtimes["qwen"].config = app.state.runtimes["qwen"].config.model_copy(
            update={"egress_proxy": True, "egress_browser": True}
        )
        app.state.runtimes["deepseek"].config = app.state.runtimes["deepseek"].config.model_copy(
            update={"enabled": False, "egress_proxy": True}
        )
        page = await client.get("/ui/providers")

    assert page.status_code == 200
    html = page.text
    assert "Egress-прокси" in html
    assert "здоровых: <strong>1</strong> из 3" in html
    assert "http://eu.proxy:8080" in html
    assert "https://us.proxy:8443" in html
    assert ">eu</span>" in html
    assert ">us</span>" in html
    assert "без региона" in html
    assert ">SOCKS5</span>" in html
    assert "glm.test, *.glm.test" in html
    assert "все хосты" in html
    assert "Browser egress передаёт cookies" in html
    assert "SOCKS5 используется только для HTTP-транспортов" in html
    assert "Auth/verification" in html
    assert "идут вне egress" in html
    assert "login IP может отличаться от chat через прокси" in html
    assert html.count("идут вне egress") == 1
    assert html.count("<dt>Auth</dt>") == 3
    assert ">direct</dd>" in html
    assert "Только чтение" in html
    assert ">disabled</span>" in html

    card_start = html.index('<section class="egress-card"')
    card_end = html.index('<div class="filterbar"', card_start)
    card = html[card_start:card_end]
    assert "<form" not in card
    assert "<button" not in card
    assert "password" not in card.lower()


@pytest.mark.asyncio
async def test_ui_providers_page_hides_auth_hint_for_disabled_opt_in_only() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    pool = ProxyPool(
        parse_proxy_urls("http://eu.proxy:8080"),
        mode=EgressProxyMode.EGRESS,
    )

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        await _loopback_csrf(client)
        app.state.egress_pool = pool
        app.state.runtimes["glm"].config = app.state.runtimes["glm"].config.model_copy(
            update={"enabled": False, "egress_proxy": True}
        )
        page = await client.get("/ui/providers")

    assert page.status_code == 200
    html = page.text
    assert '<li class="egress-policy">' in html
    assert ">disabled</span>" in html
    assert "Auth/verification" in html
    assert "login IP может отличаться" not in html


@pytest.mark.asyncio
async def test_ui_providers_page_hides_auth_hint_for_qwen_without_browser_egress() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    pool = ProxyPool(
        parse_proxy_urls("http://eu.proxy:8080"),
        mode=EgressProxyMode.EGRESS,
    )

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        await _loopback_csrf(client)
        app.state.egress_pool = pool
        app.state.runtimes["qwen"].config = app.state.runtimes["qwen"].config.model_copy(
            update={"native": "qwen", "egress_proxy": True, "egress_browser": False}
        )
        page = await client.get("/ui/providers")

    assert page.status_code == 200
    html = page.text
    assert '<li class="egress-policy">' in html
    assert "Auth/verification" in html
    assert "login IP может отличаться" not in html


@pytest.mark.asyncio
async def test_ui_providers_page_shows_auth_hint_for_glm_http_egress() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    pool = ProxyPool(
        parse_proxy_urls("http://eu.proxy:8080"),
        mode=EgressProxyMode.EGRESS,
    )

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        await _loopback_csrf(client)
        app.state.egress_pool = pool
        app.state.runtimes["glm"].config = app.state.runtimes["glm"].config.model_copy(
            update={"egress_proxy": True, "egress_browser": False}
        )
        page = await client.get("/ui/providers")

    assert page.status_code == 200
    html = page.text
    assert '<li class="egress-policy">' in html
    assert "login IP может отличаться от chat через прокси" in html


@pytest.mark.asyncio
async def test_ui_providers_page_clarifies_native_egress_policy_labels() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    pool = ProxyPool(
        parse_proxy_urls("http://eu.proxy:8080"),
        mode=EgressProxyMode.EGRESS,
        regions={"http://eu.proxy:8080": "eu"},
    )

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        await _loopback_csrf(client)
        app.state.egress_pool = pool
        app.state.runtimes["glm"].config = app.state.runtimes["glm"].config.model_copy(
            update={"egress_proxy": True, "egress_region": "eu"}
        )
        app.state.runtimes["qwen"].config = app.state.runtimes["qwen"].config.model_copy(
            update={"native": "qwen", "egress_proxy": True, "egress_browser": True}
        )
        app.state.runtimes["deepseek"].config = app.state.runtimes["deepseek"].config.model_copy(
            update={"native": "arena", "name": "Arena", "egress_proxy": True}
        )
        page = await client.get("/ui/providers")

    assert page.status_code == 200
    html = page.text

    def policy_block(name: str) -> str:
        marker = f'<span class="egress-policy__name">{name}</span>'
        start = html.index(marker)
        start = html.rindex('<li class="egress-policy">', 0, start)
        end = html.index("</li>", start)
        return html[start:end]

    generic = policy_block("Glm")
    native_qwen = policy_block("Qwen")
    native_arena = policy_block("Arena")

    assert "<dt>HTTP</dt>" in generic
    assert ">через пул</dd>" in generic
    assert "<dt>Auth</dt>" in generic
    assert "<dt>Browser</dt>" not in generic

    for native in (native_qwen, native_arena):
        assert ">control/catalog</dd>" in native
        assert "<dt>Browser</dt>" in native
        assert "<dt>Auth</dt>" in native
        assert "HTTP control/catalog" in native

    assert ">через пул</dd>" in native_qwen
    assert ">direct</dd>" in native_arena
    assert html.count("<dt>Browser</dt>") == 2
    assert html.count("<dt>Auth</dt>") == 3


@pytest.mark.asyncio
async def test_ui_providers_page_hides_auth_hint_without_egress_providers() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    pool = ProxyPool(
        parse_proxy_urls("http://eu.proxy:8080"),
        mode=EgressProxyMode.EGRESS,
    )

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        await _loopback_csrf(client)
        app.state.egress_pool = pool
        page = await client.get("/ui/providers")

    assert page.status_code == 200
    assert "нет провайдеров с egress_proxy=true" in page.text
    assert "идут вне egress" not in page.text
    assert "<dt>Auth</dt>" not in page.text


@pytest.mark.asyncio
async def test_ui_providers_page_egress_disabled_state() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        await _loopback_csrf(client)
        page = await client.get("/ui/providers")
        api = await client.get("/ui/api/providers")

    assert page.status_code == 200
    assert "Egress-прокси" in page.text
    assert "Пул выключен" in page.text
    assert "FP_PROXY_MODE" in page.text
    assert "config/providers.json" in page.text
    assert ">выключен</span>" in page.text
    assert "Только чтение" not in page.text
    assert api.status_code == 200
    assert api.json()["egress"]["enabled"] is False
    assert api.json()["egress"]["endpoints"] == []
    assert api.json()["egress"]["healthy_count"] == 0
    assert all(provider["egress_auth"] == "direct" for provider in api.json()["providers"])


@pytest.mark.asyncio
async def test_ui_providers_egress_never_renders_credentials() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    pool = ProxyPool(
        parse_proxy_urls("http://sentinel-user:sentinel-pass@proxy:8080"),
        mode=EgressProxyMode.EGRESS,
        failure_threshold=1,
    )
    pool.mark_failure(0, "407 from http://sentinel-user:sentinel-pass@proxy:8080")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        await _loopback_csrf(client)
        app.state.egress_pool = pool
        page = await client.get("/ui/providers")
        api = await client.get("/ui/api/providers")

    for body in (page.text, api.text):
        assert "sentinel-user" not in body
        assert "sentinel-pass" not in body
    assert "http://proxy:8080" in page.text
    assert "[redacted]" in page.text
