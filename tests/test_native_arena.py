from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

import freeproxy.native.arena as arena_module
from freeproxy.auth.store import TokenStore
from freeproxy.config import ProxyConfig, load_proxy_config
from freeproxy.errors import EgressDestinationDenied
from freeproxy.native.arena import (
    BASE_URL,
    CREATE_EVALUATION_PATH,
    DEFAULT_MODEL,
    MAX_SSE_LINE_CHARS,
    MODELS,
    ArenaBrowserCompletion,
    ArenaBrowserTransport,
    ArenaCatalog,
    ArenaModel,
    ArenaService,
    ArenaStreamParser,
    _retry_after,
    build_evaluation_payload,
    create_arena_app,
    parse_model_catalog,
    uuid7,
)
from freeproxy.native.common import NativeError

from .conftest import completion, gateway, make_provider, make_settings
from .test_native_qwen_cleanup import (
    FakeBrowser,
    FakeChromium,
    FakeContext,
    FakePage,
    HangingClose,
    install_playwright,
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
        self.lines = (
            lines
            if lines is not None
            else [
                'a0:"hello "',
                'ag:"why"',
                'a0:"world"',
                'ad:{"finishReason":"stop"}',
            ]
        )
        self.closed = False

    async def deltas(self):
        for line in self.lines:
            content, reasoning = self.parser.handle_line(line)
            if content or reasoning:
                yield content, reasoning

    async def aclose(self) -> None:
        self.closed = True


class UnavailableCatalog(FakeCatalog):
    async def models(self) -> None:
        return None


class FakeTransport:
    def __init__(self, lines: list[str] | None = None) -> None:
        self.prompts: list[str] = []
        self.models: list[str] = []
        self.lines = lines
        self.closed = False

    async def open_completion(self, prompt: str, model_id: str):
        self.prompts.append(prompt)
        self.models.append(model_id)
        return FakeCompletion(self.lines)

    async def aclose(self) -> None:
        self.closed = True


class ExplodingTransport(FakeTransport):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error

    async def open_completion(self, prompt: str, model_id: str):
        raise self.error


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


def test_arena_retry_after_supports_numeric_and_http_date():
    assert _retry_after("30") == 30
    assert _retry_after(7.9) == 7
    assert _retry_after(None) is None
    assert _retry_after("0") is None
    assert _retry_after("not-a-date") is None

    retry_at = datetime.now(UTC) + timedelta(seconds=60)
    parsed = _retry_after(format_datetime(retry_at, usegmt=True))
    assert parsed is not None
    assert 55 <= parsed <= 60


@pytest.mark.parametrize("raw", ["inf", "-inf", "1e309", float("inf"), float("nan")])
def test_arena_retry_after_ignores_non_finite_numbers(raw):
    assert _retry_after(raw) is None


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


def test_arena_parser_tracks_terminal_frames():
    content_only = ArenaStreamParser()
    content_only.handle_line('a0:"partial"')
    assert content_only.saw_terminal is False

    done = ArenaStreamParser()
    done.handle_line("data: [DONE]")
    assert done.saw_terminal is True

    ad_frame = ArenaStreamParser()
    ad_frame.handle_line('ad:{"finishReason":"stop"}')
    assert ad_frame.saw_terminal is True

    chunk = ArenaStreamParser()
    chunk.handle_line(
        json.dumps(
            {
                "choices": [
                    {
                        "delta": {"content": "hi"},
                        "finish_reason": None,
                    }
                ]
            }
        )
    )
    assert chunk.saw_terminal is False
    chunk.handle_line(
        json.dumps(
            {
                "choices": [
                    {
                        "delta": {"content": "!"},
                        "finish_reason": "stop",
                    }
                ]
            }
        )
    )
    assert chunk.saw_terminal is True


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
async def test_arena_catalog_logs_allowlist_denial_without_url(caplog):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise EgressDestinationDenied(
            "Egress destination 'arena.ai' is not allowed by the provider allowlist",
            host="arena.ai",
        )

    catalog = ArenaCatalog(transport=httpx.MockTransport(handler))
    try:
        with caplog.at_level(logging.WARNING, logger="freeproxy.native.arena"):
            assert await catalog.models() is None
    finally:
        await catalog.aclose()

    rendered = "\n".join(record.getMessage() for record in caplog.records)
    assert "arena.ai" in rendered
    assert "http://" not in rendered
    assert "https://" not in rendered
    assert "allowlist" in rendered


@pytest.mark.asyncio
async def test_arena_catalog_negative_caches_failures():
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503, text="catalog unavailable")

    catalog = ArenaCatalog(transport=httpx.MockTransport(handler))
    try:
        assert await catalog.models() is None
        assert await catalog.models() is None
    finally:
        await catalog.aclose()

    assert len(calls) == 1


@pytest.mark.asyncio
async def test_arena_catalog_retries_after_negative_cache_expires(monkeypatch):
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503, text="catalog unavailable")
        return httpx.Response(
            200,
            json=[
                {
                    "arena": "text",
                    "models": [{"id": "uuid-1", "publicName": "model-one"}],
                }
            ],
        )

    clock = [1000.0]
    monkeypatch.setattr(arena_module.time, "monotonic", lambda: clock[0])
    catalog = ArenaCatalog(transport=httpx.MockTransport(handler), ttl_seconds=60.0)
    try:
        assert await catalog.models() is None
        assert len(calls) == 1

        # Inside the negative-cache window the catalog is not fetched again.
        assert await catalog.models() is None
        assert len(calls) == 1

        clock[0] += arena_module.MODEL_FAILURE_TTL_SECONDS + 1
        models = await catalog.models()
        assert models is not None
        assert models[0].name == "model-one"
        assert len(calls) == 2
        assert catalog._failure_until == 0.0

        # The successful catalog is cached normally afterwards.
        clock[0] += 1
        assert await catalog.models() is not None
        assert len(calls) == 2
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
@pytest.mark.parametrize(
    "lines",
    [
        [],
        ["<html>Just a moment...</html>", ""],
        ['a0:"   "', 'ad:{"finishReason":"stop"}'],
    ],
)
async def test_arena_stream_empty_response_emits_error_event(tmp_path, lines):
    service = ArenaService(_store(tmp_path), FakeTransport(), FakeCatalog())
    payload = {"model": "model-one", "messages": [{"role": "user", "content": "hi"}]}
    try:
        body = b"".join(
            [chunk async for chunk in service.stream_chat(payload, FakeCompletion(lines))]
        )
    finally:
        await service.aclose()

    assert b'"error"' in body
    assert b"Arena returned an empty response" in body
    assert b'"finish_reason": "stop"' not in body
    assert b"data: [DONE]" in body


@pytest.mark.asyncio
async def test_arena_native_nonstream_truncated_stream_raises(tmp_path):
    transport = FakeTransport(['a0:"partial"'])
    service = ArenaService(_store(tmp_path), transport, FakeCatalog())
    try:
        with pytest.raises(NativeError) as exc_info:
            await service.chat(
                {"model": "model-one", "messages": [{"role": "user", "content": "hi"}]}
            )
    finally:
        await service.aclose()

    assert exc_info.value.status_code == 502
    assert exc_info.value.code == "stream_incomplete"


@pytest.mark.asyncio
async def test_arena_stream_chat_truncated_stream_emits_incomplete_error(tmp_path):
    service = ArenaService(_store(tmp_path), FakeTransport(), FakeCatalog())
    payload = {"model": "model-one", "messages": [{"role": "user", "content": "hi"}]}
    try:
        body = b"".join(
            [
                chunk
                async for chunk in service.stream_chat(payload, FakeCompletion(['a0:"partial"']))
            ]
        )
    finally:
        await service.aclose()

    assert b'"code": "stream_incomplete"' in body
    assert b"Arena stream ended before a terminal frame" in body
    assert b'"finish_reason": "stop"' not in body
    assert b'"usage"' not in body
    assert b"data: [DONE]" in body


@pytest.mark.asyncio
async def test_arena_nonstream_completes_on_done_without_ad_frame(tmp_path):
    transport = FakeTransport(['a0:"hello"', "data: [DONE]"])
    service = ArenaService(_store(tmp_path), transport, FakeCatalog())
    try:
        result = await service.chat(
            {"model": "model-one", "messages": [{"role": "user", "content": "hi"}]}
        )
    finally:
        await service.aclose()

    assert result["choices"][0]["message"]["content"] == "hello"
    assert result["choices"][0]["finish_reason"] == "stop"


@pytest.mark.asyncio
async def test_arena_stream_chat_closes_completion_when_client_disconnects(tmp_path):
    service = ArenaService(_store(tmp_path), FakeTransport(), FakeCatalog())
    completion = FakeCompletion()
    stream = service.stream_chat(
        {"model": "model-one", "messages": [{"role": "user", "content": "hi"}]},
        completion,
    )
    try:
        first = await anext(stream)
        assert b'"role": "assistant"' in first
        assert completion.closed is False

        await stream.aclose()
    finally:
        await service.aclose()

    assert completion.closed is True


@pytest.mark.asyncio
async def test_arena_open_stream_requires_catalog_for_public_names(tmp_path):
    service = ArenaService(_store(tmp_path), FakeTransport(), UnavailableCatalog())
    with pytest.raises(NativeError) as exc_info:
        await service.open_stream(
            {"model": "model-one", "messages": [{"role": "user", "content": "hi"}]}
        )
    await service.aclose()

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "upstream_unavailable"


@pytest.mark.asyncio
async def test_arena_open_stream_accepts_uuid_without_catalog(tmp_path):
    model_id = "12345678-1234-1234-1234-123456789abc"
    transport = FakeTransport()
    service = ArenaService(_store(tmp_path), transport, UnavailableCatalog())
    completion = await service.open_stream(
        {"model": model_id, "messages": [{"role": "user", "content": "hi"}]}
    )
    await completion.aclose()
    await service.aclose()

    assert transport.models == [model_id]


@pytest.mark.asyncio
async def test_arena_app_returns_503_when_catalog_unavailable(tmp_path):
    app = create_arena_app(
        _store(tmp_path),
        transport=FakeTransport(),
        catalog=UnavailableCatalog(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "model-one", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "upstream_unavailable"


@pytest.mark.asyncio
async def test_gateway_falls_back_from_arena_native_to_qwen_when_catalog_is_down(tmp_path):
    catalog_requests: list[str] = []

    def catalog_handler(request: httpx.Request) -> httpx.Response:
        catalog_requests.append(request.url.path)
        return httpx.Response(503, text="catalog unavailable")

    arena = make_provider(
        "arena",
        base_url="http://arena.native",
        prefix="arena",
        models=["model-one"],
        default_model="model-one",
        auth_mode="none",
        supports_tools=False,
        health_url="http://arena.native/health",
    ).model_copy(
        update={
            "native": "arena",
            "auth_required": False,
            "models_path": "/v1/models",
            "chat_path": "/v1/chat/completions",
        }
    )
    qwen = make_provider(
        "qwen",
        base_url="http://qwen.test/api",
        prefix="qwen",
        models=["qwen3.7-max"],
        default_model="qwen3.7-max",
        auth_mode="none",
    )
    config = ProxyConfig(
        providers=[arena, qwen],
        aliases={"auto": ["arena/model-one", "qwen/qwen3.7-max"]},
    )
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        assert request.url.host == "qwen.test"
        return completion(model="qwen3.7-max", content="fallback")

    settings = make_settings(auth_store_path=_store(tmp_path))
    async with gateway(
        settings,
        config,
        handler,
        native_http_transports={"arena": httpx.MockTransport(catalog_handler)},
    ) as (app, client):
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": "Bearer test-key-0123456789abcdef"},
        )

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "fallback"
    assert response.headers["x-freeproxy-provider"] == "qwen"
    assert response.headers["x-freeproxy-fallback"] == "true"
    assert calls == ["qwen.test"]
    assert catalog_requests == ["/nextjs-api/model-catalog"]
    assert app.state.metrics.providers["arena"].errors == 1
    assert app.state.metrics.providers["qwen"].successes == 1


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
async def test_arena_app_hides_internal_error_details(tmp_path, caplog):
    sentinel = "sentinel-auth-store-path"
    app = create_arena_app(
        _store(tmp_path),
        transport=ExplodingTransport(RuntimeError(f"cannot read {sentinel}")),
        catalog=FakeCatalog(),
    )
    with caplog.at_level(logging.ERROR, logger="freeproxy.native.arena"):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://native"
        ) as client:
            response = await client.post(
                "/v1/chat/completions",
                json={"model": "model-one", "messages": [{"role": "user", "content": "hi"}]},
            )
    assert response.status_code == 502
    payload = response.json()
    assert payload["error"]["code"] == "native_error"
    assert payload["error"]["message"] == "Native Arena error; check gateway logs"
    assert sentinel not in response.text
    assert any(
        record.name == "freeproxy.native.arena" and record.levelno >= logging.ERROR
        for record in caplog.records
    )


class FakeBrowserTransport:
    """Minimal transport used by ArenaBrowserCompletion unit tests."""

    def __init__(self) -> None:
        self._cleanup_timeout_seconds = 0.5
        self.aborted: list[str] = []
        self.finished: list[str] = []
        self.invalidated: list[str] = []
        self.events: list[tuple[str, bool, bool, str | None]] = []
        self._page: Any | None = object()
        self._active_id: str | None = "request-1"
        self._request_lock = asyncio.Lock()

    async def abort_request(self, request_id: str, task: asyncio.Task[Any]) -> None:
        self.events.append(
            ("abort", self._page is None, self._request_lock.locked(), self._active_id)
        )
        self.aborted.append(request_id)
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(task, timeout=self._cleanup_timeout_seconds)
        if self._active_id == request_id:
            self._active_id = None
            if self._request_lock.locked():
                self._request_lock.release()

    async def _invalidate_browser_after_proxy_failure(self, reason: str) -> None:
        self.events.append(
            ("invalidate", self._page is None, self._request_lock.locked(), self._active_id)
        )
        self.invalidated.append(reason)
        self._page = None

    async def finish_request(self, request_id: str) -> None:
        self.finished.append(request_id)


def _completion(
    transport: FakeBrowserTransport,
    task: asyncio.Task[Any],
    queue: asyncio.Queue[dict[str, Any]],
    *,
    idle_seconds: float,
) -> ArenaBrowserCompletion:
    return ArenaBrowserCompletion(
        transport,  # type: ignore[arg-type]
        task,
        queue,
        "request-1",
        ArenaStreamParser(),
        idle_seconds=idle_seconds,
    )


@pytest.mark.asyncio
async def test_arena_completion_raises_when_browser_task_fails():
    transport = FakeBrowserTransport()

    async def crash() -> None:
        raise RuntimeError("page crashed")

    task = asyncio.create_task(crash())
    completion = _completion(transport, task, asyncio.Queue(), idle_seconds=600.0)

    async def collect() -> None:
        async for _ in completion.deltas():
            pass

    with pytest.raises(NativeError) as exc_info:
        await asyncio.wait_for(collect(), timeout=2)

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "upstream_unavailable"
    assert "Arena browser request failed" in exc_info.value.message
    await completion.aclose()


@pytest.mark.asyncio
async def test_arena_completion_idle_timeout_aborts_request():
    transport = FakeBrowserTransport()
    blocker = asyncio.Event()

    async def idle() -> None:
        await blocker.wait()

    task = asyncio.create_task(idle())
    completion = _completion(transport, task, asyncio.Queue(), idle_seconds=0.01)

    async def collect() -> None:
        async for _ in completion.deltas():
            pass

    with pytest.raises(NativeError) as exc_info:
        await asyncio.wait_for(collect(), timeout=2)

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "upstream_unavailable"
    assert "stalled" in exc_info.value.message
    assert transport.aborted == ["request-1"]
    assert transport.invalidated == ["stream stalled"]
    await completion.aclose()


@pytest.mark.asyncio
async def test_arena_completion_idle_timeout_invalidates_browser_before_abort():
    """The page is dropped while the stalled request still owns the slot."""
    transport = FakeBrowserTransport()
    await transport._request_lock.acquire()
    blocker = asyncio.Event()

    task = asyncio.create_task(blocker.wait())
    completion = _completion(transport, task, asyncio.Queue(), idle_seconds=0.01)

    with pytest.raises(NativeError) as exc_info:
        await asyncio.wait_for(completion._next(), timeout=2)

    assert exc_info.value.code == "upstream_unavailable"
    assert transport.events == [
        # Invalidate runs first with the lock held and the slot still owned;
        # by the time abort runs the page is already gone.
        ("invalidate", False, True, "request-1"),
        ("abort", True, True, "request-1"),
    ]
    assert transport._active_id is None
    assert transport._request_lock.locked() is False


@pytest.mark.asyncio
async def test_arena_completion_processes_queue_until_done():
    transport = FakeBrowserTransport()
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def produce() -> None:
        await queue.put({"line": 'a0:"hello"'})
        await queue.put({"line": 'ag:"why"'})
        await queue.put({"line": 'ad:{"finishReason":"length"}'})
        await queue.put({"done": True, "status": 200})

    task = asyncio.create_task(produce())
    completion = _completion(transport, task, queue, idle_seconds=1.0)

    items = [item async for item in completion.deltas()]

    assert items == [("hello", ""), ("", "why")]
    assert completion.parser.finalize() == "length"
    await completion.aclose()
    assert transport.finished == ["request-1"]


@pytest.mark.asyncio
async def test_arena_completion_aclose_releases_request_lock(tmp_path):
    transport = ArenaBrowserTransport(_store(tmp_path))
    await transport._request_lock.acquire()
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    transport._queue = queue
    transport._active_id = "request-1"

    async def idle() -> None:
        await asyncio.Event().wait()

    task = asyncio.create_task(idle())
    completion = ArenaBrowserCompletion(
        transport, task, queue, "request-1", ArenaStreamParser(), idle_seconds=1.0
    )

    await completion.aclose()

    assert transport._request_lock.locked() is False
    assert transport._active_id is None
    assert transport._queue is None
    assert task.done()
    await transport.aclose()


@pytest.mark.asyncio
async def test_arena_completion_stops_when_task_finishes_without_done_marker():
    transport = FakeBrowserTransport()
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def produce() -> None:
        await queue.put({"line": 'a0:"bye"'})

    task = asyncio.create_task(produce())
    completion = _completion(transport, task, queue, idle_seconds=1.0)

    items = [item async for item in completion.deltas()]

    assert items == [("bye", "")]
    await completion.aclose()
    assert transport.finished == ["request-1"]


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


@pytest.mark.asyncio
async def test_arena_launch_args_disable_env_proxy(tmp_path, monkeypatch):
    chromium = FakeChromium()
    install_playwright(monkeypatch, chromium)
    transport = ArenaBrowserTransport(_store(tmp_path))

    await transport._ensure_started()

    assert chromium.launch_count == 1
    assert "--no-proxy-server" in chromium.launch_kwargs[0]["args"]
    await transport.aclose()


@pytest.mark.asyncio
async def test_arena_fallback_launch_args_disable_env_proxy(tmp_path, monkeypatch):
    chromium = FakeChromium()
    chromium.launch_errors = [RuntimeError("channel unavailable")]
    install_playwright(monkeypatch, chromium)
    transport = ArenaBrowserTransport(_store(tmp_path))

    await transport._ensure_started()

    assert chromium.launch_count == 2
    assert "--no-proxy-server" in chromium.launch_kwargs[0]["args"]
    assert "--no-proxy-server" in chromium.launch_kwargs[1]["args"]
    await transport.aclose()


@pytest.mark.asyncio
async def test_arena_persistent_launch_args_disable_env_proxy(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir()
    chromium = FakeChromium()
    chromium.persistent_context = FakeContext(FakeBrowser())
    install_playwright(monkeypatch, chromium)
    transport = ArenaBrowserTransport(_store(tmp_path), profile_dir=profile)

    await transport._ensure_started()

    assert chromium.persistent_count == 1
    assert "--no-proxy-server" in chromium.persistent_kwargs[0]["args"]
    await transport.aclose()


@pytest.mark.asyncio
async def test_arena_closed_page_restart_releases_old_resources(tmp_path, monkeypatch):
    chromium = FakeChromium()
    fake = install_playwright(monkeypatch, chromium)
    transport = ArenaBrowserTransport(_store(tmp_path))

    await transport._ensure_started()
    old_browser = transport._browser
    old_context = transport._context
    old_page = transport._page
    assert old_browser is not None and old_context is not None and old_page is not None

    old_page.closed = True
    await transport._ensure_started()

    assert fake.start_count == 2
    assert chromium.launch_count == 2
    assert old_context.close_count == 1
    assert old_browser.close_count == 1
    assert fake.stop_count == 1
    assert transport._browser is not old_browser
    assert transport._context is not old_context
    assert transport._page is not old_page
    assert transport._page is not None and not transport._page.is_closed()

    await transport.aclose()


@pytest.mark.asyncio
async def test_arena_repeated_closed_page_restarts_do_not_accumulate(tmp_path, monkeypatch):
    chromium = FakeChromium()
    fake = install_playwright(monkeypatch, chromium)
    transport = ArenaBrowserTransport(_store(tmp_path))

    await transport._ensure_started()
    released = []
    for _ in range(3):
        old_browser = transport._browser
        old_context = transport._context
        assert old_browser is not None and old_context is not None
        assert transport._page is not None
        released.append((old_browser, old_context))

        transport._page.closed = True
        await transport._ensure_started()

        assert old_browser.close_count == 1
        assert old_context.close_count == 1

    assert fake.start_count == 4
    assert chromium.launch_count == 4
    assert fake.stop_count == 3
    assert all(browser.close_count == 1 for browser, _ in released)
    assert all(context.close_count == 1 for _, context in released)

    await transport.aclose()


@pytest.mark.asyncio
async def test_arena_aclose_after_closed_page_restart_is_idempotent(tmp_path, monkeypatch):
    chromium = FakeChromium()
    fake = install_playwright(monkeypatch, chromium)
    transport = ArenaBrowserTransport(_store(tmp_path))

    await transport._ensure_started()
    assert transport._page is not None
    transport._page.closed = True
    await transport._ensure_started()
    new_browser = transport._browser
    new_context = transport._context
    assert new_browser is not None and new_context is not None

    await transport.aclose()
    await transport.aclose()

    assert new_context.close_count == 1
    assert new_browser.close_count == 1
    assert fake.stop_count == 2
    assert transport._closed is True
    assert transport._page is None
    assert transport._browser is None
    assert transport._context is None
    assert transport._playwright is None


@pytest.mark.asyncio
async def test_arena_close_browser_propagates_cancellation(tmp_path):
    transport = ArenaBrowserTransport(_store(tmp_path))
    context = HangingClose()
    transport._context = context

    task = asyncio.create_task(transport._close_browser())
    await asyncio.wait_for(context.started.wait(), timeout=1)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert context.close_count == 1
    assert transport._context is None


@pytest.mark.asyncio
async def test_arena_app_exposes_cloudflare_verification_fields(tmp_path):
    class FailingTransport:
        async def open_completion(self, prompt, model_id):
            raise NativeError(
                401,
                "Arena rejected the session",
                "captcha_failed",
                verification_reason="waf",
                verification_action="browser_captcha",
            )

        async def aclose(self):
            return None

    model_id = "00000000-0000-7000-8000-000000000000"
    app = create_arena_app(_store(tmp_path), transport=FailingTransport())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native"
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": f"arena/{model_id}",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    body = response.json()["error"]
    assert response.status_code == 401
    assert body["code"] == "captcha_failed"
    assert body["verification_reason"] == "waf"
    assert body["verification_action"] == "browser_captcha"


PROXY = {"server": "http://proxy.example:8080"}


def _proxied_transport(
    tmp_path: Path,
    *,
    proxy: tuple[int, dict[str, str]] | None,
    failures: list[tuple[int, str]],
    profile_dir: Path | None = None,
) -> ArenaBrowserTransport:
    return ArenaBrowserTransport(
        _store(tmp_path),
        profile_dir=profile_dir,
        proxy_provider=lambda: proxy,
        proxy_failure=lambda index, reason: failures.append((index, reason)),
    )


@pytest.mark.asyncio
async def test_arena_browser_uses_proxy_for_isolated_context(tmp_path, monkeypatch):
    browser = FakeBrowser()
    chromium = FakeChromium()
    chromium.browser_factory = lambda: browser
    install_playwright(monkeypatch, chromium)
    failures: list[tuple[int, str]] = []
    transport = _proxied_transport(tmp_path, proxy=(2, dict(PROXY)), failures=failures)

    await transport._ensure_started()

    assert chromium.launch_count == 1
    assert "--no-proxy-server" not in chromium.launch_kwargs[0]["args"]
    assert "proxy" not in chromium.launch_kwargs[0]
    assert browser.context_kwargs[0]["proxy"] == PROXY
    assert failures == []
    await transport.aclose()


@pytest.mark.asyncio
async def test_arena_browser_uses_proxy_for_persistent_context(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir()
    chromium = FakeChromium()
    chromium.persistent_context = FakeContext(FakeBrowser())
    install_playwright(monkeypatch, chromium)
    failures: list[tuple[int, str]] = []
    transport = _proxied_transport(
        tmp_path,
        proxy=(0, dict(PROXY)),
        failures=failures,
        profile_dir=profile,
    )

    await transport._ensure_started()

    assert chromium.persistent_count == 1
    assert "--no-proxy-server" not in chromium.persistent_kwargs[0]["args"]
    assert chromium.persistent_kwargs[0]["proxy"] == PROXY
    assert failures == []
    await transport.aclose()


@pytest.mark.asyncio
async def test_arena_no_healthy_proxy_fails_closed(tmp_path, monkeypatch):
    chromium = FakeChromium()
    fake = install_playwright(monkeypatch, chromium)
    failures: list[tuple[int, str]] = []
    transport = _proxied_transport(tmp_path, proxy=None, failures=failures)

    with pytest.raises(NativeError) as info:
        await transport._ensure_started()

    assert info.value.status_code == 503
    assert info.value.code == "proxy_unavailable"
    assert fake.start_count == 0
    assert chromium.launch_count == 0
    assert failures == []
    assert transport._playwright is None
    assert transport._context is None
    assert transport._page is None


@pytest.mark.asyncio
async def test_arena_proxy_failure_is_marked_on_navigation_error(tmp_path, monkeypatch):
    browser = FakeBrowser(goto_error=RuntimeError("net::ERR_TUNNEL_CONNECTION_FAILED"))
    chromium = FakeChromium()
    chromium.browser_factory = lambda: browser
    fake = install_playwright(monkeypatch, chromium)
    failures: list[tuple[int, str]] = []
    transport = _proxied_transport(tmp_path, proxy=(1, dict(PROXY)), failures=failures)

    with pytest.raises(RuntimeError, match="ERR_TUNNEL_CONNECTION_FAILED"):
        await transport._ensure_started()

    assert failures == [(1, "RuntimeError")]
    assert browser.close_count == 1
    assert fake.stop_count == 1
    assert transport._playwright is None
    assert transport._context is None
    assert transport._page is None


@pytest.mark.asyncio
async def test_arena_local_launch_error_does_not_mark_proxy_failure(tmp_path, monkeypatch):
    browser = FakeBrowser(goto_error=RuntimeError("chrome missing"))
    chromium = FakeChromium()
    chromium.browser_factory = lambda: browser
    fake = install_playwright(monkeypatch, chromium)
    failures: list[tuple[int, str]] = []
    transport = _proxied_transport(tmp_path, proxy=(1, dict(PROXY)), failures=failures)

    with pytest.raises(RuntimeError, match="chrome missing"):
        await transport._ensure_started()

    assert failures == []
    assert browser.close_count == 1
    assert fake.stop_count == 1


@pytest.mark.asyncio
async def test_arena_proxy_credential_error_text_is_not_logged(tmp_path, monkeypatch, caplog):
    profile = tmp_path / "profile"
    profile.mkdir()
    chromium = FakeChromium()
    chromium.persistent_error = RuntimeError(
        "net::ERR_PROXY_CONNECTION_FAILED http://user:secret@proxy.example:3128"
    )
    install_playwright(monkeypatch, chromium)
    transport = _proxied_transport(
        tmp_path,
        proxy=(1, dict(PROXY)),
        failures=[],
        profile_dir=profile,
    )

    with caplog.at_level(logging.WARNING, logger="freeproxy.native.arena"):
        await transport._ensure_started()

    assert "RuntimeError" in caplog.text
    assert "secret" not in caplog.text
    assert "user@" not in caplog.text
    assert "Traceback" not in caplog.text
    await transport.aclose()


@pytest.mark.asyncio
async def test_arena_cancelled_startup_does_not_mark_proxy_failure(tmp_path, monkeypatch):
    browser = FakeBrowser(goto_error=asyncio.CancelledError())
    chromium = FakeChromium()
    chromium.browser_factory = lambda: browser
    fake = install_playwright(monkeypatch, chromium)
    failures: list[tuple[int, str]] = []
    transport = _proxied_transport(tmp_path, proxy=(1, dict(PROXY)), failures=failures)

    with pytest.raises(asyncio.CancelledError):
        await transport._ensure_started()

    assert failures == []
    assert browser.close_count == 1
    assert fake.stop_count == 1
    assert transport._playwright is None
    assert transport._context is None
    assert transport._page is None


@pytest.mark.asyncio
async def test_create_arena_app_forwards_proxy_callbacks(tmp_path):
    def provider() -> tuple[int, dict[str, str]]:
        return 1, dict(PROXY)

    def failure(index: int, reason: str) -> None:
        return None

    app = create_arena_app(_store(tmp_path), proxy_provider=provider, proxy_failure=failure)
    try:
        transport = app.state.profile_controller
        assert isinstance(transport, ArenaBrowserTransport)
        assert transport._proxy_provider is provider
        assert transport._proxy_failure is failure
    finally:
        await app.state.close()


def _arena_page_handler(completion: dict[str, Any], *, delay: float = 0.0):
    async def handler(script: str, arg: Any) -> Any:
        if "grecaptcha" in script:
            return ""
        if isinstance(arg, dict) and arg.get("url") == BASE_URL + CREATE_EVALUATION_PATH:
            if delay:
                await asyncio.sleep(delay)
            return completion
        return None

    return handler


@pytest.mark.asyncio
async def test_arena_status_zero_resets_browser_and_reselects_proxy(tmp_path, monkeypatch):
    failures: list[tuple[int, str]] = []
    selections = [2, 5]
    chromium = FakeChromium()
    chromium.browser_factory = lambda: FakeBrowser(
        evaluate_handler=_arena_page_handler({"status": 0, "error": "proxy dead"})
    )
    install_playwright(monkeypatch, chromium)
    transport = ArenaBrowserTransport(
        _store(tmp_path),
        proxy_provider=lambda: (selections.pop(0), dict(PROXY)),
        proxy_failure=lambda index, reason: failures.append((index, reason)),
    )

    with pytest.raises(NativeError) as info:
        await transport.open_completion("hello", "model-uuid")

    assert info.value.code == "upstream_unavailable"
    assert failures == [(2, "browser request failed")]
    assert transport._page is None
    assert transport._playwright is None
    assert transport._proxy_index is None
    assert chromium.launch_count == 1

    await transport._ensure_started()

    assert transport._page is not None
    assert transport._proxy_index == 5
    assert chromium.launch_count == 2
    assert selections == []
    await transport.aclose()


@pytest.mark.asyncio
async def test_arena_evaluate_timeout_resets_browser_and_reselects_proxy(tmp_path, monkeypatch):
    failures: list[tuple[int, str]] = []
    selections = [0, 1]
    chromium = FakeChromium()
    chromium.browser_factory = lambda: FakeBrowser(
        evaluate_handler=_arena_page_handler({"status": 200, "ok": True}, delay=1.0)
    )
    install_playwright(monkeypatch, chromium)
    transport = ArenaBrowserTransport(
        _store(tmp_path),
        timeout_ms=20,
        proxy_provider=lambda: (selections.pop(0), dict(PROXY)),
        proxy_failure=lambda index, reason: failures.append((index, reason)),
    )

    with pytest.raises(NativeError) as info:
        await transport.open_completion("hello", "model-uuid")

    assert info.value.code == "upstream_unavailable"
    assert failures == [(0, "browser request failed")]
    assert transport._page is None
    assert transport._playwright is None
    assert transport._proxy_index is None

    await transport._ensure_started()

    assert transport._page is not None
    assert transport._proxy_index == 1
    assert selections == []
    await transport.aclose()


@pytest.mark.parametrize(
    ("completion", "expected_code"),
    [
        ({"status": 401, "errorText": "unauthorized"}, "upstream_auth_error"),
        ({"status": 404, "errorText": "model not available"}, "upstream_error"),
    ],
)
@pytest.mark.asyncio
async def test_arena_auth_and_model_errors_keep_browser(
    tmp_path, monkeypatch, completion, expected_code
):
    failures: list[tuple[int, str]] = []
    chromium = FakeChromium()
    chromium.browser_factory = lambda: FakeBrowser(evaluate_handler=_arena_page_handler(completion))
    install_playwright(monkeypatch, chromium)
    transport = ArenaBrowserTransport(
        _store(tmp_path),
        proxy_provider=lambda: (0, dict(PROXY)),
        proxy_failure=lambda index, reason: failures.append((index, reason)),
    )

    with pytest.raises(NativeError) as info:
        await transport.open_completion("hello", "model-uuid")

    assert info.value.code == expected_code
    assert failures == []
    assert transport._page is not None
    assert chromium.launch_count == 1
    await transport.aclose()


@pytest.mark.parametrize(
    "body",
    [
        "turnstile",
        "verify you are human",
        "attention required!",
        "cf-mitigated",
        "challenge-platform",
        "_____tmd_____",
        "punish",
        '{"type":"challenge"}',
        '{"error":{"code":"waf"}}',
    ],
)
def test_arena_waf_detector_flags_challenge_markers(body):
    assert arena_module._looks_cloudflare(body) is True


def test_arena_waf_detector_ignores_benign_bodies():
    assert arena_module._looks_cloudflare("hello world") is False
    assert arena_module._looks_cloudflare("") is False
    assert arena_module._looks_cloudflare(None) is False
    assert arena_module._looks_cloudflare("challenge accepted") is False
    assert arena_module._looks_cloudflare('{"message":"challenge accepted"}') is False


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("text/html", "<html>Just a moment...</html>"),
        ("application/json", '{"type":"challenge"}'),
        ("text/html", "<html><title>Attention Required! | Cloudflare</title></html>"),
        ("text/html", "<html>Verify you are human</html>"),
        ("text/html", '<script src="/_____tmd_____/punish?x5secdata=1"></script>'),
    ],
)
@pytest.mark.asyncio
async def test_arena_non_stream_waf_body_requests_verification(
    tmp_path, monkeypatch, content_type, body
):
    chromium = FakeChromium()
    chromium.browser_factory = lambda: FakeBrowser(
        evaluate_handler=_arena_page_handler(
            {"status": 200, "contentType": content_type, "nonStream": body}
        )
    )
    install_playwright(monkeypatch, chromium)
    transport = ArenaBrowserTransport(_store(tmp_path))

    with pytest.raises(NativeError) as info:
        await transport.open_completion("hello", "model-uuid")

    assert info.value.status_code == 503
    assert info.value.code == "upstream_waf_blocked"
    assert info.value.verification_reason == "waf"
    assert info.value.verification_action == "browser_captcha"
    # A challenge is not a dead proxy: keep the page for manual verification.
    assert transport._page is not None
    await transport.aclose()


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("application/json", '{"type":"error","message":"model not available"}'),
        ("text/html", "<html><body>Service temporarily unavailable</body></html>"),
    ],
)
@pytest.mark.asyncio
async def test_arena_non_stream_benign_body_stays_generic_error(
    tmp_path, monkeypatch, content_type, body
):
    chromium = FakeChromium()
    chromium.browser_factory = lambda: FakeBrowser(
        evaluate_handler=_arena_page_handler(
            {"status": 200, "contentType": content_type, "nonStream": body}
        )
    )
    install_playwright(monkeypatch, chromium)
    transport = ArenaBrowserTransport(_store(tmp_path))

    with pytest.raises(NativeError) as info:
        await transport.open_completion("hello", "model-uuid")

    assert info.value.status_code == 502
    assert info.value.code == "upstream_error"
    assert "non-streaming" in info.value.message
    assert transport._page is not None
    await transport.aclose()


def _arena_stalling_stream_handler():
    async def handler(script: str, arg: Any) -> Any:
        if "grecaptcha" in script:
            return ""
        if "getReader" in script:
            await asyncio.Event().wait()
        if isinstance(arg, dict) and arg.get("url") == BASE_URL + CREATE_EVALUATION_PATH:
            return {"status": 200, "ok": True}
        return None

    return handler


@pytest.mark.asyncio
async def test_arena_stream_idle_timeout_invalidates_browser_and_reselects_proxy(
    tmp_path, monkeypatch
):
    failures: list[tuple[int, str]] = []
    selections = [4, 5]
    browsers: list[FakeBrowser] = []
    chromium = FakeChromium()

    def browser_factory() -> FakeBrowser:
        browser = FakeBrowser(evaluate_handler=_arena_stalling_stream_handler())
        browsers.append(browser)
        return browser

    chromium.browser_factory = browser_factory
    install_playwright(monkeypatch, chromium)
    transport = ArenaBrowserTransport(
        _store(tmp_path),
        timeout_ms=20,
        proxy_provider=lambda: (selections.pop(0), dict(PROXY)),
        proxy_failure=lambda index, reason: failures.append((index, reason)),
    )

    completion = await transport.open_completion("hello", "model-uuid")

    async def collect() -> None:
        async for _ in completion.deltas():
            pass

    with pytest.raises(NativeError) as info:
        await asyncio.wait_for(collect(), timeout=2)

    assert info.value.code == "upstream_unavailable"
    assert "stalled" in info.value.message
    assert failures == [(4, "stream stalled")]
    assert transport._page is None
    assert transport._playwright is None
    assert transport._proxy_index is None
    assert browsers[0].close_count == 1
    assert browsers[0].contexts[0].close_count == 1

    await completion.aclose()
    await completion.aclose()
    assert transport._request_lock.locked() is False

    await transport._ensure_started()

    assert transport._proxy_index == 5
    assert chromium.launch_count == 2
    assert selections == []
    await transport.aclose()


@pytest.mark.asyncio
async def test_arena_direct_stream_stall_keeps_browser(tmp_path, monkeypatch):
    browsers: list[FakeBrowser] = []
    chromium = FakeChromium()

    def browser_factory() -> FakeBrowser:
        browser = FakeBrowser(evaluate_handler=_arena_stalling_stream_handler())
        browsers.append(browser)
        return browser

    chromium.browser_factory = browser_factory
    install_playwright(monkeypatch, chromium)
    transport = ArenaBrowserTransport(_store(tmp_path), timeout_ms=20)

    completion = await transport.open_completion("hello", "model-uuid")

    async def collect() -> None:
        async for _ in completion.deltas():
            pass

    with pytest.raises(NativeError) as info:
        await asyncio.wait_for(collect(), timeout=2)

    assert info.value.code == "upstream_unavailable"
    assert transport._page is not None
    assert browsers[0].close_count == 0

    await completion.aclose()
    assert transport._page is not None
    await transport.aclose()
    assert browsers[0].close_count == 1


@pytest.mark.asyncio
async def test_arena_queued_request_never_reuses_stalled_page(tmp_path, monkeypatch):
    failures: list[tuple[int, str]] = []
    selections = [4, 5]
    browsers: list[FakeBrowser] = []
    chromium = FakeChromium()

    def browser_factory() -> FakeBrowser:
        browser = FakeBrowser(evaluate_handler=_arena_stalling_stream_handler())
        browsers.append(browser)
        return browser

    chromium.browser_factory = browser_factory
    install_playwright(monkeypatch, chromium)
    transport = ArenaBrowserTransport(
        _store(tmp_path),
        timeout_ms=20,
        proxy_provider=lambda: (selections.pop(0), dict(PROXY)),
        proxy_failure=lambda index, reason: failures.append((index, reason)),
    )

    first = await transport.open_completion("hello", "model-uuid")
    stalled_page = transport._page

    # Queued while the stalled completion still owns the request lock.
    queued = asyncio.create_task(transport.open_completion("again", "model-uuid"))
    await asyncio.sleep(0.01)
    assert queued.done() is False

    async def collect() -> None:
        async for _ in first.deltas():
            pass

    with pytest.raises(NativeError) as info:
        await asyncio.wait_for(collect(), timeout=2)
    assert info.value.code == "upstream_unavailable"
    assert "stalled" in info.value.message
    assert failures == [(4, "stream stalled")]

    second = await asyncio.wait_for(queued, timeout=2)

    assert browsers[0].close_count == 1
    assert transport._page is not None
    assert transport._page is not stalled_page
    assert transport._page is browsers[1].contexts[0].pages[0]
    assert transport._proxy_index == 5
    assert chromium.launch_count == 2
    assert selections == []

    await second.aclose()
    await first.aclose()
    await transport.aclose()


@pytest.mark.asyncio
async def test_arena_emit_bounds_full_queue():
    transport = object.__new__(ArenaBrowserTransport)
    transport._queue = asyncio.Queue(maxsize=1)
    transport._active_id = "req"
    queue = transport._queue

    await transport._emit({"id": "req", "line": "one"})
    await transport._emit({"id": "req", "line": "two"})

    assert transport._queue is None
    overflow = queue.get_nowait()
    assert overflow["done"] is True
    assert "overflow" in overflow["error"]
    with pytest.raises(asyncio.QueueEmpty):
        queue.get_nowait()


@pytest.mark.asyncio
async def test_arena_persistent_goto_uses_first_response_timeout(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir()
    entered = asyncio.Event()

    async def hanging_goto(*args: Any, **kwargs: Any) -> None:
        entered.set()
        await asyncio.Event().wait()

    page = FakePage(goto_handler=hanging_goto)
    chromium = FakeChromium()
    chromium.persistent_context = FakeContext(FakeBrowser(), pages=[page])
    install_playwright(monkeypatch, chromium)
    transport = ArenaBrowserTransport(
        _store(tmp_path),
        timeout_ms=600_000,
        first_response_timeout_ms=20,
        profile_dir=profile,
    )

    task = asyncio.create_task(transport._ensure_started())
    await asyncio.wait_for(entered.wait(), timeout=2)
    assert page.goto_kwargs[0]["timeout"] == 20.0

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await transport.aclose()

    assert chromium.launch_count == 0


def test_arena_js_rejects_oversized_line_before_emit():
    source = inspect.getsource(ArenaBrowserTransport._read_stream)
    guard = source.index("if (index > 1000000)")
    emit = source.index("emit({line});")
    assert guard < emit


@pytest.mark.asyncio
async def test_arena_emit_rejects_oversized_line():
    transport = object.__new__(ArenaBrowserTransport)
    transport._queue = asyncio.Queue(maxsize=2)
    transport._active_id = "req"
    queue = transport._queue

    await transport._emit({"id": "req", "line": "x" * (MAX_SSE_LINE_CHARS + 1)})

    assert transport._queue is None
    overflow = queue.get_nowait()
    assert overflow["done"] is True
    assert "too large" in overflow["error"]
