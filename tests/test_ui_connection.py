"""Real uvicorn/httptools connection-level checks for early 413/408."""

from __future__ import annotations

import contextlib
import json
import socket
import threading
import time
from typing import Any

import httpx
import pytest

from freeproxy.main import create_app

from .conftest import make_config, make_settings

pytest.importorskip("httptools")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _recv_until_eof(port: int, payload: bytes, *, timeout: float = 3.0) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.sendall(payload)
        sock.settimeout(timeout)
        chunks: list[bytes] = []
        while True:
            try:
                chunk = sock.recv(65536)
            except TimeoutError:
                pytest.fail("connection stayed open after early 413/408 (no EOF)")
            except (ConnectionResetError, ConnectionAbortedError):
                # A client that is still writing when the early 413 closes can
                # observe WSAECONNABORTED instead of a clean FIN.
                break
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)


def _parse_response(raw: bytes) -> tuple[int, dict[str, str], bytes]:
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    assert lines and lines[0].startswith(b"HTTP/1.")
    status = int(lines[0].split()[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, _, value = line.partition(b":")
        headers[name.decode("latin-1").strip().lower()] = value.decode("latin-1").strip()
    return status, headers, body


def _get(port: int, path: str) -> tuple[int, dict[str, str], bytes]:
    request = (
        f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
    ).encode()
    return _parse_response(_recv_until_eof(port, request))


def _post_no_body(
    port: int,
    path: str,
    *,
    headers: list[str],
    body: bytes = b"",
) -> bytes:
    request = (
        f"POST {path} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        + "\r\n".join(headers)
        + "\r\n"
        + "Connection: keep-alive\r\n"
        + "\r\n"
    ).encode() + body
    return _recv_until_eof(port, request)


def _post_chunked(
    port: int,
    path: str,
    *,
    headers: list[str],
) -> bytes:
    """Send a chunked request with one non-terminating chunk."""
    request = (
        f"POST {path} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        + "\r\n".join(headers)
        + "\r\n"
        + "Connection: keep-alive\r\n"
        + "\r\n"
    ).encode()
    with socket.create_connection(("127.0.0.1", port), timeout=30) as sock:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        # Keep the socket timeout above the reader join timeout so a real
        # connection-close regression fails with the clear message below.
        sock.settimeout(10.0)
        chunks_out = bytearray()

        def read_response() -> None:
            while True:
                try:
                    chunk = sock.recv(65536)
                except (TimeoutError, ConnectionResetError, ConnectionAbortedError):
                    return
                if not chunk:
                    return
                chunks_out.extend(chunk)

        # Read concurrently: Windows can reset a connection that still has
        # unread server data after the early 413.
        reader = threading.Thread(target=read_response, daemon=True)
        reader.start()
        sock.sendall(request)
        # Do not send the terminating chunk: read_limited_body rejects the
        # fragment and the server closes immediately. One chunk only, so
        # no unread request bytes are left to reset the closing socket.
        # The server may close right after rejecting the fragment.
        with contextlib.suppress(OSError):
            sock.sendall(b"1\r\nx\r\n")
        reader.join(timeout=5.0)
        if reader.is_alive():
            pytest.fail("connection stayed open after chunk-limit 413 (no EOF)")
        return bytes(chunks_out)


def _wait_started(server: Any, thread: threading.Thread, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not server.started and time.monotonic() < deadline:
        if not thread.is_alive():
            break
        time.sleep(0.02)
    assert server.started, "uvicorn server did not start"


@pytest.mark.asyncio
async def test_early_body_errors_close_http11_connection() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"no upstream call expected: {request.url}")

    settings = make_settings(
        admin_api_key="admin-key-0123456789abcdef",
        control_max_body_bytes=1024,
        max_body_bytes=8192,
        body_read_timeout_seconds=0.1,
        log_level="WARNING",
        log_format="text",
    )
    app = create_app(
        settings,
        make_config(),
        http_transport=httpx.MockTransport(handler),
        start_discovery=False,
    )
    port = _free_port()
    import uvicorn

    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            http="httptools",
            # uvicorn inserts the current connection into its set before
            # checking len(connections) >= limit, so 1 rejects even the first
            # request. Two leaves headroom for the tested request; every early
            # response below must end in EOF and a fresh /health connection.
            limit_concurrency=2,
            lifespan="on",
            log_level="warning",
            access_log=False,
        )
    )
    thread = threading.Thread(target=server.run, name="freeproxy-connection-test", daemon=True)
    thread.start()
    try:
        _wait_started(server, thread)

        # 1. Oversized Content-Length must close and release the only slot.
        response = _post_no_body(
            port,
            "/ui/api/rate-limit",
            headers=[
                "Content-Type: application/json",
                "Content-Length: 5000",
            ],
        )
        status, headers, _body = _parse_response(response)
        assert status == 413
        assert headers.get("connection", "").lower() == "close"
        assert _get(port, "/health")[0] == 200

        # 2. Chunked body with no chunks times out, closes and releases the slot.
        response = _post_no_body(
            port,
            "/ui/api/rate-limit",
            headers=["Content-Type: application/json", "Transfer-Encoding: chunked"],
        )
        status, headers, _body = _parse_response(response)
        assert status == 408
        assert headers.get("connection", "").lower() == "close"
        assert _get(port, "/health")[0] == 200

        # 3. Login form declared 70 KB is rejected before reading and closes.
        _status, login_headers, _body = _get(port, "/ui/login")
        cookie = login_headers["set-cookie"].split(";", 1)[0]
        response = _post_no_body(
            port,
            "/ui/login",
            headers=[
                "Content-Type: application/x-www-form-urlencoded",
                "Content-Length: 70000",
                f"Cookie: {cookie}",
            ],
        )
        status, headers, _body = _parse_response(response)
        assert status == 413
        assert headers.get("connection", "").lower() == "close"
        assert _get(port, "/health")[0] == 200

        # 4. Chunked login form with no chunks times out and closes.
        _status, login_headers, _body = _get(port, "/ui/login")
        cookie = login_headers["set-cookie"].split(";", 1)[0]
        response = _post_no_body(
            port,
            "/ui/login",
            headers=[
                "Content-Type: application/x-www-form-urlencoded",
                "Transfer-Encoding: chunked",
                f"Cookie: {cookie}",
            ],
        )
        status, headers, _body = _parse_response(response)
        assert status == 408
        assert headers.get("connection", "").lower() == "close"
        assert _get(port, "/health")[0] == 200

        for v1_path in ("/v1/chat/completions", "/v1/responses"):
            # 5. /v1 oversized body: the route's read_limited_body returns 413
            # and the ProxyError handler must close the connection.
            response = _post_no_body(
                port,
                v1_path,
                headers=[
                    "Authorization: Bearer test-key-0123456789abcdef",
                    "Content-Type: application/json",
                    "Content-Length: 9000",
                ],
            )
            status, headers, body = _parse_response(response)
            assert status == 413
            assert headers.get("connection", "").lower() == "close"
            assert json.loads(body)["error"]["code"] == "payload_too_large"
            assert _get(port, "/health")[0] == 200

            # 6. /v1 body-read timeout: chunked request with no body ends in
            # 408 request_timeout and must release the connection.
            response = _post_no_body(
                port,
                v1_path,
                headers=[
                    "Authorization: Bearer test-key-0123456789abcdef",
                    "Content-Type: application/json",
                    "Transfer-Encoding: chunked",
                ],
            )
            status, headers, body = _parse_response(response)
            assert status == 408
            assert headers.get("connection", "").lower() == "close"
            assert json.loads(body)["error"]["code"] == "request_timeout"
            assert _get(port, "/health")[0] == 200
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        assert not thread.is_alive()


@pytest.mark.asyncio
async def test_chunk_limit_closes_http11_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    # The real 10_001 threshold and multi-message counting for read_limited_body
    # are covered by tests/test_body_limits.py; the middleware chunk counter is
    # covered by tests/test_ui_hardening.py. 0 makes the first body fragment
    # trigger TooManyChunks: uvicorn/httptools coalesces HTTP chunk writes into
    # arbitrary ASGI body messages, so a positive small threshold cannot be
    # forced reliably over a real socket.
    monkeypatch.setattr("freeproxy.api.utils.MAX_BODY_CHUNKS", 0)

    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"no upstream call expected: {request.url}")

    settings = make_settings(
        admin_api_key="admin-key-0123456789abcdef",
        control_max_body_bytes=1024,
        max_body_bytes=65_536,
        body_read_timeout_seconds=15.0,
        log_level="WARNING",
        log_format="text",
    )
    app = create_app(
        settings,
        make_config(),
        http_transport=httpx.MockTransport(handler),
        start_discovery=False,
    )
    port = _free_port()
    import uvicorn

    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            http="httptools",
            limit_concurrency=2,
            lifespan="on",
            log_level="warning",
            access_log=False,
        )
    )
    thread = threading.Thread(target=server.run, name="freeproxy-chunk-test", daemon=True)
    thread.start()
    try:
        _wait_started(server, thread)
        response = _post_chunked(
            port,
            "/v1/chat/completions",
            headers=[
                "Authorization: Bearer test-key-0123456789abcdef",
                "Content-Type: application/json",
                "Transfer-Encoding: chunked",
            ],
        )
        status, headers, body = _parse_response(response)
        assert status == 413
        assert headers.get("connection", "").lower() == "close"
        assert json.loads(body)["error"]["code"] == "request_too_many_chunks"
        assert _get(port, "/health")[0] == 200
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        assert not thread.is_alive()
