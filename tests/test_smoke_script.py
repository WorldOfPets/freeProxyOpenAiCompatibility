"""Focused tests for scripts/smoke.py content validation (#186).

A smoke check must fail when the gateway answers HTTP 200 with the wrong chat
text, a broken SSE stream or an SSE error frame: HTTP status codes alone are
not enough.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from scripts import smoke

ARGS = ["--base-url", "https://gateway.test", "--api-key", "test-key", "--model", "auto"]
REMOTE_HTTP_ARGS = [
    "--base-url",
    "http://gateway.test",
    "--api-key",
    "test-key",
    "--model",
    "auto",
]
LOOPBACK_HTTP_ARGS = [
    "--base-url",
    "http://127.0.0.1:8080",
    "--api-key",
    "test-key",
    "--model",
    "auto",
]

Handler = Callable[[httpx.Request], httpx.Response]


def _delta(text: str) -> dict[str, Any]:
    return {"choices": [{"delta": {"content": text}}]}


def _sse(*frames: Any, done: bool = True) -> bytes:
    lines = [f"data: {json.dumps(frame, ensure_ascii=False)}" for frame in frames]
    if done:
        lines.append("data: [DONE]")
    return ("\n\n".join(lines) + "\n\n").encode()


# The marker is split across deltas and wrapped in quotes to exercise
# normalisation: accumulated `"Gateway-OK" ` must normalise to `gateway-ok`.
VALID_STREAM = _sse(_delta('"Gateway-'), _delta('OK" '))


def _make_handler(
    *,
    chat_content: str = "gateway-ok",
    chat_body: bytes | None = None,
    chat_status: int = 200,
    stream_body: bytes = VALID_STREAM,
    stream_content_type: str = "text/event-stream",
    stream_status: int = 200,
    model_ids: list[str] | None = None,
    models_status: int = 200,
    health_status: int = 200,
    fail_with: str | None = None,
) -> Handler:
    ids = ["auto"] if model_ids is None else model_ids

    def handler(request: httpx.Request) -> httpx.Response:
        if fail_with is not None and request.url.path == fail_with:
            raise httpx.ConnectError("connection failed", request=request)
        if request.url.path == "/health":
            if health_status != 200:
                return httpx.Response(health_status, text="health failed")
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v1/models":
            if models_status != 200:
                return httpx.Response(models_status, text="models failed")
            return httpx.Response(200, json={"data": [{"id": item} for item in ids]})
        if request.url.path == "/v1/chat/completions":
            payload = json.loads(request.content)
            if payload.get("stream"):
                if stream_status != 200:
                    return httpx.Response(stream_status, text="stream failed")
                return httpx.Response(
                    200,
                    headers={"content-type": stream_content_type},
                    content=stream_body,
                )
            if chat_status != 200:
                return httpx.Response(chat_status, text="chat failed")
            if chat_body is not None:
                return httpx.Response(200, content=chat_body)
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": chat_content}}]},
            )
        return httpx.Response(404)

    return handler


def _run(handler: Handler) -> None:
    smoke.main(ARGS, transport=httpx.MockTransport(handler))


def test_valid_chat_and_stream_print_ok(capsys: pytest.CaptureFixture[str]) -> None:
    _run(_make_handler())

    out = capsys.readouterr().out
    assert "FAIL" not in out
    assert out.rstrip().endswith("OK")


def test_wrong_non_stream_content_fails(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(_make_handler(chat_content="WRONG"))

    assert excinfo.value.code == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "WRONG" in out
    assert "gateway-ok" in out


@pytest.mark.parametrize("content", ["gateway-okay", "gateway-ok1", "xgateway-ok"])
def test_suffixed_or_embedded_marker_fails(
    content: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(_make_handler(chat_content=content))

    assert excinfo.value.code == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert content in out


@pytest.mark.parametrize(
    "content",
    [
        "gateway-ok",
        "gateway-ok.",
        "Gateway-OK",
        " gateway-ok! ",
        "Sure! gateway-ok",
        "«gateway-ok»",
        "**gateway-ok**",
    ],
)
def test_expected_marker_boundaries_pass(content: str, capsys: pytest.CaptureFixture[str]) -> None:
    _run(_make_handler(chat_content=content))

    out = capsys.readouterr().out
    assert "FAIL" not in out
    assert out.rstrip().endswith("OK")


def test_wrong_stream_delta_fails(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(_make_handler(stream_body=_sse(_delta("WRONG"))))

    assert excinfo.value.code == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "stream content" in out
    assert "WRONG" in out


def test_stream_without_done_fails(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(_make_handler(stream_body=_sse(_delta("gateway-ok"), done=False)))

    assert excinfo.value.code == 1
    assert "[DONE]" in capsys.readouterr().out


def test_stream_done_without_content_fails(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(_make_handler(stream_body=_sse()))

    assert excinfo.value.code == 1
    assert "stream content" in capsys.readouterr().out


def test_invalid_stream_frame_fails_without_traceback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(_make_handler(stream_body=b"data: not-json\n\n"))

    assert excinfo.value.code == 1
    out = capsys.readouterr().out
    assert "not valid JSON" in out
    assert "Traceback" not in out


def test_stream_error_frame_fails(capsys: pytest.CaptureFixture[str]) -> None:
    body = _sse({"error": {"message": "boom"}}, _delta("gateway-ok"))

    with pytest.raises(SystemExit) as excinfo:
        _run(_make_handler(stream_body=body))

    assert excinfo.value.code == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "stream returned an error" in out
    assert "boom" in out


@pytest.mark.parametrize("error", [{}, ""], ids=["empty-object", "empty-string"])
def test_empty_error_value_fails(error: Any, capsys: pytest.CaptureFixture[str]) -> None:
    body = _sse({"error": error}, _delta("gateway-ok"))

    with pytest.raises(SystemExit) as excinfo:
        _run(_make_handler(stream_body=body))

    assert excinfo.value.code == 1
    assert "stream returned an error" in capsys.readouterr().out


def test_null_error_frame_is_not_an_error(capsys: pytest.CaptureFixture[str]) -> None:
    body = _sse({"error": None}, _delta("gateway-ok"))

    _run(_make_handler(stream_body=body))

    out = capsys.readouterr().out
    assert "FAIL" not in out
    assert out.rstrip().endswith("OK")


def test_stream_error_event_fails(capsys: pytest.CaptureFixture[str]) -> None:
    body = b'event: error\ndata: {"message": "boom"}\n\n'

    with pytest.raises(SystemExit) as excinfo:
        _run(_make_handler(stream_body=body))

    assert excinfo.value.code == 1
    assert "'error' event" in capsys.readouterr().out


def test_stream_without_event_stream_content_type_fails(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(_make_handler(stream_content_type="application/json"))

    assert excinfo.value.code == 1
    assert "content-type" in capsys.readouterr().out


def test_model_warn_does_not_mask_wrong_chat(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(_make_handler(model_ids=["other"], chat_content="WRONG"))

    assert excinfo.value.code == 1
    out = capsys.readouterr().out
    assert "WARN" in out
    assert "FAIL" in out


def test_invalid_chat_json_fails_without_traceback(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(_make_handler(chat_body=b"not-json"))

    assert excinfo.value.code == 1
    out = capsys.readouterr().out
    assert "invalid JSON" in out
    assert "Traceback" not in out


def test_chat_http_error_fails(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(_make_handler(chat_status=500))

    assert excinfo.value.code == 1
    assert "chat returned 500" in capsys.readouterr().out


def test_stream_http_error_fails(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(_make_handler(stream_status=500))

    assert excinfo.value.code == 1
    assert "stream returned 500" in capsys.readouterr().out


def test_connection_error_fails_without_traceback(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(_make_handler(fail_with="/v1/chat/completions"))

    assert excinfo.value.code == 1
    out = capsys.readouterr().out
    assert "HTTP error" in out
    assert "Traceback" not in out


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"health_status": 500}, "/health returned 500"),
        ({"models_status": 500}, "/v1/models returned 500"),
    ],
)
def test_probe_http_errors_fail(
    kwargs: dict[str, int], expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(_make_handler(**kwargs))

    assert excinfo.value.code == 1
    assert expected in capsys.readouterr().out


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"choices": []},
        {"choices": [{}]},
        {"choices": [{"message": {"content": ""}}]},
        {"choices": [{"message": {"content": 42}}]},
    ],
    ids=["no-choices", "empty-choices", "no-message", "empty-content", "non-string-content"],
)
def test_malformed_chat_payloads_fail(
    payload: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(_make_handler(chat_body=json.dumps(payload).encode()))

    assert excinfo.value.code == 1
    assert "FAIL" in capsys.readouterr().out


def test_help_exits_zero() -> None:
    with pytest.raises(SystemExit) as excinfo:
        smoke.main(["--help"])

    assert excinfo.value.code == 0


def test_remote_http_with_key_without_flag_fails_before_request(
    capsys: pytest.CaptureFixture[str],
) -> None:
    called: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request)
        return _make_handler()(request)

    with pytest.raises(SystemExit) as excinfo:
        smoke.main(REMOTE_HTTP_ARGS, transport=httpx.MockTransport(handler))

    assert excinfo.value.code == 1
    assert called == []
    captured = capsys.readouterr()
    assert "FAIL" in captured.out
    assert "--allow-insecure-http" in captured.out
    assert "test-key" not in captured.out + captured.err


def test_remote_http_with_flag_warns_and_prints_ok(
    capsys: pytest.CaptureFixture[str],
) -> None:
    smoke.main(
        [*REMOTE_HTTP_ARGS, "--allow-insecure-http"],
        transport=httpx.MockTransport(_make_handler()),
    )

    captured = capsys.readouterr()
    assert "warning" in captured.err
    assert "--allow-insecure-http" in captured.err
    assert captured.out.rstrip().endswith("OK")
    assert "test-key" not in captured.out + captured.err


def test_loopback_http_with_key_warns_and_prints_ok(
    capsys: pytest.CaptureFixture[str],
) -> None:
    smoke.main(LOOPBACK_HTTP_ARGS, transport=httpx.MockTransport(_make_handler()))

    captured = capsys.readouterr()
    assert "warning" in captured.err
    assert "loopback" in captured.err
    assert captured.out.rstrip().endswith("OK")
    assert "test-key" not in captured.out + captured.err


def test_https_has_no_warning(capsys: pytest.CaptureFixture[str]) -> None:
    smoke.main(ARGS, transport=httpx.MockTransport(_make_handler()))

    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.rstrip().endswith("OK")
    assert "test-key" not in captured.out + captured.err


def test_malformed_url_with_key_fails_before_request(
    capsys: pytest.CaptureFixture[str],
) -> None:
    called: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request)
        return _make_handler()(request)

    with pytest.raises(SystemExit) as excinfo:
        smoke.main(
            ["--base-url", "not a url", "--api-key", "test-key", "--model", "auto"],
            transport=httpx.MockTransport(handler),
        )

    assert excinfo.value.code == 1
    assert called == []
    captured = capsys.readouterr()
    assert "FAIL" in captured.out
    assert "malformed base URL" in captured.out
    assert "--allow-insecure-http" not in captured.out + captured.err
    assert "test-key" not in captured.out + captured.err


@pytest.mark.parametrize("api_key", ["", "   "], ids=["empty", "whitespace"])
def test_remote_http_without_key_is_not_warned_or_authenticated(
    api_key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization"))
        return _make_handler()(request)

    smoke.main(
        [
            "--base-url",
            "http://gateway.test",
            "--api-key",
            api_key,
            "--model",
            "auto",
        ],
        transport=httpx.MockTransport(handler),
    )

    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.rstrip().endswith("OK")
    assert seen_auth
    assert all(value is None for value in seen_auth)


def test_ipv6_loopback_http_with_key_warns_and_prints_ok(
    capsys: pytest.CaptureFixture[str],
) -> None:
    smoke.main(
        ["--base-url", "http://[::1]:8080", "--api-key", "test-key", "--model", "auto"],
        transport=httpx.MockTransport(_make_handler()),
    )

    captured = capsys.readouterr()
    assert "warning" in captured.err
    assert "::1" in captured.err
    assert captured.out.rstrip().endswith("OK")
    assert "test-key" not in captured.out + captured.err


def test_padded_key_is_stripped_in_authorization(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen_auth: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append((request.url.path, request.headers.get("Authorization")))
        return _make_handler()(request)

    smoke.main(
        [
            "--base-url",
            "http://127.0.0.1:8080",
            "--api-key",
            "  padded-key  ",
            "--model",
            "auto",
        ],
        transport=httpx.MockTransport(handler),
    )

    captured = capsys.readouterr()
    assert "warning" in captured.err
    assert captured.out.rstrip().endswith("OK")
    assert ("/v1/models", "Bearer padded-key") in seen_auth
    assert seen_auth
    assert all(
        value is None if path == "/health" else value == "Bearer padded-key"
        for path, value in seen_auth
    )
    assert "padded-key" not in captured.out + captured.err
