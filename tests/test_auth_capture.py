from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from freeproxy.auth import capture
from freeproxy.auth.capture import SPECS, ProviderSpec
from freeproxy.auth.cli import _login_providers
from freeproxy.auth.manual import MANUAL_LOGIN_SPECS
from freeproxy.auth.paths import AuthPaths


def test_login_all_includes_only_browser_login_providers():
    assert _login_providers("all") == ("deepseek", "qwen", "glm")
    assert _login_providers("arena") == ("arena",)
    assert _login_providers("yandex") == ("yandex",)


def test_login_all_matches_browser_specs_only():
    providers = _login_providers("all")
    assert set(providers) == {"deepseek", "qwen", "glm"}
    assert set(providers) <= set(SPECS)
    assert "arena" not in providers
    assert "yandex" not in providers
    assert not set(providers) & set(MANUAL_LOGIN_SPECS)


def test_login_all_is_the_same_in_headless_mode():
    assert _login_providers("all", headless=True) == ("deepseek", "qwen", "glm")


def test_single_arena_login_is_not_skipped_in_headless_mode():
    assert _login_providers("arena", headless=True) == ("arena",)
    assert _login_providers("yandex", headless=True) == ("yandex",)


@pytest.mark.parametrize("provider", ["deepseek", "qwen", "glm", "arena"])
def test_specs_are_complete(provider: str):
    spec = SPECS[provider]
    assert isinstance(spec, ProviderSpec)
    assert spec.provider == provider
    assert spec.name
    assert spec.url.startswith("https://")
    assert spec.instructions
    assert spec.cookie_domains and all(spec.cookie_domains)
    if spec.token_required:
        assert spec.token_keys and all(spec.token_keys)
    assert spec.grace_seconds > 0


def test_specs_registry_keys_match_provider_ids():
    assert set(SPECS) == {"deepseek", "qwen", "glm", "arena"}
    for key, spec in SPECS.items():
        assert spec.provider == key


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("plain-token", "plain-token"),
        ("Bearer abc", "abc"),
        ("bearer abc", "abc"),
        ('{"value": "abc"}', "abc"),
        ('{"token": "abc"}', "abc"),
        ('{"access_token": "abc"}', "abc"),
        ('{"accessToken": "abc"}', "abc"),
        ('{"value": "Bearer abc"}', "abc"),
        ('{ "value": " abc " }', "abc"),
        ("{not json", "{not json"),
        ('{"unrelated": "x"}', '{"unrelated": "x"}'),
        (12345, "12345"),
    ],
)
def test_normalize_token(raw: object, expected: str | None):
    assert capture._normalize_token(raw) == expected


def test_pick_token_uses_configured_key_order():
    storage = {"token": "second", "userToken": "first"}
    assert capture._pick_token(storage, ("userToken", "token")) == "first"
    assert capture._pick_token(storage, ("token", "userToken")) == "second"


def test_pick_token_falls_back_to_any_token_like_key():
    assert capture._pick_token({"MyAuthToken": "fallback"}, ("token",)) == "fallback"
    assert capture._pick_token({"access_token": "Bearer direct"}, ("missing",)) == "direct"


def test_pick_token_skips_empty_values_and_returns_none():
    assert capture._pick_token({"token": "", "auth_token": "   "}, ("token", "auth_token")) is None
    assert capture._pick_token({}, ("token",)) is None


@pytest.mark.parametrize(
    ("domain", "expected"),
    [
        (".qwen.ai", True),
        ("qwen.ai", True),
        ("chat.qwen.ai", True),
        ("sub.chat.qwen.ai", True),
        (".QWEN.AI", True),
        ("evilqwen.ai", False),
        ("qwen.ai.evil.com", False),
        ("", False),
        (None, False),
    ],
)
def test_cookie_matches_uses_domain_suffix_boundaries(domain: object, expected: bool):
    assert capture._cookie_matches({"domain": domain}, ("qwen.ai",)) is expected


def test_cookie_header_joins_and_skips_incomplete_cookies():
    cookies = [
        {"name": "a", "value": "1"},
        {"name": "b", "value": "2", "domain": ".qwen.ai"},
        {"name": "", "value": "3"},
        {"name": "c", "value": ""},
        {"name": "d"},
    ]
    assert capture._cookie_header(cookies) == "a=1; b=2"
    assert capture._cookie_header([]) == ""


def test_clean_headers_deepseek_keeps_only_lowercase_hif_headers():
    headers = {
        "X-HIF-DLIQ": "dliq",
        "x-hif-leim": "leim",
        "Authorization": "Bearer secret",
        "Cookie": "a=b",
        "X-HIF-DLIQ-Extra": "nope",
        "X-Other": "nope",
    }
    assert capture._clean_headers(headers, SPECS["deepseek"]) == {
        "x-hif-dliq": "dliq",
        "x-hif-leim": "leim",
    }


def test_clean_headers_drops_values_with_line_breaks():
    cleaned = capture._clean_headers(
        {"x-hif-dliq": "value\r\nX-Evil: 1", "x-hif-leim": "ok"},
        SPECS["deepseek"],
    )
    assert cleaned == {"x-hif-leim": "ok"}


def test_clean_headers_qwen_keeps_only_baxia_headers():
    headers = {
        "bx-ua": "ua",
        "X-BX-UMIDTOKEN": "umid",
        "Authorization": "Bearer secret",
        "Cookie": "a=b",
        "x-qwen": "nope",
    }
    assert capture._clean_headers(headers, SPECS["qwen"]) == {
        "bx-ua": "ua",
        "x-bx-umidtoken": "umid",
    }


def test_clean_headers_glm_keeps_nothing():
    headers = {"bx-ua": "ua", "x-hif-dliq": "d", "Authorization": "Bearer secret"}
    assert capture._clean_headers(headers, SPECS["glm"]) == {}


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("", True),
        ("about:blank", True),
        ("https://chat.qwen.ai/", False),
        ("https://chat.qwen.ai/chat/123", False),
        ("https://sub.chat.qwen.ai/x", False),
        ("https://evil.example/", True),
        ("https://notchat.qwen.ai/", True),
    ],
)
def test_page_needs_navigation_compares_hosts(url: str, expected: bool):
    page = SimpleNamespace(url=url)
    assert capture._page_needs_navigation(page, SPECS["qwen"]) is expected


def test_launch_chrome_disables_env_proxy(tmp_path, monkeypatch):
    captured: dict[str, Any] = {}

    class FakePopen:
        def __init__(self, args: list[str], **kwargs: Any) -> None:
            captured["args"] = args
            captured["kwargs"] = kwargs

    monkeypatch.setattr(capture.subprocess, "Popen", FakePopen)
    capture._launch_chrome(
        "/usr/bin/google-chrome",
        tmp_path / "profile",
        9222,
        "https://chat.deepseek.com/",
    )

    assert "--no-proxy-server" in captured["args"]


def _browser_path(tmp_path: Path, name: str) -> Path:
    if os.name == "nt" and not Path(name).suffix:
        name = f"{name}.exe"
    return tmp_path / name


def _make_browser(path: Path) -> Path:
    path.write_text("", encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o755)
    return path


def test_find_browser_prefers_existing_env_override(tmp_path, monkeypatch):
    chrome = _make_browser(_browser_path(tmp_path, "chrome"))
    monkeypatch.setenv("FP_AUTH_CHROME_PATH", str(chrome))
    monkeypatch.delenv("CHROME_PATH", raising=False)
    monkeypatch.setattr(capture.shutil, "which", lambda name: pytest.fail("which called"))
    assert capture._find_browser("chrome") == str(chrome)


def test_find_browser_explicit_override_beats_env(tmp_path, monkeypatch):
    explicit = _make_browser(_browser_path(tmp_path, "explicit"))
    env_chrome = _make_browser(_browser_path(tmp_path, "env-chrome"))
    monkeypatch.setenv("FP_AUTH_CHROME_PATH", str(env_chrome))
    monkeypatch.delenv("CHROME_PATH", raising=False)
    monkeypatch.setattr(capture.shutil, "which", lambda name: pytest.fail("which called"))

    assert capture._find_browser("chrome", str(explicit)) == str(explicit)


def test_find_browser_falls_back_to_env_when_override_is_missing(tmp_path, monkeypatch):
    env_chrome = _make_browser(_browser_path(tmp_path, "env-chrome"))
    monkeypatch.setenv("FP_AUTH_CHROME_PATH", str(env_chrome))
    monkeypatch.delenv("CHROME_PATH", raising=False)
    monkeypatch.setattr(capture.shutil, "which", lambda name: pytest.fail("which called"))

    assert capture._find_browser("chrome", str(tmp_path / "missing")) == str(env_chrome)


def test_find_browser_ignores_directory_override(tmp_path, monkeypatch):
    directory = tmp_path / "chrome-dir"
    directory.mkdir()
    env_chrome = _make_browser(_browser_path(tmp_path, "env-chrome"))
    monkeypatch.setenv("FP_AUTH_CHROME_PATH", str(env_chrome))
    monkeypatch.delenv("CHROME_PATH", raising=False)
    monkeypatch.setattr(capture.shutil, "which", lambda name: pytest.fail("which called"))

    assert capture._find_browser("chrome", str(directory)) == str(env_chrome)


def test_find_browser_ignores_non_executable_override(tmp_path, monkeypatch):
    chrome = tmp_path / "chrome"
    chrome.write_text("", encoding="utf-8")
    if os.name != "nt":
        chrome.chmod(0o644)
    monkeypatch.setenv("FP_AUTH_CHROME_PATH", str(chrome))
    monkeypatch.delenv("CHROME_PATH", raising=False)
    monkeypatch.setattr(capture.sys, "platform", "linux")
    monkeypatch.setattr(capture.shutil, "which", lambda name: None)

    assert capture._find_browser("chrome", str(chrome)) is None


def test_find_browser_ignores_directory_env_override(tmp_path, monkeypatch):
    directory = tmp_path / "chrome-dir"
    directory.mkdir()
    monkeypatch.setenv("FP_AUTH_CHROME_PATH", str(directory))
    monkeypatch.delenv("CHROME_PATH", raising=False)
    monkeypatch.setattr(capture.sys, "platform", "linux")
    monkeypatch.setattr(capture.shutil, "which", lambda name: None)

    assert capture._find_browser("chrome") is None


def test_auth_paths_read_browser_paths_from_dotenv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("FP_AUTH_CHROME_PATH", "CHROME_PATH", "PLAYWRIGHT_BROWSERS_PATH"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / ".env").write_text(
        "FP_AUTH_CHROME_PATH=/dotenv/chrome\nPLAYWRIGHT_BROWSERS_PATH=/dotenv/browsers\n",
        encoding="utf-8",
    )

    paths = AuthPaths.from_env()

    assert paths.chrome_path == "/dotenv/chrome"
    assert paths.playwright_browsers_path == "/dotenv/browsers"


def test_auth_paths_chrome_path_falls_back_to_chrome_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FP_AUTH_CHROME_PATH", raising=False)
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    monkeypatch.setenv("CHROME_PATH", "/generic/chrome")

    assert AuthPaths.from_env().chrome_path == "/generic/chrome"


def test_auth_paths_explicit_browser_paths_beat_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_AUTH_CHROME_PATH", "/env/chrome")
    monkeypatch.setenv("CHROME_PATH", "/env/generic-chrome")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "/env/browsers")

    paths = AuthPaths.from_env(
        chrome_path="/explicit/chrome",
        playwright_browsers_path="/explicit/browsers",
    )

    assert paths.chrome_path == "/explicit/chrome"
    assert paths.playwright_browsers_path == "/explicit/browsers"


class _StopCapture(Exception):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "initial", "expected"),
    [
        (None, "/existing/browsers", "/existing/browsers"),
        ("0", None, "0"),
        ("/custom/browsers", None, "/custom/browsers"),
    ],
)
async def test_capture_exports_playwright_browsers_path_before_launch(
    tmp_path, monkeypatch, value, initial, expected
):
    seen: list[str | None] = []

    class FakePlaywright:
        async def __aenter__(self):
            seen.append(capture.os.environ.get("PLAYWRIGHT_BROWSERS_PATH"))
            raise _StopCapture

        async def __aexit__(self, *exc_info):
            return False

    if initial is None:
        monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    else:
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", initial)
    monkeypatch.setattr(capture, "async_playwright", lambda: FakePlaywright())
    paths = AuthPaths(browser_dir=tmp_path / "browser", playwright_browsers_path=value)

    with pytest.raises(_StopCapture):
        await capture.capture("deepseek", paths)

    assert seen == [expected]


def test_find_browser_chromium_channel_prefers_chromium_on_darwin(monkeypatch):
    chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    chromium = "/Applications/Chromium.app/Contents/MacOS/Chromium"
    existing = {chrome, chromium}

    class FakePath:
        def __init__(self, value: object) -> None:
            self._value = str(value)

        def is_file(self) -> bool:
            return self._value in existing

        def exists(self) -> bool:
            return self._value in existing

    monkeypatch.delenv("FP_AUTH_CHROME_PATH", raising=False)
    monkeypatch.delenv("CHROME_PATH", raising=False)
    monkeypatch.setattr(capture.sys, "platform", "darwin")
    monkeypatch.setattr(capture, "Path", FakePath)
    monkeypatch.setattr(capture, "_is_executable_file", lambda path: path.is_file())
    monkeypatch.setattr(capture.shutil, "which", lambda name: pytest.fail("which called"))

    assert capture._find_browser("chromium") == chromium
    assert capture._find_browser("chrome") == chrome


def test_find_browser_ignores_missing_override_and_uses_path_lookup(tmp_path, monkeypatch):
    monkeypatch.setenv("FP_AUTH_CHROME_PATH", str(tmp_path / "missing"))
    monkeypatch.delenv("CHROME_PATH", raising=False)
    monkeypatch.setattr(capture.sys, "platform", "linux")

    def fake_which(name: str) -> str | None:
        return "/usr/bin/google-chrome" if name == "google-chrome" else None

    monkeypatch.setattr(capture.shutil, "which", fake_which)
    assert capture._find_browser("chrome") == "/usr/bin/google-chrome"


def test_find_browser_returns_none_when_nothing_found(monkeypatch):
    monkeypatch.delenv("FP_AUTH_CHROME_PATH", raising=False)
    monkeypatch.delenv("CHROME_PATH", raising=False)
    monkeypatch.setattr(capture.sys, "platform", "linux")
    monkeypatch.setattr(capture.shutil, "which", lambda name: None)
    assert capture._find_browser("chrome") is None


def test_find_browser_checks_chromium_first_for_chromium_channel(monkeypatch):
    monkeypatch.delenv("FP_AUTH_CHROME_PATH", raising=False)
    monkeypatch.delenv("CHROME_PATH", raising=False)
    monkeypatch.setattr(capture.sys, "platform", "linux")
    calls: list[str] = []

    def fake_which(name: str) -> str | None:
        calls.append(name)
        return None

    monkeypatch.setattr(capture.shutil, "which", fake_which)
    assert capture._find_browser("chromium") is None
    assert calls == [
        "chromium",
        "chromium-browser",
        "google-chrome",
        "google-chrome-stable",
        "microsoft-edge",
    ]


@pytest.mark.parametrize(
    ("channel", "expected"),
    [
        ("playwright", True),
        ("Playwright", True),
        (" playwright ", True),
        ("bundled", True),
        ("BUNDLED", True),
        ("chrome", False),
        ("chromium", False),
        ("", False),
    ],
)
def test_is_playwright_only(channel: str, expected: bool):
    assert capture._is_playwright_only(channel) is expected


@pytest.mark.parametrize("channel", ["playwright", "bundled"])
def test_auth_paths_read_playwright_channel_from_env(tmp_path, monkeypatch, channel: str):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_AUTH_BROWSER_CHANNEL", channel)

    assert AuthPaths.from_env().browser_channel == channel


def test_cli_parser_accepts_playwright_channel_before_login():
    from freeproxy.auth import cli as auth_cli

    parser = auth_cli.build_parser()
    args = parser.parse_args(["--browser", "playwright", "login", "qwen"])
    assert args.browser == "playwright"
    assert args.command == "login"
    assert args.provider == "qwen"

    with pytest.raises(SystemExit) as info:
        parser.parse_args(["--browser", "nosuch", "login", "qwen"])
    assert info.value.code == 2


class _RecordingChromium:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def launch_persistent_context(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        raise _StopCapture


class _RecordingPlaywright:
    def __init__(self, chromium: _RecordingChromium) -> None:
        self.chromium = chromium


class _RecordingPlaywrightManager:
    def __init__(self, playwright: _RecordingPlaywright) -> None:
        self.playwright = playwright

    async def __aenter__(self) -> _RecordingPlaywright:
        return self.playwright

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("channel", "headless"),
    [("playwright", False), ("playwright", True), ("bundled", False)],
)
async def test_capture_playwright_only_skips_system_chrome(
    tmp_path, monkeypatch, capsys, channel: str, headless: bool
):
    chromium = _RecordingChromium()
    monkeypatch.setattr(
        capture,
        "async_playwright",
        lambda: _RecordingPlaywrightManager(_RecordingPlaywright(chromium)),
    )
    monkeypatch.setattr(
        capture, "_find_browser", lambda *args, **kwargs: pytest.fail("_find_browser called")
    )
    paths = AuthPaths(browser_dir=tmp_path / "browser", browser_channel=channel)

    with pytest.raises(_StopCapture):
        await capture.capture("qwen", paths, headless=headless)

    assert len(chromium.calls) == 1
    kwargs = chromium.calls[0]
    assert kwargs["channel"] is None
    assert kwargs["user_data_dir"] == str(paths.browser_profile("qwen").resolve())
    assert kwargs["viewport"] == {"width": 1440, "height": 900}
    assert "--disable-blink-features=AutomationControlled" in kwargs["args"]
    assert "--no-proxy-server" in kwargs["args"]
    if not headless:
        assert "Режим Playwright: открываю bundled Chromium" in capsys.readouterr().out


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["chrome", "chromium"])
async def test_capture_system_channel_still_launches_system_chrome(
    tmp_path, monkeypatch, channel: str
):
    launched: list[tuple[str, Any, str]] = []

    def fake_launch(browser_path: str, profile_dir: Any, port: int, url: str) -> Any:
        launched.append((browser_path, profile_dir, url))
        raise _StopCapture

    chromium = _RecordingChromium()
    monkeypatch.setattr(capture, "_find_browser", lambda *args, **kwargs: "/fake/chrome")
    monkeypatch.setattr(capture, "_launch_chrome", fake_launch)
    monkeypatch.setattr(
        capture,
        "async_playwright",
        lambda: _RecordingPlaywrightManager(_RecordingPlaywright(chromium)),
    )
    paths = AuthPaths(browser_dir=tmp_path / "browser", browser_channel=channel)

    with pytest.raises(_StopCapture):
        await capture.capture("qwen", paths)

    assert launched
    assert launched[0][0] == "/fake/chrome"


@pytest.mark.asyncio
async def test_capture_launch_chrome_oserror_falls_back_to_playwright(tmp_path, monkeypatch):
    chromium = _RecordingChromium()

    def fake_launch(browser_path: str, profile_dir: Any, port: int, url: str) -> Any:
        raise PermissionError("not executable")

    monkeypatch.setattr(capture, "_find_browser", lambda *args, **kwargs: "/fake/chrome")
    monkeypatch.setattr(capture, "_launch_chrome", fake_launch)
    monkeypatch.setattr(
        capture,
        "async_playwright",
        lambda: _RecordingPlaywrightManager(_RecordingPlaywright(chromium)),
    )
    paths = AuthPaths(browser_dir=tmp_path / "browser", browser_channel="chromium")

    with pytest.raises(_StopCapture):
        await capture.capture("qwen", paths)

    assert len(chromium.calls) == 1
    assert chromium.calls[0]["channel"] is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (" Chrome ", "chrome"),
        ("CHROMIUM", "chromium"),
        ("PlayWright", "playwright"),
        ("BUNDLED", "bundled"),
        ("   ", "chrome"),
    ],
)
def test_auth_paths_normalises_browser_channel(tmp_path, monkeypatch, raw: str, expected: str):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_AUTH_BROWSER_CHANNEL", raw)

    assert AuthPaths.from_env().browser_channel == expected


def test_auth_paths_rejects_invalid_browser_channel(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_AUTH_BROWSER_CHANNEL", "firefox")
    with pytest.raises(ValueError, match="must be one of chrome, chromium, playwright"):
        AuthPaths.from_env()

    monkeypatch.delenv("FP_AUTH_BROWSER_CHANNEL", raising=False)
    with pytest.raises(ValueError, match="must be one of chrome, chromium, playwright"):
        AuthPaths.from_env(browser_channel="firefox")


def test_auth_cli_invalid_browser_channel_env_exits_cleanly(tmp_path, monkeypatch, capsys):
    from freeproxy.auth import cli as auth_cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_AUTH_BROWSER_CHANNEL", "firefox")
    monkeypatch.setenv("FP_AUTH_STORE_PATH", str(tmp_path / "secrets" / "tokens.json"))

    with pytest.raises(SystemExit) as info:
        auth_cli.main(["status"])

    assert info.value.code == 1
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "must be one of chrome, chromium, playwright" in captured.err
