"""Security, routing and rendering tests for the local ``/ui`` console."""

from __future__ import annotations

import importlib.resources
import io
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from asgi_lifespan import LifespanManager
from starlette.requests import Request
from starlette.responses import HTMLResponse

from freeproxy.auth.paths import AuthPaths
from freeproxy.auth.store import TokenStore
from freeproxy.chat_sessions import ChatSessionRegistry
from freeproxy.config import ProxyConfig
from freeproxy.logging import LogBuffer, LogBufferHandler, TextFormatter
from freeproxy.main import create_app
from freeproxy.services import admin_ops
from freeproxy.ui import payloads, rendering
from freeproxy.ui.router import _safe_provider_id
from freeproxy.ui.security import CSP_POLICY, UISessionCapacityError, UISessionStore

from .conftest import gateway, make_config, make_provider, make_settings

ADMIN_KEY = "admin-key-0123456789abcdef"
CLIENT_KEY = "test-key-0123456789abcdef"
CSRF_META = re.compile(r'name="csrf-token" content="([^"]+)"')
CSRF_INPUT = re.compile(r'name="csrf_token" value="([^"]+)"')
SESSION_COOKIE = "fp_ui_session"
CHAT_JS_SOURCE = (
    Path(payloads.__file__).resolve().parent.parent / "static" / "ui" / "chat.js"
).read_text(encoding="utf-8")


def _meta_csrf(html: str) -> str:
    match = CSRF_META.search(html)
    assert match is not None
    return match.group(1)


def _input_csrf(html: str) -> str:
    match = CSRF_INPUT.search(html)
    assert match is not None
    return match.group(1)


def _session_from_set_cookie(value: str) -> str:
    match = re.search(rf"{SESSION_COOKIE}=([^;]+)", value)
    assert match is not None
    return match.group(1)


class _FakeChatSessions:
    """Minimal ChatSessionRegistry stand-in for read-only dashboard tests."""

    def __init__(self, **stats: Any) -> None:
        # Sensitive store internals: the overview must drop every one of them.
        self._stats = {
            "path": "/tmp/chat_sessions.json",
            "chat_id": "upstream-chat-sentinel",
            "conversation_key": "fp-conversation-sentinel",
            "covered_hash": "covered-hash-sentinel",
            "salt": "salt-sentinel",
            **stats,
        }

    async def load(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def stats(self) -> dict[str, Any]:
        return dict(self._stats)


async def _login(client: httpx.AsyncClient, admin_key: str = ADMIN_KEY) -> str:
    page = await client.get("/ui")
    assert page.status_code == 200
    response = await client.post(
        "/ui/login",
        data={"admin_key": admin_key, "csrf_token": _input_csrf(page.text)},
    )
    assert response.status_code == 303
    dashboard = await client.get("/ui")
    assert dashboard.status_code == 200
    return _meta_csrf(dashboard.text)


async def _loopback_csrf(client: httpx.AsyncClient) -> str:
    page = await client.get("/ui")
    assert page.status_code == 200
    return _meta_csrf(page.text)


@pytest.mark.asyncio
async def test_admin_key_mode_requires_login_and_does_not_echo_key() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        page = await client.get("/ui")
        assert page.status_code == 200
        assert "Ключ администратора" in page.text
        assert 'data-screen="dashboard"' not in page.text
        assert ADMIN_KEY not in page.text
        assert CLIENT_KEY not in page.text

        wrong = await client.post(
            "/ui/login",
            data={"admin_key": "wrong-key-000000000000", "csrf_token": _input_csrf(page.text)},
        )
        assert wrong.status_code == 401
        assert "Неверный ключ" in wrong.text
        assert "wrong-key-000000000000" not in wrong.text
        assert ADMIN_KEY not in wrong.text

        # The failed login did not authenticate the pre-auth session.
        still_login = await client.get("/ui")
        assert "Ключ администратора" in still_login.text

        csrf = await _login(client)
        dashboard = await client.get("/ui")
        assert dashboard.status_code == 200
        assert 'data-screen="dashboard"' in dashboard.text
        assert "Главная" in dashboard.text
        assert csrf in dashboard.text


@pytest.mark.asyncio
async def test_login_page_hints_how_to_open_localhost_without_admin_key() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        page = await client.get("/ui")

        assert page.status_code == 200
        assert 'class="auth-page"' in page.text
        assert 'action="/ui/login"' in page.text
        assert "Ключ администратора" in page.text
        assert "FP_ADMIN_API_KEY" in page.text
        assert "FP_LOCAL_UI=1" in page.text
        assert "loopback" in page.text
        assert "не сохраняется" in page.text
        assert 'name="csrf_token"' in page.text
        # A hint only: no loopback bypass button, form or query flag.
        assert "local=1" not in page.text
        assert 'name="local"' not in page.text


@pytest.mark.asyncio
async def test_loopback_ui_has_no_login_hint_or_bypass() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        page = await client.get("/ui")

        assert page.status_code == 200
        assert "uv run freeproxy-up" not in page.text
        assert "--keyless-ui" not in page.text
        assert "--local-ui" not in page.text
        assert "local=1" not in page.text
        assert 'name="local"' not in page.text


@pytest.mark.asyncio
async def test_login_rotates_session_and_old_cookie_is_dead() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (app, client):
        page = await client.get("/ui")
        old_session = _session_from_set_cookie(page.headers["set-cookie"])
        login = await client.post(
            "/ui/login",
            data={"admin_key": ADMIN_KEY, "csrf_token": _input_csrf(page.text)},
        )
        new_session = _session_from_set_cookie(login.headers["set-cookie"])
        assert new_session and new_session != old_session

        old_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            cookies={SESSION_COOKIE: old_session},
        )
        async with old_client:
            old_page = await old_client.get("/ui")
        assert old_page.status_code == 200
        assert "Ключ администратора" in old_page.text


@pytest.mark.asyncio
async def test_logout_requires_csrf_and_deletes_the_session() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        csrf = await _login(client)
        blocked = await client.post("/ui/logout")
        assert blocked.status_code == 403
        assert "CSRF" in blocked.text

        gone = await client.post("/ui/logout", data={"csrf_token": csrf})
        assert gone.status_code == 303
        after = await client.get("/ui")
        assert "Ключ администратора" in after.text


@pytest.mark.asyncio
async def test_cookie_flags_and_secure_on_https() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    app = create_app(
        make_settings(),
        make_config(),
        http_transport=httpx.MockTransport(handler),
        start_discovery=False,
    )
    async with (
        LifespanManager(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://127.0.0.1",
        ) as client,
    ):
        page = await client.get("/ui")

    cookie = page.headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert "path=/ui" in cookie
    assert "secure" in cookie
    assert "max-age=28800" in cookie


@pytest.mark.asyncio
async def test_loopback_mode_bootstraps_without_key_and_rejects_forwarding() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        page = await client.get("/ui")
        assert page.status_code == 200
        assert 'data-screen="dashboard"' in page.text
        assert page.headers.get("set-cookie")

        forwarded = await client.get("/ui", headers={"X-Forwarded-For": "203.0.113.10"})
        assert forwarded.status_code == 403
        forwarded_header = await client.get("/ui", headers={"Forwarded": "for=203.0.113.10"})
        assert forwarded_header.status_code == 403
        foreign_host = await client.get("/ui", headers={"Host": "evil.example"})
        assert foreign_host.status_code == 403


@pytest.mark.asyncio
async def test_keyless_ui_and_admin_are_closed_without_local_ui() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(admin_api_key="", local_ui=False)
    async with gateway(settings, make_config(), handler) as (_app, client):
        ui_page = await client.get("/ui")
        assert ui_page.status_code == 403
        assert "ui_forbidden" in ui_page.text

        static = await client.get("/ui/static/app.css")
        assert static.status_code == 403

        denied = await client.get("/admin/status")
        assert denied.status_code == 403
        # Even the header that unlocks local mutations in local mode is refused.
        denied_mutation = await client.get("/admin/status", headers={"X-FreeProxy-Admin": "true"})
        assert denied_mutation.status_code == 403


@pytest.mark.asyncio
async def test_admin_key_mode_still_requires_credentials_from_loopback() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        denied = await client.get("/admin/status")
        assert denied.status_code == 403
        wrong = await client.get("/admin/status", headers={"X-Admin-Key": "wrong-key"})
        assert wrong.status_code == 403

        # The login page must stay reachable so the key can actually be entered,
        # but a pre-auth session must not be treated as authenticated.
        login = await client.get("/ui")
        assert login.status_code == 200
        assert 'action="/ui/login"' in login.text
        session = (await client.get("/ui/api/session")).json()
        assert session["authenticated"] is False
        assert session["admin_key_required"] is True
        assert (await client.get("/ui/api/overview")).status_code == 401


@pytest.mark.asyncio
async def test_local_ui_does_not_bypass_a_configured_admin_key() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(local_ui=True), make_config(), handler) as (_app, client):
        assert (await client.get("/ui")).status_code == 200
        assert (await client.get("/admin/status")).status_code == 403


@pytest.mark.asyncio
async def test_csrf_origin_and_fetch_site_protection() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        csrf = await _loopback_csrf(client)
        missing = await client.post("/ui/api/rate-limit", json={"profile": "safe"})
        assert missing.status_code == 403
        assert missing.json()["error"]["code"] == "csrf_failed"

        wrong = await client.post(
            "/ui/api/rate-limit",
            json={"profile": "safe"},
            headers={"X-CSRF-Token": "nope"},
        )
        assert wrong.status_code == 403

        foreign = await client.post(
            "/ui/api/rate-limit",
            json={"profile": "safe"},
            headers={"X-CSRF-Token": csrf, "Origin": "http://attacker.example"},
        )
        assert foreign.status_code == 403
        assert foreign.json()["error"]["code"] == "origin_rejected"

        cross_site = await client.post(
            "/ui/api/rate-limit",
            json={"profile": "safe"},
            headers={"X-CSRF-Token": csrf, "Sec-Fetch-Site": "cross-site"},
        )
        assert cross_site.status_code == 403

        same_origin = await client.post(
            "/ui/api/rate-limit",
            json={"profile": "safe"},
            headers={"X-CSRF-Token": csrf, "Origin": "http://127.0.0.1"},
        )
        assert same_origin.status_code == 200


@pytest.mark.asyncio
async def test_security_headers_on_ui_and_static_but_not_health() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        for path in ("/ui", "/ui/static/app.css", "/ui/static/theme-init.js"):
            response = await client.get(path)
            assert response.status_code == 200
            headers = response.headers
            assert headers["content-security-policy"] == (
                "default-src 'none'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; font-src 'self'; connect-src 'self' ipc: http://ipc.localhost; "
                "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
            )
            assert headers["x-content-type-options"] == "nosniff"
            assert headers["referrer-policy"] == "no-referrer"
            assert headers["x-frame-options"] == "DENY"
            assert headers["permissions-policy"] == ("camera=(), microphone=(), geolocation=()")
            assert headers["cross-origin-opener-policy"] == "same-origin"
            assert headers["cross-origin-resource-policy"] == "same-origin"
            assert headers["cache-control"] == "no-store"

        for path in ("/health", "/docs"):
            response = await client.get(path)
            assert "content-security-policy" not in response.headers


@pytest.mark.asyncio
async def test_static_asset_and_traversal() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        asset = await client.get("/ui/static/app.js")
        assert asset.status_code == 200
        # Windows mimetypes returns application/javascript for .js; both are valid.
        media_type = asset.headers["content-type"].split(";", 1)[0].strip().lower()
        assert media_type in {"text/javascript", "application/javascript"}

        theme = await client.get("/ui/static/theme-init.js")
        assert theme.status_code == 200
        media_type = theme.headers["content-type"].split(";", 1)[0].strip().lower()
        assert media_type in {"text/javascript", "application/javascript"}
        assert "fp-ui-theme" in theme.text

        chat_format = await client.get("/ui/static/chat-format.js")
        assert chat_format.status_code == 200
        media_type = chat_format.headers["content-type"].split(";", 1)[0].strip().lower()
        assert media_type in {"text/javascript", "application/javascript"}
        assert "export default api" in chat_format.text
        assert "export function parseInline" in chat_format.text
        assert "renderMarkdown" in chat_format.text

        for name in ("api.js", "chat.js", "settings.js", "providers.js", "dashboard.js"):
            module = await client.get(f"/ui/static/{name}")
            assert module.status_code == 200, name
            media_type = module.headers["content-type"].split(";", 1)[0].strip().lower()
            assert media_type in {"text/javascript", "application/javascript"}, name

        assert (await client.get("/ui/static/missing.js")).status_code == 404
        assert (await client.get("/ui/static/../app.css")).status_code == 404
        assert (await client.get("/ui/static/%2e%2e/app.css")).status_code == 404


@pytest.mark.asyncio
async def test_login_throttle_blocks_after_five_failures() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        page = await client.get("/ui")
        csrf = _input_csrf(page.text)
        for index in range(5):
            failed = await client.post(
                "/ui/login",
                data={"admin_key": "wrong-key-000000000000", "csrf_token": csrf},
                headers={"X-Forwarded-For": f"203.0.113.{index}"},
            )
            assert failed.status_code == 401
        blocked = await client.post(
            "/ui/login",
            data={"admin_key": ADMIN_KEY, "csrf_token": csrf},
        )
        assert blocked.status_code == 429


@pytest.mark.asyncio
async def test_rate_limit_switch_validation_and_state() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(
        make_settings(admin_api_key="", rate_limit_profile="balanced"),
        make_config(),
        handler,
    ) as (app, client):
        csrf = await _loopback_csrf(client)
        switched = await client.post(
            "/ui/api/rate-limit",
            json={"profile": "max"},
            headers={"X-CSRF-Token": csrf},
        )
        assert switched.status_code == 200
        body = switched.json()
        assert body["profile"] == "max"
        assert body["client_limits"]["rpm"] == 0
        assert body["restart_required"] == []

        overview = await client.get("/ui/api/overview")
        assert overview.json()["rate_limit"]["profile"] == "max"

        invalid = await client.post(
            "/ui/api/rate-limit",
            json={"profile": "turbo"},
            headers={"X-CSRF-Token": csrf},
        )
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "validation_error"

        app.state.proxy.apply_global_max_concurrency = lambda value: False
        partial = await client.post(
            "/ui/api/rate-limit",
            json={"profile": "safe"},
            headers={"X-CSRF-Token": csrf},
        )
        assert partial.status_code == 202
        assert "global_concurrency" in partial.json()["restart_required"]


@pytest.mark.asyncio
async def test_provider_reset_and_unknown_provider(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    for provider_id, model in (("glm", "glm-4.7"), ("deepseek", "deepseek-chat")):
        await registry.commit(
            provider_id=provider_id,
            conversation_key=f"fp-{provider_id}",
            payload={"messages": [{"role": "user", "content": "hello sticky chat"}]},
            model=model,
            auth_epoch="epoch-1",
            chat_id=f"chat-{provider_id}",
            parent_message_id=f"msg-{provider_id}",
            reply_message={"role": "assistant", "content": f"{provider_id} answer"},
        )

    async with gateway(
        make_settings(admin_api_key=""),
        make_config(),
        handler,
        chat_sessions=registry,
    ) as (app, client):
        csrf = await _loopback_csrf(client)
        app.state.runtimes["glm"].record_failure(status_code=500)
        app.state.runtimes["glm"].record_failure(status_code=500)
        assert app.state.runtimes["glm"].breaker.status()["consecutive_failures"] == 2

        reset = await client.post(
            "/ui/api/providers/glm/reset",
            headers={"X-CSRF-Token": csrf},
        )
        assert reset.status_code == 200
        assert reset.json()["reset"] == ["breaker", "rpm", "daily", "chat_sessions"]
        assert reset.json()["chat_sessions_removed"] == 1
        assert app.state.runtimes["glm"].breaker.status()["consecutive_failures"] == 0
        snapshot = await registry.snapshot()
        assert {entry["provider_id"] for entry in snapshot["entries_detail"]} == {"deepseek"}

        missing = await client.post(
            "/ui/api/providers/nope/reset",
            headers={"X-CSRF-Token": csrf},
        )
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "provider_not_found"


def test_audit_provider_fallback_rejects_control_characters() -> None:
    assert _safe_provider_id("glm") == "glm"
    assert _safe_provider_id("glm\nforged") == "invalid"


@pytest.mark.asyncio
async def test_provider_reset_rejects_control_chars_without_forging_log_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    calls: list[str] = []

    def fake_reset(_state: Any, provider_id: str) -> dict[str, Any]:
        calls.append(provider_id)
        return {"ok": True}

    monkeypatch.setattr(admin_ops, "reset_provider", fake_reset)

    captured = io.StringIO()
    text_handler = logging.StreamHandler(captured)
    text_handler.setFormatter(TextFormatter())
    audit = logging.getLogger("freeproxy.audit")
    audit.addHandler(text_handler)
    try:
        async with gateway(make_settings(), make_config(), handler) as (_app, client):
            csrf = await _login(client)
            # Drop the login audit events so the assertion sees only the reset.
            captured.seek(0)
            captured.truncate(0)
            response = await client.post(
                "/ui/api/providers/glm%0Aforged/reset",
                headers={"X-CSRF-Token": csrf},
            )
    finally:
        audit.removeHandler(text_handler)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "provider_not_found"
    assert calls == []
    output = captured.getvalue()
    assert output.count("\n") == 1
    assert "provider=invalid" in output
    assert "forged" not in output


@pytest.mark.asyncio
async def test_auth_status_and_export_are_sanitized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    token = "store-token-sentinel-000000000000000000"
    paths = AuthPaths(
        store=tmp_path / "tokens.json",
        browser_dir=tmp_path / "browser",
        deepseek_repo=tmp_path / "deepseek-repo",
        qwen_repo=tmp_path / "qwen-repo",
        glm_repo=tmp_path / "glm-repo",
    )
    TokenStore(paths.store).upsert("glm", {"token": token})
    (paths.browser_dir / "glm").mkdir(parents=True)

    export_path = tmp_path / "exports" / "glm" / "upstream.env"
    monkeypatch.setattr(
        admin_ops,
        "export_all",
        lambda store, seen_paths: {"glm": [str(export_path)]},
    )

    settings = make_settings(
        admin_api_key="",
        giga_auth_key="giga-auth-sentinel-000000000000",
        giga_client_id="giga-client-id-sentinel",
    )
    async with gateway(settings, make_config(), handler) as (app, client):
        app.state.auth_paths_loader = lambda: paths
        csrf = await _loopback_csrf(client)

        auth = await client.get("/ui/api/auth")
        assert auth.status_code == 200
        body = auth.json()
        # On Windows tmp_path lives under home, so safe_path returns
        # ~/AppData/.../tokens.json; only the basename is stable across platforms.
        assert Path(body["store"]).name == "tokens.json"
        assert str(tmp_path) not in auth.text
        assert token not in auth.text
        provider = next(item for item in body["providers"] if item["provider"] == "glm")
        assert provider["configured"] is True
        assert provider["profile_present"] is True
        assert body["giga"]["credentials"] == "SET"
        assert "giga-auth-sentinel-000000000000" not in auth.text
        assert "giga-client-id-sentinel" not in auth.text

        exported = await client.post(
            "/ui/api/auth/export",
            headers={"X-CSRF-Token": csrf},
        )
        assert exported.status_code == 200
        assert exported.json() == {
            "ok": True,
            "exported": [{"provider": "glm", "name": "upstream.env"}],
        }
        assert str(tmp_path) not in exported.text
        assert token not in exported.text


@pytest.mark.asyncio
async def test_yandex_auth_page_and_models_are_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    paths = AuthPaths(
        store=tmp_path / "tokens.json",
        browser_dir=tmp_path / "browser",
        deepseek_repo=tmp_path / "deepseek-repo",
        qwen_repo=tmp_path / "qwen-repo",
        glm_repo=tmp_path / "glm-repo",
    )
    TokenStore(paths.store).upsert(
        "yandex",
        {"api_key": "test-yandex-key", "folder_id": "folder-1"},
    )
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

    async with gateway(make_settings(admin_api_key=""), config, handler) as (app, client):
        app.state.auth_paths_loader = lambda: paths
        await _loopback_csrf(client)

        auth_page = await client.get("/ui/auth")
        assert auth_page.status_code == 303
        assert auth_page.headers["location"] == "/ui/providers"
        providers_page = await client.get("/ui/providers")
        assert providers_page.status_code == 200
        assert "test-yandex-key" not in providers_page.text
        assert "folder-1" not in providers_page.text

        auth = (await client.get("/ui/api/auth")).json()
        yandex_auth = next(item for item in auth["providers"] if item["provider"] == "yandex")
        assert yandex_auth["configured"] is True
        assert yandex_auth["has_api_key"] is True
        assert yandex_auth["has_folder_id"] is True
        assert yandex_auth["profile_present"] is False
        assert yandex_auth["source"] == "store"
        assert "test-yandex-key" not in json.dumps(auth)
        assert "folder-1" not in json.dumps(auth)

        models = (await client.get("/ui/api/models")).json()
        assert "yandex/yandexgpt-5.1" in {item["id"] for item in models["models"]}


@pytest.mark.asyncio
async def test_yandex_auth_env_only_is_visible_without_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    monkeypatch.setenv("YANDEX_API_KEY", "env-yandex-key")
    monkeypatch.setenv("YANDEX_FOLDER_ID", "env-folder")
    paths = AuthPaths(
        store=tmp_path / "tokens.json",
        browser_dir=tmp_path / "browser",
        deepseek_repo=tmp_path / "deepseek-repo",
        qwen_repo=tmp_path / "qwen-repo",
        glm_repo=tmp_path / "glm-repo",
    )

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        app.state.auth_paths_loader = lambda: paths
        await _loopback_csrf(client)

        auth = (await client.get("/ui/api/auth")).json()
        yandex_auth = next(item for item in auth["providers"] if item["provider"] == "yandex")
        assert yandex_auth["configured"] is True
        assert yandex_auth["has_api_key"] is True
        assert yandex_auth["has_folder_id"] is True
        assert yandex_auth["source"] == "env"
        serialized = json.dumps(auth)
        assert "env-yandex-key" not in serialized
        assert "env-folder" not in serialized

        page = await client.get("/ui/auth")
        assert page.status_code == 303
        assert page.headers["location"] == "/ui/providers"
        providers_page = await client.get("/ui/providers")
        assert providers_page.status_code == 200
        assert "env-yandex-key" not in providers_page.text
        assert "env-folder" not in providers_page.text


@pytest.mark.asyncio
async def test_yandex_auth_from_dotenv_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "YANDEX_API_KEY=dotenv-yandex-key\nYANDEX_FOLDER_ID=dotenv-folder\n",
        encoding="utf-8",
    )
    paths = AuthPaths(
        store=tmp_path / "tokens.json",
        browser_dir=tmp_path / "browser",
        deepseek_repo=tmp_path / "deepseek-repo",
        qwen_repo=tmp_path / "qwen-repo",
        glm_repo=tmp_path / "glm-repo",
    )

    async with gateway(
        make_settings(admin_api_key=""),
        make_config(),
        handler,
        yandex_env=None,
    ) as (app, client):
        app.state.auth_paths_loader = lambda: paths
        await _loopback_csrf(client)

        auth = (await client.get("/ui/api/auth")).json()
        ui_yandex = next(item for item in auth["providers"] if item["provider"] == "yandex")
        assert ui_yandex["configured"] is True
        assert ui_yandex["source"] == "env"

        admin = await client.get("/admin/auth")
        assert admin.status_code == 200
        admin_yandex = admin.json()["providers"]["yandex"]
        assert admin_yandex["configured"] is True
        assert admin_yandex["source"] == "env"

        for response in (auth, admin.json()):
            serialized = json.dumps(response)
            assert "dotenv-yandex-key" not in serialized
            assert "dotenv-folder" not in serialized

    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    paths = AuthPaths(
        store=tmp_path / "tokens.json",
        browser_dir=tmp_path / "browser",
        deepseek_repo=tmp_path / "deepseek-repo",
        qwen_repo=tmp_path / "qwen-repo",
        glm_repo=tmp_path / "glm-repo",
    )
    base = make_config()
    yandex = make_provider(
        "yandex",
        base_url="https://yandex.test/v1",
        prefix="yandex",
        models=["yandexgpt-5.1"],
        default_model="yandexgpt-5.1",
        api_key="config-yandex-key",
        auth_mode="api-key",
        folder_id="config-folder",
        model_template="gpt://{folder}/{model}",
        discover_models=False,
        rewrite_response_model=True,
        health_url="https://yandex.test/v1/models",
    )
    config = ProxyConfig(providers=[*base.providers, yandex], aliases=base.aliases)

    async with gateway(make_settings(admin_api_key=""), config, handler) as (app, client):
        app.state.auth_paths_loader = lambda: paths
        await _loopback_csrf(client)

        auth = (await client.get("/ui/api/auth")).json()
        yandex_auth = next(item for item in auth["providers"] if item["provider"] == "yandex")
        assert yandex_auth["configured"] is True
        assert yandex_auth["source"] == "config"
        serialized = json.dumps(auth)
        assert "config-yandex-key" not in serialized
        assert "config-folder" not in serialized


@pytest.mark.asyncio
async def test_auth_store_error_is_safe(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    paths = AuthPaths(store=tmp_path / "tokens.json", browser_dir=tmp_path / "browser")
    paths.store.write_text("{not json", encoding="utf-8")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        app.state.auth_paths_loader = lambda: paths
        await _loopback_csrf(client)
        response = await client.get("/ui/api/auth")
        assert response.status_code == 200
        assert response.json()["error"]
        assert str(tmp_path) not in response.text


@pytest.mark.asyncio
async def test_models_and_opencode_config() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(admin_api_key="", api_keys="client-key-sentinel-000000000000")
    async with gateway(settings, make_config(), handler) as (_app, client):
        await _loopback_csrf(client)
        models = (await client.get("/ui/api/models")).json()
        assert models["default_alias"] == "auto"
        assert [item["name"] for item in models["aliases"]] == ["auto", "coding"]
        assert {item["id"] for item in models["models"]} >= {
            "auto",
            "coding",
            "glm/glm-4.7",
            "qwen/qwen3.7-max",
        }

        response = await client.get("/ui/api/opencode-config")
        assert response.status_code == 200
        body = response.json()
        assert body["filename"] == "opencode.jsonc"
        assert body["base_url"] == "http://127.0.0.1:8080/v1"
        assert body["models"] == ["auto", "coding"]
        assert body["anonymous_mode"] is False
        assert "client-key-sentinel-000000000000" not in response.text
        assert CLIENT_KEY not in response.text

        without_comments = "\n".join(
            line for line in body["content"].splitlines() if not line.strip().startswith("//")
        )
        parsed = json.loads(without_comments)
        provider = parsed["providers"]["freeproxy"]
        assert parsed["model"] == "freeproxy/auto"
        assert provider["env"] == ["FREEPROXY_API_KEY"]
        assert provider["settings"]["baseURL"] == "http://127.0.0.1:8080/v1"
        assert provider["compatibility"]["maxTokensField"] == "max_tokens"
        assert set(provider["models"]) == {"auto", "coding"}
        assert "FREEPROXY_API_KEY=local" not in body["content"]


@pytest.mark.asyncio
async def test_opencode_config_mentions_anonymous_placeholder() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(admin_api_key="", api_keys="", allow_anonymous=True)
    async with gateway(settings, make_config(), handler) as (_app, client):
        await _loopback_csrf(client)
        body = (await client.get("/ui/api/opencode-config")).json()
        assert body["anonymous_mode"] is True
        assert "FREEPROXY_API_KEY=local" in body["content"]
        without_comments = "\n".join(
            line for line in body["content"].splitlines() if not line.strip().startswith("//")
        )
        json.loads(without_comments)


@pytest.mark.asyncio
async def test_secrets_never_reach_html_json_or_logs(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(
            200,
            content=b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\ndata: [DONE]\n\n',
            headers={"content-type": "text/event-stream"},
        )

    client_key = "client-sentinel-0123456789abcdef"
    admin_key = "admin-sentinel-0123456789abcdef"
    store_token = "store-sentinel-0123456789abcdef"
    paths = AuthPaths(store=tmp_path / "tokens.json", browser_dir=tmp_path / "browser")
    TokenStore(paths.store).upsert("glm", {"token": store_token})

    settings = make_settings(admin_api_key=admin_key, api_keys=client_key)
    async with gateway(settings, make_config(), handler) as (app, client):
        app.state.auth_paths_loader = lambda: paths
        csrf = await _login(client, admin_key)

        logger = logging.getLogger("freeproxy.ui-test")
        logger.warning(
            "upstream failed: Authorization: Bearer %s token=%s cookie: %s",
            client_key,
            store_token,
            "session-cookie-sentinel",
        )
        logger.warning("admin key=%s", admin_key)

        responses: list[str] = []
        for path in (
            "/ui",
            "/ui/providers",
            "/ui/models",
            "/ui/settings",
            "/ui/logs",
            "/ui/playground",
            "/ui/opencode",
            "/ui/api/overview",
            "/ui/api/providers",
            "/ui/api/models",
            "/ui/api/auth",
            "/ui/api/logs",
            "/ui/api/opencode-config",
            "/ui/api/opencode/status",
            "/ui/api/verifications",
        ):
            response = await client.get(path)
            assert response.status_code == 200, (path, response.text)
            responses.append(response.text)

        checked = await client.post(
            "/ui/api/providers/glm/check",
            headers={"X-CSRF-Token": csrf},
        )
        assert checked.status_code == 200
        responses.append(checked.text)

        exported = await client.post(
            "/ui/api/auth/export",
            headers={"X-CSRF-Token": csrf},
        )
        assert exported.status_code == 200
        responses.append(exported.text)

        stream = await client.post(
            "/ui/api/test-chat",
            json={"model": "auto", "prompt": "проверка", "max_tokens": 5},
            headers={"X-CSRF-Token": csrf},
        )
        assert stream.status_code == 200
        responses.append(stream.text)

    for sentinel in (
        client_key,
        admin_key,
        store_token,
        "session-cookie-sentinel",
        "glm-upstream-key",
        "deepseek-upstream-key",
    ):
        for body in responses:
            assert sentinel not in body


def test_packaged_templates_and_static_assets() -> None:
    package = importlib.resources.files("freeproxy")
    template = package / "templates" / "ui" / "base.html"
    static = package / "static" / "ui" / "app.css"
    theme_init = package / "static" / "ui" / "theme-init.js"
    assert template.is_file()
    assert static.is_file()
    assert theme_init.is_file()
    text = template.read_text(encoding="utf-8")
    chat_format = package / "static" / "ui" / "chat-format.js"
    assert chat_format.is_file()
    chat_format_text = chat_format.read_text(encoding="utf-8")
    assert "export default api" in chat_format_text
    assert "export function parseInline" in chat_format_text
    assert "renderMarkdown" in chat_format_text
    assert "csrf-token" in text
    assert 'type="module" src="/ui/static/app.js"' in text
    assert "/ui/static/theme-init.js" in text
    assert "fp-ui-theme" in theme_init.read_text(encoding="utf-8")
    for name in (
        "api.js",
        "chat.js",
        "dashboard.js",
        "logs.js",
        "models.js",
        "opencode.js",
        "providers.js",
        "settings.js",
        "shell.js",
        "state.js",
        "storage.js",
        "ui.js",
    ):
        assert (package / "static" / "ui" / name).is_file(), name
    assert (package / "templates" / "ui" / "settings.html").is_file()


def test_ui_fonts_are_self_hosted_and_licensed() -> None:
    package = importlib.resources.files("freeproxy")
    ui = package / "static" / "ui"
    fonts = ui / "fonts"
    css = (ui / "app.css").read_text(encoding="utf-8")

    assert "@font-face" in css
    assert "IBM Plex Sans" in css
    assert "IBM Plex Mono" in css
    assert "fonts.googleapis.com" not in css
    assert "fonts.gstatic.com" not in css
    assert "@import" not in css

    for name in (
        "IBMPlexSans-Variable-cyrillic.woff2",
        "IBMPlexSans-Variable-latin.woff2",
        "IBMPlexMono-Regular-cyrillic.woff2",
        "IBMPlexMono-Regular-latin.woff2",
        "IBMPlexMono-Medium-cyrillic.woff2",
        "IBMPlexMono-Medium-latin.woff2",
    ):
        data = (fonts / name).read_bytes()
        assert data[:4] == b"wOF2", name
        assert len(data) > 4_000, name

    license_text = (fonts / "LICENSE-IBMPlex.txt").read_text(encoding="utf-8")
    assert "SIL OPEN FONT LICENSE" in license_text
    assert "IBM Corp." in license_text


@pytest.mark.asyncio
async def test_ui_font_asset_is_served_locally() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (
        _app,
        client,
    ):
        response = await client.get("/ui/static/fonts/IBMPlexSans-Variable-cyrillic.woff2")
    assert response.status_code == 200
    assert response.content[:4] == b"wOF2"


def test_shell_and_settings_ship_gateway_pause_hooks() -> None:
    package = importlib.resources.files("freeproxy")
    base = (package / "templates" / "ui" / "base.html").read_text(encoding="utf-8")
    settings = (package / "templates" / "ui" / "settings.html").read_text(encoding="utf-8")
    shell = (package / "static" / "ui" / "shell.js").read_text(encoding="utf-8")
    settings_js = (package / "static" / "ui" / "settings.js").read_text(encoding="utf-8")

    assert "data-gateway-block" in base
    assert "data-gateway-pause-toggle" in base
    assert "data-gateway-pause-label" in base
    assert 'apiPost("/ui/api/gateway-pause", { paused' in shell
    assert "data-settings-pause-input" in settings
    assert "Пауза шлюза" in settings
    assert 'apiPost("/ui/api/gateway-pause", { paused: target })' in settings_js


@pytest.mark.asyncio
async def test_chat_sessions_summary_defaults_without_registry() -> None:
    summary = await payloads._chat_sessions_summary(SimpleNamespace(runtimes={}))  # noqa: SLF001

    assert summary == {
        "enabled_providers": [],
        "entries": 0,
        "active_leases": 0,
        "max_entries": 0,
        "loaded": False,
    }


@pytest.mark.asyncio
async def test_overview_reports_sticky_chat_counts_without_identifiers() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    registry = _FakeChatSessions(entries=3, active_leases=1, max_entries=256, loaded=True)
    async with gateway(
        make_settings(admin_api_key=""), make_config(), handler, chat_sessions=registry
    ) as (app, client):
        glm = app.state.runtimes["glm"]
        glm.config = glm.config.model_copy(update={"chat_reuse": True})
        await _loopback_csrf(client)
        response = await client.get("/ui/api/overview")

    assert response.status_code == 200
    assert response.json()["chat_sessions"] == {
        "enabled_providers": ["glm"],
        "entries": 3,
        "active_leases": 1,
        "max_entries": 256,
        "loaded": True,
    }
    for sentinel in (
        "/tmp/chat_sessions.json",
        "upstream-chat-sentinel",
        "fp-conversation-sentinel",
        "covered-hash-sentinel",
        "salt-sentinel",
    ):
        assert sentinel not in response.text


@pytest.mark.asyncio
async def test_chat_sticky_hint_is_disabled_without_chat_reuse() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        await _loopback_csrf(client)
        page = await client.get("/ui/playground")
        overview = (await client.get("/ui/api/overview")).json()

    assert page.status_code == 200
    assert "data-chat-sticky-hint" in page.text
    assert overview["chat_sessions"]["enabled_providers"] == []
    chat_js = CHAT_JS_SOURCE
    assert "entry.chat_reuse === true" in chat_js
    assert "Продолжение на стороне сервиса не используется" in chat_js


@pytest.mark.asyncio
async def test_chat_sticky_hint_and_overview_counts_without_identifiers() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    registry = _FakeChatSessions(entries=4, active_leases=2, max_entries=64, loaded=True)
    async with gateway(
        make_settings(admin_api_key=""), make_config(), handler, chat_sessions=registry
    ) as (app, client):
        qwen = app.state.runtimes["qwen"]
        qwen.config = qwen.config.model_copy(update={"chat_reuse": True})
        await _loopback_csrf(client)
        response = await client.get("/ui/api/overview")
        page = await client.get("/ui/playground")

    assert response.status_code == 200
    assert response.json()["chat_sessions"] == {
        "enabled_providers": ["qwen"],
        "entries": 4,
        "active_leases": 2,
        "max_entries": 64,
        "loaded": True,
    }
    for sentinel in (
        "/tmp/chat_sessions.json",
        "upstream-chat-sentinel",
        "fp-conversation-sentinel",
        "covered-hash-sentinel",
        "salt-sentinel",
    ):
        assert sentinel not in response.text
        assert sentinel not in page.text
    assert page.status_code == 200
    assert "data-chat-sticky-hint" in page.text
    chat_js = CHAT_JS_SOURCE
    assert "Сервис продолжает диалог на своей стороне" in chat_js
    assert "aliases.some" in chat_js


# Mirrors the consecutive-failure threshold in providers/base.py so raising it
# there fails this helper instead of silently leaving the breaker closed.
BREAKER_FAILURE_THRESHOLD = 3


def _warn_state(app: Any) -> None:
    """Open the GLM breaker so a breaker notice renders in the status strip."""
    for _ in range(BREAKER_FAILURE_THRESHOLD):
        app.state.runtimes["glm"].record_failure(status_code=503)
    assert app.state.runtimes["glm"].breaker.status()["open"] is True


@pytest.mark.asyncio
async def test_dashboard_uses_a_single_home_status_panel_without_attention_card() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    package = importlib.resources.files("freeproxy")
    dashboard_js = (package / "static" / "ui" / "dashboard.js").read_text(encoding="utf-8")
    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        _warn_state(app)
        await _loopback_csrf(client)
        response = await client.get("/ui/api/overview")
        page = await client.get("/ui")

    assert page.status_code == 200
    assert response.status_code == 200
    assert response.json()["providers"]["breaker_open"] == 1
    assert 'className: "panel home-status"' in dashboard_js
    assert dashboard_js.count('className: "panel home-status"') == 1
    assert "attention-title" not in dashboard_js
    assert "Требует внимания" not in page.text
    assert 'id="attention-title"' not in page.text


@pytest.mark.asyncio
async def test_dashboard_paused_state_is_rendered_by_the_home_status_panel() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    package = importlib.resources.files("freeproxy")
    dashboard_js = (package / "static" / "ui" / "dashboard.js").read_text(encoding="utf-8")
    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, client):
        _warn_state(app)
        csrf = await _loopback_csrf(client)
        paused = await client.post(
            "/ui/api/gateway-pause",
            json={"paused": True},
            headers={"X-CSRF-Token": csrf},
        )
        assert paused.status_code == 200
        assert paused.json() == {"paused": True}
        response = await client.get("/ui/api/overview")
        page = await client.get("/ui")

    assert page.status_code == 200
    assert response.json()["gateway_paused"] is True
    assert "data-home-status-pill" in dashboard_js
    assert "subscribeGateway(applyGateway)" in dashboard_js
    assert "const paused = Boolean(snapshot && snapshot.paused);" in dashboard_js
    assert 'label.textContent = paused ? "На паузе" : "Работает";' in dashboard_js
    assert "renderPrimary(paused);" in dashboard_js
    assert "overview.gateway_paused" in dashboard_js
    assert "attention-title" not in dashboard_js
    assert "Требует внимания" not in page.text


def test_settings_rate_limit_controls_keep_facts_and_warning() -> None:
    """Settings owns the rate-limit profile; facts and the max warning stay in sync."""
    package = importlib.resources.files("freeproxy")
    settings = (package / "templates" / "ui" / "settings.html").read_text(encoding="utf-8")
    script = (package / "static" / "ui" / "settings.js").read_text(encoding="utf-8")

    for value in ('value="safe"', 'value="balanced"', 'value="max"'):
        assert value in settings
    assert "data-limit-input" in settings
    assert "data-limit-facts" in settings
    assert "data-limit-warning" in settings
    assert "data-limit-error" in settings
    assert "Профиль лимитов" in settings
    assert "Новый профиль применится после текущих запросов." in settings
    assert 'apiPost("/ui/api/rate-limit", { profile: target })' in script
    assert 'limitWarning.hidden = activeProfile !== "max"' in script
    assert "rate.limits" in script
    assert "limitError.hidden = false" in script
    assert "item.checked = item.value === activeProfile" in script


def test_theme_bootstrap_precedes_stylesheet_and_dark_is_default() -> None:
    package = importlib.resources.files("freeproxy")
    base = (package / "templates" / "ui" / "base.html").read_text(encoding="utf-8")
    css = (package / "static" / "ui" / "app.css").read_text(encoding="utf-8")
    theme_init = (package / "static" / "ui" / "theme-init.js").read_text(encoding="utf-8")
    settings = (package / "templates" / "ui" / "settings.html").read_text(encoding="utf-8")

    assert '<html lang="ru" data-theme="dark">' in base
    bootstrap = '<script src="/ui/static/theme-init.js"></script>'
    stylesheet = '<link rel="stylesheet" href="/ui/static/app.css">'
    assert bootstrap in base
    assert stylesheet in base
    assert base.index(bootstrap) < base.index(stylesheet)
    assert 'var theme = "dark";' in theme_init
    assert 'stored === "light" || stored === "dark"' in theme_init
    assert "data-theme-toggle" not in base
    assert ':root[data-theme="dark"]' in css
    assert ':root[data-theme="light"]' in css
    assert "color-scheme: dark" in css
    assert "data-theme-input" in settings
    assert 'value="dark"' in settings and 'value="light"' in settings
    assert "Тёмная тема включена по умолчанию." in settings


@pytest.mark.asyncio
async def test_navigation_routes_and_playground_page_are_renamed() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (
        _app,
        client,
    ):
        dashboard = await client.get("/ui")
        assert dashboard.status_code == 200
        nav_start = dashboard.text.index('<nav class="nav"')
        nav = dashboard.text[nav_start : dashboard.text.index("</nav>", nav_start)]
        expected_nav = (
            ("/ui", "Главная"),
            ("/ui/providers", "Сервисы"),
            ("/ui/models", "Модели"),
            ("/ui/playground", "Чат"),
            ("/ui/opencode", "OpenCode"),
            ("/ui/logs", "Журнал"),
        )
        for href, label in expected_nav:
            assert f'href="{href}"' in nav
            assert f">{label}</a>" in nav
        assert 'href="/ui/settings"' in dashboard.text
        assert ">Настройки</a>" in dashboard.text
        assert nav.index('href="/ui"') < nav.index('href="/ui/providers"')
        assert nav.index('href="/ui/providers"') < nav.index('href="/ui/models"')

        chat = await client.get("/ui/playground")
        assert chat.status_code == 200
        assert "<title>Чат — FreeProxyAPI</title>" in chat.text
        assert "<h1>Чат</h1>" in chat.text
        assert "Тестовый чат" not in chat.text
        assert 'class="nav__link" href="/ui/playground" aria-current="page"' in chat.text


def test_pages_have_no_inline_script_or_style() -> None:
    template_dir = importlib.resources.files("freeproxy") / "templates" / "ui"
    names = sorted(
        entry.name
        for entry in template_dir.iterdir()
        if entry.is_file() and entry.name.endswith(".html")
    )
    assert "base.html" in names
    assert "settings.html" in names
    assert "icons.html" in names
    assert "auth.html" not in names
    for name in names:
        text = (template_dir / name).read_text(encoding="utf-8")
        assert "<style" not in text, name
        assert "style=" not in text, name
        assert "onclick=" not in text, name
        assert "onerror=" not in text, name
        assert "onload=" not in text, name
        for match in re.finditer(r"<script\b[^>]*>", text):
            assert "src=" in match.group(0), name
        assert "http://cdn" not in text, name
        assert "https://cdn" not in text, name


def test_all_ui_templates_parse() -> None:
    template_dir = importlib.resources.files("freeproxy") / "templates" / "ui"
    for entry in sorted(template_dir.iterdir(), key=lambda item: item.name):
        if not entry.is_file() or not entry.name.endswith(".html"):
            continue
        rendering.templates.env.parse(
            entry.read_text(encoding="utf-8"),
            name=entry.name,
        )


def test_log_buffer_ring_and_redaction() -> None:
    buffer = LogBuffer(maxlen=3)

    def record(message: str, level: int = logging.WARNING, **extra: Any) -> logging.LogRecord:
        item = logging.LogRecord("freeproxy.test", level, __file__, 1, message, (), None)
        for key, value in extra.items():
            setattr(item, key, value)
        return item

    buffer.add(record("one", logging.INFO))
    buffer.add(
        record(
            "Authorization: Bearer abcdefghijklmnop token=supersecret sk-abcdefghijkl",
            logging.INFO,
        )
    )
    buffer.add(record("three", provider="glm", status_code=429))
    buffer.add(record("four", level=logging.ERROR, provider="qwen"))

    assert buffer.size == 3
    entries = buffer.page(after=0, limit=10)[0]
    assert [entry["seq"] for entry in entries] == [2, 3, 4]
    assert "abcdefghijklmnop" not in entries[0]["message"]
    assert "supersecret" not in entries[0]["message"]
    assert "sk-abcdefghijkl" not in entries[0]["message"]
    assert "[redacted]" in entries[0]["message"]

    after = buffer.page(after=2)[0]
    assert [entry["seq"] for entry in after] == [3, 4]
    assert [entry["seq"] for entry in buffer.page(level="warning")[0]] == [3]
    assert [entry["seq"] for entry in buffer.page(provider="qwen")[0]] == [4]
    assert [entry["seq"] for entry in buffer.page(after=3, level="error")[0]] == [4]

    exc = record("failed")
    exc.exc_info = (ValueError, ValueError("boom-secret"), None)
    entry = buffer.add(exc)
    assert entry["exception_type"] == "ValueError"
    rendered = json.dumps(entry)
    assert "Traceback" not in rendered
    assert "boom-secret" not in rendered
    assert buffer.page(after=0)[1] == 5


def test_log_buffer_tail_returns_latest_matching_window() -> None:
    buffer = LogBuffer(maxlen=500)

    for index in range(1, 251):
        level = logging.ERROR if index % 10 == 0 else logging.INFO
        provider = "qwen" if index % 2 == 0 else "glm"
        item = logging.LogRecord("freeproxy.test", level, __file__, 1, f"m{index}", (), None)
        item.provider = provider
        buffer.add(item)

    entries, next_after, size = buffer.page(tail=True, limit=200)
    assert [entry["seq"] for entry in entries] == list(range(51, 251))
    assert next_after == 250
    assert size == 250

    errors, errors_after, _ = buffer.page(tail=True, limit=5, level="error")
    assert [entry["seq"] for entry in errors] == [210, 220, 230, 240, 250]
    assert errors_after == 250

    qwen, qwen_after, _ = buffer.page(tail=True, limit=3, provider="qwen")
    assert [entry["seq"] for entry in qwen] == [246, 248, 250]
    assert qwen_after == 250

    empty, empty_after, _ = buffer.page(tail=True, limit=5, provider="missing")
    assert empty == []
    assert empty_after == 250

    tail_with_after, after_value, _ = buffer.page(tail=True, limit=2, after=300)
    assert [entry["seq"] for entry in tail_with_after] == [249, 250]
    assert after_value == 300

    default, default_after, _ = buffer.page(after=0, limit=200)
    assert [entry["seq"] for entry in default] == list(range(1, 201))
    assert default_after == 200

    empty_buffer = LogBuffer()
    assert empty_buffer.page(tail=True, after=7) == ([], 7, 0)


@pytest.mark.asyncio
async def test_logs_api_filters_and_after() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(
        make_settings(admin_api_key="", log_level="ERROR"), make_config(), handler
    ) as (app, client):
        await _loopback_csrf(client)
        buffer = app.state.log_buffer
        assert buffer is not None

        def record(message: str, level: int, **extra: Any) -> logging.LogRecord:
            item = logging.LogRecord("freeproxy.test", level, __file__, 1, message, (), None)
            for key, value in extra.items():
                setattr(item, key, value)
            return item

        buffer.add(record("first", logging.INFO, provider="glm"))
        buffer.add(record("second", logging.WARNING, provider="qwen"))
        buffer.add(record("third", logging.ERROR, provider="glm"))

        response = await client.get("/ui/api/logs", params={"after": 0, "limit": 2})
        assert response.status_code == 200
        body = response.json()
        assert len(body["entries"]) == 2
        assert body["next_after"] == body["entries"][-1]["seq"]
        assert body["buffer_size"] == 3

        warnings = await client.get("/ui/api/logs", params={"level": "warning"})
        assert [entry["message"] for entry in warnings.json()["entries"]] == ["second"]

        glm = await client.get("/ui/api/logs", params={"provider": "glm", "after": 0})
        assert [entry["message"] for entry in glm.json()["entries"]] == ["first", "third"]

        tail = await client.get("/ui/api/logs", params={"after": glm.json()["next_after"]})
        assert tail.json()["entries"] == []


@pytest.mark.asyncio
async def test_logs_api_tail_returns_latest_and_default_stays_chronological() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(
        make_settings(admin_api_key="", log_level="ERROR"), make_config(), handler
    ) as (app, client):
        await _loopback_csrf(client)
        buffer = app.state.log_buffer
        for index in range(1, 6):
            item = logging.LogRecord(
                "freeproxy.test", logging.INFO, __file__, 1, f"m{index}", (), None
            )
            buffer.add(item)

        default = await client.get("/ui/api/logs", params={"limit": 2})
        assert default.status_code == 200
        assert [entry["message"] for entry in default.json()["entries"]] == ["m1", "m2"]

        tail = await client.get("/ui/api/logs", params={"tail": 1, "limit": 2})
        assert tail.status_code == 200
        body = tail.json()
        assert [entry["message"] for entry in body["entries"]] == ["m4", "m5"]
        assert body["next_after"] == body["entries"][-1]["seq"]

        poll = await client.get("/ui/api/logs", params={"after": body["next_after"]})
        assert poll.json()["entries"] == []

        item = logging.LogRecord("freeproxy.test", logging.INFO, __file__, 1, "m6", (), None)
        buffer.add(item)
        newer = await client.get("/ui/api/logs", params={"after": body["next_after"]})
        assert [entry["message"] for entry in newer.json()["entries"]] == ["m6"]

    async with gateway(make_settings(), make_config(), handler) as (_app, authed_client):
        unauthorized = await authed_client.get("/ui/api/logs", params={"tail": 1})
        assert unauthorized.status_code == 401


@pytest.mark.asyncio
async def test_api_session_pre_auth_and_after_login() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        no_session = await client.get("/ui/api/session")
        assert no_session.status_code == 401
        assert no_session.json()["error"]["code"] == "session_required"

        page = await client.get("/ui")
        pre = await client.get("/ui/api/session")
        assert pre.status_code == 200
        pre_body = pre.json()
        assert pre_body["authenticated"] is False
        assert pre_body["admin_key_required"] is True
        assert pre_body["csrf_token"]
        assert page.headers.get("set-cookie")

        login = await client.post(
            "/ui/login",
            data={
                "admin_key": ADMIN_KEY,
                "csrf_token": pre_body["csrf_token"],
            },
        )
        assert login.status_code == 303

        after = await client.get("/ui/api/session")
        after_body = after.json()
        assert after_body["authenticated"] is True
        assert after_body["csrf_token"] != pre_body["csrf_token"]


@pytest.mark.asyncio
async def test_api_session_is_authenticated_in_loopback_mode() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        await client.get("/ui")
        body = (await client.get("/ui/api/session")).json()
        assert body["authenticated"] is True
        assert body["admin_key_required"] is False
        assert body["csrf_token"]


def test_session_store_ttl_cap_and_rotation() -> None:
    now = [0.0]
    store = UISessionStore(ttl_seconds=10, max_sessions=2, clock=lambda: now[0])

    first = store.create()
    second = store.create()
    assert len(store) == 2
    third = store.create()
    assert len(store) == 2
    assert first.id not in {session.id for session in (second, third)}

    rotated = store.rotate(second.id, authenticated=True)
    assert rotated.id != second.id
    assert store.get(second.id) is None
    assert store.get(rotated.id) is rotated
    assert rotated.authenticated is True

    now[0] = 11.0
    assert store.get(rotated.id) is None
    assert len(store) == 0


def test_repeated_create_app_does_not_duplicate_log_handlers() -> None:
    root = logging.getLogger()
    config = make_config()
    create_app(make_settings(), config, start_discovery=False)
    create_app(make_settings(), config, start_discovery=False)

    buffers = [handler for handler in root.handlers if isinstance(handler, LogBufferHandler)]
    assert len(buffers) == 1


@pytest.mark.asyncio
async def test_root_advertises_ui() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        response = await client.get("/")
        assert response.json()["ui"] == "/ui"


@pytest.mark.asyncio
async def test_origin_accepts_tls_proxy_scheme_but_not_foreign_host() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(trust_proxy_headers=True), make_config(), handler) as (
        _app,
        client,
    ):
        csrf = await _login(client)
        proxied = await client.post(
            "/ui/api/rate-limit",
            json={"profile": "safe"},
            headers={
                "X-CSRF-Token": csrf,
                "Origin": "https://127.0.0.1",
                "X-Forwarded-Proto": "https",
            },
        )
        assert proxied.status_code == 200

        foreign = await client.post(
            "/ui/api/rate-limit",
            json={"profile": "safe"},
            headers={
                "X-CSRF-Token": csrf,
                "Origin": "https://attacker.example",
                "X-Forwarded-Proto": "https",
            },
        )
        assert foreign.status_code == 403
        assert foreign.json()["error"]["code"] == "origin_rejected"


@pytest.mark.asyncio
async def test_secure_cookie_behind_trusted_tls_proxy() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(trust_proxy_headers=True), make_config(), handler) as (
        _app,
        client,
    ):
        page = await client.get("/ui", headers={"X-Forwarded-Proto": "https"})
        assert page.status_code == 200
        assert "secure" in page.headers["set-cookie"].lower()


def test_sanitizers_remove_credentials_and_absolute_paths() -> None:
    from freeproxy.sanitize import redact_text, safe_path, safe_url

    assert safe_url("http://user:pass@example.test:8080/v1?x=1") == (
        "http://example.test:8080/v1?x=1"
    )
    assert safe_url("not a url") == ""
    assert safe_path("secrets/tokens.json") == "secrets/tokens.json"
    assert "/" not in safe_path("/etc/passwd")
    assert safe_path("/etc/passwd") == "passwd"

    redacted = redact_text(
        "Authorization: Bearer abcdefghijklmnop cookie: sid token=supersecret "
        "api_key=another sk-abcdefghijkl admin key=final"
    )
    for secret in (
        "abcdefghijklmnop",
        "sid",
        "supersecret",
        "another",
        "sk-abcdefghijkl",
        "final",
    ):
        assert secret not in redacted
    assert "max_tokens=10" in redact_text("max_tokens=10")


@pytest.mark.asyncio
async def test_native_form_login_accepts_null_origin() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        page = await client.get("/ui")
        response = await client.post(
            "/ui/login",
            data={"admin_key": ADMIN_KEY, "csrf_token": _input_csrf(page.text)},
            headers={"Origin": "null"},
        )

        assert response.status_code == 303
        assert response.headers["location"] == "/ui"
        cookie = response.headers.get("set-cookie", "")
        assert cookie.startswith(f"{SESSION_COOKIE}=")
        assert "HttpOnly" in cookie

        dashboard = await client.get("/ui")
        assert dashboard.status_code == 200
        assert 'data-screen="dashboard"' in dashboard.text


@pytest.mark.asyncio
async def test_null_origin_still_requires_a_valid_csrf_token() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        page = await client.get("/ui")
        csrf = _input_csrf(page.text)

        missing = await client.post(
            "/ui/login",
            data={"admin_key": ADMIN_KEY},
            headers={"Origin": "null"},
        )
        assert missing.status_code == 403
        assert "CSRF" in missing.text

        wrong = await client.post(
            "/ui/login",
            data={"admin_key": ADMIN_KEY, "csrf_token": "wrong-token"},
            headers={"Origin": "NULL"},
        )
        assert wrong.status_code == 403
        assert "CSRF" in wrong.text

        # The failed attempts did not authenticate the pre-auth session.
        assert "Вход в консоль" in (await client.get("/ui")).text
        # A later native submit with the real token still works.
        success = await client.post(
            "/ui/login",
            data={"admin_key": ADMIN_KEY, "csrf_token": csrf},
            headers={"Origin": "null"},
        )
        assert success.status_code == 303


@pytest.mark.asyncio
async def test_foreign_origin_is_rejected_even_with_valid_csrf() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        page = await client.get("/ui")
        response = await client.post(
            "/ui/login",
            data={"admin_key": ADMIN_KEY, "csrf_token": _input_csrf(page.text)},
            headers={"Origin": "https://evil.example"},
        )
        assert response.status_code == 403
        assert "Origin" in response.text
        assert "Вход в консоль" in (await client.get("/ui")).text


@pytest.mark.asyncio
async def test_native_form_logout_accepts_null_origin() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        csrf = await _login(client)
        response = await client.post(
            "/ui/logout",
            data={"csrf_token": csrf},
            headers={"Origin": "null"},
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/ui/login"
        assert "Вход в консоль" in (await client.get("/ui")).text


def test_session_store_protects_authenticated_sessions_from_preauth_flood() -> None:
    store = UISessionStore(max_sessions=2)
    admin = store.create(authenticated=True)
    first_preauth = store.create()
    assert len(store) == 2

    second_preauth = store.create()
    assert len(store) == 2
    assert store.get(admin.id) is admin
    assert store.get(first_preauth.id) is None
    assert store.get(second_preauth.id) is second_preauth

    third_preauth = store.create()
    assert store.get(admin.id) is admin
    assert store.get(second_preauth.id) is None
    assert store.get(third_preauth.id) is third_preauth


def test_session_store_refuses_to_evict_authenticated_sessions() -> None:
    store = UISessionStore(max_sessions=2)
    first = store.create(authenticated=True)
    second = store.create(authenticated=True)

    with pytest.raises(UISessionCapacityError):
        store.create()
    with pytest.raises(UISessionCapacityError):
        store.create(authenticated=True)
    with pytest.raises(UISessionCapacityError):
        store.rotate("missing-session", authenticated=False)

    assert store.get(first.id) is first
    assert store.get(second.id) is second
    assert len(store) == 2


@pytest.mark.asyncio
async def test_admin_session_survives_preauth_flood() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (app, client):
        await _login(client)
        admin_session = client.cookies.get(SESSION_COOKIE)
        assert admin_session
        app.state.ui_sessions.max_sessions = 2

        for _ in range(6):
            flood_client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1",
            )
            async with flood_client:
                page = await flood_client.get("/ui")
            assert page.status_code == 200

        assert app.state.ui_sessions.get(admin_session) is not None
        dashboard = await client.get("/ui")
        assert dashboard.status_code == 200
        assert 'data-screen="dashboard"' in dashboard.text


@pytest.mark.asyncio
async def test_capacity_full_of_authenticated_sessions_returns_503() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), make_config(), handler) as (app, client):
        await _login(client)
        admin_session = client.cookies.get(SESSION_COOKIE)
        app.state.ui_sessions.max_sessions = 1

        flood_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
        )
        async with flood_client:
            blocked = await flood_client.get("/ui")

        assert blocked.status_code == 503
        assert blocked.headers["content-type"].startswith("text/html")
        assert "ui_capacity" in blocked.text
        assert app.state.ui_sessions.get(admin_session) is not None
        assert (await client.get("/ui")).status_code == 200


def test_log_buffer_handler_skips_self_polling() -> None:
    buffer = LogBuffer()
    handler = LogBufferHandler(buffer)

    poll = logging.LogRecord("freeproxy.request", logging.INFO, __file__, 1, "request", (), None)
    poll.path = "/ui/api/logs"
    handler.emit(poll)
    assert buffer.size == 0

    api = logging.LogRecord("freeproxy.request", logging.INFO, __file__, 1, "request", (), None)
    api.path = "/v1/chat/completions"
    handler.emit(api)
    assert buffer.size == 1

    ui_page = logging.LogRecord("freeproxy.request", logging.INFO, __file__, 1, "request", (), None)
    ui_page.path = "/ui/logs"
    handler.emit(ui_page)
    assert buffer.size == 2


def test_request_id_is_not_treated_as_a_bare_secret() -> None:
    from freeproxy.sanitize import redact_text

    request_id = "a" * 32
    verification_id = "c" * 32
    long_token = "b" * 32
    record = logging.LogRecord(
        "freeproxy.test",
        logging.WARNING,
        __file__,
        1,
        f"failed with {long_token}",
        (),
        None,
    )
    record.request_id = request_id
    record.verification_id = verification_id

    buffer = LogBuffer()
    entry = buffer.add(record)
    assert entry["request_id"] == request_id
    assert entry["verification_id"] == verification_id
    assert long_token not in entry["message"]
    assert "[redacted]" in entry["message"]
    assert redact_text(request_id, redact_bare_tokens=False) == request_id
    assert redact_text(request_id) == "[redacted]"


@pytest.mark.asyncio
async def test_static_assets_follow_loopback_boundary() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        normal = await client.get("/ui/static/app.css")
        assert normal.status_code == 200
        blocked = await client.get(
            "/ui/static/app.css",
            headers={"Host": "evil.example"},
        )
        assert blocked.status_code == 403
        assert "Forbidden" in blocked.text

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        allowed = await client.get(
            "/ui/static/app.css",
            headers={"Host": "evil.example"},
        )
        assert allowed.status_code == 200


@pytest.mark.asyncio
async def test_unhandled_ui_page_errors_are_html_and_api_errors_json() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async def boom() -> None:
        raise RuntimeError("sentinel-exception-body")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (app, _client):
        app.add_api_route("/ui/_boom", boom, methods=["GET"], include_in_schema=False)
        app.add_api_route("/ui/api/_boom", boom, methods=["GET"], include_in_schema=False)

        raw = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://127.0.0.1",
        )
        async with raw:
            page = await raw.get("/ui/_boom")
            api = await raw.get("/ui/api/_boom")

        assert page.status_code == 500
        assert page.headers["content-type"].startswith("text/html")
        assert "Внутренняя ошибка UI." in page.text
        assert "sentinel-exception-body" not in page.text

        assert api.status_code == 500
        assert api.headers["content-type"].startswith("application/json")
        assert api.json()["error"]["code"] == "internal_error"
        assert "sentinel-exception-body" not in api.text

        for response in (page, api):
            assert response.headers["content-security-policy"] == CSP_POLICY
            assert response.headers["x-frame-options"] == "DENY"
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["cache-control"] == "no-store"

        buffer = app.state.log_buffer
        assert buffer is not None
        entries = buffer.snapshot()
        assert "sentinel-exception-body" not in json.dumps(entries)
        assert "ui.unhandled_error" in {entry.get("event") for entry in entries}


def test_render_sets_admin_key_required_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(make_settings(), make_config(), start_discovery=False)
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/ui",
        "headers": [],
        "app": app,
        "state": {},
        "client": ("127.0.0.1", 1),
    }
    captured: dict[str, Any] = {}

    def fake_template_response(
        request: Request,
        name: str,
        context: dict[str, Any] | None = None,
        status_code: int = 200,
        **_kwargs: Any,
    ) -> HTMLResponse:
        captured.update(context or {})
        return HTMLResponse("ok", status_code=status_code)

    monkeypatch.setattr(rendering.templates, "TemplateResponse", fake_template_response)
    response = rendering.render(Request(scope), "error.html", {})
    assert response.status_code == 200
    assert captured["admin_key_required"] is True


def test_default_store_survives_260_preauth_flood() -> None:
    store = UISessionStore()
    admin = store.create(authenticated=True)

    for _ in range(260):
        store.create(authenticated=False)

    assert store.get(admin.id) is admin
    assert len(store) == store.max_sessions == 256


@pytest.mark.asyncio
async def test_logs_self_poll_does_not_consume_ring_buffer() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    settings = make_settings(admin_api_key="", log_level="INFO")
    async with gateway(settings, make_config(), handler) as (app, client):
        await _loopback_csrf(client)
        buffer = app.state.log_buffer
        before = buffer.size

        await client.get("/ui/api/logs")
        assert buffer.size == before

        await client.get("/ui/api/overview")
        assert buffer.size == before + 1


def test_rotate_preauth_to_authenticated_works_at_capacity_one() -> None:
    store = UISessionStore(max_sessions=1)
    preauth = store.create(authenticated=False)
    authenticated = store.rotate(preauth.id, authenticated=True)

    assert store.get(preauth.id) is None
    assert store.get(authenticated.id) is authenticated
    assert authenticated.authenticated is True
    assert len(store) == 1
