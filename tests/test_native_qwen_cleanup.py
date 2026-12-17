"""Regression tests for Qwen browser startup cleanup.

Only fake Playwright objects are used: no browser is launched and no network
call is made.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

from freeproxy.native.common import NativeError
from freeproxy.native.qwen import (
    CHAT_API_PATH,
    CREATE_CHAT_PATH,
    QwenBrowserTransport,
)


class FakePage:
    def __init__(
        self,
        *,
        goto_error: BaseException | None = None,
        goto_handler: Any = None,
        expose_error: BaseException | None = None,
        evaluate_handler: Any = None,
    ) -> None:
        self.closed = False
        self.goto_count = 0
        self.goto_kwargs: list[dict[str, Any]] = []
        self.exposed: list[str] = []
        self.evaluate_calls: list[tuple[str, Any]] = []
        self._goto_error = goto_error
        self._goto_handler = goto_handler
        self._expose_error = expose_error
        self._evaluate_handler = evaluate_handler

    def is_closed(self) -> bool:
        return self.closed

    async def goto(self, *args: Any, **kwargs: Any) -> None:
        self.goto_count += 1
        self.goto_kwargs.append(kwargs)
        if self._goto_handler is not None:
            await self._goto_handler(*args, **kwargs)
        if self._goto_error is not None:
            raise self._goto_error

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        self.evaluate_calls.append((script, arg))
        if self._evaluate_handler is not None:
            return await self._evaluate_handler(script, arg)
        return None

    async def expose_function(self, name: str, fn: Any) -> None:
        if self._expose_error is not None:
            raise self._expose_error
        self.exposed.append(name)

    async def close(self) -> None:
        self.closed = True


class FakeContext:
    def __init__(
        self,
        browser: FakeBrowser | None,
        *,
        pages: list[FakePage] | None = None,
        page_error: BaseException | None = None,
        goto_error: BaseException | None = None,
        expose_error: BaseException | None = None,
        evaluate_handler: Any = None,
    ) -> None:
        self.browser = browser
        self.pages: list[FakePage] = list(pages or [])
        self.close_count = 0
        self.new_page_count = 0
        self.added_cookies: list[Any] = []
        self.init_scripts: list[str] = []
        self._page_error = page_error
        self._goto_error = goto_error
        self._expose_error = expose_error
        self._evaluate_handler = evaluate_handler

    async def new_page(self) -> FakePage:
        self.new_page_count += 1
        if self._page_error is not None:
            raise self._page_error
        page = FakePage(
            goto_error=self._goto_error,
            expose_error=self._expose_error,
            evaluate_handler=self._evaluate_handler,
        )
        self.pages.append(page)
        return page

    async def add_cookies(self, cookies: Any) -> None:
        self.added_cookies.append(cookies)

    async def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)

    async def close(self) -> None:
        self.close_count += 1


class FakeBrowser:
    def __init__(
        self,
        *,
        context_error: BaseException | None = None,
        page_error: BaseException | None = None,
        goto_error: BaseException | None = None,
        expose_error: BaseException | None = None,
        evaluate_handler: Any = None,
    ) -> None:
        self.close_count = 0
        self.contexts: list[FakeContext] = []
        self.context_kwargs: list[dict[str, Any]] = []
        self._context_error = context_error
        self._page_error = page_error
        self._goto_error = goto_error
        self._expose_error = expose_error
        self._evaluate_handler = evaluate_handler

    async def new_context(self, **kwargs: Any) -> FakeContext:
        if self._context_error is not None:
            raise self._context_error
        self.context_kwargs.append(kwargs)
        context = FakeContext(
            self,
            page_error=self._page_error,
            goto_error=self._goto_error,
            expose_error=self._expose_error,
            evaluate_handler=self._evaluate_handler,
        )
        self.contexts.append(context)
        return context

    async def close(self) -> None:
        self.close_count += 1


class FakeChromium:
    def __init__(self) -> None:
        self.launch_count = 0
        self.launch_kwargs: list[dict[str, Any]] = []
        self.launch_errors: list[BaseException | None] = []
        self.browser_factory: Any = FakeBrowser
        self.persistent_count = 0
        self.persistent_kwargs: list[dict[str, Any]] = []
        self.persistent_error: BaseException | None = None
        self.persistent_context: FakeContext | None = None

    async def launch(self, **kwargs: Any) -> FakeBrowser:
        index = self.launch_count
        self.launch_count += 1
        self.launch_kwargs.append(kwargs)
        if index < len(self.launch_errors) and self.launch_errors[index] is not None:
            raise self.launch_errors[index]
        return self.browser_factory()

    async def launch_persistent_context(self, **kwargs: Any) -> FakeContext:
        self.persistent_count += 1
        self.persistent_kwargs.append(kwargs)
        if self.persistent_error is not None:
            raise self.persistent_error
        if self.persistent_context is None:
            self.persistent_context = FakeContext(FakeBrowser())
        return self.persistent_context


class FakePlaywright:
    def __init__(self, chromium: FakeChromium) -> None:
        self.chromium = chromium
        self.start_count = 0
        self.stop_count = 0

    async def start(self) -> FakePlaywright:
        self.start_count += 1
        return self

    async def stop(self) -> None:
        self.stop_count += 1


class HangingClose:
    """Context stub whose ``close`` blocks until the caller is cancelled."""

    def __init__(self) -> None:
        self.close_count = 0
        self.started = asyncio.Event()

    async def close(self) -> None:
        self.close_count += 1
        self.started.set()
        await asyncio.Event().wait()


def install_playwright(monkeypatch: pytest.MonkeyPatch, chromium: FakeChromium) -> FakePlaywright:
    fake = FakePlaywright(chromium)
    monkeypatch.setattr("playwright.async_api.async_playwright", lambda: fake)
    return fake


def make_transport(tmp_path: Path, *, profile_dir: Path | None = None) -> QwenBrowserTransport:
    return QwenBrowserTransport(tmp_path / "tokens.json", profile_dir=profile_dir)


def assert_clean(transport: QwenBrowserTransport) -> None:
    assert transport._playwright is None
    assert transport._browser is None
    assert transport._context is None
    assert transport._page is None
    assert transport._closed is False


async def test_startup_launch_failure_releases_playwright(tmp_path, monkeypatch):
    chromium = FakeChromium()
    chromium.launch_errors = [RuntimeError("channel unavailable"), RuntimeError("no chromium")]
    fake = install_playwright(monkeypatch, chromium)
    transport = make_transport(tmp_path)

    with pytest.raises(NativeError) as info:
        await transport._ensure_started()

    assert info.value.status_code == 503
    assert info.value.code == "browser_unavailable"
    assert "uv run playwright install chromium" in info.value.message
    assert "no chromium" not in info.value.message
    assert chromium.launch_count == 2
    assert fake.stop_count == 1
    assert_clean(transport)


async def test_startup_new_context_failure_closes_browser(tmp_path, monkeypatch):
    browser = FakeBrowser(context_error=RuntimeError("context boom"))
    chromium = FakeChromium()
    chromium.browser_factory = lambda: browser
    fake = install_playwright(monkeypatch, chromium)
    transport = make_transport(tmp_path)

    with pytest.raises(NativeError) as info:
        await transport._ensure_started()

    assert (info.value.status_code, info.value.code) == (503, "browser_unavailable")
    assert "context boom" not in info.value.message
    assert browser.close_count == 1
    assert fake.stop_count == 1
    assert_clean(transport)


async def test_startup_new_page_failure_closes_context_and_browser(tmp_path, monkeypatch):
    browser = FakeBrowser(page_error=RuntimeError("page boom"))
    chromium = FakeChromium()
    chromium.browser_factory = lambda: browser
    fake = install_playwright(monkeypatch, chromium)
    transport = make_transport(tmp_path)

    with pytest.raises(NativeError) as info:
        await transport._ensure_started()

    assert (info.value.status_code, info.value.code) == (503, "browser_unavailable")
    assert "page boom" not in info.value.message
    assert browser.contexts and browser.contexts[0].close_count == 1
    assert browser.close_count == 1
    assert fake.stop_count == 1
    assert_clean(transport)


async def test_startup_goto_failure_closes_context_and_browser(tmp_path, monkeypatch):
    browser = FakeBrowser(goto_error=RuntimeError("goto boom"))
    chromium = FakeChromium()
    chromium.browser_factory = lambda: browser
    fake = install_playwright(monkeypatch, chromium)
    transport = make_transport(tmp_path)

    with pytest.raises(NativeError) as info:
        await transport._ensure_started()

    assert (info.value.status_code, info.value.code) == (503, "browser_unavailable")
    assert "goto boom" not in info.value.message
    assert browser.contexts and browser.contexts[0].close_count == 1
    assert browser.close_count == 1
    assert fake.stop_count == 1
    assert_clean(transport)


async def test_retry_after_failed_startup_succeeds(tmp_path, monkeypatch):
    chromium = FakeChromium()
    chromium.launch_errors = [
        RuntimeError("transient"),
        RuntimeError("transient"),
    ]
    fake = install_playwright(monkeypatch, chromium)
    transport = make_transport(tmp_path)

    with pytest.raises(NativeError) as info:
        await transport._ensure_started()
    assert info.value.code == "browser_unavailable"
    assert_clean(transport)

    await transport._ensure_started()

    assert transport._page is not None
    assert transport._closed is False
    assert fake.start_count == 2
    assert fake.stop_count == 1


async def test_launch_args_disable_env_proxy(tmp_path, monkeypatch):
    chromium = FakeChromium()
    install_playwright(monkeypatch, chromium)
    transport = make_transport(tmp_path)

    await transport._ensure_started()

    assert chromium.launch_count == 1
    assert "--no-proxy-server" in chromium.launch_kwargs[0]["args"]
    await transport.aclose()


async def test_persistent_launch_args_disable_env_proxy(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir()
    chromium = FakeChromium()
    chromium.persistent_context = FakeContext(FakeBrowser())
    install_playwright(monkeypatch, chromium)
    transport = make_transport(tmp_path, profile_dir=profile)

    await transport._ensure_started()

    assert chromium.persistent_count == 1
    assert "--no-proxy-server" in chromium.persistent_kwargs[0]["args"]
    await transport.aclose()


async def test_persistent_launch_failure_falls_back_without_stopping_playwright(
    tmp_path, monkeypatch
):
    profile = tmp_path / "profile"
    profile.mkdir()
    chromium = FakeChromium()
    chromium.persistent_error = RuntimeError("profile boom")
    fake = install_playwright(monkeypatch, chromium)
    transport = make_transport(tmp_path, profile_dir=profile)

    await transport._ensure_started()

    assert transport._page is not None
    assert chromium.persistent_count == 1
    assert chromium.launch_count == 1
    assert fake.stop_count == 0


async def test_persistent_page_failure_closes_context_and_falls_back(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir()
    persistent = FakeContext(FakeBrowser(), goto_error=RuntimeError("profile page boom"))
    chromium = FakeChromium()
    chromium.persistent_context = persistent
    fake = install_playwright(monkeypatch, chromium)
    transport = make_transport(tmp_path, profile_dir=profile)

    await transport._ensure_started()

    assert transport._page is not None
    assert persistent.close_count == 1
    assert chromium.launch_count == 1
    assert fake.stop_count == 0


async def test_aclose_is_idempotent(tmp_path, monkeypatch):
    chromium = FakeChromium()
    fake = install_playwright(monkeypatch, chromium)
    transport = make_transport(tmp_path)
    await transport._ensure_started()
    browser = transport._browser
    context = transport._context
    assert browser is not None and context is not None

    await transport.aclose()
    await transport.aclose()

    assert fake.stop_count == 1
    assert browser.close_count == 1
    assert context.close_count == 1
    assert transport._closed is True
    assert transport._page is None


async def test_closed_page_restart_releases_old_resources(tmp_path, monkeypatch):
    chromium = FakeChromium()
    fake = install_playwright(monkeypatch, chromium)
    transport = make_transport(tmp_path)

    await transport._ensure_started()
    old_browser = transport._browser
    old_context = transport._context
    old_page = transport._page
    assert old_browser is not None and old_context is not None and old_page is not None

    old_page.closed = True
    await transport._ensure_started()

    assert fake.start_count == 2
    assert chromium.launch_count == 2
    assert old_context.close_count == 1
    assert old_browser.close_count == 1
    assert fake.stop_count == 1
    assert transport._browser is not old_browser
    assert transport._context is not old_context
    assert transport._page is not old_page
    assert transport._page is not None and not transport._page.is_closed()

    await transport.aclose()


async def test_repeated_closed_page_restarts_do_not_accumulate(tmp_path, monkeypatch):
    chromium = FakeChromium()
    fake = install_playwright(monkeypatch, chromium)
    transport = make_transport(tmp_path)

    await transport._ensure_started()
    released = []
    for _ in range(3):
        old_browser = transport._browser
        old_context = transport._context
        assert old_browser is not None and old_context is not None
        assert transport._page is not None
        released.append((old_browser, old_context))

        transport._page.closed = True
        await transport._ensure_started()

        assert old_browser.close_count == 1
        assert old_context.close_count == 1

    assert fake.start_count == 4
    assert chromium.launch_count == 4
    assert fake.stop_count == 3
    assert all(browser.close_count == 1 for browser, _ in released)
    assert all(context.close_count == 1 for _, context in released)

    await transport.aclose()


async def test_aclose_after_closed_page_restart_is_idempotent(tmp_path, monkeypatch):
    chromium = FakeChromium()
    fake = install_playwright(monkeypatch, chromium)
    transport = make_transport(tmp_path)

    await transport._ensure_started()
    assert transport._page is not None
    transport._page.closed = True
    await transport._ensure_started()
    new_browser = transport._browser
    new_context = transport._context
    assert new_browser is not None and new_context is not None

    await transport.aclose()
    await transport.aclose()

    assert new_context.close_count == 1
    assert new_browser.close_count == 1
    assert fake.stop_count == 2
    assert transport._closed is True
    assert transport._page is None
    assert transport._browser is None
    assert transport._context is None
    assert transport._playwright is None


async def test_close_browser_propagates_cancellation(tmp_path):
    transport = make_transport(tmp_path)
    context = HangingClose()
    transport._context = context

    task = asyncio.create_task(transport._close_browser())
    await asyncio.wait_for(context.started.wait(), timeout=1)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert context.close_count == 1
    assert transport._context is None


async def test_live_page_does_not_restart_playwright(tmp_path, monkeypatch):
    chromium = FakeChromium()
    fake = install_playwright(monkeypatch, chromium)
    transport = make_transport(tmp_path)

    await transport._ensure_started()
    await transport._ensure_started()

    assert fake.start_count == 1
    assert chromium.launch_count == 1


async def test_closed_transport_raises_without_starting(tmp_path, monkeypatch):
    chromium = FakeChromium()
    fake = install_playwright(monkeypatch, chromium)
    transport = make_transport(tmp_path)
    transport._closed = True

    with pytest.raises(NativeError) as info:
        await transport._ensure_started()

    assert info.value.code == "native_closed"
    assert fake.start_count == 0
    assert chromium.launch_count == 0


async def test_cancelled_startup_still_cleans_up(tmp_path, monkeypatch):
    browser = FakeBrowser(goto_error=asyncio.CancelledError())
    chromium = FakeChromium()
    chromium.browser_factory = lambda: browser
    fake = install_playwright(monkeypatch, chromium)
    transport = make_transport(tmp_path)

    with pytest.raises(asyncio.CancelledError):
        await transport._ensure_started()

    assert browser.contexts and browser.contexts[0].close_count == 1
    assert browser.close_count == 1
    assert fake.stop_count == 1
    assert_clean(transport)


PROXY = {"server": "http://proxy.example:8080"}


def make_proxied_transport(
    tmp_path: Path,
    *,
    proxy: tuple[int, dict[str, str]] | None,
    failures: list[tuple[int, str]],
    profile_dir: Path | None = None,
) -> QwenBrowserTransport:
    return QwenBrowserTransport(
        tmp_path / "tokens.json",
        profile_dir=profile_dir,
        proxy_provider=lambda: proxy,
        proxy_failure=lambda index, reason: failures.append((index, reason)),
    )


async def test_proxy_is_used_for_isolated_context(tmp_path, monkeypatch):
    browser = FakeBrowser()
    chromium = FakeChromium()
    chromium.browser_factory = lambda: browser
    install_playwright(monkeypatch, chromium)
    failures: list[tuple[int, str]] = []
    transport = make_proxied_transport(tmp_path, proxy=(2, dict(PROXY)), failures=failures)

    await transport._ensure_started()

    assert chromium.launch_count == 1
    assert "--no-proxy-server" not in chromium.launch_kwargs[0]["args"]
    assert "proxy" not in chromium.launch_kwargs[0]
    assert browser.context_kwargs[0]["proxy"] == PROXY
    assert failures == []
    await transport.aclose()


async def test_proxy_is_used_for_persistent_context(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir()
    chromium = FakeChromium()
    chromium.persistent_context = FakeContext(FakeBrowser())
    install_playwright(monkeypatch, chromium)
    failures: list[tuple[int, str]] = []
    transport = make_proxied_transport(
        tmp_path,
        proxy=(0, dict(PROXY)),
        failures=failures,
        profile_dir=profile,
    )

    await transport._ensure_started()

    assert chromium.persistent_count == 1
    assert "--no-proxy-server" not in chromium.persistent_kwargs[0]["args"]
    assert chromium.persistent_kwargs[0]["proxy"] == PROXY
    assert failures == []
    await transport.aclose()


async def test_no_healthy_proxy_fails_closed(tmp_path, monkeypatch):
    chromium = FakeChromium()
    fake = install_playwright(monkeypatch, chromium)
    failures: list[tuple[int, str]] = []
    transport = make_proxied_transport(tmp_path, proxy=None, failures=failures)

    with pytest.raises(NativeError) as info:
        await transport._ensure_started()

    assert info.value.status_code == 503
    assert info.value.code == "proxy_unavailable"
    assert fake.start_count == 0
    assert chromium.launch_count == 0
    assert failures == []
    assert_clean(transport)


async def test_proxy_failure_is_marked_on_navigation_error(tmp_path, monkeypatch):
    browser = FakeBrowser(goto_error=RuntimeError("net::ERR_PROXY_CONNECTION_FAILED"))
    chromium = FakeChromium()
    chromium.browser_factory = lambda: browser
    fake = install_playwright(monkeypatch, chromium)
    failures: list[tuple[int, str]] = []
    transport = make_proxied_transport(tmp_path, proxy=(1, dict(PROXY)), failures=failures)

    with pytest.raises(NativeError) as info:
        await transport._ensure_started()

    assert info.value.status_code == 503
    assert info.value.code == "browser_unavailable"
    assert "ERR_PROXY_CONNECTION_FAILED" not in info.value.message
    assert failures == [(1, "RuntimeError")]
    assert browser.close_count == 1
    assert fake.stop_count == 1
    assert_clean(transport)


async def test_local_launch_error_does_not_mark_proxy_failure(tmp_path, monkeypatch):
    browser = FakeBrowser(goto_error=RuntimeError("chrome missing"))
    chromium = FakeChromium()
    chromium.browser_factory = lambda: browser
    install_playwright(monkeypatch, chromium)
    failures: list[tuple[int, str]] = []
    transport = make_proxied_transport(tmp_path, proxy=(1, dict(PROXY)), failures=failures)

    with pytest.raises(NativeError) as info:
        await transport._ensure_started()

    assert (info.value.status_code, info.value.code) == (503, "browser_unavailable")
    assert "chrome missing" not in info.value.message
    assert failures == []
    assert browser.close_count == 1
    assert_clean(transport)


async def test_proxy_credential_error_text_is_not_logged(tmp_path, monkeypatch, caplog):
    profile = tmp_path / "profile"
    profile.mkdir()
    chromium = FakeChromium()
    chromium.persistent_error = RuntimeError(
        "net::ERR_PROXY_CONNECTION_FAILED http://user:secret@proxy.example:3128"
    )
    install_playwright(monkeypatch, chromium)
    transport = make_proxied_transport(
        tmp_path,
        proxy=(1, dict(PROXY)),
        failures=[],
        profile_dir=profile,
    )

    with caplog.at_level(logging.WARNING, logger="freeproxy.native.qwen"):
        await transport._ensure_started()

    assert "RuntimeError" in caplog.text
    assert "secret" not in caplog.text
    assert "user@" not in caplog.text
    assert "Traceback" not in caplog.text
    await transport.aclose()


async def test_cancelled_startup_does_not_mark_proxy_failure(tmp_path, monkeypatch):
    browser = FakeBrowser(goto_error=asyncio.CancelledError())
    chromium = FakeChromium()
    chromium.browser_factory = lambda: browser
    fake = install_playwright(monkeypatch, chromium)
    failures: list[tuple[int, str]] = []
    transport = make_proxied_transport(tmp_path, proxy=(1, dict(PROXY)), failures=failures)

    with pytest.raises(asyncio.CancelledError):
        await transport._ensure_started()

    assert failures == []
    assert browser.close_count == 1
    assert fake.stop_count == 1
    assert_clean(transport)


def _qwen_page_handler(
    completion: dict[str, Any] | None = None,
    *,
    delay: float = 0.0,
):
    async def handler(script: str, arg: Any) -> Any:
        if "localStorage.getItem('token')" in script:
            return "qwen-token"
        if isinstance(arg, dict):
            url = str(arg.get("url") or "")
            if url.endswith(CREATE_CHAT_PATH):
                return {"status": 200, "data": {"data": {"id": "chat-1"}}}
            if CHAT_API_PATH in url:
                if delay:
                    await asyncio.sleep(delay)
                return completion
        return None

    return handler


async def test_qwen_status_zero_resets_browser_and_reselects_proxy(tmp_path, monkeypatch):
    failures: list[tuple[int, str]] = []
    selections = [3, 4]
    chromium = FakeChromium()
    chromium.browser_factory = lambda: FakeBrowser(
        evaluate_handler=_qwen_page_handler({"status": 0, "error": "proxy dead"})
    )
    install_playwright(monkeypatch, chromium)
    transport = QwenBrowserTransport(
        tmp_path / "tokens.json",
        proxy_provider=lambda: (selections.pop(0), dict(PROXY)),
        proxy_failure=lambda index, reason: failures.append((index, reason)),
    )

    with pytest.raises(NativeError) as info:
        await transport.open_completion("hello", "qwen3.7-max", [])

    assert info.value.code == "upstream_unavailable"
    assert failures == [(3, "browser request failed")]
    assert transport._page is None
    assert transport._playwright is None
    assert transport._proxy_index is None
    assert chromium.launch_count == 1

    await transport._ensure_started()

    assert transport._page is not None
    assert transport._proxy_index == 4
    assert chromium.launch_count == 2
    assert selections == []
    await transport.aclose()


async def test_qwen_evaluate_timeout_resets_browser_and_reselects_proxy(tmp_path, monkeypatch):
    failures: list[tuple[int, str]] = []
    selections = [0, 1]
    chromium = FakeChromium()
    chromium.browser_factory = lambda: FakeBrowser(
        evaluate_handler=_qwen_page_handler({"status": 200, "ok": True}, delay=1.0)
    )
    install_playwright(monkeypatch, chromium)
    transport = QwenBrowserTransport(
        tmp_path / "tokens.json",
        timeout_ms=20,
        proxy_provider=lambda: (selections.pop(0), dict(PROXY)),
        proxy_failure=lambda index, reason: failures.append((index, reason)),
    )

    with pytest.raises(NativeError) as info:
        await transport.open_completion("hello", "qwen3.7-max", [])

    assert info.value.code == "upstream_unavailable"
    assert failures == [(0, "browser request failed")]
    assert transport._page is None
    assert transport._playwright is None
    assert transport._proxy_index is None

    await transport._ensure_started()

    assert transport._page is not None
    assert transport._proxy_index == 1
    assert selections == []
    await transport.aclose()


@pytest.mark.parametrize(
    ("completion", "expected_code"),
    [
        ({"status": 401, "errorText": "unauthorized"}, "upstream_auth_error"),
        ({"status": 200, "nonSse": '{"code":"Not_Found"}'}, "model_not_found"),
    ],
)
async def test_qwen_auth_and_model_errors_keep_browser(
    tmp_path, monkeypatch, completion, expected_code
):
    failures: list[tuple[int, str]] = []
    chromium = FakeChromium()
    chromium.browser_factory = lambda: FakeBrowser(evaluate_handler=_qwen_page_handler(completion))
    install_playwright(monkeypatch, chromium)
    transport = QwenBrowserTransport(
        tmp_path / "tokens.json",
        proxy_provider=lambda: (0, dict(PROXY)),
        proxy_failure=lambda index, reason: failures.append((index, reason)),
    )

    with pytest.raises(NativeError) as info:
        await transport.open_completion("hello", "qwen3.7-max", [])

    assert info.value.code == expected_code
    assert failures == []
    assert transport._page is not None
    assert chromium.launch_count == 1
    await transport.aclose()


async def test_qwen_token_timeout_resets_browser_and_reselects_proxy(tmp_path, monkeypatch):
    failures: list[tuple[int, str]] = []
    selections = [6, 7]
    chromium = FakeChromium()

    async def token_timeout_handler(script: str, arg: Any) -> Any:
        if "localStorage.getItem('token')" in script:
            await asyncio.sleep(1.0)
            return "qwen-token"
        return None

    chromium.browser_factory = lambda: FakeBrowser(evaluate_handler=token_timeout_handler)
    install_playwright(monkeypatch, chromium)
    transport = QwenBrowserTransport(
        tmp_path / "tokens.json",
        timeout_ms=20,
        proxy_provider=lambda: (selections.pop(0), dict(PROXY)),
        proxy_failure=lambda index, reason: failures.append((index, reason)),
    )

    with pytest.raises(NativeError) as info:
        await transport.open_completion("hello", "qwen3.7-max", [])

    assert info.value.code == "upstream_unavailable"
    assert "token lookup timed out" in info.value.message
    assert failures == [(6, "browser request failed")]
    assert transport._page is None
    assert transport._playwright is None
    assert transport._proxy_index is None
    assert chromium.launch_count == 1

    await transport._ensure_started()

    assert transport._page is not None
    assert transport._proxy_index == 7
    assert chromium.launch_count == 2
    assert selections == []
    await transport.aclose()


def _qwen_stalling_stream_handler():
    async def handler(script: str, arg: Any) -> Any:
        if "localStorage.getItem('token')" in script:
            return "qwen-token"
        if "getReader" in script:
            await asyncio.Event().wait()
        if isinstance(arg, dict):
            url = str(arg.get("url") or "")
            if url.endswith(CREATE_CHAT_PATH):
                return {"status": 200, "data": {"data": {"id": "chat-1"}}}
            if CHAT_API_PATH in url:
                return {"status": 200, "contentType": "text/event-stream", "ok": True}
        return None

    return handler


async def test_qwen_stream_idle_timeout_invalidates_browser_and_reselects_proxy(
    tmp_path, monkeypatch
):
    failures: list[tuple[int, str]] = []
    selections = [2, 3]
    browsers: list[FakeBrowser] = []
    chromium = FakeChromium()

    def browser_factory() -> FakeBrowser:
        browser = FakeBrowser(evaluate_handler=_qwen_stalling_stream_handler())
        browsers.append(browser)
        return browser

    chromium.browser_factory = browser_factory
    install_playwright(monkeypatch, chromium)
    transport = QwenBrowserTransport(
        tmp_path / "tokens.json",
        timeout_ms=20,
        proxy_provider=lambda: (selections.pop(0), dict(PROXY)),
        proxy_failure=lambda index, reason: failures.append((index, reason)),
    )

    completion = await transport.open_completion("hello", "qwen3.7-max", [])

    async def collect() -> None:
        async for _ in completion.deltas():
            pass

    with pytest.raises(NativeError) as info:
        await asyncio.wait_for(collect(), timeout=2)

    assert info.value.code == "upstream_unavailable"
    assert "stream stalled" in info.value.message
    assert failures == [(2, "stream stalled")]
    assert transport._page is None
    assert transport._playwright is None
    assert transport._proxy_index is None
    assert browsers[0].close_count == 1
    assert browsers[0].contexts[0].close_count == 1

    await completion.aclose()
    await completion.aclose()
    assert transport._request_lock.locked() is False

    await transport._ensure_started()

    assert transport._proxy_index == 3
    assert chromium.launch_count == 2
    assert selections == []
    await transport.aclose()


def _qwen_stalling_stream_handler_with_events(
    events: list[str],
    state: dict[str, Any] | None = None,
):
    state = state if state is not None else {}

    async def handler(script: str, arg: Any) -> Any:
        if "localStorage.getItem('token')" in script:
            return "qwen-token"
        if "getReader" in script:
            events.append("read")
            await asyncio.Event().wait()
        if isinstance(arg, dict):
            url = str(arg.get("url") or "")
            if url.endswith(CREATE_CHAT_PATH):
                events.append("create")
                return {"status": 200, "data": {"data": {"id": "chat-1"}}}
            if url.endswith("/api/v2/chats/chat-1"):
                transport = state.get("transport")
                state["page_open_at_delete"] = bool(
                    transport is not None
                    and transport._page is not None
                    and transport._context is not None
                )
                events.append("delete")
                return 200
            if CHAT_API_PATH in url:
                events.append("chat")
                return {"status": 200, "contentType": "text/event-stream", "ok": True}
        return None

    return handler


async def test_qwen_proxy_stream_stall_deletes_chat_before_closing_browser(tmp_path, monkeypatch):
    failures: list[tuple[int, str]] = []
    events: list[str] = []
    state: dict[str, Any] = {}
    browsers: list[FakeBrowser] = []
    chromium = FakeChromium()

    def browser_factory() -> FakeBrowser:
        browser = FakeBrowser(
            evaluate_handler=_qwen_stalling_stream_handler_with_events(events, state)
        )
        browsers.append(browser)
        return browser

    chromium.browser_factory = browser_factory
    install_playwright(monkeypatch, chromium)
    transport = QwenBrowserTransport(
        tmp_path / "tokens.json",
        timeout_ms=20,
        proxy_provider=lambda: (2, dict(PROXY)),
        proxy_failure=lambda index, reason: failures.append((index, reason)),
    )
    state["transport"] = transport

    completion = await transport.open_completion("hello", "qwen3.7-max", [])

    async def collect() -> None:
        async for _ in completion.deltas():
            pass

    with pytest.raises(NativeError):
        await asyncio.wait_for(collect(), timeout=2)

    assert failures == [(2, "stream stalled")]
    assert events == ["create", "chat", "read", "delete"]
    assert state["page_open_at_delete"] is True
    assert transport._page is None
    assert browsers[0].close_count == 1
    await completion.aclose()
    await transport.aclose()


async def test_qwen_direct_stream_stall_keeps_browser_and_deletes_chat(tmp_path, monkeypatch):
    events: list[str] = []
    browsers: list[FakeBrowser] = []
    chromium = FakeChromium()

    def browser_factory() -> FakeBrowser:
        browser = FakeBrowser(evaluate_handler=_qwen_stalling_stream_handler_with_events(events))
        browsers.append(browser)
        return browser

    chromium.browser_factory = browser_factory
    install_playwright(monkeypatch, chromium)
    transport = QwenBrowserTransport(tmp_path / "tokens.json", timeout_ms=20)

    completion = await transport.open_completion("hello", "qwen3.7-max", [])

    async def collect() -> None:
        async for _ in completion.deltas():
            pass

    with pytest.raises(NativeError):
        await asyncio.wait_for(collect(), timeout=2)

    assert events[0] == "create"
    assert transport._page is not None
    assert browsers[0].close_count == 0

    await completion.aclose()

    assert events[-1] == "delete"
    assert transport._page is not None
    await transport.aclose()
    assert browsers[0].close_count == 1


async def test_qwen_queued_request_never_reuses_stalled_page(tmp_path, monkeypatch):
    """A request queued behind a stalled stream starts a fresh browser.

    The stalled completion must invalidate the page before it releases the
    request lock; otherwise the queued request can observe and reuse the old
    page while it is being closed.
    """
    failures: list[tuple[int, str]] = []
    selections = [2, 3]
    browsers: list[FakeBrowser] = []
    chromium = FakeChromium()

    def browser_factory() -> FakeBrowser:
        browser = FakeBrowser(evaluate_handler=_qwen_stalling_stream_handler())
        browsers.append(browser)
        return browser

    chromium.browser_factory = browser_factory
    install_playwright(monkeypatch, chromium)
    transport = QwenBrowserTransport(
        tmp_path / "tokens.json",
        timeout_ms=20,
        proxy_provider=lambda: (selections.pop(0), dict(PROXY)),
        proxy_failure=lambda index, reason: failures.append((index, reason)),
    )

    first = await transport.open_completion("hello", "qwen3.7-max", [])
    stalled_page = transport._page

    # This request passes ``_ensure_started`` while the page is still open and
    # then blocks on the request lock held by the stalled completion.
    queued = asyncio.create_task(transport.open_completion("again", "qwen3.7-max", []))
    await asyncio.sleep(0.01)
    assert queued.done() is False

    async def collect() -> None:
        async for _ in first.deltas():
            pass

    with pytest.raises(NativeError) as info:
        await asyncio.wait_for(collect(), timeout=2)
    assert info.value.code == "upstream_unavailable"
    assert "stream stalled" in info.value.message
    assert failures == [(2, "stream stalled")]

    second = await asyncio.wait_for(queued, timeout=2)

    assert browsers[0].close_count == 1
    assert transport._page is not None
    assert transport._page is not stalled_page
    assert transport._page is browsers[1].contexts[0].pages[0]
    assert transport._proxy_index == 3
    assert chromium.launch_count == 2
    assert selections == []

    await second.aclose()
    await first.aclose()
    await transport.aclose()


@pytest.mark.asyncio
async def test_persistent_goto_uses_first_response_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr("freeproxy.native.qwen.FIRST_RESPONSE_TIMEOUT_SECONDS", 0.02)
    profile = tmp_path / "profile"
    profile.mkdir()
    entered = asyncio.Event()

    async def hanging_goto(*args: Any, **kwargs: Any) -> None:
        entered.set()
        await asyncio.Event().wait()

    page = FakePage(goto_handler=hanging_goto)
    chromium = FakeChromium()
    chromium.persistent_context = FakeContext(FakeBrowser(), pages=[page])
    install_playwright(monkeypatch, chromium)
    transport = QwenBrowserTransport(
        tmp_path / "tokens.json",
        timeout_ms=600_000,
        profile_dir=profile,
    )

    task = asyncio.create_task(transport._ensure_started())
    await asyncio.wait_for(entered.wait(), timeout=2)
    assert page.goto_kwargs[0]["timeout"] == 20.0

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await transport.aclose()

    assert chromium.launch_count == 0
