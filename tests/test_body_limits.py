from __future__ import annotations

import pytest
from starlette.requests import Request

from freeproxy.api.utils import read_limited_body
from freeproxy.errors import TooManyChunks


def _request(messages: list[dict[str, object]]) -> Request:
    async def receive() -> dict[str, object]:
        return messages.pop(0)

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8080),
    }
    return Request(scope, receive)


@pytest.mark.asyncio
async def test_read_limited_body_accepts_normal_chunks() -> None:
    request = _request(
        [
            {"type": "http.request", "body": b'{"model":', "more_body": True},
            {"type": "http.request", "body": b'"auto"}', "more_body": False},
        ]
    )

    assert await read_limited_body(request, 1024) == b'{"model":"auto"}'


@pytest.mark.asyncio
async def test_read_limited_body_rejects_too_many_chunks() -> None:
    request = _request([{"type": "http.request", "body": b"x", "more_body": True}] * 10_001)

    with pytest.raises(TooManyChunks) as info:
        await read_limited_body(request, 1_000_000)

    assert info.value.status_code == 413
    assert info.value.code == "request_too_many_chunks"
