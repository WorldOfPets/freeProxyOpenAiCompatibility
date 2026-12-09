from __future__ import annotations

import base64
import json
import os
from pathlib import Path

import pytest

from freeproxy.auth import cli as auth_cli
from freeproxy.auth.exporters import export_all, export_provider
from freeproxy.auth.paths import AuthPaths
from freeproxy.auth.store import AuthStoreError, TokenStore, decode_jwt_expiry
from freeproxy.config import ProxyConfig

from .conftest import gateway, make_config, make_provider, make_settings

ROOT = Path(__file__).resolve().parents[1]


def _jwt(payload: dict) -> str:
    def encode(value: dict) -> str:
        raw = json.dumps(value, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{encode({'alg': 'none'})}.{encode(payload)}.signature"


def _paths(tmp_path: Path) -> AuthPaths:
    return AuthPaths(
        store=tmp_path / "secrets" / "tokens.json",
        browser_dir=tmp_path / "secrets" / "browser",
        deepseek_repo=tmp_path / "FreeDeepseekAPI",
        qwen_repo=tmp_path / "FreeQwenApi",
        glm_repo=tmp_path / "GLM-Free-API",
    )


def test_jwt_expiry_decode():
    token = _jwt({"exp": 2_000_000_000})
    assert decode_jwt_expiry(token) == 2_000_000_000
    assert decode_jwt_expiry("opaque-token") is None


def test_token_store_status_redacts_tokens(tmp_path):
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    token = _jwt({"exp": 2_000_000_000})
    store.upsert("qwen", {"token": token, "cookies": [{"name": "a", "value": "b"}]})
    status = store.status()["qwen"]
    assert status["configured"] is True
    assert status["expired"] is False
    assert token not in json.dumps(status)
    assert status["token_length"] == len(token)


def test_yandex_status_requires_api_key_and_folder_and_redacts_values(tmp_path):
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    store.upsert("yandex", {"api_key": "test-yandex-key", "folder_id": "folder-1"})
    status = store.status()["yandex"]
    assert status["configured"] is True
    assert status["expires_at"] is None
    assert status["expired"] is False
    assert status["has_api_key"] is True
    assert status["has_folder_id"] is True
    serialized = json.dumps(status)
    assert "test-yandex-key" not in serialized
    assert "folder-1" not in serialized

    store.upsert("yandex", {"api_key": "test-yandex-key", "folder_id": ""})
    partial = store.status()["yandex"]
    assert partial["configured"] is False
    assert partial["has_api_key"] is True
    assert partial["has_folder_id"] is False

    store.upsert("yandex", {"api_key": "replace-with-a-yandex-key", "folder_id": "folder-1"})
    placeholder = store.status()["yandex"]
    assert placeholder["configured"] is False
    assert placeholder["has_api_key"] is False
    assert placeholder["has_folder_id"] is True


def _yandex_status_registry(tmp_path: Path) -> Path:
    data = json.loads((ROOT / "config" / "providers.json").read_text(encoding="utf-8"))
    for provider in data["providers"]:
        if provider.get("id") == "yandex":
            provider["api_key"] = "config-yandex-key"
            provider["folder_id"] = "config-folder"
            provider["enabled"] = True
    path = tmp_path / "providers.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_auth_status_prints_yandex_presence_without_values(tmp_path, capsys):
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    store.upsert("yandex", {"api_key": "test-yandex-key", "folder_id": "folder-1"})
    base_env = {"FP_PROVIDERS_FILE": str(ROOT / "config" / "providers.json")}

    auth_cli._print_status(store, paths, env=base_env)
    store_output = capsys.readouterr().out
    assert "yandex" in store_output
    assert "api_key=yes, folder=yes" in store_output
    assert "source=store" in store_output
    assert "test-yandex-key" not in store_output
    assert "folder-1" not in store_output

    empty_store = TokenStore(paths.store)
    # remove the yandex entry to make the next checks env/config-only
    empty_store.upsert("yandex", {"api_key": "", "folder_id": ""})
    env_values = {
        **base_env,
        "YANDEX_API_KEY": "env-yandex-key",
        "YANDEX_FOLDER_ID": "env-folder",
    }
    auth_cli._print_status(store, paths, env=env_values)
    env_output = capsys.readouterr().out
    assert "source=env" in env_output
    assert "env-yandex-key" not in env_output
    assert "env-folder" not in env_output

    config_path = _yandex_status_registry(tmp_path)
    auth_cli._print_status(
        store,
        paths,
        env={"FP_PROVIDERS_FILE": str(config_path)},
    )
    config_output = capsys.readouterr().out
    assert "source=config" in config_output
    assert "config-yandex-key" not in config_output
    assert "config-folder" not in config_output


def test_auth_paths_include_manual_yandex_provider(tmp_path):
    paths = _paths(tmp_path)
    assert "yandex" in AuthPaths.providers()
    assert paths.browser_profile("yandex") == paths.browser_dir / "yandex"
    assert paths.export_dir_for("yandex") == paths.export_dir / "yandex"
    assert paths.repo_for("yandex") == paths.export_dir


def test_token_store_load_rejects_non_utf8(tmp_path):
    path = tmp_path / "tokens.json"
    path.write_bytes(b'{"providers": {"deepseek": {"token": "\xff"}}}')

    with pytest.raises(AuthStoreError, match="not valid UTF-8"):
        TokenStore(path).load()


def test_export_all_writes_native_files(tmp_path):
    paths = _paths(tmp_path)
    for repo in (paths.deepseek_repo, paths.qwen_repo, paths.glm_repo):
        repo.mkdir(parents=True)
    (paths.qwen_repo / "session").mkdir()
    (paths.qwen_repo / "session" / "tokens.json").write_text(
        json.dumps([{"id": "acc_existing", "token": "old", "resetAt": None}]),
        encoding="utf-8",
    )

    store = TokenStore(paths.store)
    qwen_token = _jwt({"exp": 2_000_000_000})
    store.upsert(
        "deepseek",
        {
            "token": "deepseek-token",
            "cookie": "ds_session_id=abc; smidV2=def",
            "hif_dliq": "dliq",
            "hif_leim": "leim",
            "wasm_url": "https://example.test/sha3.wasm",
        },
    )
    store.upsert(
        "qwen",
        {
            "token": qwen_token,
            "cookies": [{"name": "qwen-cookie", "value": "yes", "domain": ".qwen.ai"}],
            "baxia_headers": {"bx-ua": "ua", "bx-umidtoken": "umid"},
        },
    )
    store.upsert("glm", {"token": _jwt({"exp": 2_000_000_000})})

    exported = export_all(store, paths)
    assert set(exported) == {"deepseek", "qwen", "glm"}

    deepseek_auth = json.loads(
        (paths.deepseek_repo / "deepseek-auth.json").read_text(encoding="utf-8")
    )
    assert deepseek_auth["token"] == "deepseek-token"
    assert deepseek_auth["cookie"] == "ds_session_id=abc; smidV2=def"
    assert deepseek_auth["hif_dliq"] == "dliq"

    qwen_session = paths.qwen_repo / "session"
    assert (qwen_session / "auth_token.txt").read_text(encoding="utf-8") == qwen_token
    tokens = json.loads((qwen_session / "tokens.json").read_text(encoding="utf-8"))
    assert tokens[0]["id"] == "acc_existing"
    assert any(item["token"] == qwen_token for item in tokens)
    baxia = json.loads((qwen_session / "baxia.json").read_text(encoding="utf-8"))
    assert baxia["headers"]["bx-ua"] == "ua"

    env_file = paths.upstream_env_path.read_text(encoding="utf-8")
    assert "ZAI_TOKEN=" in env_file


@pytest.mark.asyncio
async def test_admin_auth_status_redacts_token(tmp_path, monkeypatch):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("deepseek", {"token": "super-secret-token", "cookie": "a=b"})
    monkeypatch.setenv("FP_AUTH_STORE", str(store.path))
    # ``FP_AUTH_STORE_PATH`` wins over the legacy name; set both so a local
    # .env cannot override the path selected by this test.
    monkeypatch.setenv("FP_AUTH_STORE_PATH", str(store.path))

    async def handler(request):
        raise AssertionError(f"unexpected upstream call: {request.url}")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.get(
            "/admin/auth",
            headers={"X-Admin-Key": "admin-key-0123456789abcdef"},
        )
        assert response.status_code == 200
        assert response.json()["providers"]["deepseek"]["configured"] is True
        assert "super-secret-token" not in response.text


def _yandex_provider():
    return make_provider(
        "yandex",
        base_url="https://yandex.test/v1",
        prefix="yandex",
        models=["yandexgpt-5.1"],
        default_model="yandexgpt-5.1",
        api_key="config-yandex-key",
        auth_mode="api-key",
        folder_id="config-folder",
        model_template="gpt://{folder}/{model}",
        discover_models=False,
        rewrite_response_model=True,
        health_url="https://yandex.test/v1/models",
    )


@pytest.mark.asyncio
async def test_admin_auth_status_uses_store_env_and_config_for_yandex(tmp_path, monkeypatch):
    async def handler(request):
        raise AssertionError(f"unexpected upstream call: {request.url}")

    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("yandex", {"api_key": "store-yandex-key", "folder_id": "store-folder"})
    monkeypatch.setenv("FP_AUTH_STORE_PATH", str(store.path))
    monkeypatch.setenv("FP_PROVIDERS_FILE", str(ROOT / "config" / "providers.json"))

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.get(
            "/admin/auth",
            headers={"X-Admin-Key": "admin-key-0123456789abcdef"},
        )
        body = response.json()["providers"]["yandex"]
        assert body["configured"] is True
        assert body["source"] == "store"
        assert "store-yandex-key" not in response.text
        assert "store-folder" not in response.text

    monkeypatch.setenv("YANDEX_API_KEY", "env-yandex-key")
    monkeypatch.setenv("YANDEX_FOLDER_ID", "env-folder")
    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.get(
            "/admin/auth",
            headers={"X-Admin-Key": "admin-key-0123456789abcdef"},
        )
        body = response.json()["providers"]["yandex"]
        assert body["configured"] is True
        assert body["source"] == "env"
        assert "env-yandex-key" not in response.text
        assert "env-folder" not in response.text

    monkeypatch.delenv("YANDEX_API_KEY", raising=False)
    monkeypatch.delenv("YANDEX_FOLDER_ID", raising=False)
    store.upsert("yandex", {"api_key": "", "folder_id": ""})
    base = make_config()
    config = ProxyConfig(
        providers=[*base.providers, _yandex_provider()],
        aliases=base.aliases,
    )
    async with gateway(make_settings(), config, handler) as (_app, client):
        response = await client.get(
            "/admin/auth",
            headers={"X-Admin-Key": "admin-key-0123456789abcdef"},
        )
        body = response.json()["providers"]["yandex"]
        assert body["configured"] is True
        assert body["source"] == "config"
        assert "config-yandex-key" not in response.text
        assert "config-folder" not in response.text


@pytest.mark.asyncio
async def test_login_confirmation_is_bound_to_provider(tmp_path, monkeypatch):
    seen: dict[str, str] = {}

    async def fake_terminal_confirm(provider: str) -> None:
        seen["provider"] = provider

    async def fake_capture(provider, paths, *, headless=False, confirm=None, cdp_url=None):
        assert confirm is not None
        await confirm()
        return {"token": "captured-token"}

    monkeypatch.setattr(auth_cli, "_terminal_confirm", fake_terminal_confirm)
    monkeypatch.setattr(auth_cli, "capture", fake_capture)
    paths = _paths(tmp_path)
    await auth_cli._login_one(
        "deepseek",
        paths,
        TokenStore(paths.store),
        headless=False,
        export_files=False,
        require_confirmation=True,
    )
    assert seen["provider"] == "deepseek"


def test_export_falls_back_to_secrets_when_repo_missing(tmp_path):
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    store.upsert("deepseek", {"token": "token", "cookie": "a=b"})
    files = export_all(store, paths)["deepseek"]
    assert files == [str(paths.export_dir / "deepseek" / "deepseek-auth.json")]
    assert Path(files[0]).is_file()


def test_legacy_glm_zai_token_is_counted_and_exported(tmp_path):
    paths = _paths(tmp_path)
    paths.glm_repo.mkdir(parents=True)
    legacy = _jwt({"exp": 2_000_000_000})
    store = TokenStore(paths.store)
    store.upsert("glm", {"zai_token": legacy})

    status = store.status()["glm"]
    assert status["configured"] is True
    assert status["token_length"] == len(legacy)

    files = export_provider(store, paths, "glm")
    assert files == [paths.upstream_env_path]
    assert f"ZAI_TOKEN={legacy}" in paths.upstream_env_path.read_text(encoding="utf-8")


def test_export_qwen_backs_up_malformed_tokens_file(tmp_path):
    paths = _paths(tmp_path)
    (paths.qwen_repo / "session").mkdir(parents=True)
    tokens_path = paths.qwen_repo / "session" / "tokens.json"
    tokens_path.write_text("{not-valid-json", encoding="utf-8")
    store = TokenStore(paths.store)
    store.upsert("qwen", {"token": "qwen-token"})

    files = export_provider(store, paths, "qwen")

    assert files
    backups = list(tokens_path.parent.glob("tokens.json.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "{not-valid-json"
    assert isinstance(json.loads(tokens_path.read_text(encoding="utf-8")), list)


def test_export_qwen_backup_skips_dangling_bak_symlink(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    session = paths.qwen_repo / "session"
    session.mkdir(parents=True)
    tokens_path = session / "tokens.json"
    tokens_path.write_text("{not-valid-json", encoding="utf-8")
    victim = tmp_path / "victim.txt"
    occupied = tokens_path.with_name("tokens.json.bak-20260101-000000")
    try:
        occupied.symlink_to(victim)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")
    monkeypatch.setattr("freeproxy.setup.backup.timestamp", lambda: "20260101-000000")

    store = TokenStore(paths.store)
    store.upsert("qwen", {"token": "qwen-token"})
    files = export_provider(store, paths, "qwen")

    assert files
    assert not victim.exists()
    assert occupied.is_symlink()
    backup = tokens_path.with_name("tokens.json.bak-20260101-000000-1")
    assert backup.is_file()
    assert not backup.is_symlink()
    assert backup.read_text(encoding="utf-8") == "{not-valid-json"


def test_export_qwen_backup_preserves_source_symlink(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    session = paths.qwen_repo / "session"
    session.mkdir(parents=True)
    real = tmp_path / "real-tokens.json"
    real.write_text("{not-valid-json", encoding="utf-8")
    tokens_path = session / "tokens.json"
    try:
        tokens_path.symlink_to(real)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")
    link_target = os.readlink(tokens_path)
    monkeypatch.setattr("freeproxy.setup.backup.timestamp", lambda: "20260101-000000")

    store = TokenStore(paths.store)
    store.upsert("qwen", {"token": "qwen-token"})
    export_provider(store, paths, "qwen")

    backup = tokens_path.with_name("tokens.json.bak-20260101-000000")
    assert backup.is_symlink()
    assert os.readlink(backup) == link_target
    assert real.read_text(encoding="utf-8") == "{not-valid-json"
    assert not tokens_path.is_symlink()
    assert isinstance(json.loads(tokens_path.read_text(encoding="utf-8")), list)


def test_export_blank_repo_env_does_not_write_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in (
        "FP_AUTH_BROWSER_DIR",
        "FP_DEEPSEEK_REPO",
        "FP_QWEN_REPO",
        "FP_GLM_REPO",
    ):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("FP_AUTH_STORE_PATH", str(tmp_path / "secrets" / "tokens.json"))

    paths = AuthPaths.from_env()
    store = TokenStore(paths.store)
    store.upsert("deepseek", {"token": "deepseek-token", "cookie": "a=b"})
    store.upsert("qwen", {"token": "qwen-token"})
    store.upsert("glm", {"token": "glm-token"})

    exported = export_all(store, paths)

    assert {"deepseek", "qwen", "glm"} <= set(exported)
    assert not (tmp_path / "deepseek-auth.json").exists()
    assert not (tmp_path / "session").exists()
    assert exported["deepseek"] == [str(paths.export_dir / "deepseek" / "deepseek-auth.json")]
    assert exported["qwen"]
    assert exported["glm"] == [str(paths.upstream_env_path)]
