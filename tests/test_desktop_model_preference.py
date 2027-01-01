"""Wizard selection reaches both chat and generated OpenCode configs without secrets."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from pathlib import Path

import httpx
import pytest

from freeproxy import opencode
from freeproxy.contract.desktop import update_settings
from freeproxy.model_preference import preferred_route
from freeproxy.ui import payloads

from .conftest import gateway, make_config, make_settings


def _model_id(config: dict) -> str:
    name = config["model"].removeprefix("freeproxy/")
    return config["providers"]["freeproxy"]["models"][name]["modelID"]


@pytest.mark.asyncio
async def test_chat_and_generated_config_follow_the_same_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEPROXY_DESKTOP", "1")
    monkeypatch.setenv("FP_HOME", str(tmp_path))
    monkeypatch.setenv("FP_STATE_DIR", str(tmp_path / "state"))
    update_settings({"default_provider": "qwen"})

    async def no_upstream(request: httpx.Request) -> httpx.Response:
        raise AssertionError("preference lookup must not contact a provider")

    async with gateway(make_settings(admin_api_key=""), make_config(), no_upstream) as (
        app,
        client,
    ):
        await client.get("/ui")
        models = (await client.get("/ui/api/models")).json()
        config = (await client.get("/ui/api/opencode-config")).json()
        selected = models["preferred_model"]
        assert selected == "qwen/qwen3.7-max"
        assert selected in {m["id"] for m in models["models"]}
        assert _model_id(opencode._parse_jsonc(config["content"])) == selected
        assert "glm-upstream-key" not in config["content"]
        runtime = app.state.runtimes["qwen"]
        runtime.config = runtime.config.model_copy(update={"enabled": False})
        assert (await client.get("/ui/api/models")).json()["preferred_model"] is None
        fallback = (await client.get("/ui/api/opencode-config")).json()
        assert _model_id(opencode._parse_jsonc(fallback["content"])) == "auto"


@pytest.mark.asyncio
async def test_desktop_preferences_are_read_off_gateway_event_loop(monkeypatch):
    loop_thread = threading.get_ident()
    read_threads = []

    def preference():
        read_threads.append(threading.get_ident())
        return "qwen"

    monkeypatch.setattr(payloads, "preferred_provider_id", preference)

    async def no_upstream(request: httpx.Request) -> httpx.Response:
        raise AssertionError("reading settings must not contact a provider")

    async with gateway(make_settings(admin_api_key=""), make_config(), no_upstream) as (_, client):
        await client.get("/ui")
        for route in ("models", "playground", "opencode", "api/models", "api/opencode-config"):
            read_threads.clear()
            response = await client.get(f"/ui/{route}")
            assert response.status_code == 200
            assert len(read_threads) == 1 and read_threads[0] != loop_thread


@pytest.mark.parametrize(
    "provider_id,prefix,expected_key",
    [
        ("qwen", "qwen", "qwen-max"),
        ("qwen", "custom", "desktop-qwen"),
        ("unknown", "custom", "auto"),
    ],
)
def test_new_desktop_opencode_config_preserves_existing_files(
    tmp_path: Path,
    monkeypatch,
    provider_id: str,
    prefix: str,
    expected_key: str,
):
    monkeypatch.setenv("FREEPROXY_DESKTOP", "1")
    monkeypatch.setenv("FP_HOME", str(tmp_path))
    monkeypatch.setenv("FP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("FP_API_KEYS", "client-key-stays-private")
    monkeypatch.setenv("FP_PROVIDERS_FILE", "config/providers.json")
    update_settings({"default_provider": provider_id})
    registry = tmp_path / "config" / "providers.json"
    registry.parent.mkdir()
    registry.write_text(
        json.dumps(
            {
                "providers": [
                    {
                        "id": "qwen",
                        "prefix": prefix,
                        "name": "Test",
                        "auth_mode": "none",
                        "models": ["qwen3.7-max"],
                        "default_model": "qwen3.7-max",
                        "base_url": "https://example.test",
                    }
                ],
                "aliases": {"auto": ["qwen/qwen3.7-max"]},
            }
        ),
        encoding="utf-8",
    )
    opencode.ensure_config(force=False, cwd=tmp_path)
    target = tmp_path / opencode.CONFIG_NAME
    content = target.read_text(encoding="utf-8")
    assert "client-key-stays-private" not in content
    cfg = opencode._parse_jsonc(content)
    assert cfg["model"] == "freeproxy/" + expected_key
    if provider_id == "qwen":
        assert _model_id(cfg) == prefix + "/qwen3.7-max"
    target.write_bytes(b"// custom user config\n{}\n")
    assert opencode.ensure_config(force=False, cwd=tmp_path) == []
    assert target.read_bytes() == b"// custom user config\n{}\n"


def test_only_advertised_models_can_be_selected():
    provider = make_config().provider_map["qwen"]
    assert preferred_route(provider, []) is None
    assert preferred_route(provider, ["other", "another"]) == "qwen/another"
    assert preferred_route(provider, ["qwen3.7-max", "another"]) == "qwen/qwen3.7-max"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js unavailable")
def test_chat_model_precedence_in_browser_module() -> None:
    module = Path(__file__).resolve().parents[1] / "src/freeproxy/static/ui/chat.js"
    script = """
import { strict as assert } from "node:assert";
const { resolveChatModel } = await import(process.argv[1]);
const ids = new Set(["auto", "deepseek/deepseek-chat", "qwen/picked", "glm/manual"]);
const resolve = (s, p) => resolveChatModel(ids, s, p, "auto", "auto");
assert.equal(resolve("", "qwen/picked"), "qwen/picked");
assert.equal(resolve("glm/manual", "qwen/picked"), "glm/manual");
assert.equal(resolve("removed/model", "qwen/picked"), "qwen/picked");
assert.equal(resolve("", "removed/model"), "deepseek/deepseek-chat");
assert.equal(resolveChatModel(new Set(["custom"]), "", "", "auto", "auto"), "custom");
"""
    subprocess.run(
        ["node", "--input-type=module", "-e", script, module.as_uri()],
        check=True,
        timeout=30,
        capture_output=True,
        text=True,
    )
