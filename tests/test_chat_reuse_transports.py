from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from freeproxy.auth.store import TokenStore
from freeproxy.native.common import NativeError
from freeproxy.native.common import format_delta_prompt as common_delta_prompt
from freeproxy.native.deepseek import (
    DeepSeekService,
)
from freeproxy.native.deepseek import (
    format_delta_prompt as deepseek_delta_prompt,
)
from freeproxy.native.glm import GlmHttpTransport
from freeproxy.native.pow import PowSolver
from freeproxy.native.qwen import (
    CHAT_API_PATH,
    CREATE_CHAT_PATH,
    QwenBrowserCompletion,
    QwenBrowserTransport,
    QwenStreamParser,
    build_chat_payload,
)


def _glm_store(tmp_path: Path) -> Path:
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("glm", {"token": "glm-token", "user_id": "user-1"})
    return store.path


def _deepseek_store(tmp_path: Path) -> Path:
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert(
        "deepseek",
        {
            "token": "deepseek-web-token",
            "cookie": "ds_session_id=abc",
            "hif_dliq": "dliq",
            "hif_leim": "leim",
            "wasm_url": "http://wasm.test/test.wasm",
        },
    )
    return store.path


def _challenge_response() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "data": {
                "biz_data": {
                    "challenge": {
                        "algorithm": "sha3",
                        "challenge": "challenge",
                        "salt": "salt",
                        "expire_at": 2_000_000_000,
                        "difficulty": 100,
                        "signature": "sig",
                    }
                }
            }
        },
    )


class _Solver:
    async def get(self) -> str:
        return "captcha-param"

    async def aclose(self) -> None:
        return None


# --- delta prompts ----------------------------------------------------------


def test_common_delta_prompt_skips_system_and_formats_only_new_turn():
    messages = [
        {"role": "system", "content": "system rules"},
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": "two"},
    ]
    assert common_delta_prompt(messages, 3) == "User: two"


def test_common_delta_prompt_resolves_tool_name_from_full_history():
    messages = [
        {"role": "system", "content": "system rules"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call-1", "content": "42"},
    ]
    assert common_delta_prompt(messages, 2) == "[Tool Result: lookup]\n42"


def test_common_delta_prompt_compacts_long_tails():
    prompt = common_delta_prompt(
        [{"role": "user", "content": "x" * 15_000}],
        0,
        max_chars=10_000,
    )
    assert "[context compacted]" in prompt
    assert len(prompt) < 15_000


def test_deepseek_delta_prompt_matches_its_tool_shim():
    messages = [
        {"role": "system", "content": "system rules"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": '{"q":"x"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call-1", "content": "42"},
        {"role": "user", "content": "next"},
    ]
    prompt = deepseek_delta_prompt(messages, 2)
    assert "system rules" not in prompt
    assert prompt.startswith("[Tool Result: lookup]\n42")
    assert prompt.endswith("User: next")


# --- DeepSeek transport -----------------------------------------------------


@pytest.mark.asyncio
async def test_deepseek_reuses_external_session_without_create_or_delete(tmp_path, monkeypatch):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path.endswith("/chat_session/create"):
            raise AssertionError("an external session must not create a new chat")
        if path.endswith("/chat_session/delete"):
            raise AssertionError("delete_on_close=False must keep the chat")
        if path.endswith("/create_pow_challenge"):
            return _challenge_response()
        if path.endswith("/chat/completion"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b'data: {"v":{"response":{"message_id":"m2","fragments":[],"finish_reason":"stop"}}}\n\n',
            )
        raise AssertionError(f"unexpected path: {path}")

    service = DeepSeekService(
        _deepseek_store(tmp_path),
        transport=httpx.MockTransport(handler),
    )
    completion = await service.open_completion(
        "hi",
        "deepseek-chat",
        session_id="sticky-session",
        parent_message_id="parent-1",
        delete_on_close=False,
    )
    assert completion.session_id == "sticky-session"
    body = json.loads(
        [request for request in seen if request.url.path.endswith("/chat/completion")][0].content
    )
    assert body["chat_session_id"] == "sticky-session"
    assert body["parent_message_id"] == "parent-1"
    await completion.aclose()


@pytest.mark.asyncio
async def test_deepseek_open_error_keeps_external_session(tmp_path, monkeypatch):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path.endswith("/create_pow_challenge"):
            return _challenge_response()
        if path.endswith("/chat/completion"):
            return httpx.Response(500, text="upstream failed")
        if path.endswith("/chat_session/delete"):
            raise AssertionError("an external session must not be deleted on error")
        raise AssertionError(f"unexpected path: {path}")

    service = DeepSeekService(
        _deepseek_store(tmp_path),
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(NativeError):
        await service.open_completion(
            "hi",
            "deepseek-chat",
            session_id="sticky-session",
            delete_on_close=False,
        )
    assert not [request for request in seen if request.url.path.endswith("/chat_session/delete")]


@pytest.mark.asyncio
async def test_deepseek_created_chat_is_still_deleted_on_error(tmp_path, monkeypatch):
    async def fake_solve(self, challenge):
        return 42

    monkeypatch.setattr(PowSolver, "solve", fake_solve)
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path.endswith("/chat_session/create"):
            return httpx.Response(
                200,
                json={"data": {"biz_data": {"chat_session": {"id": "new-session"}}}},
            )
        if path.endswith("/chat_session/delete"):
            return httpx.Response(200, json={"code": 0})
        if path.endswith("/create_pow_challenge"):
            return _challenge_response()
        if path.endswith("/chat/completion"):
            return httpx.Response(500, text="upstream failed")
        raise AssertionError(f"unexpected path: {path}")

    service = DeepSeekService(
        _deepseek_store(tmp_path),
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(NativeError):
        await service.open_completion("hi", "deepseek-chat")
    deletes = [request for request in seen if request.url.path.endswith("/chat_session/delete")]
    assert len(deletes) == 1
    assert json.loads(deletes[0].content) == {"chat_session_id": "new-session"}


# --- Qwen transport ---------------------------------------------------------


class _FakeQwenPage:
    def __init__(self) -> None:
        self.closed = False
        self.evaluate_calls: list[tuple[str, Any]] = []

    def is_closed(self) -> bool:
        return self.closed

    async def goto(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def expose_function(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        self.evaluate_calls.append((script, arg))
        if "localStorage.getItem('token')" in script:
            return "qwen-token"
        if isinstance(arg, dict) and arg.get("url"):
            url = str(arg["url"])
            if url.endswith(CREATE_CHAT_PATH):
                return {"status": 200, "data": {"data": {"id": "created-chat"}}}
            if CHAT_API_PATH in url:
                return {"status": 200, "contentType": "text/event-stream", "ok": True}
            if "/api/v2/chats/" in url:
                return 204
        return None

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_qwen_reuses_chat_id_and_keeps_chat(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("qwen", {"token": "qwen-token"})
    page = _FakeQwenPage()
    transport = QwenBrowserTransport(store.path)
    transport._page = page

    completion = await transport.open_completion(
        "hi",
        "qwen3.7-max",
        [],
        chat_id="existing-chat",
        parent_id="parent-1",
        delete_on_close=False,
    )

    urls = [
        str(arg.get("url"))
        for _script, arg in page.evaluate_calls
        if isinstance(arg, dict) and arg.get("url")
    ]
    assert not [url for url in urls if url.endswith(CREATE_CHAT_PATH)]
    request_args = [
        arg
        for _script, arg in page.evaluate_calls
        if isinstance(arg, dict) and CHAT_API_PATH in str(arg.get("url") or "")
    ]
    assert request_args[0]["payload"]["chat_id"] == "existing-chat"
    assert request_args[0]["payload"]["parent_id"] == "parent-1"

    await completion.aclose()
    deletes = [
        str(arg.get("url"))
        for _script, arg in page.evaluate_calls
        if isinstance(arg, dict) and "/api/v2/chats/" in str(arg.get("url") or "")
    ]
    assert deletes == []


def test_qwen_parser_captures_continuation_ids():
    parser = QwenStreamParser()
    parser.handle_payload(
        {
            "response.created": {
                "response_id": "response-1",
                "chat_id": "chat-1",
                "parent_id": "parent-1",
            }
        }
    )
    assert parser.response_id == "response-1"
    assert parser.chat_id == "chat-1"
    assert parser.parent_id == "parent-1"


def test_qwen_build_chat_payload_uses_parent_id():
    payload = build_chat_payload("hi", "qwen3.7-max", "chat-1", parent_id="parent-1")
    assert payload["chat_id"] == "chat-1"
    assert payload["parent_id"] == "parent-1"
    assert payload["messages"][0]["parentId"] == "parent-1"


@pytest.mark.asyncio
async def test_qwen_completion_aclose_passes_delete_flag_only_for_sticky_chats():
    class RecordingTransport:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict[str, Any]]] = []

        async def finish_request(
            self,
            request_id: str,
            chat_id: str,
            **kwargs: Any,
        ) -> None:
            self.calls.append((request_id, chat_id, kwargs))

    transport = RecordingTransport()
    completion = QwenBrowserCompletion(
        transport,
        _finished_task(),
        _queue(),
        "req-1",
        "chat-1",
        QwenStreamParser(),
        delete_on_close=False,
    )
    await completion.aclose()
    assert transport.calls == [("req-1", "chat-1", {"delete": False})]


def _queue() -> asyncio.Queue[dict[str, Any]]:
    return asyncio.Queue()


def _finished_task() -> asyncio.Task[None]:
    return asyncio.create_task(asyncio.sleep(0))


# --- GLM transport ----------------------------------------------------------


@pytest.mark.asyncio
async def test_glm_reuses_chat_id_and_keeps_chat(tmp_path):
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b'data: {"data":{"phase":"done"}}\n\ndata: [DONE]\n\n',
            )
        if request.method == "DELETE":
            raise AssertionError("delete_on_close=False must keep the chat")
        raise AssertionError(f"unexpected method: {request.method}")

    transport = GlmHttpTransport(
        _glm_store(tmp_path),
        captcha_solver=_Solver(),  # type: ignore[arg-type]
        transport=httpx.MockTransport(handler),
    )
    completion = await transport.open_completion(
        "hi",
        "glm-5.3",
        [],
        chat_id="chat-fixed",
        delete_on_close=False,
        extra_body={
            "id": "completion-1",
            "current_user_message_id": "message-1",
            "current_user_message_parent_id": "parent-1",
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert completion.chat_id == "chat-fixed"
    body = json.loads(seen[0].content)
    assert body["chat_id"] == "chat-fixed"
    assert body["id"] == "completion-1"
    assert body["current_user_message_id"] == "message-1"
    assert body["current_user_message_parent_id"] == "parent-1"
    await completion.aclose()
    assert not [request for request in seen if request.method == "DELETE"]


@pytest.mark.asyncio
async def test_glm_default_delete_on_close_removes_generated_chat(tmp_path):
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b'data: {"data":{"phase":"done"}}\n\ndata: [DONE]\n\n',
            )
        return httpx.Response(204)

    transport = GlmHttpTransport(
        _glm_store(tmp_path),
        captcha_solver=_Solver(),  # type: ignore[arg-type]
        transport=httpx.MockTransport(handler),
    )
    completion = await transport.open_completion("hi", "glm-5.3", [])
    generated = completion.chat_id
    assert generated
    await completion.aclose()

    deletes = [request for request in seen if request.method == "DELETE"]
    assert len(deletes) == 1
    assert deletes[0].url.path.endswith(f"/chats/{generated}")
