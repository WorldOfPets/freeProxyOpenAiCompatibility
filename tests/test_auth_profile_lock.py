from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import Error as PlaywrightError

from freeproxy.auth import browser_lock, capture
from freeproxy.auth.capture import AuthCaptureError
from freeproxy.auth.paths import AuthPaths

from ._platform import symlink_or_skip


def _paths(tmp_path: Path) -> AuthPaths:
    return AuthPaths(
        store=tmp_path / "secrets" / "tokens.json",
        browser_dir=tmp_path / "secrets" / "browser",
    )


def _lexists(path: Path) -> bool:
    return os.path.lexists(path)


def _install_lock(profile: Path, target: str) -> None:
    profile.mkdir(parents=True, exist_ok=True)
    symlink_or_skip(target, profile / "SingletonLock")


def _install_all_lock_files(profile: Path, target: str = "host-111") -> None:
    profile.mkdir(parents=True, exist_ok=True)
    symlink_or_skip(target, profile / "SingletonLock")
    symlink_or_skip("socket-target", profile / "SingletonSocket")
    symlink_or_skip("cookie-target", profile / "SingletonCookie")


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("MacBook-Air-Maksim-2.local-82305", 82305),
        ("host-1234", 1234),
        ("1234", 1234),
        ("", None),
        ("   ", None),
        ("host-notpid", None),
        ("host-", None),
        ("-1234", None),
        ("host-0", None),
        ("host-12x", None),
    ],
)
def test_parse_lock_pid_handles_hostname_pid_and_invalid_targets(target: str, expected: int | None):
    assert browser_lock.parse_lock_pid(target) == expected


def test_read_lock_pid_requires_symlink(tmp_path):
    profile = tmp_path / "qwen"
    profile.mkdir()
    assert browser_lock.read_lock_pid(profile) is None

    (profile / "SingletonLock").write_text("host-1234", encoding="utf-8")
    assert browser_lock.read_lock_pid(profile) is None

    (profile / "SingletonLock").unlink()
    symlink_or_skip("MacBook-Air-Maksim-2.local-82305", profile / "SingletonLock")
    assert browser_lock.read_lock_pid(profile) == 82305


def test_read_lock_pid_ignores_unparseable_symlink(tmp_path):
    profile = tmp_path / "qwen"
    _install_lock(profile, "not-a-pid-target")
    assert browser_lock.read_lock_pid(profile) is None


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("python -m freeproxy server", "gateway"),
        ("/opt/freeproxy/bin/python gateway.py", "gateway"),
        ("node /app/node_modules/playwright-core/cli.js run-driver", "gateway"),
        (
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir=/x",
            "browser",
        ),
        ("/usr/bin/chromium --user-data-dir=/x", "browser"),
        ("/usr/bin/msedge --user-data-dir=/x", "browser"),
        (
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome "
            "--user-data-dir=/Users/me/freeProxyOpenAiCompatibility/secrets/browser/qwen",
            "browser",
        ),
        (
            "/Users/me/Library/Caches/ms-playwright/chromium-1234/chrome-mac/"
            "Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing "
            "--user-data-dir=/Users/me/freeProxyOpenAiCompatibility/secrets/browser/qwen",
            "browser",
        ),
        (
            "/usr/bin/node /opt/freeproxy/node_modules/playwright/driver/node run-driver",
            "gateway",
        ),
        ("python -m freeproxy --browser chrome", "gateway"),
        (
            "/Users/me/freeproxy/Google Chrome --user-data-dir=/tmp/qwen",
            "browser",
        ),
        ("python -m http.server", None),
        (None, "unknown"),
    ],
)
def test_classify_process(command: str | None, expected: str | None):
    assert browser_lock.classify_process(command) == expected


def test_is_profile_lock_error_matches_playwright_singleton_errors():
    assert browser_lock.is_profile_lock_error(
        PlaywrightError("Failed to create a ProcessSingleton for your profile directory")
    )
    assert browser_lock.is_profile_lock_error("SingletonLock: File exists (17)")
    assert browser_lock.is_profile_lock_error("profile is already in use")
    assert not browser_lock.is_profile_lock_error("net::ERR_CONNECTION_REFUSED")


def test_stale_lock_dead_pid_is_removed_and_profile_data_kept(tmp_path, monkeypatch):
    profile = tmp_path / "qwen"
    _install_all_lock_files(profile, target="host-999999")
    (profile / "Cookies").write_text("session", encoding="utf-8")
    (profile / "Default").mkdir()

    monkeypatch.setattr(browser_lock, "is_pid_alive", lambda pid: False)
    monkeypatch.setattr(
        browser_lock,
        "process_command",
        lambda pid: pytest.fail("process_command called for dead PID"),
    )

    assert browser_lock.check_profile_lock(profile) is None
    for name in browser_lock.LOCK_FILE_NAMES:
        assert not os.path.lexists(profile / name)
    assert (profile / "Cookies").read_text(encoding="utf-8") == "session"
    assert (profile / "Default").is_dir()


def test_stale_lock_reused_pid_is_removed(tmp_path, monkeypatch):
    profile = tmp_path / "qwen"
    _install_all_lock_files(profile, target="host-4242")

    monkeypatch.setattr(browser_lock, "is_pid_alive", lambda pid: pid == 4242)
    monkeypatch.setattr(browser_lock, "process_command", lambda pid: "python -m http.server")

    assert browser_lock.check_profile_lock(profile) is None
    for name in browser_lock.LOCK_FILE_NAMES:
        assert not os.path.lexists(profile / name)


def test_unparseable_lock_does_not_block_or_delete(tmp_path, monkeypatch):
    profile = tmp_path / "qwen"
    _install_lock(profile, "garbage-target")
    monkeypatch.setattr(
        browser_lock,
        "is_pid_alive",
        lambda pid: pytest.fail("is_pid_alive called for unparseable lock"),
    )
    assert browser_lock.check_profile_lock(profile) is None
    assert (profile / "SingletonLock").is_symlink()


def test_regular_file_lock_is_not_treated_as_pid_lock(tmp_path, monkeypatch):
    profile = tmp_path / "qwen"
    profile.mkdir()
    (profile / "SingletonLock").write_text("host-1234", encoding="utf-8")
    monkeypatch.setattr(
        browser_lock,
        "is_pid_alive",
        lambda pid: pytest.fail("is_pid_alive called for regular file lock"),
    )
    assert browser_lock.check_profile_lock(profile) is None
    assert (profile / "SingletonLock").is_file()


@pytest.mark.asyncio
async def test_capture_rejects_profile_locked_by_gateway(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    profile = paths.browser_profile("qwen")
    _install_lock(profile, "MacBook-Air-Maksim-2.local-82305")
    (profile / "Cookies").write_text("keep", encoding="utf-8")

    monkeypatch.setattr(browser_lock, "is_pid_alive", lambda pid: pid == 82305)
    monkeypatch.setattr(browser_lock, "process_command", lambda pid: "python -m freeproxy server")
    monkeypatch.setattr(
        capture, "async_playwright", lambda: pytest.fail("Playwright must not start")
    )

    with pytest.raises(AuthCaptureError) as info:
        await capture.capture("qwen", paths)

    text = str(info.value)
    assert "PID 82305" in text
    assert "gateway/Playwright" in text
    assert "uv run freeproxy-down" in text
    assert "uv run freeproxy-auth login qwen" in text
    assert "uv run freeproxy-up" in text
    assert "freeproxy-verify" in text
    assert (profile / "SingletonLock").is_symlink()
    assert (profile / "Cookies").read_text(encoding="utf-8") == "keep"


@pytest.mark.asyncio
async def test_capture_rejects_profile_locked_by_chrome(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    profile = paths.browser_profile("qwen")
    _install_lock(profile, "host-5151")

    monkeypatch.setattr(browser_lock, "is_pid_alive", lambda pid: pid == 5151)
    monkeypatch.setattr(
        browser_lock,
        "process_command",
        lambda pid: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    )
    monkeypatch.setattr(
        capture, "async_playwright", lambda: pytest.fail("Playwright must not start")
    )

    with pytest.raises(AuthCaptureError) as info:
        await capture.capture("qwen", paths)

    text = str(info.value)
    assert "PID 5151" in text
    assert "Chrome/Chromium" in text
    assert "Закройте окно" in text
    assert "uv run freeproxy-auth login qwen" in text
    assert "freeproxy-down" not in text


@pytest.mark.asyncio
async def test_capture_fails_closed_for_live_pid_without_commandline(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    profile = paths.browser_profile("qwen")
    _install_lock(profile, "host-6161")

    monkeypatch.setattr(browser_lock, "is_pid_alive", lambda pid: pid == 6161)
    monkeypatch.setattr(browser_lock, "process_command", lambda pid: None)
    monkeypatch.setattr(
        capture, "async_playwright", lambda: pytest.fail("Playwright must not start")
    )

    with pytest.raises(AuthCaptureError) as info:
        await capture.capture("qwen", paths)

    text = str(info.value)
    assert "PID 6161" in text
    assert "профиль браузера уже используется" in text
    assert "gateway/Playwright" not in text
    assert "Chrome/Chromium" not in text


@pytest.mark.asyncio
async def test_capture_cleans_stale_lock_and_starts_browser(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    profile = paths.browser_profile("qwen")
    _install_all_lock_files(profile, target="host-777")
    (profile / "Cookies").write_text("keep", encoding="utf-8")

    monkeypatch.setattr(browser_lock, "is_pid_alive", lambda pid: False)
    monkeypatch.setattr(
        browser_lock,
        "process_command",
        lambda pid: pytest.fail("process_command called for dead PID"),
    )

    class StopCapture(Exception):
        pass

    class FakePlaywrightManager:
        async def __aenter__(self):
            raise StopCapture

        async def __aexit__(self, *exc_info: object) -> bool:
            return False

    monkeypatch.setattr(capture, "async_playwright", lambda: FakePlaywrightManager())

    with pytest.raises(StopCapture):
        await capture.capture("qwen", paths)

    for name in browser_lock.LOCK_FILE_NAMES:
        assert not _lexists(profile / name)
    assert (profile / "Cookies").read_text(encoding="utf-8") == "keep"


class _RaisingChromium:
    def __init__(self, error: PlaywrightError) -> None:
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def launch_persistent_context(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        raise self.error


class _FakePlaywright:
    def __init__(self, chromium: _RaisingChromium) -> None:
        self.chromium = chromium


class _FakePlaywrightManager:
    def __init__(self, playwright: _FakePlaywright) -> None:
        self.playwright = playwright

    async def __aenter__(self) -> _FakePlaywright:
        return self.playwright

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


@pytest.mark.asyncio
async def test_capture_wraps_playwright_process_singleton_error(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    profile = paths.browser_profile("qwen")
    profile.mkdir(parents=True)
    raw = (
        "BrowserType.launch_persistent_context: Failed to create a ProcessSingleton "
        "for your profile directory.\n"
        "Call log:\n"
        f"  - launching Chrome --user-data-dir={profile}\n"
        "  - SingletonLock: File exists (17)"
    )
    chromium = _RaisingChromium(PlaywrightError(raw))
    monkeypatch.setattr(
        capture,
        "async_playwright",
        lambda: _FakePlaywrightManager(_FakePlaywright(chromium)),
    )
    monkeypatch.setattr(capture, "_find_browser", lambda *args, **kwargs: None)

    with pytest.raises(AuthCaptureError) as info:
        await capture.capture("qwen", paths)

    text = str(info.value)
    assert "профиль браузера уже используется" in text
    assert "uv run freeproxy-auth login qwen" in text
    assert "Call log" not in text
    assert "BrowserType.launch_persistent_context" not in text
    assert "SingletonLock" not in text
    assert str(profile) not in text


@pytest.mark.asyncio
async def test_capture_lock_error_on_channel_does_not_try_bundled_fallback(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    profile = paths.browser_profile("qwen")
    profile.mkdir(parents=True)
    raw = (
        "BrowserType.launch_persistent_context: Failed to create a ProcessSingleton "
        "for your profile directory.\nCall log:\n  - SingletonLock: File exists (17)"
    )
    chromium = _RaisingChromium(PlaywrightError(raw))
    monkeypatch.setattr(
        capture,
        "async_playwright",
        lambda: _FakePlaywrightManager(_FakePlaywright(chromium)),
    )
    monkeypatch.setattr(capture, "_find_browser", lambda *args, **kwargs: "/fake/chrome")

    with pytest.raises(AuthCaptureError) as info:
        await capture.capture("qwen", paths, headless=True)

    text = str(info.value)
    assert "профиль браузера уже используется" in text
    assert "Call log" not in text
    assert len(chromium.calls) == 1
    assert chromium.calls[0]["channel"] == "chrome"


@pytest.mark.asyncio
async def test_capture_playwright_channel_still_checks_profile_lock(tmp_path, monkeypatch):
    paths = AuthPaths(
        store=tmp_path / "secrets" / "tokens.json",
        browser_dir=tmp_path / "secrets" / "browser",
        browser_channel="playwright",
    )
    profile = paths.browser_profile("qwen")
    _install_lock(profile, "host-8282")

    monkeypatch.setattr(browser_lock, "is_pid_alive", lambda pid: pid == 8282)
    monkeypatch.setattr(browser_lock, "process_command", lambda pid: "python -m freeproxy server")
    monkeypatch.setattr(
        capture, "async_playwright", lambda: pytest.fail("Playwright must not start")
    )

    with pytest.raises(AuthCaptureError) as info:
        await capture.capture("qwen", paths)

    text = str(info.value)
    assert "PID 8282" in text
    assert "uv run freeproxy-down" in text


def test_huge_pid_lock_is_treated_as_stale_without_overflow(tmp_path):
    profile = tmp_path / "qwen"
    _install_all_lock_files(profile, target=f"host-{10**30}")

    assert browser_lock.is_pid_alive(10**30) is False
    assert browser_lock.check_profile_lock(profile) is None
    assert not os.path.lexists(profile / "SingletonLock")
    assert not os.path.lexists(profile / "SingletonSocket")
    assert not os.path.lexists(profile / "SingletonCookie")


def test_zombie_lock_owner_is_treated_as_stale(tmp_path, monkeypatch):
    profile = tmp_path / "qwen"
    _install_all_lock_files(profile, target="host-3131")

    monkeypatch.setattr(browser_lock, "is_pid_alive", lambda pid: pid == 3131)
    monkeypatch.setattr(browser_lock, "is_zombie", lambda pid: pid == 3131)
    monkeypatch.setattr(
        browser_lock,
        "process_command",
        lambda pid: pytest.fail("process_command called for zombie PID"),
    )

    assert browser_lock.check_profile_lock(profile) is None
    assert not os.path.lexists(profile / "SingletonLock")


def test_check_profile_lock_keeps_lock_that_changed_before_cleanup(tmp_path, monkeypatch):
    profile = tmp_path / "qwen"
    _install_all_lock_files(profile, target="host-111")
    reads = 0

    def fake_read_lock_pid(path: Path) -> int | None:
        nonlocal reads
        reads += 1
        return 111 if reads == 1 else 222

    monkeypatch.setattr(browser_lock, "read_lock_pid", fake_read_lock_pid)
    monkeypatch.setattr(browser_lock, "is_pid_alive", lambda pid: pid == 222)
    monkeypatch.setattr(browser_lock, "is_zombie", lambda pid: False)
    monkeypatch.setattr(browser_lock, "process_command", lambda pid: "python -m freeproxy server")

    owner = browser_lock.check_profile_lock(profile)

    assert owner == browser_lock.ProfileLockOwner(pid=222, kind="gateway")
    assert os.path.lexists(profile / "SingletonLock")
    assert os.path.lexists(profile / "SingletonSocket")


def test_symlink_or_skip_skips_when_symlinks_unavailable(tmp_path, monkeypatch):
    def fail_symlink(*args: object, **kwargs: object) -> None:
        raise OSError("privilege not held")

    monkeypatch.setattr(os, "symlink", fail_symlink)
    with pytest.raises(pytest.skip.Exception, match="cannot create a symlink"):
        symlink_or_skip("target", tmp_path / "link")
