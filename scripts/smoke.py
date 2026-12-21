"""Smoke test for a running FreeProxyAPI gateway.

The script sends real requests and checks their content, not only HTTP status
codes: the non-stream reply must contain ``gateway-ok`` and the SSE stream must
finish with ``data: [DONE]`` and carry the same marker. Any mismatch prints
``FAIL`` and exits 1.

Usage:
    uv run python scripts/smoke.py
    uv run python scripts/smoke.py --base-url http://127.0.0.1:8080 --model auto
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from typing import Any, NoReturn

import httpx

from freeproxy.http_safety import InsecureHTTPError, check_http_key_safety

EXPECTED_PREFIX = "gateway-ok"
PROMPT = "Reply with exactly: gateway-ok"
STREAM_PREVIEW_CHARS = 800
STREAM_MAX_LINES = 10_000
STREAM_MAX_BYTES = 1024 * 1024
_QUOTE_CHARS = "\"'`"


def _headers(api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    key = api_key.strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def _fail(message: str) -> NoReturn:
    print(f"FAIL: {message}")
    raise SystemExit(1)


def _shorten(value: str, *, limit: int = 200) -> str:
    text = " ".join(value.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _normalize_content(value: str) -> str:
    """Lowercase, collapse whitespace and strip wrapping quotes or backticks."""
    text = " ".join(value.split()).lower()
    for _ in range(3):
        stripped = text.strip(_QUOTE_CHARS + " ")
        if stripped == text:
            break
        text = stripped
    return text


def _has_expected_content(text: str) -> bool:
    """Require ``gateway-ok`` as a separate token, not a prefix of a longer word."""
    start = text.find(EXPECTED_PREFIX)
    while start != -1:
        before = text[start - 1] if start else ""
        end = start + len(EXPECTED_PREFIX)
        after = text[end] if end < len(text) else ""
        if not before.isalnum() and not after.isalnum():
            return True
        start = text.find(EXPECTED_PREFIX, start + 1)
    return False


def _json_payload(response: httpx.Response, label: str) -> Any:
    try:
        return response.json()
    except ValueError:
        _fail(f"{label} returned invalid JSON: {response.text[:300]!r}")


def _print_json(label: str, payload: Any) -> None:
    print(f"\n{label}:")
    print(json.dumps(payload, ensure_ascii=False, indent=2)[:4000])


def _check_health(client: httpx.Client, base_url: str) -> None:
    health = client.get(f"{base_url}/health")
    if health.status_code != 200:
        _fail(f"/health returned {health.status_code}: {health.text[:500]}")
    _print_json("health", _json_payload(health, "/health"))


def _model_ids(client: httpx.Client, base_url: str, headers: dict[str, str]) -> list[str]:
    models = client.get(f"{base_url}/v1/models", headers=headers)
    if models.status_code != 200:
        _fail(f"/v1/models returned {models.status_code}: {models.text[:500]}")
    payload = _json_payload(models, "/v1/models")
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        _fail("/v1/models returned JSON without a data list")
    model_ids = [
        item["id"] for item in data if isinstance(item, dict) and isinstance(item.get("id"), str)
    ]
    print(f"\nmodels ({len(model_ids)}): {', '.join(model_ids[:20])}")
    return model_ids


def _check_chat(response: httpx.Response) -> str:
    payload = _json_payload(response, "chat")
    if not isinstance(payload, dict):
        _fail("chat response is not a JSON object")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        _fail("chat response has no choices")
    first = choices[0]
    message = first.get("message") if isinstance(first, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        _fail("chat response has no non-empty message.content")
    if not _has_expected_content(_normalize_content(content)):
        _fail(f"chat content {_shorten(content)!r} does not contain {EXPECTED_PREFIX!r}")
    return content


def _print_stream_preview(preview: str) -> None:
    print("\nstream preview:")
    print(preview.rstrip())


def _fail_stream(preview: str, message: str) -> NoReturn:
    _print_stream_preview(preview)
    _fail(message)


def _check_stream(stream: httpx.Response) -> str:
    content_type = stream.headers.get("content-type", "")
    if not content_type.lower().startswith("text/event-stream"):
        _fail(f"stream content-type is {content_type!r}, expected text/event-stream")

    lines = 0
    size = 0
    done = False
    parts: list[str] = []
    preview = ""

    for line in stream.iter_lines():
        lines += 1
        size += len(line.encode("utf-8")) + 1
        if lines > STREAM_MAX_LINES or size > STREAM_MAX_BYTES:
            _fail_stream(
                preview,
                f"stream exceeded {STREAM_MAX_LINES} lines or "
                f"{STREAM_MAX_BYTES} bytes before [DONE]",
            )
        if len(preview) < STREAM_PREVIEW_CHARS:
            preview += line[: STREAM_PREVIEW_CHARS - len(preview)] + "\n"

        if line.startswith("event:"):
            if line[len("event:") :].strip() == "error":
                _fail_stream(preview, "stream sent an 'error' event")
            continue
        if not line.startswith("data:"):
            continue
        data = line[len("data:") :].strip()
        if not data:
            continue
        if data == "[DONE]":
            done = True
            break
        try:
            frame = json.loads(data)
        except ValueError:
            _fail_stream(preview, f"stream frame is not valid JSON: {data[:200]!r}")
        if not isinstance(frame, dict):
            _fail_stream(preview, f"stream frame is not a JSON object: {data[:200]!r}")
        error = frame.get("error")
        if "error" in frame and error is not None:
            detail = json.dumps(error, ensure_ascii=False)
            _fail_stream(preview, f"stream returned an error: {_shorten(detail)}")
        choices = frame.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta")
                if not isinstance(delta, dict):
                    continue
                content = delta.get("content")
                if isinstance(content, str):
                    parts.append(content)

    _print_stream_preview(preview)
    if not done:
        _fail(f"stream ended without data: [DONE] ({lines} line(s) read)")

    text = "".join(parts)
    if not _has_expected_content(_normalize_content(text)):
        _fail(f"stream content {_shorten(text)!r} does not contain {EXPECTED_PREFIX!r}")
    return text


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
) -> None:
    parser = argparse.ArgumentParser(description="Check health, models, chat and streaming")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("FREEPROXY_BASE_URL", "http://127.0.0.1:8080"),
        help="Gateway base URL without /v1",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("FREEPROXY_API_KEY", ""),
        help="Client API key (or set FREEPROXY_API_KEY)",
    )
    parser.add_argument("--model", default="auto", help="Model alias or namespaced ID")
    parser.add_argument(
        "--allow-insecure-http",
        action="store_true",
        help="allow sending the API key over plaintext HTTP to a non-loopback host",
    )
    args = parser.parse_args(argv)

    base_url = args.base_url.rstrip("/")
    try:
        warning = check_http_key_safety(
            base_url,
            has_secret=bool(args.api_key.strip()),
            allow_insecure_http=args.allow_insecure_http,
        )
    except InsecureHTTPError as exc:
        _fail(str(exc))
    if warning:
        print(warning, file=sys.stderr)
    headers = _headers(args.api_key)

    payload = {
        "model": args.model,
        "messages": [{"role": "user", "content": PROMPT}],
        "stream": False,
        "max_tokens": 64,
    }

    try:
        with httpx.Client(timeout=120.0, trust_env=False, transport=transport) as client:
            _check_health(client, base_url)

            model_ids = _model_ids(client, base_url, headers)
            if args.model not in model_ids:
                print(f"WARN: requested model '{args.model}' is not in /v1/models")

            chat = client.post(f"{base_url}/v1/chat/completions", headers=headers, json=payload)
            if chat.status_code != 200:
                _fail(f"chat returned {chat.status_code}: {chat.text[:1000]}")
            content = _check_chat(chat)
            print(
                "\nchat:",
                f"provider={chat.headers.get('x-freeproxy-provider')}",
                f"model={chat.headers.get('x-freeproxy-model')}",
                f"content={_shorten(content)!r}",
            )

            with client.stream(
                "POST",
                f"{base_url}/v1/chat/completions",
                headers=headers,
                json={**payload, "stream": True},
            ) as stream:
                if stream.status_code != 200:
                    _fail(f"stream returned {stream.status_code}: {stream.read()[:1000]!r}")
                print(
                    "\nstream:",
                    f"status={stream.status_code}",
                    f"provider={stream.headers.get('x-freeproxy-provider')}",
                    f"content-type={stream.headers.get('content-type')}",
                )
                _check_stream(stream)
    except (httpx.HTTPError, httpx.StreamError) as exc:
        _fail(f"HTTP error: {exc}")

    print("\nOK")


if __name__ == "__main__":
    main()
