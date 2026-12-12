from __future__ import annotations

import json
import re

import pytest

from freeproxy.auth.paths import AuthPaths
from freeproxy.auth.store import TokenStore
from freeproxy.verification.browser import capture_provider

from ._platform import make_dir_link_or_skip


def test_upsert_assigns_and_rotates_auth_epoch(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")

    first = store.upsert("deepseek", {"token": "dummy-token"})
    epoch = first["auth_epoch"]
    assert re.fullmatch(r"[0-9a-f]{32}", epoch)

    second = store.upsert("deepseek", {"token": "dummy-token"})
    assert second["auth_epoch"] != epoch
    assert store.provider("deepseek")["auth_epoch"] == second["auth_epoch"]


def test_upsert_can_preserve_auth_epoch(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")
    epoch = store.upsert("glm", {"token": "dummy-token"})["auth_epoch"]

    updated = store.upsert("glm", {"token": "dummy-token-2"}, rotate_auth_epoch=False)

    assert updated["auth_epoch"] == epoch
    assert store.provider("glm")["auth_epoch"] == epoch


def test_upsert_preserve_does_not_add_epoch_to_legacy_store(tmp_path):
    path = tmp_path / "tokens.json"
    path.write_text(
        json.dumps({"version": 1, "providers": {"qwen": {"token": "dummy-legacy"}}}),
        encoding="utf-8",
    )
    store = TokenStore(path)

    updated = store.upsert("qwen", {"token": "dummy-legacy-2"}, rotate_auth_epoch=False)

    assert "auth_epoch" not in updated
    assert "auth_epoch" not in store.provider("qwen")


async def test_capture_provider_preserves_epoch_for_verification(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")
    epoch = store.upsert("glm", {"token": "dummy-token", "user_id": "u1"})["auth_epoch"]
    paths = AuthPaths(store=store.path, browser_dir=tmp_path / "browser")

    async def fake_capture(provider, paths, **kwargs):
        return {"token": "dummy-token-2", "user_id": "u1"}

    await capture_provider(
        "glm",
        paths,
        store=store,
        export_files=False,
        rotate_auth_epoch=False,
        capture_func=fake_capture,
    )
    assert store.provider("glm")["auth_epoch"] == epoch

    # A real login (the default) still starts a new epoch.
    await capture_provider(
        "glm",
        paths,
        store=store,
        export_files=False,
        capture_func=fake_capture,
    )
    assert store.provider("glm")["auth_epoch"] != epoch


@pytest.mark.parametrize("kind", ("symlink", "junction"))
async def test_capture_provider_keeps_login_when_qwen_export_is_unsafe(tmp_path, kind, caplog):
    store = TokenStore(tmp_path / "tokens.json")
    qwen_repo = tmp_path / "FreeQwenApi"
    session = qwen_repo / "session"
    session.mkdir(parents=True)
    outside = tmp_path / "outside-accounts"
    outside.mkdir()
    make_dir_link_or_skip(session / "accounts", outside, kind)

    paths = AuthPaths(
        store=store.path,
        browser_dir=tmp_path / "browser",
        qwen_repo=qwen_repo,
    )

    async def fake_capture(provider, paths, **kwargs):
        return {
            "token": "new-token",
            "cookies": [{"name": "qwen-cookie", "value": "yes"}],
        }

    with caplog.at_level("WARNING", logger="freeproxy.verification.browser"):
        outcome = await capture_provider(
            "qwen",
            paths,
            store=store,
            export_files=True,
            capture_func=fake_capture,
        )

    # The store write is the successful login; an unsafe legacy export path
    # must not turn it into an exception.
    assert outcome.exported == ()
    assert store.provider("qwen")["token"] == "new-token"
    assert list(outside.iterdir()) == []
    assert not (outside / "token.txt").exists()
    assert not (outside / "cookies.json").exists()
    assert any("legacy qwen export skipped" in message for message in caplog.messages)
    assert "new-token" not in caplog.text


def test_auth_epoch_is_per_provider(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")
    deepseek = store.upsert("deepseek", {"token": "dummy-deepseek"})
    qwen = store.upsert("qwen", {"token": "dummy-qwen"})

    assert deepseek["auth_epoch"] != qwen["auth_epoch"]
    assert store.provider("deepseek")["auth_epoch"] == deepseek["auth_epoch"]
    assert store.provider("qwen")["auth_epoch"] == qwen["auth_epoch"]


def test_auth_epoch_is_not_part_of_public_status(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("glm", {"token": "dummy-token", "user_id": "u1"})

    status = store.status()["glm"]

    assert "auth_epoch" not in status
