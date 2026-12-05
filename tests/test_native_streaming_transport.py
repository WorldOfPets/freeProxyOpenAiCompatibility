from __future__ import annotations

import asyncio
import contextlib
import time

import httpx
import pytest
from fastapi import FastAPI, Request
from starlette.responses import JSONResponse

from freeproxy.native.transport import StreamingASGITransport


def _client(app, *, timeout: float = 5.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=StreamingASGITransport(app),
        base_url="http://native",
        timeout=timeout,
    )


def _start(status: int = 200, content_type: bytes = b"text/plain") -> dict:
    return {
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", content_type)],
    }


async def test_first_chunk_is_streamed_before_app_finishes() -> None:
    async def app(scope, receive, send) -> None:
        assert scope["type"] == "http"
        assert scope["asgi"]["version"] == "3.0"
        await send(_start())
        await send({"type": "http.response.body", "body": b"Hel", "more_body": True})
        await asyncio.sleep(0.5)
        await send({"type": "http.response.body", "body": b"lo", "more_body": False})

    async with _client(app) as client:
        async with client.stream("POST", "/stream") as response:
            chunks: list[bytes] = []
            first_elapsed: float | None = None
            started = time.perf_counter()
            async for chunk in response.aiter_raw():
                if first_elapsed is None:
                    first_elapsed = time.perf_counter() - started
                chunks.append(chunk)
            assert time.perf_counter() - started >= 0.4
        assert first_elapsed is not None
        assert first_elapsed < 0.3
        assert b"".join(chunks) == b"Hello"


async def test_timeout_while_waiting_for_response_start() -> None:
    cancelled = asyncio.Event()

    async def app(scope, receive, send) -> None:
        try:
            await asyncio.sleep(0.5)
        finally:
            cancelled.set()
        await send(_start())

    async with _client(app, timeout=0.05) as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.get("/slow-start")

    assert cancelled.is_set()


async def test_timeout_between_body_chunks() -> None:
    cancelled = asyncio.Event()

    async def app(scope, receive, send) -> None:
        await send(_start())
        await send({"type": "http.response.body", "body": b"first", "more_body": True})
        try:
            await asyncio.sleep(0.5)
        finally:
            cancelled.set()
        await send({"type": "http.response.body", "body": b"second", "more_body": False})

    async with _client(app, timeout=0.05) as client, client.stream("GET", "/slow-body") as response:
        iterator = response.aiter_raw()
        assert await anext(iterator) == b"first"
        with pytest.raises(httpx.ReadTimeout):
            await anext(iterator)
        await iterator.aclose()

    assert cancelled.is_set()


async def test_non_streaming_json_response() -> None:
    async def app(scope, receive, send) -> None:
        response = JSONResponse({"ok": True, "path": scope["path"]})
        await response(scope, receive, send)

    async with _client(app) as client:
        response = await client.get("/json")

    assert response.status_code == 200
    assert response.json() == {"ok": True, "path": "/json"}


async def test_malformed_response_start_fails_fast() -> None:
    async def app(scope, receive, send) -> None:
        # Missing ``status``: the transport must fail the start future instead
        # of waiting for the read timeout.
        await send({"type": "http.response.start"})

    async with _client(app, timeout=0.05) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("/malformed-start")


async def test_request_body_round_trips() -> None:
    app = FastAPI()

    @app.post("/echo")
    async def echo(request: Request) -> dict:
        payload = await request.json()
        return {"payload": payload}

    async with _client(app) as client:
        response = await client.post("/echo", json={"hello": "world", "n": 1})

    assert response.status_code == 200
    assert response.json() == {"payload": {"hello": "world", "n": 1}}


async def test_app_exception_before_start_is_connect_error() -> None:
    async def app(scope, receive, send) -> None:
        raise RuntimeError("boom before start")

    async with _client(app) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("/boom")


async def test_app_exception_after_start_is_request_error() -> None:
    async def app(scope, receive, send) -> None:
        await send(_start())
        raise RuntimeError("boom after start")

    async with _client(app) as client:
        with pytest.raises(httpx.RequestError) as exc_info:
            await client.get("/boom-after-start")

    assert isinstance(exc_info.value, httpx.ReadError)


async def test_early_close_cancels_app_task() -> None:
    cancelled = asyncio.Event()
    task_ref: list[asyncio.Task] = []

    async def app(scope, receive, send) -> None:
        current = asyncio.current_task()
        assert current is not None
        task_ref.append(current)
        try:
            await send(_start())
            await send({"type": "http.response.body", "body": b"chunk", "more_body": True})
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async with _client(app) as client, client.stream("GET", "/forever") as response:
        iterator = response.aiter_raw()
        assert await anext(iterator) == b"chunk"
        await response.aclose()
        with contextlib.suppress(Exception):
            await iterator.aclose()

    assert cancelled.is_set()
    assert len(task_ref) == 1
    assert task_ref[0].done()
