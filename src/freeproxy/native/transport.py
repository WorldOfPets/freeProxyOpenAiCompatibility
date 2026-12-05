"""Streaming in-process ASGI transport for native providers.

``httpx.ASGITransport`` buffers the whole ASGI response body and only returns
the ``httpx.Response`` once the application has finished.  Native providers
stream OpenAI-compatible SSE, so they need the response as soon as
``http.response.start`` is sent, with body chunks forwarded from a bounded
queue as the app produces them.

This module is intentionally isolated: it only depends on ``httpx`` and the
stdlib ASGI contract.  It performs no network I/O and does not own lifespan
handling (same limitation as ``httpx.ASGITransport``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, MutableMapping
from typing import Any

import httpx

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

# Default number of body chunks buffered before the app is back-pressured.
DEFAULT_QUEUE_SIZE = 1


class _EndOfBody:
    """Sentinel marking a clean end of the response body."""

    __slots__ = ()


class _AppError:
    """Sentinel carrying an application exception raised after start."""

    __slots__ = ("exception",)

    def __init__(self, exception: BaseException) -> None:
        self.exception = exception


_END = _EndOfBody()


def _scope_from_request(
    request: httpx.Request,
    *,
    root_path: str = "",
    client: tuple[str, int] = ("127.0.0.1", 0),
) -> Scope:
    url = request.url
    default_port = 443 if url.scheme == "https" else 80
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": request.method,
        "scheme": url.scheme,
        "path": url.path,
        "raw_path": url.raw_path.split(b"?")[0],
        "query_string": url.query,
        "root_path": root_path,
        "headers": [(name.lower(), value) for name, value in request.headers.raw],
        "client": client,
        "server": (url.host, url.port or default_port),
    }


def _read_timeout(request: httpx.Request) -> float | None:
    """Extract the per-request read timeout, ``None`` meaning unbounded."""
    timeout = request.extensions.get("timeout")
    if not isinstance(timeout, dict):
        return None
    value = timeout.get("read")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


async def _cancel_task(task: asyncio.Task[None]) -> None:
    """Cancel ``task`` and await it without leaking exceptions."""
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        # Re-raise only if *our* caller was cancelled, not the app task.
        if not task.cancelled():
            raise
    except Exception:  # noqa: BLE001 - defensive cleanup best effort
        pass


class _StreamingASGIByteStream(httpx.AsyncByteStream):
    """Body stream fed by an app task through a bounded queue."""

    def __init__(
        self,
        *,
        queue: asyncio.Queue[bytes | _EndOfBody | _AppError],
        task: asyncio.Task[None],
        read_timeout: float | None,
        request: httpx.Request,
        disconnected: asyncio.Event,
    ) -> None:
        self._queue = queue
        self._task = task
        self._read_timeout = read_timeout
        self._request = request
        self._disconnected = disconnected
        self._closed = False

    async def _next_chunk(self) -> bytes | _EndOfBody | _AppError:
        if self._read_timeout is None:
            return await self._queue.get()
        try:
            return await asyncio.wait_for(self._queue.get(), self._read_timeout)
        except TimeoutError:
            raise httpx.ReadTimeout(
                f"Timed out reading response body after {self._read_timeout}s",
                request=self._request,
            ) from None

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            while True:
                item = await self._next_chunk()
                if isinstance(item, _EndOfBody):
                    return
                if isinstance(item, _AppError):
                    raise httpx.ReadError(
                        "ASGI application raised after response start",
                        request=self._request,
                    ) from None
                yield item
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        # Wake a pending ``receive`` in the app so it can observe the
        # disconnect before the app task is cancelled.
        self._disconnected.set()
        await _cancel_task(self._task)


class StreamingASGITransport(httpx.AsyncBaseTransport):
    """ASGI transport that forwards response chunks while the app is running.

    Drop-in replacement for ``httpx.ASGITransport`` for streaming endpoints.
    The response is returned once the app emits ``http.response.start``; each
    ``http.response.body`` chunk is pushed through a bounded queue which
    applies back-pressure to the application.

    The task that drives the app is owned by the returned response stream and
    is cancelled when the stream is closed, so consumers that stop iterating
    early do not leak tasks.

    The request body is read fully from ``request.content`` and delivered in a
    single ``http.request`` message; streaming uploads are not supported
    (native provider requests are JSON or empty).
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        root_path: str = "",
        client: tuple[str, int] = ("127.0.0.1", 0),
        queue_size: int = DEFAULT_QUEUE_SIZE,
    ) -> None:
        if queue_size < 1:
            raise ValueError("queue_size must be >= 1")
        self.app = app
        self.root_path = root_path
        self.client = client
        self.queue_size = queue_size

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        loop = asyncio.get_running_loop()
        scope = _scope_from_request(request, root_path=self.root_path, client=self.client)
        read_timeout = _read_timeout(request)

        queue: asyncio.Queue[bytes | _EndOfBody | _AppError] = asyncio.Queue(
            maxsize=self.queue_size
        )
        start_future: asyncio.Future[tuple[int, list[tuple[bytes, bytes]]]] = loop.create_future()
        body_complete = asyncio.Event()
        disconnected = asyncio.Event()
        response_started = False
        receive_done = False

        async def receive() -> Message:
            nonlocal receive_done
            if receive_done:
                # Do not fake a disconnect: streaming frameworks listen for
                # ``http.disconnect`` to stop the response early.  Block until
                # the consumer actually closes the stream (or cancels the app).
                await disconnected.wait()
                return {"type": "http.disconnect"}
            receive_done = True
            return {
                "type": "http.request",
                "body": request.content,
                "more_body": False,
            }

        async def send(message: Message) -> None:
            nonlocal response_started

            message_type = message.get("type")
            if message_type == "http.response.start":
                if response_started:
                    raise RuntimeError("Duplicate http.response.start message")
                # Parse before flipping ``response_started``: a malformed
                # start must propagate to ``run_app`` so it fails
                # ``start_future`` fast instead of hanging the client until
                # the read timeout.
                status = int(message["status"])
                headers = [
                    (bytes(name).lower(), bytes(value))
                    for name, value in message.get("headers", [])
                ]
                response_started = True
                if not start_future.done():
                    start_future.set_result((status, headers))
                return

            if message_type == "http.response.body":
                if not response_started:
                    raise RuntimeError("http.response.body received before http.response.start")
                body = message.get("body", b"")
                if body:
                    await queue.put(body)
                if not message.get("more_body", False):
                    body_complete.set()
                    await queue.put(_END)
                return

            # ``http.response.trailers`` and unknown extensions are ignored.
            return

        async def run_app() -> None:
            try:
                await self.app(scope, receive, send)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - mapped to httpx errors below
                if not response_started:
                    if not start_future.done():
                        start_future.set_exception(
                            httpx.ConnectError(
                                "ASGI application raised before response start",
                                request=request,
                            )
                        )
                    return
                if not body_complete.is_set():
                    body_complete.set()
                    await queue.put(_AppError(exc))
                return

            if not response_started:
                if not start_future.done():
                    start_future.set_exception(
                        httpx.ReadError(
                            "ASGI application exited before response start",
                            request=request,
                        )
                    )
                return
            if not body_complete.is_set():
                body_complete.set()
                await queue.put(_END)

        task = loop.create_task(run_app(), name="freeproxy-streaming-asgi-app")

        try:
            if read_timeout is None:
                status, headers = await start_future
            else:
                status, headers = await asyncio.wait_for(start_future, read_timeout)
        except TimeoutError:
            await _cancel_task(task)
            raise httpx.ReadTimeout(
                f"Timed out waiting for response start after {read_timeout}s",
                request=request,
            ) from None
        except httpx.HTTPError:
            await _cancel_task(task)
            raise
        except asyncio.CancelledError:
            await _cancel_task(task)
            raise

        stream = _StreamingASGIByteStream(
            queue=queue,
            task=task,
            read_timeout=read_timeout,
            request=request,
            disconnected=disconnected,
        )
        return httpx.Response(
            status_code=status,
            headers=headers,
            stream=stream,
            request=request,
        )


__all__ = ["StreamingASGITransport"]
