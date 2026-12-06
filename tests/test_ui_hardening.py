"""Backend hardening coverage for the local UI (PR review P2/P3)."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from freeproxy.api.body_limit import BodyLimitMiddleware
from freeproxy.logging import LogBuffer
from freeproxy.sanitize import redact_text, safe_url
from freeproxy.ui.security import CSP_POLICY, LoginThrottle, UISessionStore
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
async def test_x_forwarded_proto_only_trusted_for_loopback_peer() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (app, client):
        page = await client.get("/ui")
        csrf = _input_csrf(page.text)
        trusted = await client.post(
            "/ui/login",
            data={"admin_key": ADMIN_KEY, "csrf_token": csrf},
            headers={"Origin": "https://127.0.0.1", "X-Forwarded-Proto": "https"},
        )
        assert trusted.status_code == 303
        trusted_cookie = trusted.headers["set-cookie"].lower()
        assert "secure" in trusted_cookie

        remote = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.0.0.5", 1234)),
            base_url="http://127.0.0.1",
        )
        async with remote:
            remote_page = await remote.get("/ui")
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


@pytest.mark.asyncio
async def test_ui_xss_payloads_are_escaped_in_html() -> None:
    payload = '<script>alert(1)</script><img src=x onerror="alert(2)">'

    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        await _loopback_csrf(client)
        runtime = app.state.runtimes["glm"]
        runtime.config = runtime.config.model_copy(update={"name": payload})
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
