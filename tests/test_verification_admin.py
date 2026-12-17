from __future__ import annotations

import asyncio
import json

import pytest

from freeproxy.api.admin import _prepare_payload
from freeproxy.auth.paths import AuthPaths
from freeproxy.egress import EgressProxyMode, ProxyPool, parse_proxy_urls
from freeproxy.verification.broker import VerificationNotFound, VerificationStateError
from freeproxy.verification.detector import VerificationSignal
from freeproxy.verification.models import VerificationAction, VerificationReason

from .conftest import gateway, make_settings
from .test_verification_gateway import ADMIN_HEADERS, _config, _verification_error

SIGNAL = VerificationSignal(
    reason=VerificationReason.CAPTCHA,
    action=VerificationAction.BROWSER_CAPTCHA,
    code="captcha_failed",
)


async def _make_session(app, *, provider: str = "glm", request_id: str = "req-admin"):
    return await app.state.verification_broker.request(
        provider=provider,
        signal=SIGNAL,
        request_id=request_id,
        model="glm-4.7",
        route="glm/glm-4.7",
    )


@pytest.mark.asyncio
async def test_list_get_prepare_complete_and_cancel(tmp_path, auth_headers):
    async def handler(request):
        raise AssertionError("no upstream call expected")

    settings = make_settings()
    async with gateway(settings, _config(), handler) as (app, client):
        app.state.auth_paths_loader = lambda: AuthPaths(
            store=tmp_path / "tokens.json",
            browser_dir=tmp_path / "browser",
        )
        session = await _make_session(app)

        listed = await client.get("/admin/verifications", headers=ADMIN_HEADERS)
        assert listed.status_code == 200
        payload = listed.json()
        assert payload["count"] == 1
        assert payload["verifications"][0]["id"] == session.id
        assert payload["verifications"][0]["command"].startswith("uv run freeproxy-verify")
        assert str(tmp_path) not in listed.text

        filtered = await client.get(
            "/admin/verifications",
            params={"provider": "qwen"},
            headers=ADMIN_HEADERS,
        )
        assert filtered.json()["count"] == 0

        detail = await client.get(f"/admin/verifications/{session.id}", headers=ADMIN_HEADERS)
        assert detail.status_code == 200
        assert detail.json()["status"] == "pending"

        prepared = await client.post(
            f"/admin/verifications/{session.id}/prepare", headers=ADMIN_HEADERS
        )
        assert prepared.status_code == 200
        prepared_body = prepared.json()
        assert prepared_body["status"] == "awaiting_human"
        assert prepared_body["profile_dir"] == str(tmp_path / "browser" / "glm")
        assert prepared_body["profile"]["store_path"] == str(tmp_path / "tokens.json")
        assert prepared_body["instructions"]
        assert "browser_channel" in prepared_body
        assert "chrome_path" not in prepared_body
        assert "chrome_path" not in prepared_body["profile"]

        completed = await client.post(
            f"/admin/verifications/{session.id}/complete", headers=ADMIN_HEADERS
        )
        assert completed.status_code == 200
        assert completed.json()["session"]["status"] == "completed"

        second = await _make_session(app, request_id="req-admin-2")
        cancelled = await client.post(
            f"/admin/verifications/{second.id}/cancel", headers=ADMIN_HEADERS
        )
        assert cancelled.status_code == 200
        assert cancelled.json()["session"]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_prepare_payload_uses_profile_allowlist(tmp_path, auth_headers):
    async def handler(request):
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), _config(), handler) as (app, _client):
        session = await _make_session(app)
        profile = {
            "store_path": "tokens.json",
            "profile_dir": "browser/glm",
            "browser_channel": "chrome",
            "timeout_seconds": 600,
            "chrome_path": "C:/secret/chrome.exe",
            "unexpected": "drop-me",
        }

        payload = _prepare_payload(session, profile)

        assert payload["profile"] == {
            "store_path": "tokens.json",
            "profile_dir": "browser/glm",
            "browser_channel": "chrome",
            "timeout_seconds": 600,
        }
        assert payload["profile_dir"] == "browser/glm"
        assert payload["store_path"] == "tokens.json"
        assert "chrome_path" not in payload["profile"]
        assert "unexpected" not in payload["profile"]


@pytest.mark.asyncio
async def test_unknown_session_and_invalid_status(tmp_path, auth_headers):
    async def handler(request):
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), _config(), handler) as (_app, client):
        missing = await client.get("/admin/verifications/ver_missing", headers=ADMIN_HEADERS)
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "verification_not_found"

        invalid = await client.get(
            "/admin/verifications", params={"status": "nope"}, headers=ADMIN_HEADERS
        )
        assert invalid.status_code == 400
        assert invalid.json()["error"]["code"] == "invalid_verification_status"


@pytest.mark.asyncio
async def test_admin_endpoints_require_admin_key(auth_headers):
    async def handler(request):
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), _config(), handler) as (_app, client):
        missing = await client.get("/admin/verifications")
        assert missing.status_code == 403
        wrong = await client.get(
            "/admin/verifications", headers={"X-Admin-Key": "wrong-key-000000000000"}
        )
        assert wrong.status_code == 403
        # A client API key is not an admin key.
        bearer = await client.get("/admin/verifications", headers=auth_headers)
        assert bearer.status_code == 403


@pytest.mark.asyncio
async def test_loopback_admin_post_requires_csrf_header(tmp_path):
    async def handler(request):
        raise AssertionError("no upstream call expected")

    settings = make_settings(admin_api_key="")
    async with gateway(settings, _config(), handler) as (app, client):
        session = await _make_session(app)
        blocked = await client.post(f"/admin/verifications/{session.id}/prepare")
        assert blocked.status_code == 403
        allowed = await client.post(
            f"/admin/verifications/{session.id}/prepare",
            headers={"X-FreeProxy-Admin": "true"},
        )
        assert allowed.status_code == 200


@pytest.mark.asyncio
async def test_prepare_is_idempotent_and_conflicts_are_safe(tmp_path, auth_headers):
    async def handler(request):
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), _config(), handler) as (app, client):
        app.state.auth_paths_loader = lambda: AuthPaths(store=tmp_path / "tokens.json")
        session = await _make_session(app)
        assert (
            await client.post(f"/admin/verifications/{session.id}/prepare", headers=ADMIN_HEADERS)
        ).status_code == 200
        assert (
            await client.post(f"/admin/verifications/{session.id}/prepare", headers=ADMIN_HEADERS)
        ).status_code == 200
        await client.post(f"/admin/verifications/{session.id}/complete", headers=ADMIN_HEADERS)
        conflict = await client.post(
            f"/admin/verifications/{session.id}/cancel", headers=ADMIN_HEADERS
        )
        assert conflict.status_code == 409


@pytest.mark.asyncio
async def test_verification_required_error_does_not_leak_profile_path(tmp_path, auth_headers):
    async def handler(request):
        return _verification_error()

    settings = make_settings(
        verification_mode="async",
        verification_hold_seconds=10,
        verification_ttl_seconds=30,
    )
    async with gateway(settings, _config(alias=["glm/glm-4.7"]), handler) as (app, client):
        app.state.auth_paths_loader = lambda: AuthPaths(
            store=tmp_path / "tokens.json",
            browser_dir=tmp_path / "secret-browser",
        )
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
            headers=auth_headers,
        )
        assert response.status_code == 503
        assert str(tmp_path) not in response.text
        assert "secret-browser" not in response.text
        assert "tokens.json" not in response.text


@pytest.mark.asyncio
async def test_admin_status_and_providers_expose_egress_pool(auth_headers):
    async def handler(request):
        raise AssertionError("no upstream call expected")

    pool = ProxyPool(
        parse_proxy_urls("http://proxy-user:proxy-secret@proxy.test:8080,http://proxy.test:8081"),
        mode=EgressProxyMode.EGRESS,
    )
    async with gateway(make_settings(), _config(), handler) as (app, client):
        app.state.egress_pool = pool

        status_response = await client.get("/admin/status", headers=ADMIN_HEADERS)
        assert status_response.status_code == 200
        status_payload = status_response.json()
        egress = status_payload["egress_proxy"]
        assert egress["enabled"] is True
        assert egress["mode"] == "egress"
        assert [item["safe_url"] for item in egress["endpoints"]] == [
            "http://proxy.test:8080",
            "http://proxy.test:8081",
        ]
        for endpoint in egress["endpoints"]:
            assert "username" not in endpoint
            assert "password" not in endpoint
            assert "httpx_proxy" not in endpoint
            assert endpoint["scheme"] in {"http", "https", "socks5", "socks5h"}
            assert "region" in endpoint

        providers_response = await client.get("/admin/providers", headers=ADMIN_HEADERS)
        assert providers_response.status_code == 200
        providers_body = providers_response.json()
        assert providers_body["egress_proxy"] == egress
        assert providers_body["providers"]
        assert all(item["egress_proxy"] is False for item in providers_body["providers"])
        assert all(item["egress_browser"] is False for item in providers_body["providers"])
        assert all(item["egress_allow_hosts"] is None for item in providers_body["providers"])
        assert all(item["egress_region"] is None for item in providers_body["providers"])
        assert all(item["egress_browser"] is False for item in status_payload["providers"])
        assert all(item["egress_allow_hosts"] is None for item in status_payload["providers"])
        assert all(item["egress_region"] is None for item in status_payload["providers"])

        rendered = json.dumps(status_payload)
        for secret in ("proxy-user", "proxy-secret", "httpx_proxy"):
            assert secret not in rendered


@pytest.mark.asyncio
async def test_admin_egress_is_disabled_without_a_pool(auth_headers):
    async def handler(request):
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), _config(), handler) as (_app, client):
        status_payload = (await client.get("/admin/status", headers=ADMIN_HEADERS)).json()
        providers_payload = (await client.get("/admin/providers", headers=ADMIN_HEADERS)).json()

    expected = {"enabled": False, "mode": "off", "endpoints": []}
    assert status_payload["egress_proxy"] == expected
    assert providers_payload["egress_proxy"] == expected


@pytest.mark.asyncio
async def test_status_and_stats_include_verification_metrics(auth_headers):
    async def handler(request):
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(), _config(), handler) as (app, client):
        session = await _make_session(app)
        status = await client.get("/admin/status", headers=ADMIN_HEADERS)
        assert status.json()["verifications"]["pending"] == 1
        assert status.json()["verification"]["mode"] == "hybrid"
        stats = await client.get("/admin/stats", headers=ADMIN_HEADERS)
        snapshot = stats.json()
        assert snapshot["verification_sessions"] == 1
        assert snapshot["verification_requests"] == 0
        assert snapshot["verification_by_reason"] == {}
        await app.state.verification_broker.cancel(session.id)


@pytest.mark.asyncio
async def test_missing_session_object_raises_broker_not_found():
    broker_missing = VerificationNotFound("ver_missing")
    assert broker_missing.session_id == "ver_missing"


@pytest.mark.asyncio
async def test_prepare_and_complete_delegate_profile_controller(tmp_path, auth_headers):
    async def handler(request):
        raise AssertionError("no upstream call expected")

    class Controller:
        def __init__(self) -> None:
            self.released = 0
            self.resumed = 0

        async def release_profile(self) -> None:
            self.released += 1

        async def resume_profile(self) -> None:
            self.resumed += 1

    async with gateway(make_settings(), _config(), handler) as (app, client):
        app.state.auth_paths_loader = lambda: AuthPaths(store=tmp_path / "tokens.json")
        controller = Controller()
        runtime = app.state.runtimes["glm"]
        runtime.profile_controller = controller
        session = await _make_session(app)

        prepared = await client.post(
            f"/admin/verifications/{session.id}/prepare", headers=ADMIN_HEADERS
        )
        assert prepared.status_code == 200
        assert controller.released == 1
        completed = await client.post(
            f"/admin/verifications/{session.id}/complete", headers=ADMIN_HEADERS
        )
        assert completed.status_code == 200
        assert controller.resumed == 1

        second = await _make_session(app, request_id="req-admin-3")
        cancelled = await client.post(
            f"/admin/verifications/{second.id}/cancel", headers=ADMIN_HEADERS
        )
        assert cancelled.status_code == 200
        assert controller.resumed == 2


@pytest.mark.asyncio
async def test_prepare_release_failure_leaves_session_pending(tmp_path, auth_headers, caplog):
    async def handler(request):
        raise AssertionError("no upstream call expected")

    class FailingController:
        def __init__(self) -> None:
            self.resumed = 0

        async def release_profile(self) -> None:
            raise RuntimeError("profile locked")

        async def resume_profile(self) -> None:
            self.resumed += 1

    caplog.set_level("INFO", logger="freeproxy.audit")
    async with gateway(make_settings(), _config(), handler) as (app, client):
        app.state.auth_paths_loader = lambda: AuthPaths(store=tmp_path / "tokens.json")
        controller = FailingController()
        app.state.runtimes["glm"].profile_controller = controller
        session = await _make_session(app)

        prepared = await client.post(
            f"/admin/verifications/{session.id}/prepare", headers=ADMIN_HEADERS
        )
        assert prepared.status_code == 503
        assert prepared.json()["error"]["code"] == "provider_unavailable"
        current = await client.get(f"/admin/verifications/{session.id}", headers=ADMIN_HEADERS)
        assert current.json()["status"] == "pending"
        assert controller.resumed == 0
        opened = [
            record
            for record in caplog.records
            if getattr(record, "event", None) == "verification.opened"
            and getattr(record, "verification_id", None) == session.id
        ]
        assert opened == []


@pytest.mark.asyncio
async def test_prepare_broker_failure_after_release_resumes_profile(
    tmp_path, auth_headers, monkeypatch
):
    async def handler(request):
        raise AssertionError("no upstream call expected")

    class Controller:
        def __init__(self) -> None:
            self.released = 0
            self.resumed = 0

        async def release_profile(self) -> None:
            self.released += 1

        async def resume_profile(self) -> None:
            self.resumed += 1

    async with gateway(make_settings(), _config(), handler) as (app, client):
        app.state.auth_paths_loader = lambda: AuthPaths(store=tmp_path / "tokens.json")
        controller = Controller()
        app.state.runtimes["glm"].profile_controller = controller
        session = await _make_session(app)

        async def fail_prepare(session_id: str, *, actor: str = "cli"):
            raise VerificationStateError("session changed while preparing")

        monkeypatch.setattr(app.state.verification_broker, "prepare", fail_prepare)
        prepared = await client.post(
            f"/admin/verifications/{session.id}/prepare", headers=ADMIN_HEADERS
        )
        assert prepared.status_code == 409
        assert prepared.json()["error"]["code"] == "verification_conflict"
        assert (controller.released, controller.resumed) == (1, 1)


@pytest.mark.asyncio
async def test_hint_matches_action(tmp_path, auth_headers):
    from freeproxy.verification.instructions import hint_for

    wait_hint = hint_for("glm", "waf_ip", "wait")
    env_hint = hint_for("giga", "auth", "env_config")
    browser_hint = hint_for("qwen", "captcha", "browser_captcha")
    assert "freeproxy-verify" not in wait_hint
    assert "wait" in wait_hint.lower()
    assert "freeproxy-verify" not in env_hint
    assert "GIGA_AUTH_KEY" in env_hint
    assert "freeproxy-verify --provider qwen" in browser_hint


def test_glm_challenge_hint_says_automatic_solving_is_unsupported():
    from freeproxy.verification.instructions import hint_for, instruction_for

    hint = hint_for("glm", "captcha", "env_config")
    instruction = instruction_for("glm", "captcha", "env_config")
    assert "automatic captcha solving is not supported" in hint
    assert "captcha_verify_param" in hint
    assert "DeepSeek" in hint
    assert "автоматическое решение captcha не поддерживается" in instruction
    assert "captcha_verify_param" in instruction
    assert "DeepSeek, Qwen" in instruction
    assert "freeproxy-verify" not in hint


def test_glm_auth_none_hint_says_login_does_not_help():
    from freeproxy.verification.instructions import hint_for, instruction_for

    hint = hint_for("glm", "auth", "none")
    instruction = instruction_for("glm", "auth", "none")
    assert "not chat-capable" in hint
    assert "login" in hint
    assert "DeepSeek" in hint
    assert "no HITL session is created for GLM" in hint
    assert "не станет chat-capable" in instruction
    assert "вход в аккаунт" in instruction
    assert "DeepSeek, Qwen" in instruction
    assert "freeproxy-verify" not in hint
    assert "freeproxy-verify" not in instruction


def test_glm_waf_none_hint_does_not_suggest_glm_verify():
    from freeproxy.verification.instructions import hint_for, instruction_for

    hint = hint_for("glm", "waf", "none")
    instruction = instruction_for("glm", "waf", "none")
    assert "WAF challenges" in hint
    assert "captcha_verify_param" in hint
    assert "DeepSeek" in hint
    assert "no HITL session is created" in hint
    assert "WAF-проверка" in instruction
    assert "captcha_verify_param" in instruction
    assert "DeepSeek, Qwen" in instruction
    assert "freeproxy-verify" not in hint
    assert "freeproxy-verify" not in instruction


@pytest.mark.parametrize("provider", ["qwen", "deepseek", "arena"])
def test_provider_not_configured_hints_use_auth_login_not_verify(provider):
    from freeproxy.verification.instructions import (
        provider_not_configured_hint,
        provider_not_configured_instruction,
    )

    hint = provider_not_configured_hint(provider, "browser_login")
    instruction = provider_not_configured_instruction(provider, "browser_login")
    login = f"uv run freeproxy-auth login {provider}"
    assert login in hint
    assert "uv run freeproxy-auth status" in hint
    assert login in instruction
    assert "uv run freeproxy-auth status" in instruction
    assert "freeproxy-verify" not in hint
    assert "freeproxy-verify" not in instruction
    assert "Chrome" not in instruction
    assert "терминал" not in instruction.lower()


def test_provider_not_configured_preserves_glm_and_env_texts():
    from freeproxy.verification.instructions import (
        provider_not_configured_hint,
        provider_not_configured_instruction,
    )

    glm_hint = provider_not_configured_hint("glm", "none")
    glm_instruction = provider_not_configured_instruction("glm", "none")
    assert "not chat-capable" in glm_hint
    assert "no HITL session is created for GLM" in glm_hint
    assert "не станет chat-capable" in glm_instruction
    assert "HITL-сессия для GLM не создаётся" in glm_instruction

    giga_hint = provider_not_configured_hint("giga", "env_config")
    giga_instruction = provider_not_configured_instruction("giga", "env_config")
    assert "GIGA_AUTH_KEY" in giga_hint
    assert "GIGA_CLIENT_ID/GIGA_CLIENT_SECRET" in giga_hint
    assert "GIGA_AUTH_KEY" in giga_instruction
    assert "GIGA_CA_BUNDLE" in giga_instruction
    assert ".env" in giga_instruction
    assert "freeproxy-verify" not in giga_hint
    assert "freeproxy-verify" not in giga_instruction

    yandex_hint = provider_not_configured_hint("yandex", "env_config")
    yandex_instruction = provider_not_configured_instruction("yandex", "env_config")
    assert ".env" in yandex_hint
    assert ".env" in yandex_instruction
    assert "freeproxy-verify" not in yandex_hint
    assert "freeproxy-verify" not in yandex_instruction


def test_glm_zai_token_passes_auth_validation(tmp_path):
    from freeproxy.auth.store import TokenStore
    from freeproxy.verification.browser import validate_refreshed_credentials

    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("glm", {"zai_token": "legacy-zai-token"})
    ok, detail = validate_refreshed_credentials("glm", store.path)
    assert ok is True
    assert detail == ""


@pytest.mark.parametrize("expires_at", [float("inf"), float("nan")])
def test_auth_validation_tolerates_non_finite_expiry(tmp_path, expires_at):
    """``POST /admin/verifications/{id}/complete`` must not 500 on bad ``expires_at``."""
    from freeproxy.verification.browser import validate_refreshed_credentials

    store_path = tmp_path / "tokens.json"
    store_path.write_text(
        json.dumps(
            {
                "version": 1,
                "providers": {"deepseek": {"token": "opaque", "expires_at": expires_at}},
            }
        ),
        encoding="utf-8",
    )

    ok, detail = validate_refreshed_credentials("deepseek", store_path)

    assert ok is True
    assert detail == ""


def test_auth_validation_keeps_negative_expiry_expired(tmp_path):
    """A finite negative timestamp is still a past expiry, so it stays fail-closed."""
    from freeproxy.verification.browser import validate_refreshed_credentials

    store_path = tmp_path / "tokens.json"
    store_path.write_text(
        json.dumps(
            {
                "version": 1,
                "providers": {"deepseek": {"token": "opaque", "expires_at": -1}},
            }
        ),
        encoding="utf-8",
    )

    ok, detail = validate_refreshed_credentials("deepseek", store_path)

    assert ok is False
    assert "still expired" in detail


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [KeyboardInterrupt(), asyncio.CancelledError()])
async def test_prepare_base_exception_after_release_resumes_profile(
    tmp_path, auth_headers, monkeypatch, error
):
    async def handler(request):
        raise AssertionError("no upstream call expected")

    class Controller:
        def __init__(self) -> None:
            self.released = 0
            self.resumed = 0

        async def release_profile(self) -> None:
            self.released += 1

        async def resume_profile(self) -> None:
            self.resumed += 1

    async with gateway(make_settings(), _config(), handler) as (app, client):
        app.state.auth_paths_loader = lambda: AuthPaths(store=tmp_path / "tokens.json")
        controller = Controller()
        app.state.runtimes["glm"].profile_controller = controller
        session = await _make_session(app)

        async def fail_prepare(session_id: str, *, actor: str = "cli"):
            raise error

        monkeypatch.setattr(app.state.verification_broker, "prepare", fail_prepare)
        with pytest.raises(type(error)):
            await client.post(f"/admin/verifications/{session.id}/prepare", headers=ADMIN_HEADERS)
        assert (controller.released, controller.resumed) == (1, 1)
