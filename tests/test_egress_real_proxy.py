"""Transport tests against a local HTTP forward proxy.

Only plain HTTP is used: the proxy is an ``asyncio.start_server`` instance and
target hostnames are never resolved or contacted. This proves that
``ProxyPoolTransport`` speaks absolute-form HTTP to the proxy instead of
connecting directly.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import httpx
import pytest

from freeproxy.egress import EgressProxyUnavailable, ProxyPool, parse_proxy_urls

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


@dataclass
class _SocksRequest:
    host: str
    port: int
    request_line: str
    headers: bytes


@dataclass
class _SocksServer:
    requests: list[_SocksRequest] = field(default_factory=list)
    auth: list[tuple[str, str]] = field(default_factory=list)
    server: asyncio.AbstractServer | None = None
    port: int = 0
    scheme: str = "socks5"
    response: bytes = field(default_factory=lambda: _response("HTTP/1.1 200 OK"))

    @property
    def url(self) -> str:
        return f"{self.scheme}://127.0.0.1:{self.port}"


async def _read_socks_auth(reader: asyncio.StreamReader) -> tuple[str, str]:
    version = (await reader.readexactly(1))[0]
    if version != 1:
        raise AssertionError(f"unexpected auth version {version}")
    username = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
    password = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
    return username, password


@contextlib.asynccontextmanager
async def _start_socks_proxy(
    *,
    scheme: str = "socks5",
    with_auth: bool = False,
    expected_auth: tuple[str, str] | None = None,
    response: bytes | None = None,
) -> AsyncIterator[_SocksServer]:
    proxy = _SocksServer(
        scheme=scheme,
        response=response or _response("HTTP/1.1 200 OK"),
    )

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            version, method_count = await reader.readexactly(2)
            if version != 5:
                raise AssertionError(f"unexpected socks version {version}")
            methods = await reader.readexactly(method_count)
            if with_auth:
                if 0x02 not in methods:
                    writer.write(b"\x05\xff")
                    return
                writer.write(b"\x05\x02")
                await writer.drain()
                credentials = await _read_socks_auth(reader)
                proxy.auth.append(credentials)
                if expected_auth is not None and credentials != expected_auth:
                    writer.write(b"\x01\x01")
                    await writer.drain()
                    return
                writer.write(b"\x01\x00")
                await writer.drain()
            else:
                writer.write(b"\x05\x00")
                await writer.drain()

            version, command, _reserved, address_type = await reader.readexactly(4)
            if version != 5 or command != 1:
                raise AssertionError("unexpected SOCKS5 CONNECT")
            if address_type == 3:
                host = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
            elif address_type == 1:
                host = str(ipaddress.IPv4Address(await reader.readexactly(4)))
            elif address_type == 4:
                host = str(ipaddress.IPv6Address(await reader.readexactly(16)))
            else:
                raise AssertionError(f"unexpected address type {address_type}")
            port = int.from_bytes(await reader.readexactly(2), "big")
            writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            await writer.drain()

            request_line, headers, _body = await _read_request(reader)
            proxy.requests.append(
                _SocksRequest(host=host, port=port, request_line=request_line, headers=headers)
            )
            writer.write(proxy.response)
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


@pytest.mark.asyncio
async def test_transport_uses_local_socks5_proxy() -> None:
    async with _start_socks_proxy() as proxy:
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
    assert proxy.requests[0].host == "upstream.test"
    assert proxy.requests[0].port == 80
    assert "Host: upstream.test" in proxy.requests[0].headers.decode("latin-1")


@pytest.mark.asyncio
async def test_transport_uses_socks5h_with_proxy_auth() -> None:
    async with _start_socks_proxy(scheme="socks5h", with_auth=True) as proxy:
        authenticated_url = proxy.url.replace("socks5h://", "socks5h://alice:topsecret@")
        pool = _pool(authenticated_url)
        transport = pool.transport("provider")
        assert transport is not None
        try:
            async with httpx.AsyncClient(transport=transport) as client:
                response = await client.get("http://upstream.test/v1/chat")
        finally:
            await pool.aclose()

    assert response.status_code == 200
    assert response.text == "ok"
    assert proxy.requests
    assert proxy.requests[0].host == "upstream.test"
    assert proxy.requests[0].port == 80
    assert proxy.auth == [("alice", "topsecret")]


@pytest.mark.asyncio
async def test_health_probe_uses_local_socks5_proxy() -> None:
    async with _start_socks_proxy() as proxy:
        pool = ProxyPool(
            parse_proxy_urls(proxy.url),
            health_url="http://upstream.test/health",
            failure_threshold=1,
            max_attempts=1,
            allow_private=True,
            health_interval_seconds=3600.0,
        )
        try:
            await pool.check_all()
            snapshot = pool.snapshot()[0]
        finally:
            await pool.aclose()

    assert snapshot["healthy"] is True
    assert snapshot["failures"] == 0
    assert snapshot["scheme"] == "socks5"
    assert proxy.requests
    assert proxy.requests[0].host == "upstream.test"
    assert proxy.requests[0].port == 80


@pytest.mark.asyncio
async def test_socks_upstream_407_is_returned_without_penalty() -> None:
    async with _start_socks_proxy(
        response=_response(
            "HTTP/1.1 407 Proxy Authentication Required",
            b"upstream says no",
        )
    ) as proxy:
        pool = _pool(proxy.url, max_attempts=1)
        transport = pool.transport("provider")
        assert transport is not None
        try:
            response = await transport.handle_async_request(
                httpx.Request("GET", "http://upstream.test/v1/chat")
            )
            snapshot = pool.snapshot()[0]
            assert response.status_code == 407
            assert snapshot["failures"] == 0
            # The SOCKS tunnel itself succeeded: headers may mark it healthy,
            # but it must not be punished or cooled down.
            assert snapshot["healthy"] is not False
            assert snapshot["cooldown_remaining"] == 0.0
            assert snapshot["last_error"] is None
            assert await response.aread() == b"upstream says no"
        finally:
            await pool.aclose()


@pytest.mark.asyncio
async def test_socks_auth_failure_fails_over_to_next_endpoint() -> None:
    async with (
        _start_socks_proxy(
            with_auth=True,
            expected_auth=("alice", "correct"),
        ) as bad_socks,
        _start_proxy([_response("HTTP/1.1 200 OK")]) as http_proxy,
    ):
        bad_url = bad_socks.url.replace("socks5://", "socks5://alice:wrong@")
        pool = ProxyPool(
            parse_proxy_urls(f"{bad_url},{http_proxy.url}"),
            failure_threshold=1,
            max_attempts=2,
            allow_private=True,
            health_interval_seconds=3600.0,
        )
        transport = pool.transport("provider")
        assert transport is not None
        try:
            async with httpx.AsyncClient(transport=transport) as client:
                response = await client.get("http://upstream.test/v1/models")
            snapshot = {item["index"]: item for item in pool.snapshot()}
        finally:
            await pool.aclose()

    assert response.status_code == 200
    assert bad_socks.auth == [("alice", "wrong")]
    assert http_proxy.requests
    assert snapshot[0]["failures"] == 1
    assert snapshot[0]["healthy"] is False
    last_error = snapshot[0]["last_error"] or ""
    assert "wrong" not in last_error
    assert "alice" not in last_error


@pytest.mark.asyncio
async def test_socks_auth_failure_fails_closed_without_direct_fallback() -> None:
    async with _start_socks_proxy(
        with_auth=True,
        expected_auth=("alice", "correct"),
    ) as bad_socks:
        bad_url = bad_socks.url.replace("socks5://", "socks5://alice:topsecret@")
        pool = _pool(bad_url, max_attempts=1)
        transport = pool.transport("provider")
        assert transport is not None
        try:
            with pytest.raises(EgressProxyUnavailable):
                await transport.handle_async_request(httpx.Request("GET", "http://upstream.test/"))
            snapshot = pool.snapshot()[0]
        finally:
            await pool.aclose()

    assert snapshot["failures"] == 1
    assert snapshot["healthy"] is False
    last_error = snapshot["last_error"] or ""
    assert "topsecret" not in last_error
    assert "alice" not in last_error
