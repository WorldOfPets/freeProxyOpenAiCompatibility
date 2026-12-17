"""Tests for `freeproxy-check`.

Every probe runs against `httpx.MockTransport`; the suite never opens a socket.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

from freeproxy import check

KEY = "client-key-super-secret-0123456789"
OTHER_KEY = "another-client-key-0123456789"
BASE = "http://127.0.0.1:8080"

Route = tuple[str, str]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("FP_", "FREEPROXY_")):
            monkeypatch.delenv(name, raising=False)


def _handle(routes: dict[Route, Any]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        result = routes.get((request.method, request.url.path))
        if result is None:
            return httpx.Response(404, json={"error": {"message": "not found"}})
        if isinstance(result, BaseException):
            raise result
        return result

    return httpx.MockTransport(handler)


def _ok_routes() -> dict[Route, httpx.Response]:
    return {
        ("GET", "/health"): httpx.Response(200, json={"status": "ok"}),
        ("GET", "/readyz"): httpx.Response(
            200,
            json={"status": "ready", "ready": True, "providers": {"deepseek": {"ok": True}}},
        ),
        ("GET", "/v1/models"): httpx.Response(200, json={"data": [{"id": "auto"}]}),
        ("POST", "/v1/chat/completions"): httpx.Response(
            200,
            json={
                "model": "auto",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}}],
            },
        ),
    }


def _write_env(root: Path, values: dict[str, str]) -> Path:
    path = root / ".env"
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    return path


def _by_name(report: check.CheckReport) -> dict[str, check.CheckResult]:
    return {result.name: result for result in report.checks}


def test_run_checks_reports_all_ok() -> None:
    report = check.run_checks(BASE, KEY, transport=_handle(_ok_routes()))

    assert report.gateway == BASE
    assert report.ok is True
    assert [result.name for result in report.checks] == ["health", "readyz", "models", "chat"]
    assert all(result.ok and not result.skipped for result in report.checks)
    assert report.checks[2].detail == "HTTP 200, 1 model(s)"
    assert "model=auto" in report.checks[3].detail


def test_chat_request_shape_and_auth_header() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            seen["authorization"] = request.headers.get("authorization")
            seen["body"] = json.loads(request.content)
        return _ok_routes()[(request.method, request.url.path)]

    report = check.run_checks(BASE, KEY, transport=httpx.MockTransport(handler))

    assert report.ok is True
    assert seen["authorization"] == f"Bearer {KEY}"
    assert seen["body"]["model"] == "auto"
    assert seen["body"]["max_tokens"] == 16
    assert seen["body"]["messages"] == [
        {"role": "user", "content": "Reply with the single word OK."}
    ]


def test_connect_error_points_at_the_launcher() -> None:
    routes = {
        ("GET", "/health"): httpx.ConnectError("refused"),
        ("GET", "/readyz"): httpx.ConnectError("refused"),
        ("GET", "/v1/models"): httpx.ConnectError("refused"),
        ("POST", "/v1/chat/completions"): httpx.ConnectError("refused"),
    }

    report = check.run_checks(BASE, KEY, transport=_handle(routes))

    assert report.ok is False
    health = _by_name(report)["health"]
    assert health.status_code is None
    assert "ConnectError" in health.detail
    assert "freeproxy-up" in (health.hint or "")


def test_health_non_200_is_reported() -> None:
    routes = _ok_routes()
    routes[("GET", "/health")] = httpx.Response(500, text="boom")

    report = check.run_checks(BASE, KEY, include_chat=False, transport=_handle(routes))

    health = _by_name(report)["health"]
    assert health.ok is False
    assert health.status_code == 500
    assert "freeproxy" in (health.hint or "")


def test_readyz_lists_ready_providers() -> None:
    routes = _ok_routes()
    routes[("GET", "/readyz")] = httpx.Response(
        503,
        json={
            "status": "not_ready",
            "ready": False,
            "providers": {"glm": {"ok": False}, "qwen": {"ok": True}},
        },
    )

    report = check.run_checks(BASE, KEY, include_chat=False, transport=_handle(routes))

    readyz = _by_name(report)["readyz"]
    assert readyz.ok is False
    assert readyz.status_code == 503
    assert "ready: qwen" in readyz.detail
    assert "freeproxy-auth" in (readyz.hint or "")
    assert report.ok is False


def test_models_rejects_the_client_key() -> None:
    routes = _ok_routes()
    routes[("GET", "/v1/models")] = httpx.Response(401, json={"error": {"message": "invalid key"}})

    report = check.run_checks(BASE, KEY, include_chat=False, transport=_handle(routes))

    models = _by_name(report)["models"]
    assert models.ok is False
    assert models.status_code == 401
    assert "client key" in (models.hint or "").lower()


@pytest.mark.parametrize("status_code", [401, 403])
def test_chat_auth_failure_uses_the_key_hint(status_code: int) -> None:
    routes = _ok_routes()
    routes[("POST", "/v1/chat/completions")] = httpx.Response(status_code)

    report = check.run_checks(BASE, KEY, transport=_handle(routes))

    chat = _by_name(report)["chat"]
    assert chat.ok is False
    assert chat.status_code == status_code
    assert "--api-key" in (chat.hint or "")


def test_chat_rate_limit_has_its_own_hint() -> None:
    routes = _ok_routes()
    routes[("POST", "/v1/chat/completions")] = httpx.Response(429)

    report = check.run_checks(BASE, KEY, transport=_handle(routes))

    chat = _by_name(report)["chat"]
    assert chat.status_code == 429
    assert "rate limit" in chat.detail.lower()
    assert "Retry later" in (chat.hint or "")


def test_chat_unknown_model_points_at_models_list() -> None:
    routes = _ok_routes()
    routes[("POST", "/v1/chat/completions")] = httpx.Response(404)

    report = check.run_checks(BASE, "auto-model", transport=_handle(routes))

    chat = _by_name(report)["chat"]
    assert chat.status_code == 404
    assert "case-sensitive" in (chat.hint or "")


def test_chat_without_choices_is_a_failure() -> None:
    routes = _ok_routes()
    routes[("POST", "/v1/chat/completions")] = httpx.Response(
        200, json={"model": "auto", "choices": []}
    )

    report = check.run_checks(BASE, KEY, transport=_handle(routes))

    chat = _by_name(report)["chat"]
    assert chat.ok is False
    assert chat.status_code == 200
    assert "no choices" in chat.detail


def test_chat_failure_surfaces_the_gateway_reason() -> None:
    routes = _ok_routes()
    routes[("POST", "/v1/chat/completions")] = httpx.Response(
        503,
        json={
            "error": {
                "message": "No provider could serve the request (glm=503, qwen=503, deepseek=503)",
                "code": "provider_unavailable",
                "hint": "Check provider auth with `uv run freeproxy-auth status`.",
            }
        },
    )

    report = check.run_checks(BASE, KEY, transport=_handle(routes))

    chat = _by_name(report)["chat"]
    assert chat.status_code == 503
    assert "No provider could serve the request" in chat.detail
    assert "glm=503" in chat.detail
    assert chat.hint == "Check provider auth with `uv run freeproxy-auth status`."


def test_ready_hint_recommends_deepseek_first() -> None:
    assert "uv run freeproxy-auth login deepseek" in check._READY_HINT
    assert check._READY_HINT.index("login deepseek") < check._READY_HINT.index("qwen")
    assert "(or qwen / arena)" in check._READY_HINT
    assert "login glm" not in check._READY_HINT
    assert "glm" not in check._READY_HINT


def test_chat_error_detail_is_bounded_and_single_line() -> None:
    routes = _ok_routes()
    routes[("POST", "/v1/chat/completions")] = httpx.Response(
        500, json={"error": {"message": "x" * 1000 + "\nsecret-shaped padding"}}
    )

    report = check.run_checks(BASE, KEY, transport=_handle(routes))

    chat = _by_name(report)["chat"]
    assert len(chat.detail) <= len("HTTP 500: ") + 300
    assert "\n" not in chat.detail
    assert chat.hint == check._READY_HINT


def test_models_failure_includes_the_gateway_message() -> None:
    routes = _ok_routes()
    routes[("GET", "/v1/models")] = httpx.Response(
        400, json={"error": {"message": "providers config is invalid"}}
    )

    report = check.run_checks(BASE, KEY, include_chat=False, transport=_handle(routes))

    models = _by_name(report)["models"]
    assert models.status_code == 400
    assert "providers config is invalid" in models.detail


def test_no_chat_skips_the_post_request() -> None:
    routes = _ok_routes()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            raise AssertionError("--no-chat must not send a chat request")
        return routes[(request.method, request.url.path)]

    report = check.run_checks(BASE, KEY, include_chat=False, transport=httpx.MockTransport(handler))

    assert report.ok is True
    chat = _by_name(report)["chat"]
    assert chat.skipped is True
    assert "--no-chat" in chat.detail


def test_chat_skip_reason_is_reported_without_a_post_request() -> None:
    routes = _ok_routes()
    posted: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posted.append(request)
            raise AssertionError("a skipped chat must not send a request")
        return routes[(request.method, request.url.path)]

    report = check.run_checks(
        BASE,
        KEY,
        include_chat=False,
        chat_skip_reason="нет провайдера",
        transport=httpx.MockTransport(handler),
    )

    assert posted == []
    assert report.ok is True
    chat = _by_name(report)["chat"]
    assert chat.ok is True
    assert chat.skipped is True
    assert chat.detail == "skipped (нет провайдера); would use model=auto"


def test_no_chat_label_is_kept_without_a_skip_reason() -> None:
    report = check.run_checks(BASE, KEY, include_chat=False, transport=_handle(_ok_routes()))

    chat = _by_name(report)["chat"]
    assert chat.skipped is True
    assert chat.detail == "skipped (--no-chat); would use model=auto"


def test_skip_chat_when_unready_skips_the_post_request() -> None:
    routes = _ok_routes()
    routes[("GET", "/readyz")] = httpx.Response(503, json={"providers": {}})
    posted: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posted.append(request)
            raise AssertionError("unready gateway must not receive a chat request")
        return routes[(request.method, request.url.path)]

    report = check.run_checks(
        BASE,
        KEY,
        skip_chat_when_unready=True,
        chat_skip_reason="нет провайдера",
        transport=httpx.MockTransport(handler),
    )

    assert posted == []
    assert report.ok is False
    chat = _by_name(report)["chat"]
    assert chat.ok is True
    assert chat.skipped is True
    assert chat.detail == "skipped (нет провайдера); would use model=auto"


def test_skip_chat_when_unready_runs_chat_on_a_ready_gateway() -> None:
    posted: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posted.append(request)
        return _ok_routes()[(request.method, request.url.path)]

    report = check.run_checks(
        BASE,
        KEY,
        skip_chat_when_unready=True,
        chat_skip_reason="нет провайдера",
        transport=httpx.MockTransport(handler),
    )

    assert len(posted) == 1
    assert report.ok is True
    chat = _by_name(report)["chat"]
    assert chat.ok is True
    assert chat.skipped is False
    assert "model=auto" in chat.detail


def test_readyz_failure_does_not_skip_chat_by_default() -> None:
    routes = _ok_routes()
    routes[("GET", "/readyz")] = httpx.Response(503, json={"providers": {}})
    posted: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posted.append(request)
        return routes[(request.method, request.url.path)]

    report = check.run_checks(BASE, KEY, transport=httpx.MockTransport(handler))

    assert len(posted) == 1
    assert _by_name(report)["chat"].skipped is False


def test_render_marks_skipped_checks_and_summarises() -> None:
    report = check.run_checks(BASE, KEY, include_chat=False, transport=_handle(_ok_routes()))

    text = check.render(report)

    assert "FreeProxyAPI check" in text
    assert f"gateway  {BASE}" in text
    assert "SKIP" in text
    assert "Summary: 3 OK, 0 failed, 1 skipped" in text
    assert "Result: gateway answered all checked endpoints." in text


def test_render_points_at_failures() -> None:
    routes = _ok_routes()
    routes[("GET", "/readyz")] = httpx.Response(503, json={"providers": {}})

    text = check.render(check.run_checks(BASE, KEY, include_chat=False, transport=_handle(routes)))

    assert "FAIL" in text
    assert "Summary: 2 OK, 1 failed, 1 skipped" in text
    assert "rerun `uv run freeproxy-check`" in text


def test_main_json_output_and_exit_code(capsys: pytest.CaptureFixture[str]) -> None:
    code = check.main(
        ["--base-url", BASE, "--api-key", KEY, "--json"], transport=_handle(_ok_routes())
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["gateway"] == BASE
    assert payload["ok"] is True
    assert [item["name"] for item in payload["checks"]] == ["health", "readyz", "models", "chat"]
    assert payload["checks"][3]["status_code"] == 200


def test_main_returns_one_when_a_check_fails(capsys: pytest.CaptureFixture[str]) -> None:
    routes = _ok_routes()
    routes[("GET", "/health")] = httpx.Response(503)

    code = check.main(
        ["--base-url", BASE, "--api-key", KEY, "--no-chat"], transport=_handle(routes)
    )

    assert code == 1
    assert "FAIL" in capsys.readouterr().out


def test_main_reads_env_and_never_prints_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(
        tmp_path,
        {"FP_HOST": "127.0.0.1", "FP_PORT": "9123", "FP_API_KEYS": KEY},
    )
    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["authorization"] = request.headers.get("authorization")
        if request.method == "POST":
            raise AssertionError("--no-chat must not send a chat request")
        return _ok_routes()[(request.method, request.url.path)]

    code = check.main(["--no-chat"], transport=httpx.MockTransport(handler))

    captured = capsys.readouterr().out
    assert code == 0
    assert "http://127.0.0.1:9123" in captured
    assert seen["authorization"] == f"Bearer {KEY}"
    assert KEY not in captured


def test_main_ignores_a_placeholder_client_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(
        tmp_path,
        {
            "FP_HOST": "127.0.0.1",
            "FP_PORT": "9123",
            "FP_API_KEYS": "replace-with-a-long-random-key-0123456789",
        },
    )
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(401, json={"error": {"message": "invalid key"}})

    code = check.main(["--no-chat"], transport=httpx.MockTransport(handler))

    assert code == 1
    assert seen and all(value is None for value in seen)
    assert "FAIL" in capsys.readouterr().out


def test_main_prefers_the_api_key_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path, {"FP_HOST": "127.0.0.1", "FP_PORT": "9123", "FP_API_KEYS": KEY})
    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["authorization"] = request.headers.get("authorization")
        return _ok_routes()[(request.method, request.url.path)]

    code = check.main(["--api-key", OTHER_KEY], transport=httpx.MockTransport(handler))

    assert code == 0
    assert seen["authorization"] == f"Bearer {OTHER_KEY}"
    assert OTHER_KEY not in capsys.readouterr().out


def test_main_can_read_the_key_from_a_named_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MY_PROXY_KEY", OTHER_KEY)
    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["authorization"] = request.headers.get("authorization")
        return _ok_routes()[(request.method, request.url.path)]

    code = check.main(
        ["--base-url", BASE, "--api-key-env", "MY_PROXY_KEY", "--no-chat"],
        transport=httpx.MockTransport(handler),
    )

    assert code == 0
    assert seen["authorization"] == f"Bearer {OTHER_KEY}"


@pytest.mark.parametrize("value", ["0", "-1", "-0.5"])
def test_main_rejects_non_positive_timeout(value: str) -> None:
    with pytest.raises(SystemExit) as excinfo:
        check.main(["--base-url", BASE, "--api-key", KEY, "--timeout", value])

    assert excinfo.value.code == 2


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "1e400"])
def test_main_rejects_non_finite_timeout(value: str, capsys: pytest.CaptureFixture[str]) -> None:
    # "=" keeps a value such as "-inf" from being read as an option.
    with pytest.raises(SystemExit) as excinfo:
        check.main(["--base-url", BASE, "--api-key", KEY, f"--timeout={value}"])

    assert excinfo.value.code == 2
    assert "finite" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["nan", "inf", "1e400"])
def test_rejected_timeout_never_runs_a_probe(value: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("probe must not run")

    with pytest.raises(SystemExit) as excinfo:
        check.main(
            ["--base-url", BASE, "--api-key", KEY, f"--timeout={value}"],
            transport=httpx.MockTransport(handler),
        )

    assert excinfo.value.code == 2


def test_main_rejects_non_numeric_timeout(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        check.main(["--base-url", BASE, "--api-key", KEY, "--timeout=abc"])

    assert excinfo.value.code == 2
    assert "number of seconds" in capsys.readouterr().err


def test_main_json_rejects_non_finite_timeout(capsys: pytest.CaptureFixture[str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("probe must not run")

    with pytest.raises(SystemExit) as excinfo:
        check.main(
            ["--base-url", BASE, "--api-key", KEY, "--json", "--timeout", "nan"],
            transport=httpx.MockTransport(handler),
        )

    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "finite" in payload["error"]


@pytest.mark.parametrize(
    "value",
    ["127.0.0.1:8080", "http://user:pass@127.0.0.1:8080", "http://127.0.0.1:8080/v1"],
)
def test_main_rejects_bad_base_urls(value: str) -> None:
    with pytest.raises(SystemExit) as excinfo:
        check.main(["--base-url", value, "--api-key", KEY])

    assert excinfo.value.code == 2


def test_main_json_argparse_error(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        check.main(["--json", "--nope"])
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "unrecognized arguments" in payload["error"]


def test_settings_errors_do_not_abort_the_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("FP_API_KEYS=\n", encoding="utf-8")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "providers.json").write_text("{not json", encoding="utf-8")

    code = check.main(["--base-url", BASE, "--no-chat"], transport=_handle(_ok_routes()))

    captured = capsys.readouterr().out
    assert code == 0
    assert "settings" in captured
    assert "FAIL" not in captured
