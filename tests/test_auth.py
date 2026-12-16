from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path

import pytest

from freeproxy.auth import cli as auth_cli
from freeproxy.auth.egress_notice import auth_direct_notice
from freeproxy.auth.exporters import _account_id, export_all, export_provider
from freeproxy.auth.paths import AuthPaths
from freeproxy.auth.store import AuthStoreError, TokenStore, decode_jwt_expiry
from freeproxy.config import ProxyConfig

from ._platform import assert_mode, assert_private_mode, make_dir_link_or_skip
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


def _write_qwen_tokens(paths: AuthPaths, records: list[object]) -> Path:
    session = paths.qwen_repo / "session"
    session.mkdir(parents=True, exist_ok=True)
    tokens_path = session / "tokens.json"
    tokens_path.write_text(json.dumps(records), encoding="utf-8")
    return tokens_path


def _assert_qwen_records_safe(paths: AuthPaths) -> list[dict]:
    session = paths.qwen_repo / "session"
    accounts = session / "accounts"
    for entry in accounts.iterdir():
        assert _account_id(entry.name) == entry.name, entry.name
    tokens = json.loads((session / "tokens.json").read_text(encoding="utf-8"))
    assert isinstance(tokens, list)
    for record in tokens:
        assert isinstance(record, dict)
        record_id = record.get("id")
        assert isinstance(record_id, str)
        assert _account_id(record_id) == record_id, record_id
    return tokens


def _write_egress_provider(
    root: Path,
    *,
    provider: str = "qwen",
    provider_id: str | None = None,
    egress_proxy: bool = True,
    egress_browser: bool = True,
    egress_region: str | None = None,
    enabled: bool = True,
) -> Path:
    provider_id = provider_id or provider
    model = f"{provider_id}-model"
    config = {
        "version": 1,
        "providers": [
            {
                "id": provider_id,
                "name": f"{provider_id} native",
                "base_url": f"http://{provider_id}.native",
                "auth_mode": "none",
                "auth_required": False,
                "native": provider,
                "prefix": provider_id,
                "enabled": enabled,
                "models": [model],
                "default_model": model,
                "egress_proxy": egress_proxy,
                "egress_browser": egress_browser,
                "egress_region": egress_region,
            }
        ],
        "aliases": {"auto": [f"{provider_id}/{model}"]},
    }
    path = root / "providers.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def test_auth_direct_notice_only_when_egress_covers_chat(tmp_path: Path) -> None:
    qwen = _write_egress_provider(tmp_path)
    secrets = {"FP_PROXY_URLS": "http://auth-user:auth-pass@proxy.example:8080"}
    env = {"FP_PROXY_MODE": "egress", "FP_PROVIDERS_FILE": str(qwen), **secrets}

    notice = auth_direct_notice("qwen", env)
    assert notice is not None
    assert "stays direct" in notice
    assert "auth-user" not in notice
    assert "auth-pass" not in notice
    assert "proxy.example" not in notice

    assert auth_direct_notice("qwen", {**env, "FP_PROXY_MODE": "off"}) is None
    assert auth_direct_notice("qwen", {**env, "FP_PROXY_MODE": "all"}) is not None
    assert auth_direct_notice("arena", env) is None

    glm = _write_egress_provider(tmp_path, provider="glm", egress_browser=False)
    assert auth_direct_notice("glm", {**env, "FP_PROVIDERS_FILE": str(glm)}) is not None
    qwen_http_only = _write_egress_provider(tmp_path, egress_browser=False)
    assert auth_direct_notice("qwen", {**env, "FP_PROVIDERS_FILE": str(qwen_http_only)}) is None
    qwen_disabled = _write_egress_provider(tmp_path, enabled=False)
    assert auth_direct_notice("qwen", {**env, "FP_PROVIDERS_FILE": str(qwen_disabled)}) is None
    glm_disabled = _write_egress_provider(
        tmp_path, provider="glm", egress_browser=False, enabled=False
    )
    assert auth_direct_notice("glm", {**env, "FP_PROVIDERS_FILE": str(glm_disabled)}) is None


def test_auth_direct_notice_matches_custom_provider_id(tmp_path: Path) -> None:
    config_path = _write_egress_provider(tmp_path, provider_id="qwen-main")
    env = {
        "FP_PROXY_MODE": "egress",
        "FP_PROVIDERS_FILE": str(config_path),
        "FP_PROXY_URLS": "http://proxy.example:8080",
    }

    assert auth_direct_notice("qwen", env) is not None


def test_auth_direct_notice_requires_a_valid_proxy_url(tmp_path: Path) -> None:
    config_path = _write_egress_provider(tmp_path)
    env = {
        "FP_PROXY_MODE": "egress",
        "FP_PROVIDERS_FILE": str(config_path),
        "FP_PROXY_URLS": "",
    }
    assert auth_direct_notice("qwen", env) is None
    assert auth_direct_notice("qwen", {**env, "FP_PROXY_URLS": "not-a-proxy"}) is None


def test_auth_direct_notice_respects_scheme_and_region(tmp_path: Path) -> None:
    qwen = _write_egress_provider(tmp_path)
    socks_env = {
        "FP_PROXY_MODE": "egress",
        "FP_PROVIDERS_FILE": str(qwen),
        "FP_PROXY_URLS": "socks5://proxy.example:1080",
    }
    assert auth_direct_notice("qwen", socks_env) is None

    glm = _write_egress_provider(tmp_path, provider="glm", egress_browser=False, egress_region="eu")
    assert auth_direct_notice("glm", {**socks_env, "FP_PROVIDERS_FILE": str(glm)}) is None
    assert (
        auth_direct_notice(
            "glm",
            {
                **socks_env,
                "FP_PROVIDERS_FILE": str(glm),
                "FP_PROXY_REGIONS": '{"socks5://proxy.example:1080": "eu"}',
            },
        )
        is not None
    )

    qwen_region = _write_egress_provider(tmp_path, egress_region="eu")
    region_env = {
        "FP_PROXY_MODE": "egress",
        "FP_PROVIDERS_FILE": str(qwen_region),
        "FP_PROXY_URLS": "http://proxy.example:8080",
        "FP_PROXY_REGIONS": '{"http://proxy.example:8080": "us"}',
    }
    assert auth_direct_notice("qwen", region_env) is None
    assert (
        auth_direct_notice(
            "qwen",
            {
                **region_env,
                "FP_PROXY_REGIONS": '{"http://proxy.example:8080": "eu"}',
            },
        )
        is not None
    )


def test_auth_direct_notice_skips_unreadable_config(tmp_path: Path) -> None:
    env = {
        "FP_PROXY_MODE": "egress",
        "FP_PROVIDERS_FILE": str(tmp_path / "missing.json"),
        "FP_PROXY_URLS": "http://proxy.example:8080",
    }
    assert auth_direct_notice("qwen", env) is None

    broken = tmp_path / "broken.json"
    broken.write_text("{not-json", encoding="utf-8")
    assert auth_direct_notice("qwen", {**env, "FP_PROVIDERS_FILE": str(broken)}) is None

    missing_env = tmp_path / "missing-env.json"
    missing_env.write_text(
        json.dumps(
            {
                "version": 1,
                "providers": [
                    {
                        "id": "qwen",
                        "name": "qwen",
                        "base_url": "${MISSING_PROVIDER_URL}",
                        "auth_mode": "none",
                        "auth_required": False,
                        "native": "qwen",
                        "prefix": "qwen",
                        "enabled": True,
                        "models": ["qwen-model"],
                        "default_model": "qwen-model",
                        "egress_proxy": True,
                        "egress_browser": True,
                    }
                ],
                "aliases": {"auto": ["qwen/qwen-model"]},
            }
        ),
        encoding="utf-8",
    )
    assert auth_direct_notice("qwen", {**env, "FP_PROVIDERS_FILE": str(missing_env)}) is None


@pytest.mark.asyncio
async def test_login_warns_when_egress_skips_auth_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_egress_provider(tmp_path)
    monkeypatch.setattr(
        auth_cli,
        "auth_env",
        lambda: {
            "FP_PROXY_MODE": "egress",
            "FP_PROVIDERS_FILE": str(config_path),
            "FP_PROXY_URLS": "http://auth-user:auth-pass@proxy.example:8080",
        },
    )

    async def fake_login_one(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(auth_cli, "_login_one", fake_login_one)
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    args = argparse.Namespace(
        provider="qwen",
        headless=False,
        cdp_url=None,
        no_export=True,
        no_confirm=True,
    )

    code = await auth_cli._run_login(args, paths, store)

    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert code == 0
    assert "WARNING" in captured.err
    assert "stays direct" in captured.err
    assert "auth-user" not in output
    assert "auth-pass" not in output
    assert "proxy.example" not in output


@pytest.mark.asyncio
async def test_login_skips_egress_warning_with_cdp_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_egress_provider(tmp_path)
    monkeypatch.setattr(
        auth_cli,
        "auth_env",
        lambda: {
            "FP_PROXY_MODE": "egress",
            "FP_PROVIDERS_FILE": str(config_path),
            "FP_PROXY_URLS": "http://auth-user:auth-pass@proxy.example:8080",
        },
    )

    async def fake_login_one(*args: object, **kwargs: object) -> None:
        seen.append(kwargs.get("cdp_url"))

    seen: list[object] = []
    monkeypatch.setattr(auth_cli, "_login_one", fake_login_one)
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    args = argparse.Namespace(
        provider="qwen",
        headless=False,
        cdp_url="http://127.0.0.1:9222",
        no_export=True,
        no_confirm=True,
    )

    code = await auth_cli._run_login(args, paths, store)

    assert code == 0
    assert seen == ["http://127.0.0.1:9222"]
    assert "stays direct" not in capsys.readouterr().err


@pytest.mark.asyncio
async def test_login_warns_with_blank_cdp_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_egress_provider(tmp_path)
    monkeypatch.setattr(
        auth_cli,
        "auth_env",
        lambda: {
            "FP_PROXY_MODE": "egress",
            "FP_PROVIDERS_FILE": str(config_path),
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )

    async def fake_login_one(*args: object, **kwargs: object) -> None:
        seen.append(kwargs.get("cdp_url"))

    seen: list[object] = []
    monkeypatch.setattr(auth_cli, "_login_one", fake_login_one)
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    args = argparse.Namespace(
        provider="qwen",
        headless=False,
        cdp_url="   ",
        no_export=True,
        no_confirm=True,
    )

    code = await auth_cli._run_login(args, paths, store)

    captured = capsys.readouterr()
    assert code == 0
    assert seen == [None]
    assert "stays direct" in captured.err
    assert "proxy.example" not in captured.out + captured.err


@pytest.mark.asyncio
async def test_login_skips_egress_warning_when_pool_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_egress_provider(tmp_path)
    monkeypatch.setattr(
        auth_cli,
        "auth_env",
        lambda: {
            "FP_PROXY_MODE": "off",
            "FP_PROVIDERS_FILE": str(config_path),
        },
    )

    async def fake_login_one(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(auth_cli, "_login_one", fake_login_one)
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    args = argparse.Namespace(
        provider="qwen",
        headless=False,
        cdp_url=None,
        no_export=True,
        no_confirm=True,
    )

    code = await auth_cli._run_login(args, paths, store)

    assert code == 0
    assert "WARNING" not in capsys.readouterr().err


def test_jwt_expiry_decode():
    token = _jwt({"exp": 2_000_000_000})
    assert decode_jwt_expiry(token) == 2_000_000_000
    assert decode_jwt_expiry("opaque-token") is None


@pytest.mark.parametrize(
    "exp", [float("inf"), float("nan"), "not-a-number", True, 10**20, -(10**20)]
)
def test_jwt_expiry_decode_rejects_implausible_values(exp):
    assert decode_jwt_expiry(_jwt({"exp": exp})) is None


@pytest.mark.parametrize("exp", [-1, 0])
def test_jwt_expiry_decode_keeps_negative_and_zero(exp):
    """Master kept these verbatim; negation must not silently become "unknown"."""
    assert decode_jwt_expiry(_jwt({"exp": exp})) == exp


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


@pytest.mark.parametrize("exp", [float("inf"), float("nan")])
def test_token_store_status_tolerates_non_finite_jwt_expiry(tmp_path, exp):
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    store.upsert("qwen", {"token": _jwt({"exp": exp})})
    status = store.status()["qwen"]
    assert status["configured"] is True
    assert status["expires_at"] is None
    assert status["expired"] is False


@pytest.mark.parametrize("expires_at", [1_700_000_000_000, 10**20])
def test_token_store_status_tolerates_out_of_range_expires_at(tmp_path, expires_at):
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    _write_expiry_store(store, expires_at)
    status = store.status()["qwen"]
    assert status["configured"] is True
    assert status["expires_at"] is None
    assert status["expired"] is False


@pytest.mark.parametrize("expires_at, expired", [(-1, True), (0, False)])
def test_token_store_status_keeps_negative_and_zero_expiry(tmp_path, expires_at, expired):
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    _write_expiry_store(store, expires_at)
    status = store.status()["qwen"]
    assert status["expires_at"] == expires_at
    assert status["expired"] is expired


def _write_expiry_store(store: TokenStore, expires_at: int | float) -> None:
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text(
        json.dumps(
            {"version": 1, "providers": {"qwen": {"token": "opaque", "expires_at": expires_at}}}
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize("expires_at", [1_700_000_000_000, 10**20])
def test_auth_status_prints_unknown_for_invalid_expiry(tmp_path, capsys, expires_at):
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    _write_expiry_store(store, expires_at)

    auth_cli._print_status(
        store,
        paths,
        env={"FP_PROVIDERS_FILE": str(ROOT / "config" / "providers.json")},
    )

    output = capsys.readouterr().out
    assert "expires=unknown" in output
    assert "Traceback" not in output


def test_auth_status_prints_unknown_for_zero_expiry(tmp_path, capsys):
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    _write_expiry_store(store, 0)

    auth_cli._print_status(
        store,
        paths,
        env={"FP_PROVIDERS_FILE": str(ROOT / "config" / "providers.json")},
    )

    assert "expires=unknown" in capsys.readouterr().out


def test_auth_status_formats_valid_expiry(tmp_path, capsys):
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    store.upsert("qwen", {"token": _jwt({"exp": 2_000_000_000})})

    auth_cli._print_status(
        store,
        paths,
        env={"FP_PROVIDERS_FILE": str(ROOT / "config" / "providers.json")},
    )

    assert "expires=2033-05-18 03:33 UTC" in capsys.readouterr().out


def test_auth_status_cli_survives_millisecond_expiry(
    tmp_path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    _write_expiry_store(store, 1_700_000_000_000)
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit) as info:
        auth_cli.main(["--store", str(paths.store), "status"])

    assert info.value.code == 0
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out + captured.err
    assert "expires=unknown" in captured.out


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


@pytest.mark.parametrize("expires_at", [float("inf"), float("nan")])
def test_export_provider_tolerates_non_finite_expiry(tmp_path, expires_at):
    """The export command must not crash on Infinity/NaN stored as ``expires_at``."""
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    _write_expiry_store(store, expires_at)

    files = export_provider(store, paths, "qwen")

    assert files
    assert all(path.is_file() for path in files)


@pytest.mark.asyncio
async def test_admin_auth_status_redacts_token(tmp_path, monkeypatch):
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("deepseek", {"token": "super-secret-token", "cookie": "a=b"})
    monkeypatch.setenv("FP_AUTH_STORE", str(store.path))
    # ``FP_AUTH_STORE_PATH`` wins over the legacy name; set both so a local
    # .env cannot override the path selected by this test.
    monkeypatch.setenv("FP_AUTH_STORE_PATH", str(store.path))
    monkeypatch.setenv("FP_DEEPSEEK_REPO", str(tmp_path / "deepseek-repo"))
    monkeypatch.setenv("FP_QWEN_REPO", str(tmp_path / "qwen-repo"))
    monkeypatch.setenv("FP_GLM_REPO", str(tmp_path / "glm-repo"))

    async def handler(request):
        raise AssertionError(f"unexpected upstream call: {request.url}")

    async with gateway(make_settings(), make_config(), handler) as (_app, client):
        response = await client.get(
            "/admin/auth",
            headers={"X-Admin-Key": "admin-key-0123456789abcdef"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["providers"]["deepseek"]["configured"] is True
        assert body["store"].endswith("tokens.json")
        assert str(tmp_path) not in response.text
        assert not body["store"].startswith("/")
        for repo in body["repos"].values():
            assert str(tmp_path) not in repo
            assert not repo.startswith("/")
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


def _export_cli_args(paths: AuthPaths) -> list[str]:
    return [
        "--store",
        str(paths.store),
        "--deepseek-repo",
        str(paths.deepseek_repo),
        "--qwen-repo",
        str(paths.qwen_repo),
        "--glm-repo",
        str(paths.glm_repo),
        "export",
    ]


def test_cli_export_writes_files_and_exits_zero(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    paths = _paths(tmp_path)
    TokenStore(paths.store).upsert("deepseek", {"token": "deepseek-token"})

    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*_export_cli_args(paths), "deepseek"])
    assert exc.value.code == 0

    captured = capsys.readouterr()
    exported = paths.export_dir / "deepseek" / "deepseek-auth.json"
    assert exported.is_file()
    assert "[deepseek]" in captured.out
    assert str(exported) in captured.out
    assert captured.err == ""


def test_cli_export_reports_write_error_without_traceback(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    paths = _paths(tmp_path)
    TokenStore(paths.store).upsert("deepseek", {"token": "deepseek-token"})
    paths.secrets_dir.mkdir(parents=True, exist_ok=True)
    (paths.secrets_dir / "exports").write_text("not a directory", encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        auth_cli.main(_export_cli_args(paths))
    assert exc.value.code == 1

    captured = capsys.readouterr()
    assert "ERROR:" in captured.err
    assert "Traceback" not in captured.err + captured.out
    assert "exports" in captured.err
    assert len([line for line in captured.err.splitlines() if line.strip()]) == 1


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


def test_export_qwen_backup_is_private(tmp_path):
    paths = _paths(tmp_path)
    token = "qwen-secret-token"
    tokens_path = _write_qwen_tokens(
        paths,
        [{"id": "../../escape", "token": token, "resetAt": None}],
    )
    os.chmod(tokens_path, 0o644)
    assert_mode(tokens_path, 0o644)

    store = TokenStore(paths.store)
    store.upsert("qwen", {"token": token})
    files = export_provider(store, paths, "qwen")

    assert files
    backups = list(tokens_path.parent.glob("tokens.json.bak-*"))
    assert len(backups) == 1
    assert_private_mode(backups[0])
    assert_private_mode(tokens_path)


def test_export_qwen_backs_up_recursive_tokens_file(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    tokens_path = _write_qwen_tokens(paths, [{"id": "acc_existing", "token": "old"}])
    original = tokens_path.read_text(encoding="utf-8")
    real_loads = json.loads

    def loads_with_recursion_error(text, *args, **kwargs):
        # The Qwen export file is a JSON array; the token store is an object.
        if text.lstrip().startswith("["):
            raise RecursionError("too deep")
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr("freeproxy.auth.exporters.json.loads", loads_with_recursion_error)
    store = TokenStore(paths.store)
    store.upsert("qwen", {"token": "qwen-token"})

    files = export_provider(store, paths, "qwen")

    assert files
    backups = list(tokens_path.parent.glob("tokens.json.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == original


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


def test_export_qwen_regenerates_traversal_account_id(tmp_path, caplog):
    # The extra nesting makes four ``..`` components land inside this test's
    # tmp_path instead of a shared pytest temp parent.
    paths = AuthPaths(
        store=tmp_path / "secrets" / "tokens.json",
        browser_dir=tmp_path / "secrets" / "browser",
        deepseek_repo=tmp_path / "FreeDeepseekAPI",
        qwen_repo=tmp_path / "nested" / "FreeQwenApi",
        glm_repo=tmp_path / "GLM-Free-API",
    )
    token = "qwen-secret-token"
    session = paths.qwen_repo / "session"
    _write_qwen_tokens(
        paths,
        [{"id": "../../../../escape", "token": token, "resetAt": None}],
    )
    store = TokenStore(paths.store)
    store.upsert(
        "qwen",
        {"token": token, "cookies": [{"name": "qwen-cookie", "value": "yes"}]},
    )

    with caplog.at_level("WARNING", logger="freeproxy.auth.exporters"):
        files = export_provider(store, paths, "qwen")

    assert files
    escaped_root = tmp_path / "escape"
    assert not escaped_root.exists()
    assert not (escaped_root / "token.txt").exists()
    assert not (escaped_root / "cookies.json").exists()
    records = _assert_qwen_records_safe(paths)
    assert len(records) == 1
    record = records[0]
    assert record["id"] != "../../../../escape"
    assert record["id"].startswith("acc_")
    assert record["token"] == token
    assert record["resetAt"] is None
    assert "label" not in record
    assert any("regenerated 1" in message for message in caplog.messages)
    assert token not in caplog.text

    assert len(list(session.glob("tokens.json.bak-*"))) == 1
    account_dirs = sorted((session / "accounts").iterdir())
    assert [entry.name for entry in account_dirs] == [record["id"]]
    assert (account_dirs[0] / "token.txt").read_text(encoding="utf-8") == token
    assert json.loads((account_dirs[0] / "cookies.json").read_text(encoding="utf-8")) == [
        {"name": "qwen-cookie", "value": "yes"}
    ]


def test_export_qwen_regenerates_absolute_account_id(tmp_path):
    paths = _paths(tmp_path)
    token = "qwen-secret-token"
    session = paths.qwen_repo / "session"
    absolute_id = str(tmp_path / "absolute-escape")
    _write_qwen_tokens(paths, [{"id": absolute_id, "token": token, "resetAt": None}])
    store = TokenStore(paths.store)
    store.upsert("qwen", {"token": token})

    files = export_provider(store, paths, "qwen")

    assert files
    assert not (tmp_path / "absolute-escape").exists()
    records = _assert_qwen_records_safe(paths)
    assert len(records) == 1
    assert records[0]["id"] != absolute_id
    assert records[0]["id"].startswith("acc_")
    assert records[0]["token"] == token
    assert len(list(session.glob("tokens.json.bak-*"))) == 1


@pytest.mark.parametrize(
    "bad_id",
    [
        "..",
        ".",
        "",
        "...",
        "acc.",
        "acc/child",
        "acc\\child",
        "C:acc",
        "acc:child",
        "acc child",
        "аккаунт",
        "a" * 65,
        "CON",
        "con.txt",
        "PRN",
        "AUX",
        "NUL",
        "NUL.txt",
        "COM1",
        "COM9",
        "LPT1",
        "LPT9",
        123,
        1.5,
        True,
        None,
        ["acc_safe"],
        {"id": "acc_safe"},
    ],
)
def test_export_qwen_regenerates_invalid_account_ids(tmp_path, bad_id):
    paths = _paths(tmp_path)
    token = "qwen-secret-token"
    _write_qwen_tokens(
        paths,
        [
            {"id": bad_id, "token": token, "resetAt": None},
            {"id": "acc_keep", "token": "kept-token", "resetAt": None},
        ],
    )
    store = TokenStore(paths.store)
    store.upsert("qwen", {"token": token})

    files = export_provider(store, paths, "qwen")

    assert files
    records = _assert_qwen_records_safe(paths)
    assert len(records) == 2
    kept = [record for record in records if record["token"] == "kept-token"]
    assert len(kept) == 1
    assert kept[0]["id"] == "acc_keep"
    current = [record for record in records if record["token"] == token]
    assert len(current) == 1
    assert current[0]["id"].startswith("acc_")
    if isinstance(bad_id, str):
        assert current[0]["id"] != bad_id
    assert current[0]["resetAt"] is None

    session = paths.qwen_repo / "session"
    accounts = session / "accounts"
    assert sorted(entry.name for entry in accounts.iterdir()) == [current[0]["id"]]
    # ``..`` used to make the account directory resolve back to the session.
    assert not (session / "token.txt").exists()
    assert not (session / "cookies.json").exists()
    assert len(list(session.glob("tokens.json.bak-*"))) == 1


def test_export_qwen_preserves_regenerated_foreign_token(tmp_path):
    paths = _paths(tmp_path)
    session = paths.qwen_repo / "session"
    current_token = "current-token"
    foreign_token = "foreign-token"
    _write_qwen_tokens(
        paths,
        [
            {"id": "../../escape", "token": foreign_token, "resetAt": 123, "label": "other"},
            {"id": "acc_existing", "token": "existing-token"},
        ],
    )
    store = TokenStore(paths.store)
    store.upsert("qwen", {"token": current_token})

    files = export_provider(store, paths, "qwen")

    assert files
    records = _assert_qwen_records_safe(paths)
    assert len(records) == 3
    foreign = [record for record in records if record["token"] == foreign_token]
    assert len(foreign) == 1
    assert foreign[0]["id"].startswith("acc_")
    assert foreign[0]["id"] != "../../escape"
    assert foreign[0]["resetAt"] == 123
    assert foreign[0]["label"] == "other"
    existing = [record for record in records if record["token"] == "existing-token"]
    assert len(existing) == 1
    assert existing[0]["id"] == "acc_existing"
    current = [record for record in records if record["token"] == current_token]
    assert len(current) == 1
    assert current[0]["id"].startswith("acc_")
    assert current[0]["id"] not in {foreign[0]["id"], "acc_existing"}

    accounts = session / "accounts"
    assert sorted(entry.name for entry in accounts.iterdir()) == [current[0]["id"]]
    assert len(list(session.glob("tokens.json.bak-*"))) == 1


def test_export_qwen_drops_non_object_records_with_backup(tmp_path, caplog):
    paths = _paths(tmp_path)
    session = paths.qwen_repo / "session"
    token = "current-token"
    original = ["not-a-record", 42, None, {"id": "acc_keep", "token": "kept-token"}]
    _write_qwen_tokens(paths, original)
    store = TokenStore(paths.store)
    store.upsert("qwen", {"token": token})

    with caplog.at_level("WARNING", logger="freeproxy.auth.exporters"):
        files = export_provider(store, paths, "qwen")

    assert files
    records = _assert_qwen_records_safe(paths)
    assert len(records) == 2
    kept = [record for record in records if record["token"] == "kept-token"]
    assert len(kept) == 1
    assert kept[0]["id"] == "acc_keep"
    current = [record for record in records if record["token"] == token]
    assert len(current) == 1
    assert current[0]["id"].startswith("acc_")
    assert any("dropped 3" in message for message in caplog.messages)
    assert token not in caplog.text

    backups = list(session.glob("tokens.json.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == json.dumps(original)


def test_export_qwen_keeps_64_char_account_id(tmp_path):
    paths = _paths(tmp_path)
    session = paths.qwen_repo / "session"
    account_id = "a" * 64
    token = "qwen-secret-token"
    _write_qwen_tokens(paths, [{"id": account_id, "token": token, "resetAt": None}])
    store = TokenStore(paths.store)
    store.upsert("qwen", {"token": token})

    files = export_provider(store, paths, "qwen")

    assert files
    records = _assert_qwen_records_safe(paths)
    assert len(records) == 1
    assert records[0]["id"] == account_id
    assert records[0]["token"] == token
    account_dir = session / "accounts" / account_id
    assert (account_dir / "token.txt").read_text(encoding="utf-8") == token
    assert not list(session.glob("tokens.json.bak-*"))


@pytest.mark.parametrize("kind", ("symlink", "junction"))
def test_export_qwen_refuses_symlinked_account_dir(tmp_path, kind):
    paths = _paths(tmp_path)
    token = "qwen-secret-token"
    session = paths.qwen_repo / "session"
    accounts = session / "accounts"
    accounts.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    make_dir_link_or_skip(accounts / "acc_safe", outside, kind)
    tokens_path = _write_qwen_tokens(paths, [{"id": "acc_safe", "token": token}])
    original = tokens_path.read_text(encoding="utf-8")
    store = TokenStore(paths.store)
    store.upsert("qwen", {"token": token, "cookies": [{"name": "c", "value": "v"}]})

    with pytest.raises(AuthStoreError) as excinfo:
        export_provider(store, paths, "qwen")

    assert token not in str(excinfo.value)
    assert not (outside / "token.txt").exists()
    assert not (outside / "cookies.json").exists()
    assert not (session / "auth_token.txt").exists()
    assert tokens_path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("kind", ("symlink", "junction"))
def test_export_qwen_refuses_symlinked_accounts_root(tmp_path, kind):
    paths = _paths(tmp_path)
    token = "qwen-secret-token"
    session = paths.qwen_repo / "session"
    session.mkdir(parents=True)
    outside = tmp_path / "outside-accounts"
    outside.mkdir()
    make_dir_link_or_skip(session / "accounts", outside, kind)
    _write_qwen_tokens(paths, [])
    store = TokenStore(paths.store)
    store.upsert("qwen", {"token": token})

    with pytest.raises(AuthStoreError, match="symlink or junction") as excinfo:
        export_provider(store, paths, "qwen")

    assert token not in str(excinfo.value)
    assert list(outside.iterdir()) == []
    assert not (session / "auth_token.txt").exists()


@pytest.mark.parametrize("kind", ("symlink", "junction"))
def test_export_qwen_refuses_symlinked_session(tmp_path, kind):
    paths = _paths(tmp_path)
    token = "qwen-secret-token"
    qwen_repo = paths.qwen_repo
    qwen_repo.mkdir(parents=True)
    outside = tmp_path / "outside-session"
    outside.mkdir()
    malformed = "{not-json"
    tokens_path = outside / "tokens.json"
    tokens_path.write_text(malformed, encoding="utf-8")
    make_dir_link_or_skip(qwen_repo / "session", outside, kind)
    store = TokenStore(paths.store)
    store.upsert(
        "qwen",
        {"token": token, "cookies": [{"name": "qwen-cookie", "value": "yes"}]},
    )

    with pytest.raises(AuthStoreError, match="symlink or junction") as excinfo:
        export_provider(store, paths, "qwen")

    assert token not in str(excinfo.value)
    for name in ("accounts", "token.txt", "cookies.json", "auth_token.txt"):
        assert not (outside / name).exists()
    assert not list(outside.glob("tokens.json.bak-*"))
    assert tokens_path.read_text(encoding="utf-8") == malformed
    assert [entry.name for entry in outside.iterdir()] == ["tokens.json"]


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
