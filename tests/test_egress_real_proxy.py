"""Transport tests against a local HTTP forward proxy.

Only plain HTTP is used: the proxy is an ``asyncio.start_server`` instance and
target hostnames are never resolved or contacted. This proves that
``ProxyPoolTransport`` speaks absolute-form HTTP to the proxy instead of
connecting directly.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import httpx
import pytest

from freeproxy.egress import ProxyPool, parse_proxy_urls

_HEADER_END = b"\r\n\r\n"


@dataclass
class _ProxyServer:
    requests: list[tuple[str, bytes, bytes]] = field(default_factory=list)
    responses: list[bytes] = field(default_factory=list)
    server: asyncio.AbstractServer | None = None
    port: int = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


async def _read_request(
    reader: asyncio.StreamReader,
) -> tuple[str, bytes, bytes]:
    header = await reader.readuntil(_HEADER_END)
    head, _, body = header.partition(_HEADER_END)
    lines = head.split(b"\r\n")
    request_line = lines[0].decode("latin-1")
    content_length = 0
    for line in lines[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            content_length = int(value.strip() or 0)
    if content_length:
        body += await reader.readexactly(content_length)
    return request_line, head, body


@contextlib.asynccontextmanager
async def _start_proxy(responses: list[bytes]) -> AsyncIterator[_ProxyServer]:
    proxy = _ProxyServer(responses=list(responses))

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            proxy.requests.append(await _read_request(reader))
            response = proxy.responses.pop(0)
            writer.write(response)
            await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    proxy.server = server
    proxy.port = server.sockets[0].getsockname()[1]
    try:
        yield proxy
    finally:
        server.close()
        await server.wait_closed()


def _response(status_line: str, body: bytes = b"ok") -> bytes:
    return (
        f"{status_line}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Content-Type: text/plain\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("latin-1") + body


def _pool(urls: str, *, max_attempts: int = 2) -> ProxyPool:
    return ProxyPool(
        parse_proxy_urls(urls),
        failure_threshold=1,
        max_attempts=max_attempts,
        allow_private=True,
        health_interval_seconds=3600.0,
    )


@pytest.mark.asyncio
async def test_transport_uses_absolute_form_forward_proxy() -> None:
    async with _start_proxy([_response("HTTP/1.1 200 OK")]) as proxy:
        pool = _pool(proxy.url)
        transport = pool.transport("provider")
        assert transport is not None
        try:
            async with httpx.AsyncClient(transport=transport) as client:
                response = await client.get("http://upstream.test/v1/models")
        finally:
            await pool.aclose()

    assert response.status_code == 200
    assert response.text == "ok"
    assert proxy.requests
    request_line, headers, _ = proxy.requests[0]
    assert request_line == "GET http://upstream.test/v1/models HTTP/1.1"
    assert b"Host: upstream.test" in headers


@pytest.mark.asyncio
async def test_transport_fails_over_when_proxy_returns_407() -> None:
    async with (
        _start_proxy([_response("HTTP/1.1 407 Proxy Authentication Required", b"")]) as first,
        _start_proxy([_response("HTTP/1.1 200 OK")]) as second,
    ):
        pool = _pool(f"{first.url},{second.url}")
        transport = pool.transport("provider")
        assert transport is not None
        try:
            async with httpx.AsyncClient(transport=transport) as client:
                response = await client.get("http://upstream.test/v1/chat")
        finally:
            await pool.aclose()

    assert response.status_code == 200
    assert response.text == "ok"
    assert len(first.requests) == 1
    assert len(second.requests) == 1
    assert first.requests[0][0] == "GET http://upstream.test/v1/chat HTTP/1.1"
    snapshot = {item["index"]: item for item in pool.snapshot()}
    assert snapshot[0]["last_error"] == "HTTP 407"
    assert snapshot[0]["failures"] == 1
