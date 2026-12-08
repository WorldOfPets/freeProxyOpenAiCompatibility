from __future__ import annotations

import asyncio
import json
import math
from typing import Any

from fastapi import Request

from ..errors import InvalidRequest, PayloadTooLarge, RequestTimeout, TooManyChunks

MAX_BODY_CHUNKS = 10_000


async def read_limited_body(
    request: Request,
    limit: int,
    *,
    timeout_seconds: float = 30.0,
) -> bytes:
    declared = request.headers.get("content-length")
    if declared:
        try:
            if int(declared) > limit:
                raise PayloadTooLarge(limit)
        except ValueError:
            pass

    buffer = bytearray()
    total = 0
    chunks = 0
    try:
        async with asyncio.timeout(timeout_seconds):
            async for chunk in request.stream():
                chunks += 1
                if chunks > MAX_BODY_CHUNKS:
                    raise TooManyChunks(MAX_BODY_CHUNKS)
                total += len(chunk)
                if total > limit:
                    raise PayloadTooLarge(limit)
                buffer.extend(chunk)
    except TimeoutError:
        raise RequestTimeout from None
    return bytes(buffer)


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"{value} is not valid JSON")


def _validate_json_tree(payload: Any) -> None:
    """Reject values that parse cleanly but cannot be proxied safely.

    Iterative walk so deeply nested input cannot exhaust the stack: strings
    must be UTF-8 encodable (no lone surrogates) and floats must be finite
    (``NaN``/``Infinity``/overflow). Arbitrary-precision integers are kept.
    """
    stack: list[Any] = [payload]
    while stack:
        value = stack.pop()
        if isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise InvalidRequest("Request body contains text that is not valid UTF-8") from None
        elif isinstance(value, float):
            if not math.isfinite(value):
                raise InvalidRequest("Request body contains a non-finite number")
        elif isinstance(value, dict):
            for key, item in value.items():
                stack.append(key)
                stack.append(item)
        elif isinstance(value, list):
            stack.extend(value)


def parse_json_object(raw: bytes) -> dict[str, Any]:
    if not raw:
        raise InvalidRequest("Request body is empty")
    try:
        payload = json.loads(raw, parse_constant=_reject_json_constant)
    except (ValueError, OverflowError, UnicodeDecodeError, RecursionError):
        raise InvalidRequest("Request body must be valid JSON") from None
    if not isinstance(payload, dict):
        raise InvalidRequest("Request body must be a JSON object")
    _validate_json_tree(payload)
    return payload
