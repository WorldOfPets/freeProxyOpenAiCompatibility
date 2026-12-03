from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from freeproxy.auth.store import (
    TokenStore,
    has_arena_cookie_list,
    has_arena_cookies,
)
from scripts.check_upstreams import main as check_upstreams_main
from scripts.check_upstreams import native_auth_status, native_status

ARENA_COOKIE_DETAIL = "session cookies configured (validity not checked)"
ARENA_MISSING_DETAIL = (
    "Arena cookies missing or incomplete; run `uv run freeproxy-auth login arena`"
)


def _cookie(name: str, value: str = "session") -> dict[str, str]:
    return {"name": name, "value": value, "domain": ".arena.ai", "path": "/"}


def _jwt(payload: dict[str, Any]) -> str:
    def encode(value: dict[str, Any]) -> str:
        raw = json.dumps(value, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{encode({'alg': 'none'})}.{encode(payload)}.signature"


@pytest.mark.parametrize(
    ("cookies", "expected"),
    [
        ([_cookie("arena-auth-prod-v1")], True),
        ([_cookie("arena-auth-prod-v1.0"), _cookie("arena-auth-prod-v1.1")], True),
        (
            [
                _cookie("arena-auth-prod-v1.0"),
                _cookie("arena-auth-prod-v1.1"),
                _cookie("arena-auth-prod-v1.2"),
            ],
            True,
        ),
        ([_cookie("Arena-Auth-Prod-V1.0"), _cookie("ARENA-AUTH-PROD-V1.1")], True),
        ([_cookie("ARENA-AUTH-PROD-V1")], True),
        ([_cookie("arena-auth-prod-v1.foo"), _cookie("arena-auth-prod-v1.bar")], False),
        ([_cookie("arena-auth-prod-v1.٠"), _cookie("arena-auth-prod-v1.١")], False),
        ([_cookie("arena-auth-prod-v1.0"), _cookie("arena-auth-prod-v1.1")], True),
        ([_cookie("arena-auth-prod-v1.0")], False),
        ([_cookie("arena-auth-prod-v1.0", ""), _cookie("arena-auth-prod-v1.1")], False),
        ([], False),
        (None, False),
        ([_cookie("unrelated-cookie")], False),
        ([_cookie("arena-auth-prod-v1", "")], False),
        ([{"name": "arena-auth-prod-v1"}], False),
        ([None, "x", {"name": "arena-auth-prod-v1", "value": "v"}], True),
        ([None, "x", {"name": "arena-auth-prod-v1.0", "value": "v"}], False),
        ("arena-auth-prod-v1", False),
        ({"name": "arena-auth-prod-v1", "value": "session"}, False),
    ],
)
def test_has_arena_cookie_list(cookies: Any, expected: bool) -> None:
    assert has_arena_cookie_list(cookies) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"cookies": [_cookie("arena-auth-prod-v1")]}, True),
        (
            {"cookies": [_cookie("arena-auth-prod-v1.0"), _cookie("arena-auth-prod-v1.1")]},
            True,
        ),
        ({"cookies": [_cookie("arena-auth-prod-v1.0")]}, False),
        ({"cookies": []}, False),
        ({"token": "unused"}, False),
        ({"cookies": "arena-auth-prod-v1"}, False),
        ("x", False),
        (None, False),
    ],
)
def test_has_arena_cookies(value: Any, expected: bool) -> None:
    assert has_arena_cookies(value) is expected


def test_native_status_arena_with_cookies():
    data = {
        "cookies": [_cookie("arena-auth-prod-v1.0"), _cookie("arena-auth-prod-v1.1")],
    }
    assert native_status("arena", data) == (True, ARENA_COOKIE_DETAIL)


def test_native_status_arena_ignores_token_without_cookies():
    assert native_status("arena", {"token": "some-token"}) == (False, ARENA_MISSING_DETAIL)


def test_native_status_arena_rejects_incomplete_cookies():
    data = {"cookies": [_cookie("arena-auth-prod-v1.0")], "token": "some-token"}
    assert native_status("arena", data) == (False, ARENA_MISSING_DETAIL)


def test_native_status_arena_accepts_exact_name_with_stale_token():
    data = {"token": "stale", "cookies": [_cookie("arena-auth-prod-v1", "v")]}
    assert native_status("arena", data) == (True, ARENA_COOKIE_DETAIL)


def test_native_status_arena_rejects_empty_cookies_with_stale_token():
    data = {"token": "stale", "cookies": []}
    assert native_status("arena", data) == (False, ARENA_MISSING_DETAIL)


@pytest.mark.parametrize("native", ["deepseek", "qwen", "glm"])
def test_native_status_token_providers(native: str):
    assert native_status(native, {"token": "jwt"}) == (True, "auth store ok")


def test_native_status_accepts_zai_token():
    assert native_status("glm", {"zai_token": "zai"}) == (True, "auth store ok")


def test_native_status_rejects_expired_token():
    data = {"token": "jwt", "expires_at": 1}
    assert native_status("qwen", data) == (False, "token missing or expired")


def test_native_status_accepts_future_expiry():
    data = {"token": "jwt", "expires_at": 9_999_999_999}
    assert native_status("qwen", data) == (True, "auth store ok")


def test_native_status_rejects_missing_token():
    assert native_status("deepseek", {}) == (False, "token missing or expired")


def test_native_auth_status_reports_unreadable_store(tmp_path: Path):
    path = tmp_path / "tokens.json"
    path.write_text("{not-json", encoding="utf-8")

    ok, detail = native_auth_status(TokenStore(path), "deepseek")

    assert ok is False
    assert detail.startswith("auth store unreadable:")


def test_native_auth_status_reports_non_utf8_store(tmp_path: Path):
    path = tmp_path / "tokens.json"
    path.write_bytes(b'{"providers": {"deepseek": {"token": "\xff"}}}')

    ok, detail = native_auth_status(TokenStore(path), "deepseek")

    assert ok is False
    assert detail.startswith("auth store unreadable:")


def test_checker_reports_non_utf8_store_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    config_path = tmp_path / "providers.json"
    config_path.write_text(
        json.dumps(
            {
                "version": 1,
                "providers": [
                    {
                        "id": "deepseek",
                        "name": "DeepSeek native",
                        "base_url": "http://deepseek.native",
                        "auth_mode": "none",
                        "auth_required": False,
                        "native": "deepseek",
                        "prefix": "deepseek",
                        "enabled": True,
                        "models": ["deepseek-chat"],
                        "default_model": "deepseek-chat",
                    }
                ],
                "aliases": {"auto": ["deepseek/deepseek-chat"]},
            }
        ),
        encoding="utf-8",
    )
    store_path = tmp_path / "tokens.json"
    store_path.write_bytes(b'{"providers": {"deepseek": {"token": "\xff"}}}')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", "client-key-0123456789abcdef")
    monkeypatch.setenv("FP_AUTH_STORE_PATH", str(store_path))
    monkeypatch.setattr(
        sys,
        "argv",
        ["check_upstreams.py", "--config", str(config_path)],
    )

    with pytest.raises(SystemExit) as exc_info:
        check_upstreams_main()

    output = capsys.readouterr().out
    assert exc_info.value.code == 1
    assert "FAIL deepseek: native (auth store unreadable:" in output
    assert "Traceback" not in output


def test_native_auth_status_reads_arena_cookies(tmp_path: Path):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert(
        "arena",
        {
            "token": "",
            "cookies": [_cookie("arena-auth-prod-v1.0"), _cookie("arena-auth-prod-v1.1")],
        },
    )

    ok, detail = native_auth_status(store, "arena")

    assert ok is True
    assert detail == ARENA_COOKIE_DETAIL


def test_arena_status_ignores_stale_token_without_cookies(tmp_path: Path):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("arena", {"token": "stale-token", "cookies": []})
    status = store.status()["arena"]
    assert status["configured"] is False
    assert status["token_length"] == len("stale-token")


def test_arena_status_accepts_cookies_with_stale_token(tmp_path: Path):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert(
        "arena",
        {
            "token": "stale-token",
            "cookies": [_cookie("arena-auth-prod-v1.0"), _cookie("arena-auth-prod-v1.1")],
        },
    )
    status = store.status()["arena"]
    assert status["configured"] is True
    assert status["has_cookies"] is True


def test_arena_status_ignores_expired_jwt_when_cookies_are_valid(tmp_path: Path):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert(
        "arena",
        {
            "token": _jwt({"exp": 1}),
            "cookies": [_cookie("arena-auth-prod-v1.0"), _cookie("arena-auth-prod-v1.1")],
        },
    )
    status = store.status()["arena"]
    assert status["configured"] is True
    assert status["expired"] is False
    assert status["expires_at"] is None


@pytest.mark.parametrize("provider", ["qwen", "arena"])
def test_upsert_empty_token_clears_legacy_expiry(tmp_path: Path, provider: str):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert(provider, {"token": _jwt({"exp": 1})})
    assert (store.provider(provider) or {})["expires_at"] == 1

    store.upsert(provider, {"token": ""})

    assert "expires_at" not in (store.provider(provider) or {})
