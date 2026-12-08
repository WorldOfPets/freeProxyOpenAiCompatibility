from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from freeproxy.auth import cli as auth_cli
from freeproxy.auth import manual
from freeproxy.auth.capture import AuthCaptureError
from freeproxy.auth.paths import AuthPaths
from freeproxy.auth.store import TokenStore

FAKE_KEY = "test-yandex-key"
FAKE_FOLDER = "folder-1"


def _paths(tmp_path: Path) -> AuthPaths:
    return AuthPaths(
        store=tmp_path / "secrets" / "tokens.json",
        browser_dir=tmp_path / "secrets" / "browser",
        deepseek_repo=tmp_path / "FreeDeepseekAPI",
        qwen_repo=tmp_path / "FreeQwenApi",
        glm_repo=tmp_path / "GLM-Free-API",
    )


def _patch_readers(
    monkeypatch: pytest.MonkeyPatch,
    *,
    key: str,
    folder: str,
) -> None:
    monkeypatch.setattr(manual.getpass, "getpass", lambda prompt="": key)
    monkeypatch.setattr("builtins.input", lambda prompt="": folder)


@pytest.mark.asyncio
async def test_manual_login_saves_yandex_credentials_without_printing(
    tmp_path, monkeypatch, capsys
):
    paths = _paths(tmp_path)
    opened: list[str] = []
    monkeypatch.setattr(manual.webbrowser, "open", opened.append)
    _patch_readers(monkeypatch, key=FAKE_KEY, folder=FAKE_FOLDER)

    saved = await manual.manual_login("yandex", paths=paths, headless=False)

    assert saved is True
    assert opened == [manual.MANUAL_LOGIN_SPECS["yandex"].console_url]
    entry = TokenStore(paths.store).provider("yandex")
    assert entry is not None
    assert entry["api_key"] == FAKE_KEY
    assert entry["folder_id"] == FAKE_FOLDER
    output = capsys.readouterr().out
    assert FAKE_KEY not in output
    assert FAKE_FOLDER not in output


@pytest.mark.asyncio
async def test_manual_login_headless_does_not_open_browser(tmp_path, monkeypatch, capsys):
    paths = _paths(tmp_path)
    monkeypatch.setattr(
        manual.webbrowser,
        "open",
        lambda url: pytest.fail("browser must not open in headless mode"),
    )
    _patch_readers(monkeypatch, key=FAKE_KEY, folder=FAKE_FOLDER)

    assert await manual.manual_login("yandex", paths=paths, headless=True) is True

    output = capsys.readouterr().out
    assert FAKE_KEY not in output
    assert FAKE_FOLDER not in output


@pytest.mark.asyncio
async def test_manual_login_all_skips_empty_values(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    monkeypatch.setattr(manual.webbrowser, "open", lambda url: None)
    _patch_readers(monkeypatch, key="", folder="")

    saved = await manual.manual_login("yandex", paths=paths, allow_skip=True)

    assert saved is False
    assert TokenStore(paths.store).provider("yandex") is None


@pytest.mark.asyncio
async def test_manual_login_explicit_empty_key_is_an_error(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    monkeypatch.setattr(manual.webbrowser, "open", lambda url: None)
    _patch_readers(monkeypatch, key="", folder=FAKE_FOLDER)

    with pytest.raises(AuthCaptureError, match="обязательное значение"):
        await manual.manual_login("yandex", paths=paths, allow_skip=False)

    assert TokenStore(paths.store).provider("yandex") is None


@pytest.mark.asyncio
async def test_manual_login_keeps_existing_values_on_empty_input(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    store.upsert("yandex", {"api_key": FAKE_KEY, "folder_id": FAKE_FOLDER})
    monkeypatch.setattr(manual.webbrowser, "open", lambda url: None)
    _patch_readers(monkeypatch, key="", folder="")

    assert await manual.manual_login("yandex", paths=paths, store=store) is True

    entry = store.provider("yandex")
    assert entry is not None
    assert entry["api_key"] == FAKE_KEY
    assert entry["folder_id"] == FAKE_FOLDER


@pytest.mark.asyncio
async def test_manual_login_validates_folder_id_and_loops(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    monkeypatch.setattr(manual.webbrowser, "open", lambda url: None)
    monkeypatch.setattr(manual.getpass, "getpass", lambda prompt="": FAKE_KEY)
    answers = iter(["bad/folder", FAKE_FOLDER])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

    assert await manual.manual_login("yandex", paths=paths) is True
    assert TokenStore(paths.store).provider("yandex")["folder_id"] == FAKE_FOLDER


def test_manual_login_specs_contain_only_api_key_providers():
    assert set(manual.MANUAL_LOGIN_SPECS) == {"yandex"}
    spec = manual.MANUAL_LOGIN_SPECS["yandex"]
    assert spec.console_url.startswith("https://console.yandex.cloud")
    assert "ai.languageModels.user" in spec.instructions
    assert "ai.models.viewer" in spec.instructions
    assert manual._valid_api_key("replace-with-a-yandex-key") is False
    assert manual._valid_api_key("test-yandex-key") is True


@pytest.mark.asyncio
async def test_login_one_dispatches_yandex_to_manual_login(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    called: dict[str, object] = {}

    async def fake_manual(provider, **kwargs):
        called["provider"] = provider
        called["kwargs"] = kwargs
        return True

    monkeypatch.setattr(auth_cli, "manual_login", fake_manual)
    monkeypatch.setattr(
        "freeproxy.verification.browser.capture_provider",
        lambda *args, **kwargs: pytest.fail("browser capture must not run for yandex"),
    )

    await auth_cli._login_one(
        "yandex",
        paths,
        store,
        False,
        export_files=True,
        require_confirmation=True,
        allow_skip=True,
    )

    assert called["provider"] == "yandex"
    assert called["kwargs"]["allow_skip"] is True
    assert called["kwargs"]["headless"] is False


@pytest.mark.asyncio
async def test_login_all_eof_skips_yandex_and_continues(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)

    def eof(*args, **kwargs):
        raise EOFError

    async def fake_capture(provider, paths, **kwargs):
        return SimpleNamespace(exported=[])

    monkeypatch.setattr(manual.getpass, "getpass", eof)
    monkeypatch.setattr("builtins.input", eof)
    monkeypatch.setattr(
        "freeproxy.verification.browser.capture_provider",
        fake_capture,
    )
    args = SimpleNamespace(
        provider="all",
        headless=True,
        no_export=True,
        no_confirm=True,
        cdp_url=None,
    )

    code = await auth_cli._run_login(args, paths, store)

    assert code == 0
    assert store.provider("yandex") is None


@pytest.mark.asyncio
async def test_login_all_skips_yandex_after_empty_input_without_failure(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    manual_calls: list[dict[str, object]] = []

    async def fake_manual(provider, **kwargs):
        manual_calls.append({"provider": provider, **kwargs})
        return False

    async def fake_capture(provider, paths, **kwargs):
        return SimpleNamespace(exported=[])

    monkeypatch.setattr(auth_cli, "manual_login", fake_manual)
    monkeypatch.setattr(
        "freeproxy.verification.browser.capture_provider",
        fake_capture,
    )
    args = SimpleNamespace(
        provider="all",
        headless=True,
        no_export=True,
        no_confirm=True,
        cdp_url=None,
    )

    code = await auth_cli._run_login(args, paths, store)

    assert code == 0
    assert [call["provider"] for call in manual_calls] == ["yandex"]
    assert manual_calls[0]["allow_skip"] is True
