from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from freeproxy.auth.store import TokenStore
from freeproxy.config import load_proxy_config
from freeproxy.native.arena import (
    DEFAULT_MODEL,
    MODELS,
    ArenaCatalog,
    ArenaModel,
    ArenaStreamParser,
    build_evaluation_payload,
    create_arena_app,
    parse_model_catalog,
    uuid7,
)

ARENA_MODALITIES = {"auto", "chat", "webdev", "search", "image", "p2l", "video", "audio"}


def _store(tmp_path: Path, *, configured: bool = True) -> Path:
    store = TokenStore(tmp_path / "tokens.json")
    if configured:
        store.upsert(
            "arena",
            {
                "token": "",
                "cookies": [
                    {
                        "name": "arena-auth-prod-v1.0",
                        "value": "session",
                        "domain": ".arena.ai",
                        "path": "/",
                    },
                    {
                        "name": "arena-auth-prod-v1.1",
                        "value": "session-2",
                        "domain": ".arena.ai",
                        "path": "/",
                    },
                ],
            },
        )
    return store.path


class FakeCatalog:
    def __init__(self, models: list[ArenaModel] | None = None) -> None:
        self._models = models or [ArenaModel("uuid-1", "model-one", "text")]
        self.closed = False

    async def models(self) -> list[ArenaModel]:
        return list(self._models)

    async def model_id(self, name: str) -> str:
        for model in self._models:
            if model.name == name:
                return model.id
        return name

    async def aclose(self) -> None:
        self.closed = True


class FakeCompletion:
    def __init__(self, lines: list[str] | None = None) -> None:
        self.parser = ArenaStreamParser()
        self.lines = lines or [
            'a0:"hello "',
            'ag:"why"',
            'a0:"world"',
            'ad:{"finishReason":"stop"}',
        ]
        self.closed = False

    async def deltas(self):
        for line in self.lines:
            content, reasoning = self.parser.handle_line(line)
            if content or reasoning:
                yield content, reasoning

    async def aclose(self) -> None:
        self.closed = True


class FakeTransport:
    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.models: list[str] = []
        self.closed = False

    async def open_completion(self, prompt: str, model_id: str):
        self.prompts.append(prompt)
        self.models.append(model_id)
        return FakeCompletion()

    async def aclose(self) -> None:
        self.closed = True


def test_arena_parser_content_reasoning_and_finish():
    parser = ArenaStreamParser()
    assert parser.handle_line('data: a0:"Hello"') == ("Hello", "")
    assert parser.handle_line('ag:"thinking"') == ("", "thinking")
    parser.handle_line('ad:{"finishReason":"length"}')
    assert parser.content == "Hello"
    assert parser.reasoning == "thinking"
    assert parser.finalize() == "length"


def test_arena_parser_error_chunk():
    parser = ArenaStreamParser()
    parser.handle_line('a3:{"message":"upstream boom"}')
    assert parser.error == "upstream boom"
    assert parser.finalize() == "error"


def test_arena_parser_openai_chunk():
    parser = ArenaStreamParser()
    content, reasoning = parser.handle_line(
        json.dumps(
            {
                "choices": [
                    {
                        "delta": {"content": "hi", "reasoning_content": "why"},
                        "finish_reason": "stop",
                    }
                ]
            }
        )
    )
    assert content == "hi"
    assert reasoning == "why"


def test_parse_model_catalog_filters_and_deduplicates():
    models = parse_model_catalog(
        [
            {
                "arena": "text",
                "models": [
                    {"id": "uuid-1", "publicName": "model-one"},
                    {"id": "uuid-2", "publicName": "model-one"},
                ],
            },
            {
                "arena": "code",
                "models": [{"id": "uuid-3", "publicName": "model-code"}],
            },
            {
                "arena": "image",
                "models": [{"id": "uuid-4", "publicName": "image-model"}],
            },
        ]
    )
    assert [(model.name, model.id) for model in models] == [
        ("model-one", "uuid-1"),
        ("model-code", "uuid-3"),
    ]


def test_build_evaluation_payload_and_uuid7():
    payload = build_evaluation_payload("hi", "uuid-1", "captcha")
    assert payload["modelAId"] == "uuid-1"
    assert payload["userMessage"]["content"] == "hi"
    assert payload["modality"] == "chat"
    assert payload["recaptchaV3Token"] == "captcha"
    assert payload["mode"] == "direct-battle"
    assert payload["id"] != payload["userMessageId"]
    assert len(uuid7()) == 36


def test_arena_payload_modality_is_supported():
    payload = build_evaluation_payload("hi", "uuid-1")
    assert payload["modality"] in ARENA_MODALITIES
    assert payload["modality"] != "text"


def test_arena_default_model_is_in_static_models():
    assert DEFAULT_MODEL in MODELS


@pytest.mark.parametrize("path", ["config/providers.json", "config/providers.docker.json"])
def test_arena_config_models_match_static_fallback(path):
    config = load_proxy_config(Path(__file__).resolve().parents[1] / path, env={})
    arena = config.provider_map["arena"]
    assert arena.default_model == DEFAULT_MODEL
    assert arena.default_model in arena.models
    assert set(arena.models) == set(MODELS)


def test_arena_store_counts_cookies_as_configured(tmp_path):
    store = TokenStore(_store(tmp_path))
    status = store.status()["arena"]
    assert status["configured"] is True
    assert status["has_cookies"] is True


@pytest.mark.asyncio
async def test_arena_catalog_reads_public_catalog():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/nextjs-api/model-catalog"
        return httpx.Response(
            200,
            json=[
                {
                    "arena": "text",
                    "models": [{"id": "uuid-1", "publicName": "model-one"}],
                }
            ],
        )

    catalog = ArenaCatalog(transport=httpx.MockTransport(handler))
    try:
        models = await catalog.models()
        assert models is not None
        assert models[0].name == "model-one"
        assert await catalog.model_id("model-one") == "uuid-1"
        assert await catalog.model_id("uuid-2") == "uuid-2"
    finally:
        await catalog.aclose()


@pytest.mark.asyncio
async def test_arena_native_nonstream(tmp_path):
    transport = FakeTransport()
    app = create_arena_app(_store(tmp_path), transport=transport, catalog=FakeCatalog())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "arena/model-one",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code == 200
    payload = response.json()
    assert payload["choices"][0]["message"]["content"] == "hello world"
    assert payload["choices"][0]["message"]["reasoning_content"] == "why"
    assert transport.models == ["uuid-1"]
    assert "User: hi" in transport.prompts[0]


@pytest.mark.asyncio
async def test_arena_native_stream(tmp_path):
    transport = FakeTransport()
    app = create_arena_app(_store(tmp_path), transport=transport, catalog=FakeCatalog())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "model-one",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
        )
    assert response.status_code == 200
    assert "data: " in response.text
    assert "hello " in response.text
    assert '"reasoning_content": "why"' in response.text
    assert "data: [DONE]" in response.text


@pytest.mark.asyncio
async def test_arena_not_configured_returns_503(tmp_path):
    app = create_arena_app(
        _store(tmp_path, configured=False),
        transport=FakeTransport(),
        catalog=FakeCatalog(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "model-one", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "provider_not_configured"


@pytest.mark.asyncio
async def test_arena_unknown_model_returns_404(tmp_path):
    app = create_arena_app(_store(tmp_path), transport=FakeTransport(), catalog=FakeCatalog())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "unknown-model", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"


@pytest.mark.asyncio
async def test_arena_models_endpoint(tmp_path):
    app = create_arena_app(
        _store(tmp_path),
        transport=FakeTransport(),
        catalog=FakeCatalog([ArenaModel("uuid-1", "model-one", "text")]),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.get("/v1/models")
    assert response.status_code == 200
    assert response.json()["data"][0]["id"] == "model-one"
