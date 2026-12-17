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

    # The old single-output region is now a transcript container for both roles.
    assert 'class="stream chat-transcript" data-test-chat-output role="log"' in template
    assert 'aria-label="История диалога с моделью"' in template
    assert "data-test-chat-new" in template
    assert "Новый диалог" in template
    # Sticky reuse state and a short conversation id live in the meta row.
    assert "data-test-chat-sticky" in template
    assert "sticky: —" in template
    assert "data-chat-conversation" in template
    # The copy action points at the last assistant answer, not at the transcript.
    assert 'data-copy-target="[data-chat-last-answer]"' in template
    assert "data-chat-last-answer" in template
    # The sticky guarantee is explained next to the model selector.
    assert "chat_reuse" in template
    assert "deepseek/deepseek-chat" in template
    assert "sessionStorage" in template


def test_playground_script_contains_full_history_and_conversation_hooks() -> None:
    script = _ui_static("app.js")

    assert "freeproxy.playground.messages" in script
    assert "freeproxy.playground.conversation" in script
    assert "freeproxy.playground.model" in script
    assert "freeproxy.playground.max_tokens" in script
    assert "sessionStorage" in script
    assert "conversationId" in script
    assert "conversation_id: conversationId" in script
    assert "chat_reused" in script
    assert "messages: messages.map" in script
    assert '"продолжение"' in script
    assert '"новый чат"' in script
    assert '"sticky: —"' in script
    # The old one-shot request body must not silently come back.
    assert "prompt: promptValue" not in script
    assert "window.confirm" in script
    assert "data-test-chat-new" in script


def test_playground_script_contains_sse_reader_close_after_terminal() -> None:
    script = _ui_static("app.js")

    assert "async function closeReader()" in script
    assert "await reader.cancel();" in script
    assert "completed = true;" in script
    # Cancelling after done is safe because the server drains the inner gateway
    # to EOF after [DONE]; keep the fallback cancel in finally for error/abort.
    assert "after [DONE]" in script
    assert "} finally {\n        await closeReader();" in script


def test_playground_script_clears_storage_on_login_logout_and_expiry() -> None:
    script = _ui_static("app.js")

    assert "function clearPlaygroundStorage()" in script
    assert 'const PLAYGROUND_STORAGE_PREFIX = "freeproxy.playground."' in script
    assert "key.startsWith(PLAYGROUND_STORAGE_PREFIX)" in script
    for key in (
        "freeproxy.playground.messages",
        "freeproxy.playground.conversation",
        "freeproxy.playground.model",
        "freeproxy.playground.max_tokens",
    ):
        assert key in script
    # Successful login, both logout paths (normal and already-expired 403) and
    # the shared 401 session_required expiry helper used by api() and the
    # Playground submit handler.
    assert script.count("clearPlaygroundStorage();") >= 4
    api_block = script[
        script.index("async function api(") : script.index("const PLAYGROUND_STORAGE_PREFIX")
    ]
    assert "if (isSessionExpired(response, payload))" in api_block
    assert "expireSession();" in api_block
    expiry = script[
        script.index("function isSessionExpired(") : script.index("async function api(")
    ]
    assert "response.status === 401" in expiry
    assert 'payload?.error?.code === "session_required"' in expiry
    assert "clearPlaygroundStorage();" in expiry
    assert 'window.location.assign("/ui/login");' in expiry


def test_playground_script_expires_session_on_test_chat_401() -> None:
    script = _ui_static("app.js")

    submit = script[
        script.index("const response = await fetch(endpoint") : script.index("if (!response.body)")
    ]
    # A 401 session_required from the streamed endpoint is not an ordinary
    # request failure: the snapshot must be dropped and the tab redirected
    # before rollbackTurn()/saveState() can write the history back.
    assert "if (!response.ok)" in submit
    assert "payload = await response.json();" in submit
    assert "isSessionExpired(response, payload)" in submit
    expiry = submit[
        submit.index("if (isSessionExpired(response, payload))") : submit.index("throw new Error(")
    ]
    assert "expireSession();" in expiry
    assert "return;" in expiry
    assert expiry.index("expireSession();") < expiry.index("return;")
    # The expiry branch must not call rollbackTurn(): saveState() would write
    # the history back. Check the code without comments so the explanation
    # above cannot satisfy the assertion.
    code = "\n".join(line for line in expiry.splitlines() if not line.lstrip().startswith("//"))
    assert "rollbackTurn(" not in code


def test_playground_script_contains_rollback_and_storage_hooks() -> None:
    script = _ui_static("app.js")

    submit = script[
        script.index('const userTurn = createTurn("user", promptValue);') : script.index(
            "setRunning(true);"
        )
    ]
    assert "messages.push(" in submit
    assert "syncPlaceholder();" in submit

    ensure = script[
        script.index("function ensureAssistantTurn()") : script.index("function appendAssistant(")
    ]
    assert "syncPlaceholder();" in ensure

    rollback = script[
        script.index("function rollbackTurn(") : script.index("function requestedMaxTokens(")
    ]
    # A draft typed during the stream is kept after the sent question instead
    # of being dropped or overwriting it.
    assert "const draft = prompt.value;" in rollback
    assert "draft.trim() && draft.trim() !== promptValue" in rollback
    assert "prompt.value = `${promptValue}\\n\\n${draft}`;" in rollback
    assert "prompt.value = promptValue;" in rollback
    assert "setText(promptCount, formatNumber(prompt.value.length));" in rollback
    assert "prompt.focus();" in rollback

    save = script[script.index("function saveState()") : script.index("function restoreState()")]
    # An invalid or oversized history never overwrites the previous snapshot.
    assert "if (normalizeHistory(messages) !== null)" in save
    assert "writeStorage(storageKeys.messages, JSON.stringify(messages));" in save

    restore = script[
        script.index("function restoreState()") : script.index("function setChatState(")
    ]
    assert "validConversation" in restore
    assert "if (restored !== null)" in restore
    assert "messages = restored;" in restore
    assert "restored !== null && validConversation" not in restore
    assert "conversationId = storedConversation;" in restore
    assert "повреждена или превышает" in restore

    finalize = script[
        script.index("function finalizeAssistant(") : script.index("function rollbackTurn(")
    ]
    assert "messages.length >= maxMessages" in finalize
    assert "totalChars >= maxTotalChars" in finalize
    assert "showError(" in finalize
    assert "транспортного лимита" in finalize


def test_playground_script_asks_before_clearing_history_or_draft() -> None:
    script = _ui_static("app.js")

    helper = script[
        script.index("function confirmNewConversation()") : script.index(
            "function startNewConversation("
        )
    ]
    assert "const hasHistory = messages.length > 0;" in helper
    assert "const hasDraft = Boolean(prompt && prompt.value.trim());" in helper
    assert "История диалога и черновик будут очищены." in helper
    assert "Текущая история будет очищена." in helper
    assert "Черновик будет очищен." in helper
    start = script[
        script.index("function startNewConversation(") : script.index("function handleEvent(")
    ]
    # An already-confirmed caller (model switch) passes confirm: false.
    assert "options.confirm !== false && !confirmNewConversation()" in start
    assert "startNewConversation({ confirm: false })" in script


def test_playground_css_contains_transcript_bubble_styles() -> None:
    css = _ui_static("app.css")

    assert ".chat-transcript" in css
    assert ".chat-turn--user" in css
    assert ".chat-turn--assistant" in css
    assert ".chat-turn__bubble" in css
    assert ".chat-turn.is-streaming" in css
    assert ".chat-turn__text strong" in css
    assert ".chat-turn__text em" in css


def test_playground_stream_rerenders_markdown_and_keeps_raw_content() -> None:
    script = _ui_static("app.js")

    append = script[
        script.index("function appendAssistant(") : script.index("function clearReasoning(")
    ]
    assert "turn.content += content;" in append
    assert "renderAssistantText(turn.text, turn.content);" in append

    create = script[
        script.index("function createTurn(") : script.index("function ensureAssistantTurn(")
    ]
    assert 'if (role === "assistant")' in create
    assert "renderAssistantText(text, content);" in create
    assert "text.textContent = content;" in create

    finalize = script[
        script.index("function finalizeAssistant(") : script.index("function rollbackTurn(")
    ]
    assert 'messages.push({ role: "assistant", content: turn.content });' in finalize
    assert "lastAssistantContent = turn.content;" in finalize
