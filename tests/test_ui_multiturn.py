"""Multi-turn contract for the UI playground test-chat endpoint.

Covers request validation, forwarding the full history and the sticky-chat
session header to the internal ``/v1/chat/completions`` call, and the
``chat_reused`` flag carried by the ``meta`` SSE event.
"""

from __future__ import annotations

import hashlib
import importlib.resources
import json
import re
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import Response

import freeproxy.main as main_module
from freeproxy.chat_sessions import ChatSessionRegistry, derive_conversation_key
from freeproxy.config import ProviderConfig, ProxyConfig
from freeproxy.ui.stream import UITestChatStream

from .conftest import gateway, make_config, make_provider, make_settings, sse_response

CSRF_META = re.compile(r'name="csrf-token" content="([^"]+)"')
CLIENT_KEY = "client-key-sentinel-000000000000"
CLIENT_ID = hashlib.sha256(CLIENT_KEY.encode("utf-8")).hexdigest()[:16]
CONVERSATION_ID = "ui-8f14e45fceea-1"

SSE_BODY = (
    b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\n\n"
)


async def _csrf(client: httpx.AsyncClient) -> str:
    page = await client.get("/ui")
    assert page.status_code == 200
    match = CSRF_META.search(page.text)
    assert match is not None
    return match.group(1)


def parse_events(text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].lstrip())
        if not data_lines:
            continue
        events.append((event, json.loads("\n".join(data_lines))))
    return events


def _meta(events: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    return next(data for name, data in events if name == "meta")


def _native_provider() -> ProviderConfig:
    return make_provider(
        "deepseek",
        base_url="http://deepseek.native",
        prefix="deepseek",
        models=["deepseek-chat"],
        default_model="deepseek-chat",
        health_url="http://deepseek.native/health",
        auth_mode="none",
        auth_required=False,
        native="deepseek",
        chat_path="/v1/chat/completions",
        models_path="/v1/models",
        chat_reuse=True,
    )


def _native_config() -> ProxyConfig:
    return ProxyConfig(
        providers=[_native_provider()],
        aliases={"auto": ["deepseek/deepseek-chat"]},
    )


def _fake_native_app(
    seen: list[dict[str, Any]],
    *,
    reused: str | None = None,
) -> FastAPI:
    """Native stand-in: records the gateway request and answers with SSE."""
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> Response:
        seen.append(
            {
                "headers": {name.lower(): value for name, value in request.headers.items()},
                "body": json.loads(await request.body()),
            }
        )
        headers = {"X-FreeProxy-Chat-Reused": reused} if reused is not None else None
        return Response(content=SSE_BODY, media_type="text/event-stream", headers=headers)

    return app


def _install_native(monkeypatch: pytest.MonkeyPatch, app: FastAPI) -> None:
    monkeypatch.setattr(main_module, "create_deepseek_app", lambda *args, **kwargs: app)


@pytest.mark.asyncio
async def test_ui_stream_forwards_history_and_session_header() -> None:
    seen: list[tuple[dict[str, str], dict[str, Any]]] = []
    history = [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hello there"},
        {"role": "assistant", "content": "Hi!"},
        {"role": "user", "content": "continue"},
    ]

    async def fake_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        message = await receive()
        headers = {name.decode().lower(): value.decode() for name, value in scope["headers"]}
        seen.append((headers, json.loads(message["body"])))
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/event-stream"),
                    (b"x-freeproxy-chat-reused", b"true"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": SSE_BODY, "more_body": False})

    stream = UITestChatStream(
        fake_app,
        model="deepseek/deepseek-chat",
        max_tokens=64,
        api_key=CLIENT_KEY,
        messages=history,
        conversation_id=CONVERSATION_ID,
    )
    chunks = [chunk async for chunk in stream]

    headers, body = seen[0]
    assert body["model"] == "deepseek/deepseek-chat"
    assert body["messages"] == history
    assert body["stream"] is True
    assert body["max_tokens"] == 64
    assert headers["x-freeproxy-session"] == CONVERSATION_ID
    assert headers["authorization"] == f"Bearer {CLIENT_KEY}"
    # Internal sticky-chat state is derived by the gateway, never sent by the UI.
    assert "x-freeproxy-chat-key" not in headers
    assert stream.closed is True

    events = parse_events(b"".join(chunks).decode())
    assert _meta(events)["chat_reused"] is True


@pytest.mark.asyncio
async def test_ui_stream_keeps_one_shot_prompt_contract() -> None:
    seen: list[dict[str, Any]] = []

    async def fake_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        message = await receive()
        headers = {name.decode().lower(): value.decode() for name, value in scope["headers"]}
        seen.append({"headers": headers, "body": json.loads(message["body"])})
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send({"type": "http.response.body", "body": SSE_BODY, "more_body": False})

    stream = UITestChatStream(
        fake_app,
        model="auto",
        max_tokens=16,
        api_key=None,
        prompt="hello",
    )
    chunks = [chunk async for chunk in stream]

    assert seen[0]["body"]["messages"] == [{"role": "user", "content": "hello"}]
    assert "x-freeproxy-session" not in seen[0]["headers"]
    assert "authorization" not in seen[0]["headers"]
    assert _meta(parse_events(b"".join(chunks).decode()))["chat_reused"] is None


@pytest.mark.parametrize("reused", ["false", "yes", None])
@pytest.mark.asyncio
async def test_ui_stream_meta_chat_reused_only_accepts_booleans(reused: str | None) -> None:
    async def fake_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await receive()
        headers = [(b"content-type", b"text/event-stream")]
        if reused is not None:
            headers.append((b"x-freeproxy-chat-reused", reused.encode()))
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": SSE_BODY, "more_body": False})

    stream = UITestChatStream(
        fake_app,
        model="auto",
        max_tokens=16,
        api_key=None,
        messages=[{"role": "user", "content": "hello"}],
    )
    chunks = [chunk async for chunk in stream]

    expected = False if reused == "false" else None
    assert _meta(parse_events(b"".join(chunks).decode()))["chat_reused"] is expected


@pytest.mark.asyncio
async def test_test_chat_accepts_full_history_and_keeps_client_key_private() -> None:
    seen: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        seen.update(json.loads(request.content))
        return sse_response()

    history = [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hello there"},
        {"role": "assistant", "content": "Hi!"},
        {"role": "user", "content": "continue"},
    ]
    settings = make_settings(admin_api_key="", api_keys=CLIENT_KEY)
    async with gateway(settings, make_config(), handler) as (_app, client):
        csrf = await _csrf(client)
        response = await client.post(
            "/ui/api/test-chat",
            json={
                "model": "auto",
                "messages": history,
                "conversation_id": CONVERSATION_ID,
                "max_tokens": 12,
            },
            headers={"X-CSRF-Token": csrf},
        )

    assert response.status_code == 200
    assert seen["messages"] == history
    assert seen["max_tokens"] == 12
    assert CLIENT_KEY not in response.text
    assert "authorization" not in response.text.lower()
    assert "x-freeproxy-chat-key" not in {name.lower() for name in response.headers}
    events = parse_events(response.text)
    assert _meta(events)["max_tokens"] == 12
    # A non-native target cannot report reuse: the flag stays unknown.
    assert _meta(events)["chat_reused"] is None


@pytest.mark.asyncio
async def test_test_chat_passes_conversation_id_as_gateway_session(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = ChatSessionRegistry(tmp_path / "chat_sessions.json")
    seen: list[dict[str, Any]] = []
    _install_native(monkeypatch, _fake_native_app(seen, reused="true"))
    history = [
        {"role": "user", "content": "hello sticky chat"},
        {"role": "assistant", "content": "Hi!"},
        {"role": "user", "content": "next"},
    ]
    expected_key = derive_conversation_key(
        CLIENT_ID,
        {"messages": history},
        {"x-freeproxy-session": CONVERSATION_ID},
    )
    settings = make_settings(
        admin_api_key="",
        api_keys=CLIENT_KEY,
        chat_sessions_file=tmp_path / "chat_sessions.json",
    )

    async def unused(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("unexpected HTTP transport call")

    async with gateway(
        settings,
        _native_config(),
        unused,
        chat_sessions=registry,
    ) as (_app, client):
        csrf = await _csrf(client)
        response = await client.post(
            "/ui/api/test-chat",
            json={
                "model": "auto",
                "messages": history,
                "conversation_id": CONVERSATION_ID,
            },
            headers={"X-CSRF-Token": csrf},
        )

    assert response.status_code == 200
    assert seen, response.text
    assert seen[0]["headers"]["x-freeproxy-chat-key"] == expected_key
    # The client key authenticates the UI inner call only; it never reaches the
    # native app and never comes back to the browser.
    assert "authorization" not in seen[0]["headers"]
    assert CLIENT_KEY not in response.text
    meta = _meta(parse_events(response.text))
    assert meta["chat_reused"] is True
    assert (await registry.stats())["active_leases"] == 0


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        pytest.param({"model": "auto"}, "invalid_messages", id="neither"),
        pytest.param(
            {
                "model": "auto",
                "prompt": "hi",
                "messages": [{"role": "user", "content": "hi"}],
            },
            "invalid_messages",
            id="both",
        ),
        pytest.param({"model": "auto", "messages": []}, "validation_error", id="empty-list"),
        pytest.param(
            {"model": "auto", "messages": [{"role": "tool", "content": "x"}]},
            "validation_error",
            id="tool-role",
        ),
        pytest.param(
            {"model": "auto", "messages": [{"role": "user", "content": "   "}]},
            "invalid_messages",
            id="blank-user",
        ),
        pytest.param(
            {"model": "auto", "messages": [{"role": "system", "content": ""}]},
            "invalid_messages",
            id="blank-system",
        ),
        pytest.param(
            {
                "model": "auto",
                "messages": [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "answer"},
                ],
            },
            "invalid_messages",
            id="assistant-last",
        ),
        pytest.param(
            {"model": "auto", "messages": [{"role": "user", "content": "x" * 32_001}]},
            "validation_error",
            id="message-too-long",
        ),
        pytest.param(
            {"model": "auto", "messages": [{"role": "user", "content": "hi"}] * 101},
            "validation_error",
            id="too-many-messages",
        ),
        pytest.param(
            {
                "model": "auto",
                "messages": [{"role": "user", "content": "hi"}],
                "conversation_id": "bad id!",
            },
            "invalid_conversation_id",
            id="session-chars",
        ),
        pytest.param(
            {
                "model": "auto",
                "messages": [{"role": "user", "content": "hi"}],
                "conversation_id": "",
            },
            "invalid_conversation_id",
            id="session-empty",
        ),
        pytest.param(
            {
                "model": "auto",
                "messages": [{"role": "user", "content": "hi"}],
                "conversation_id": "a" * 129,
            },
            "validation_error",
            id="session-too-long",
        ),
        pytest.param(
            {
                "model": "auto",
                "messages": [{"role": "user", "content": "hi"}],
                "unknown": 1,
            },
            "validation_error",
            id="extra-field",
        ),
    ],
)
@pytest.mark.asyncio
async def test_test_chat_rejects_invalid_history(payload: dict[str, Any], code: str) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        csrf = await _csrf(client)
        response = await client.post(
            "/ui/api/test-chat",
            json=payload,
            headers={"X-CSRF-Token": csrf},
        )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == code


@pytest.mark.asyncio
async def test_test_chat_enforces_total_history_budget() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    # 9 x 32 000 chars exceeds the 256 000 total budget while each message and
    # the message count stay within their own limits.
    messages = [
        {"role": "user" if index % 2 == 0 else "assistant", "content": "x" * 32_000}
        for index in range(9)
    ]
    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        csrf = await _csrf(client)
        response = await client.post(
            "/ui/api/test-chat",
            json={"model": "auto", "messages": messages},
            headers={"X-CSRF-Token": csrf},
        )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "messages_too_long"


@pytest.mark.asyncio
async def test_test_chat_accepts_empty_assistant_and_maximal_history() -> None:
    seen: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        seen.update(json.loads(request.content))
        return sse_response()

    # 9 messages with one empty assistant answer is exactly the 256 000 total
    # budget; the empty assistant answer and the conversation id charset are
    # both valid.
    messages = [
        {"role": "user" if index % 2 == 0 else "assistant", "content": "x" * 32_000}
        for index in range(9)
    ]
    messages[1]["content"] = ""
    conversation_id = "UI-1:abc.def_ghi-jkl"
    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        csrf = await _csrf(client)
        response = await client.post(
            "/ui/api/test-chat",
            json={
                "model": "auto",
                "messages": messages,
                "conversation_id": conversation_id,
            },
            headers={"X-CSRF-Token": csrf},
        )

    assert response.status_code == 200
    assert seen["messages"] == messages
    assert response.headers["content-type"].startswith("text/event-stream")


# 7 x 30 000 CJK symbols: 210 000 characters (under the 256 000 char budget)
# but 630 000 UTF-8 bytes, i.e. over the default 512 KiB control body limit.
CJK_HISTORY = [
    {
        "role": "user" if index % 2 == 0 else "assistant",
        "content": "汉" * 30_000,
    }
    for index in range(7)
]


@pytest.mark.asyncio
async def test_test_chat_accepts_cjk_history_above_control_body_limit() -> None:
    seen: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        seen.update(json.loads(request.content))
        return sse_response()

    body = json.dumps({"model": "auto", "messages": CJK_HISTORY}, ensure_ascii=False).encode(
        "utf-8"
    )
    assert 512 * 1024 < len(body) < 4 * 1024 * 1024

    async with gateway(make_settings(admin_api_key=""), make_config(), handler) as (_app, client):
        csrf = await _csrf(client)
        response = await client.post(
            "/ui/api/test-chat",
            content=body,
            headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"},
        )

    assert response.status_code == 200, response.text
    assert seen["messages"] == CJK_HISTORY
    assert response.headers["content-type"].startswith("text/event-stream")


@pytest.mark.asyncio
async def test_test_chat_still_rejects_a_body_over_the_route_limit() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream call expected")

    # The route-specific 4 MiB budget has a hard ceiling (and is capped by
    # FP_MAX_BODY_BYTES): a really huge body keeps returning 413.
    settings = make_settings(admin_api_key="", max_body_bytes=8_000_000)
    async with gateway(settings, make_config(), handler) as (_app, client):
        csrf = await _csrf(client)
        response = await client.post(
            "/ui/api/test-chat",
            content=b"x" * (4 * 1024 * 1024 + 1),
            headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"},
        )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "payload_too_large"


@pytest.mark.asyncio
async def test_ui_stream_requires_prompt_or_messages() -> None:
    async def fake_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        raise AssertionError("no inner request expected")

    with pytest.raises(ValueError):
        UITestChatStream(
            fake_app,
            model="auto",
            max_tokens=1,
            api_key=None,
        )


def _ui_asset(name: str) -> str:
    package = importlib.resources.files("freeproxy")
    return (package / "templates" / "ui" / name).read_text(encoding="utf-8")


def _ui_static(name: str) -> str:
    package = importlib.resources.files("freeproxy")
    return (package / "static" / "ui" / name).read_text(encoding="utf-8")


# --- static markup/source checks -------------------------------------------
# The tests below grep the shipped template/JS/CSS text for the hooks the
# Playground relies on. They are markup/source checks, not state-machine
# tests: they cannot prove how the browser behaves at runtime. Transcript
# behaviour (turn rollback, draft restore, storage snapshot) is verified
# manually in a browser; real JS tests need a separate PR that extracts the
# pure Playground functions into a testable module.


def test_playground_markup_contains_multiturn_transcript_controls() -> None:
    template = _ui_asset("playground.html")

    assert "data-chat-screen" in template
    assert 'data-endpoint="/ui/api/test-chat"' in template
    assert "data-max-tokens" in template
    assert "data-default-max-tokens" in template
    assert "data-default-alias" in template
    assert 'class="chat-transcript" data-chat-transcript role="log"' in template
    assert 'aria-label="История диалога"' in template
    assert "data-chat-new" in template
    assert "Новый диалог" in template
    assert "data-chat-sticky-hint" in template
    assert "data-chat-model" in template
    assert "data-chat-input" in template
    assert "data-chat-form" in template
    assert "data-chat-dialog" in template
    assert "data-test-chat-output" not in template


def test_playground_script_contains_full_history_and_conversation_hooks() -> None:
    script = _ui_static("chat.js")
    storage = _ui_static("storage.js")

    assert 'const CHAT_STORAGE_PREFIX = "freeproxy.playground."' in storage
    assert "export function clearChatStorage()" in storage
    assert "window.sessionStorage" in storage
    assert "conversation: `${CHAT_STORAGE_PREFIX}conversation`" in script
    assert "history: `${CHAT_STORAGE_PREFIX}history`" in script
    assert "model: `${CHAT_STORAGE_PREFIX}model`" in script
    assert "draft: `${CHAT_STORAGE_PREFIX}draft`" in script
    assert "conversationId" in script
    assert "conversation_id: conversationId" in script
    assert (
        "const messages = history.map((item) => ({ role: item.role, content: item.content }));"
        in script
    )
    assert "messages," in script
    assert "chat_reuse" in script
    assert "aliases.some" in script
    assert "Продолжение на стороне сервиса не используется" in script
    assert "Сервис продолжает диалог на своей стороне" in script
    # The old one-shot request body must not silently come back.
    assert "prompt: promptValue" not in script
    assert "data-chat-new" in script


def test_playground_script_contains_sse_reader_close_after_terminal() -> None:
    api = _ui_static("api.js")
    chat = _ui_static("chat.js")

    assert "export async function consumeSse(response, onEvent, signal)" in api
    assert "const reader = response.body.getReader();" in api
    assert "reader.cancel();" in api
    assert "reader.releaseLock();" in api
    assert "} finally {" in api
    assert "await consumeSse(response, handleEvent" in chat
    assert "let terminalSeen = false;" in chat
    assert 'if (eventName === "done") {' in chat
    assert "terminalSeen = true;" in chat
    assert "if (!terminalSeen)" in chat


def test_playground_script_clears_storage_on_login_logout_and_expiry() -> None:
    app = _ui_static("app.js")
    shell = _ui_static("shell.js")
    api = _ui_static("api.js")
    chat = _ui_static("chat.js")
    storage = _ui_static("storage.js")

    assert 'export const CHAT_STORAGE_PREFIX = "freeproxy.playground."' in storage
    assert "export const SESSION_MARKER_KEY = `${CHAT_STORAGE_PREFIX}session`;" in storage
    assert 'export const SESSION_CHANGED_KEY = "fp-ui-session-changed";' in storage
    assert "key.startsWith(CHAT_STORAGE_PREFIX)" in storage
    assert "export function clearChatStorage()" in storage
    assert "export function syncChatSessionMarker()" in storage
    assert "if (stored && stored !== token) {" in storage
    assert "function hasOtherChatKeys()" in storage
    assert "key !== SESSION_MARKER_KEY" in storage
    assert "} else if (!stored && hasOtherChatKeys()) {" in storage
    assert "clearChatStorage();" in storage
    assert "sessionSet(SESSION_MARKER_KEY, token);" in storage

    assert (
        'import { clearChatStorage, SESSION_CHANGED_KEY, syncChatSessionMarker } from "./storage.js";'
        in app
    )
    assert 'const LOGIN_PENDING_KEY = "fp-ui-login-pending";' in app
    assert "clearChatStorage();" in app
    assert "syncChatSessionMarker();" in app
    assert "notifyCompletedLogin();" in app
    assert "initSessionChangedListener();" in app
    assert "window.localStorage.setItem(SESSION_CHANGED_KEY, String(Date.now()));" in app
    assert 'window.sessionStorage.setItem(LOGIN_PENDING_KEY, "1");' in app
    assert "if (event.key !== SESSION_CHANGED_KEY || !event.newValue) {" in app
    assert "window.location.reload();" in app
    assert 'if (qs("[data-shell]")) {' in app
    assert 'form.addEventListener("submit", () => {' in app
    # The cross-tab signal carries only a timestamp, never the CSRF token.
    for line in app.splitlines():
        if "localStorage" in line:
            lowered = line.lower()
            assert "csrf" not in lowered and "token" not in lowered, line
    for line in storage.splitlines():
        if "localStorage" in line:
            lowered = line.lower()
            assert "csrf" not in lowered and "token" not in lowered, line

    assert 'import { clearChatStorage } from "./storage.js";' in shell
    assert "clearChatStorage();" in shell
    assert "fp-ui-session-logout" in shell
    assert 'window.addEventListener("storage"' in shell
    assert 'if (event.key !== "fp-ui-session-logout" || !event.newValue) {' in shell
    assert 'window.dispatchEvent(new Event("fp-session-expired"));' in shell
    assert 'window.location.assign("/ui/login");' in shell
    assert 'if (error && (error.status === 401 || error.kind === "session")) {' in shell

    assert 'import { clearChatStorage } from "./storage.js";' in api
    assert "function handleSessionExpired()" in api
    assert api.count("clearChatStorage();") == 1
    assert api.count("handleSessionExpired();") >= 2
    assert 'window.dispatchEvent(new Event("fp-session-expired"));' in api
    assert 'window.location.assign("/ui/login");' in api
    assert "if (sessionRedirecting) {" in api
    assert 'const kind = response.status === 401 ? "session" : "http";' in api

    assert "clearChatStorage();" in chat
    assert "clearSessionState" in chat
    assert 'window.addEventListener("fp-session-expired", handleSessionExpired);' in chat


def test_playground_script_expires_session_on_test_chat_401() -> None:
    api = _ui_static("api.js")
    chat = _ui_static("chat.js")

    stream = api[
        api.index("export async function testChatRequest(") : api.index(
            "function findSseSeparator("
        )
    ]
    assert "if (!response.ok)" in stream
    assert "const body = await readJson(response);" in stream
    assert "if (response.status === 401)" in stream
    assert "handleSessionExpired();" in stream
    assert 'const kind = response.status === 401 ? "session" : "http";' in stream
    assert "throw new ApiError(message" in stream

    handler = chat[
        chat.rindex('if (error && (error.status === 401 || error.kind === "session"))') :
    ]
    handler = handler[: handler.index("let message =")]
    assert "handleSessionExpired();" in handler
    assert "return;" in handler
    # The expiry branch must not roll the failed turn back into history.
    code = "\n".join(line for line in handler.splitlines() if not line.lstrip().startswith("//"))
    assert "history.push" not in code

    expired = chat[
        chat.index("const handleSessionExpired = () => {") : chat.index(
            "const resetConversation = () => {"
        )
    ]
    assert "clearSessionState();" in expired
    assert 'showError("Сессия истекла. Обновите страницу.", "session");' in expired

    load_models = chat[chat.index("const loadModels = async") : chat.index("const startStream")]
    assert 'modelsState = "error";' in load_models
    assert 'if (error && (error.status === 401 || error.kind === "session")) {' in load_models
    assert "handleSessionExpired();" in load_models


def test_playground_script_contains_rollback_and_storage_hooks() -> None:
    script = _ui_static("chat.js")

    start = script[
        script.index("const startStream = async") : script.index("let terminalSeen = false;")
    ]
    assert 'history.push({ role: "user", content: text });' in start
    assert "saveHistory();" in start
    assert 'sessionSet(KEYS.draft, "");' in start
    assert "transcript.append(makeUserTurn(text));" in start

    stop = script[
        script.index("const stopStream = () =>") : script.index("const submitSend = () =>")
    ]
    assert "const hasNewDraft = input.value.length > 0;" in stop
    assert (
        'if (!hasNewDraft && history.length && history[history.length - 1].role === "user")' in stop
    )
    assert "restored = last.content;" in stop
    assert "history.pop();" in stop
    assert 'transcript.querySelectorAll(".chat-turn--user")' in stop
    assert "turn.article.remove();" in stop
    assert "saveHistory();" in stop
    assert "input.value = restored;" in stop
    assert "sessionSet(KEYS.draft, restored);" in stop
    assert "input.focus();" in stop

    restore = script[
        script.index("function readStoredHistory()") : script.index("export function initChat()")
    ]
    assert "const CONVERSATION_RE = /^[A-Za-z0-9._:-]{1,128}$/;" in script
    assert "CONVERSATION_RE.test(storedConversation)" in script
    assert "sessionRemove(KEYS.history);" in restore
    assert 'item.role !== "user" && item.role !== "assistant"' in restore
    assert 'typeof item.content !== "string"' in restore

    complete = script[script.index("const completeStream =") : script.index("const failStream =")]
    assert "finishTurn(turn);" in complete
    assert 'history.push({ role: "assistant", content: turn.rawContent });' in complete
    assert "saveHistory();" in complete
    assert "rawAnswers.set(turn.article, turn.rawContent);" in complete


def test_playground_script_asks_before_clearing_history_or_draft() -> None:
    script = _ui_static("chat.js")
    template = _ui_asset("playground.html")

    request_new = script[
        script.index("const requestNewDialog = () =>") : script.index("select.addEventListener")
    ]
    assert "const hasContent = history.length > 0 || input.value.trim().length > 0;" in request_new
    assert 'openConfirm("new", newButton, "");' in request_new
    assert "resetConversation();" in request_new

    change_start = script.index('select.addEventListener("change"')
    change = script[change_start : script.index("if (newButton) {", change_start)]
    assert "if (history.length > 0) {" in change
    assert 'openConfirm("model", select, `Модель изменится на ${nextModel}.`);' in change

    confirm_start = script.index("if (dialogConfirm) {")
    confirm_end = script.index("if (dialog) {\n    dialog.addEventListener", confirm_start)
    confirm = script[confirm_start:confirm_end]
    assert 'if (action === "model" && nextModel)' in confirm
    assert '} else if (action === "new") {' in confirm
    assert "resetConversation();" in confirm
    assert "closeDialog(dialog, { restoreFocus: false });" in confirm
    assert "input.focus();" in confirm
    assert "Начать новый диалог" in template
    assert "Отмена" in template

    reset = script[
        script.index("const resetConversation = () => {") : script.index("const dialogNoteFor =")
    ]
    assert "const modelError = modelsErrorMessage();" in reset
    assert "if (modelError) {" in reset
    assert 'showError(modelError, "models");' in reset


def test_playground_css_contains_transcript_bubble_styles() -> None:
    css = _ui_static("app.css")

    assert ".chat-transcript" in css
    assert ".chat-turn--user" in css
    assert ".chat-turn--assistant" in css
    assert ".chat-turn__text" in css
    assert ".chat-turn__text strong" in css
    assert ".chat-turn__text em" in css
    assert ".chat-turn__text .code-block" in css
    assert ".chat-reasoning" in css


def test_playground_stream_rerenders_markdown_and_keeps_raw_content() -> None:
    script = _ui_static("chat.js")

    assistant = script[
        script.index("const makeAssistantTurn =") : script.index("const makeUserTurn =")
    ]
    assert "renderMarkdown(textEl, content);" in assistant
    assert 'el("div", { className: "chat-turn__text" })' in assistant

    delta = script[
        script.index('if (eventName === "delta") {') : script.index(
            'if (eventName === "reasoning")'
        )
    ]
    assert "turn.rawContent += chunk;" in delta
    assert "scheduleTurnRender(turn);" in delta

    render = script[
        script.index("const scheduleTurnRender =") : script.index("const completeStream =")
    ]
    assert "renderMarkdown(turn.textEl, turn.rawContent);" in render

    complete = script[script.index("const completeStream =") : script.index("const failStream =")]
    assert "rawAnswers.set(turn.article, turn.rawContent);" in complete
    assert 'history.push({ role: "assistant", content: turn.rawContent });' in complete

    copy = script[script.index('transcript.addEventListener("click"') :]
    assert "const raw = rawAnswers.get(article);" in copy
    assert "await copyText(raw);" in copy
