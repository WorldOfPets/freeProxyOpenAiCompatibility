from __future__ import annotations

import asyncio
from typing import Any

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


class FakeResource:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakeBrowser(FakeResource):
    pass


class FakePlaywright:
    def __init__(self) -> None:
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True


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
    assert runtime.status()["verification"]["pending"] is False
    await asyncio.sleep(0)
