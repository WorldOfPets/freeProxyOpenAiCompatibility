from __future__ import annotations

import asyncio
from typing import Any

import playwright.async_api as playwright_api
import pytest

import freeproxy.native.arena as arena_module
import freeproxy.native.qwen as qwen_module
from freeproxy.native.arena import ArenaBrowserTransport
from freeproxy.native.common import NativeError
from freeproxy.native.qwen import QwenBrowserTransport


class FakePage:
    def __init__(self) -> None:
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    async def goto(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def expose_function(self, *args: Any, **kwargs: Any) -> None:
        return None


class FakeResource:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakeContext(FakeResource):
    def __init__(self) -> None:
        super().__init__()
        self.pages: list[FakePage] = []

    async def new_page(self) -> FakePage:
        page = FakePage()
        self.pages.append(page)
        return page

    async def add_cookies(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def add_init_script(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def close(self) -> None:
        await super().close()
        for page in self.pages:
            page.closed = True


class FakeBrowser(FakeResource):
    def __init__(self) -> None:
        super().__init__()
        self.contexts: list[FakeContext] = []

    async def new_context(self, *args: Any, **kwargs: Any) -> FakeContext:
        context = FakeContext()
        self.contexts.append(context)
        return context


class FakePlaywright:
    def __init__(self) -> None:
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True


class StartGate:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.launches = 0
        self.browsers: list[FakeBrowser] = []
        self.drivers: list[FakeDriver] = []

    async def wait_for_start(self) -> None:
        self.started.set()
        await self.release.wait()


class FakeChromium:
    def __init__(self, gate: StartGate) -> None:
        self.gate = gate

    async def launch(self, *args: Any, **kwargs: Any) -> FakeBrowser:
        self.gate.launches += 1
        await self.gate.wait_for_start()
        browser = FakeBrowser()
        self.gate.browsers.append(browser)
        return browser

    async def launch_persistent_context(self, *args: Any, **kwargs: Any):
        self.gate.launches += 1
        await self.gate.wait_for_start()
        context = FakeContext()
        return context


class FakeDriver(FakePlaywright):
    def __init__(self, gate: StartGate) -> None:
        super().__init__()
        self.chromium = FakeChromium(gate)


class FakePlaywrightManager:
    def __init__(self, gate: StartGate) -> None:
        self.gate = gate

    async def start(self) -> FakeDriver:
        driver = FakeDriver(self.gate)
        self.gate.drivers.append(driver)
        return driver


def _install_fake_playwright(monkeypatch: pytest.MonkeyPatch) -> StartGate:
    gate = StartGate()
    monkeypatch.setattr(playwright_api, "async_playwright", lambda: FakePlaywrightManager(gate))
    return gate


def _wire(transport: Any) -> tuple[FakePage, FakeResource, FakeBrowser, FakePlaywright]:
    page = FakePage()
    context = FakeResource()
    browser = FakeBrowser()
    playwright = FakePlaywright()
    transport._page = page
    transport._context = context
    transport._browser = browser
    transport._playwright = playwright
    return page, context, browser, playwright


@pytest.mark.asyncio
async def test_qwen_release_closes_browser_and_pauses(tmp_path):
    transport = QwenBrowserTransport(tmp_path / "tokens.json")
    page, context, browser, playwright = _wire(transport)

    await transport.release_profile()

    assert page.closed is False  # page is dropped, not explicitly closed
    assert context.closed is True
    assert browser.closed is True
    assert playwright.stopped is True
    assert transport._page is None
    assert transport._context is None
    assert transport._browser is None
    assert transport._playwright is None
    assert transport._verification_paused is True
    assert transport._request_lock.locked() is False

    with pytest.raises(NativeError) as info:
        await transport._ensure_started()
    assert (info.value.status_code, info.value.code) == (503, "verification_paused")

    await transport.resume_profile()
    assert transport._verification_paused is False


@pytest.mark.asyncio
async def test_qwen_release_fails_fast_when_profile_is_busy(tmp_path, monkeypatch):
    monkeypatch.setattr(qwen_module, "PROFILE_RELEASE_TIMEOUT_SECONDS", 0.01)
    transport = QwenBrowserTransport(tmp_path / "tokens.json")
    await transport._request_lock.acquire()
    try:
        with pytest.raises(NativeError) as info:
            await transport.release_profile()
        assert (info.value.status_code, info.value.code) == (503, "provider_busy")
        assert transport._request_lock.locked() is True
        assert transport._verification_paused is False
    finally:
        transport._request_lock.release()


@pytest.mark.asyncio
async def test_qwen_release_is_safe_before_browser_started(tmp_path):
    transport = QwenBrowserTransport(tmp_path / "tokens.json")
    await transport.release_profile()
    assert transport._verification_paused is True
    await transport.resume_profile()
    assert transport._verification_paused is False


@pytest.mark.asyncio
async def test_qwen_release_rejects_closed_transport(tmp_path):
    transport = QwenBrowserTransport(tmp_path / "tokens.json")
    await transport.aclose()
    with pytest.raises(NativeError) as info:
        await transport.release_profile()
    assert info.value.code == "native_closed"


@pytest.mark.asyncio
async def test_arena_release_and_resume(tmp_path):
    transport = ArenaBrowserTransport(tmp_path / "tokens.json")
    page, context, browser, playwright = _wire(transport)

    await transport.release_profile()

    assert page.closed is False
    assert context.closed is True
    assert browser.closed is True
    assert playwright.stopped is True
    assert transport._verification_paused is True
    with pytest.raises(NativeError) as info:
        await transport._ensure_started()
    assert (info.value.status_code, info.value.code) == (503, "verification_paused")
    await transport.resume_profile()
    assert transport._verification_paused is False


@pytest.mark.asyncio
async def test_arena_release_fails_fast_when_profile_is_busy(tmp_path, monkeypatch):
    monkeypatch.setattr(arena_module, "PROFILE_RELEASE_TIMEOUT_SECONDS", 0.01)
    transport = ArenaBrowserTransport(tmp_path / "tokens.json")
    await transport._request_lock.acquire()
    try:
        with pytest.raises(NativeError) as info:
            await transport.release_profile()
        assert (info.value.status_code, info.value.code) == (503, "provider_busy")
    finally:
        transport._request_lock.release()


class FakeController:
    def __init__(self) -> None:
        self.released = 0
        self.resumed = 0

    async def release_profile(self) -> None:
        self.released += 1

    async def resume_profile(self) -> None:
        self.resumed += 1


@pytest.mark.asyncio
async def test_runtime_delegates_profile_release_and_resume():
    from freeproxy.config import ProviderConfig
    from freeproxy.metrics import Metrics
    from freeproxy.providers.base import ProviderRuntime
    from freeproxy.providers.http import ProviderHTTP

    class Client:
        async def aclose(self) -> None:
            return None

    config = ProviderConfig(
        id="qwen",
        name="Qwen",
        base_url="http://qwen.native",
        default_model="qwen3.7-max",
        auth_mode="none",
        auth_required=False,
    )
    controller = FakeController()
    runtime = ProviderRuntime(
        config,
        ProviderHTTP(Client(), config),
        Metrics(started_at=0),
        profile_controller=controller,
    )
    await runtime.release_profile()
    await runtime.resume_profile()
    assert (controller.released, controller.resumed) == (1, 1)
    runtime.record_verification("waf")
    assert runtime.status()["verification"] == {
        "enabled": False,
        "pending": True,
        "last_reason": "waf",
    }
    runtime.clear_verification()
    verification = runtime.status()["verification"]
    assert verification["pending"] is False
    assert verification["last_reason"] is None
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_qwen_release_serializes_with_inflight_start(tmp_path, monkeypatch):
    gate = _install_fake_playwright(monkeypatch)
    transport = QwenBrowserTransport(tmp_path / "tokens.json")

    start_task = asyncio.create_task(transport._ensure_started())
    await asyncio.wait_for(gate.started.wait(), timeout=2)
    release_task = asyncio.create_task(transport.release_profile())
    await asyncio.sleep(0)
    assert transport._request_lock.locked()

    gate.release.set()
    await asyncio.wait_for(start_task, timeout=2)
    await asyncio.wait_for(release_task, timeout=2)

    assert gate.launches == 1
    assert transport._verification_paused is True
    assert transport._page is None
    assert transport._context is None
    assert transport._browser is None
    assert transport._playwright is None
    assert gate.browsers[0].closed is True
    assert gate.browsers[0].contexts[0].closed is True
    assert gate.drivers[0].stopped is True

    with pytest.raises(NativeError) as info:
        await transport._ensure_started()
    assert (info.value.status_code, info.value.code) == (503, "verification_paused")
    assert gate.launches == 1

    await transport.resume_profile()
    await transport._ensure_started()
    assert gate.launches == 2
    await transport.aclose()


@pytest.mark.asyncio
async def test_arena_release_serializes_with_inflight_start(tmp_path, monkeypatch):
    gate = _install_fake_playwright(monkeypatch)
    transport = ArenaBrowserTransport(tmp_path / "tokens.json")

    async def auth() -> dict[str, Any]:
        return {}

    monkeypatch.setattr(transport, "_auth_async", auth)
    start_task = asyncio.create_task(transport._ensure_started())
    await asyncio.wait_for(gate.started.wait(), timeout=2)
    release_task = asyncio.create_task(transport.release_profile())
    await asyncio.sleep(0)
    assert transport._request_lock.locked()

    gate.release.set()
    await asyncio.wait_for(start_task, timeout=2)
    await asyncio.wait_for(release_task, timeout=2)

    assert gate.launches == 1
    assert transport._verification_paused is True
    assert transport._page is None
    assert transport._context is None
    assert transport._browser is None
    assert transport._playwright is None
    assert gate.browsers[0].closed is True
    assert gate.browsers[0].contexts[0].closed is True
    assert gate.drivers[0].stopped is True

    with pytest.raises(NativeError) as info:
        await transport._ensure_started()
    assert (info.value.status_code, info.value.code) == (503, "verification_paused")
    assert gate.launches == 1

    await transport.resume_profile()
    await transport._ensure_started()
    assert gate.launches == 2
    await transport.aclose()


@pytest.mark.asyncio
async def test_qwen_open_completion_rechecks_pause_after_request_lock(tmp_path, monkeypatch):
    transport = QwenBrowserTransport(tmp_path / "tokens.json")
    calls = 0

    async def fake_ensure_started() -> None:
        nonlocal calls
        calls += 1

    monkeypatch.setattr(transport, "_ensure_started", fake_ensure_started)
    await transport._request_lock.acquire()
    task = asyncio.create_task(transport.open_completion("hi", "qwen3.7-max", []))
    await asyncio.sleep(0.01)
    transport._verification_paused = True
    transport._request_lock.release()

    with pytest.raises(NativeError) as info:
        await asyncio.wait_for(task, timeout=2)
    assert (info.value.status_code, info.value.code) == (503, "verification_paused")
    assert calls == 1
    assert transport._request_lock.locked() is False


@pytest.mark.asyncio
async def test_arena_open_completion_rechecks_pause_after_request_lock(tmp_path, monkeypatch):
    transport = ArenaBrowserTransport(tmp_path / "tokens.json")
    calls = 0

    async def fake_ensure_started() -> None:
        nonlocal calls
        calls += 1

    monkeypatch.setattr(transport, "_ensure_started", fake_ensure_started)
    await transport._request_lock.acquire()
    task = asyncio.create_task(transport.open_completion("hi", "model-id"))
    await asyncio.sleep(0.01)
    transport._verification_paused = True
    transport._request_lock.release()

    with pytest.raises(NativeError) as info:
        await asyncio.wait_for(task, timeout=2)
    assert (info.value.status_code, info.value.code) == (503, "verification_paused")
    assert calls == 1
    assert transport._request_lock.locked() is False


@pytest.mark.asyncio
async def test_qwen_release_timeout_then_retry_prepare(tmp_path, monkeypatch):
    gate = _install_fake_playwright(monkeypatch)
    monkeypatch.setattr(qwen_module, "PROFILE_RELEASE_TIMEOUT_SECONDS", 0.01)
    transport = QwenBrowserTransport(tmp_path / "tokens.json")

    start_task = asyncio.create_task(transport._ensure_started())
    await asyncio.wait_for(gate.started.wait(), timeout=2)
    with pytest.raises(NativeError) as info:
        await transport.release_profile()
    assert (info.value.status_code, info.value.code) == (503, "provider_busy")
    assert transport._verification_paused is False
    assert transport._request_lock.locked() is False
    assert transport._start_lock.locked() is True

    gate.release.set()
    await asyncio.wait_for(start_task, timeout=2)
    assert gate.launches == 1

    await transport.release_profile()
    assert transport._verification_paused is True
    assert transport._page is None
    assert transport._browser is None
    assert gate.browsers[0].closed is True

    await transport.resume_profile()
    await transport._ensure_started()
    assert gate.launches == 2
    await transport.aclose()


@pytest.mark.asyncio
async def test_arena_release_timeout_then_retry_prepare(tmp_path, monkeypatch):
    gate = _install_fake_playwright(monkeypatch)
    monkeypatch.setattr(arena_module, "PROFILE_RELEASE_TIMEOUT_SECONDS", 0.01)
    transport = ArenaBrowserTransport(tmp_path / "tokens.json")

    async def auth() -> dict[str, Any]:
        return {}

    monkeypatch.setattr(transport, "_auth_async", auth)
    start_task = asyncio.create_task(transport._ensure_started())
    await asyncio.wait_for(gate.started.wait(), timeout=2)
    with pytest.raises(NativeError) as info:
        await transport.release_profile()
    assert (info.value.status_code, info.value.code) == (503, "provider_busy")
    assert transport._verification_paused is False
    assert transport._request_lock.locked() is False
    assert transport._start_lock.locked() is True

    gate.release.set()
    await asyncio.wait_for(start_task, timeout=2)
    assert gate.launches == 1

    await transport.release_profile()
    assert transport._verification_paused is True
    assert transport._page is None
    assert transport._browser is None
    assert gate.browsers[0].closed is True

    await transport.resume_profile()
    await transport._ensure_started()
    assert gate.launches == 2
    await transport.aclose()
