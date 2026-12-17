from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from freeproxy import status, up
from freeproxy.auth.yandex_state import yandex_auth_state
from tests.test_doctor import TEST_CA_PEM

from ._platform import requires_posix

KEY = "client-key-0123456789abcdef"
ADMIN = "admin-key-0123456789abcdefgh"
GIGA_SECRET = "fake-giga-auth-secret-value"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("FP_", "GIGA_", "YANDEX_")):
            monkeypatch.delenv(name, raising=False)


def _write_env(root: Path, values: dict[str, str]) -> Path:
    path = root / ".env"
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    path.chmod(0o600)
    return path


def _write_providers(
    root: Path,
    *,
    enabled: bool = True,
    egress_proxy: bool = False,
    egress_browser: bool = False,
    egress_allow_hosts: list[str] | None = None,
    egress_region: str | None = None,
) -> Path:
    config = {
        "version": 1,
        "providers": [
            {
                "id": "deepseek",
                "name": "DeepSeek native",
                "base_url": "http://deepseek.native",
                "auth_mode": "none",
                "auth_required": False,
                "native": "deepseek",
                "prefix": "deepseek",
                "enabled": enabled,
                "models": ["deepseek-chat"],
                "default_model": "deepseek-chat",
                "egress_proxy": egress_proxy,
                "egress_browser": False,
                "egress_allow_hosts": egress_allow_hosts,
                "egress_region": egress_region,
            },
            {
                "id": "qwen",
                "name": "Qwen native",
                "base_url": "http://qwen.native",
                "auth_mode": "none",
                "auth_required": False,
                "native": "qwen",
                "prefix": "qwen",
                "enabled": enabled,
                "models": ["qwen3-max", "qwen3-plus"],
                "default_model": "qwen3-max",
                "egress_proxy": egress_proxy,
                "egress_browser": egress_browser,
            },
        ],
        "aliases": {"auto": ["deepseek/deepseek-chat", "qwen/qwen3-max"]},
    }
    path = root / "config" / "providers.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def _write_store(
    root: Path,
    *,
    entries: dict[str, dict[str, object]] | None = None,
) -> Path:
    if entries is None:
        entries = {
            "deepseek": {
                "token": "t" * 48,
                "updated_at": "2026-01-01T00:00:00Z",
                "cookies": [{"name": "session", "value": "cookie-secret-value"}],
            }
        }
    path = root / "secrets" / "tokens.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": 1, "providers": entries}),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def _setup(
    root: Path,
    *,
    api_keys: str = KEY,
    admin_key: str = ADMIN,
    store: bool = True,
    providers: bool = True,
    extra: dict[str, str] | None = None,
) -> Path:
    providers_path = _write_providers(root) if providers else root / "config" / "providers.json"
    if store:
        _write_store(root)
    values = {
        "FP_API_KEYS": api_keys,
        "FP_ADMIN_API_KEY": admin_key,
        "FP_PROVIDERS_FILE": str(providers_path),
        "FP_AUTH_STORE_PATH": str(root / "secrets" / "tokens.json"),
        "FP_HOST": "127.0.0.1",
        "FP_PORT": "18080",
    }
    if extra:
        values.update(extra)
    return _write_env(root, values)


def _client_for(handler) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(handler),
        timeout=1.0,
        follow_redirects=False,
        trust_env=False,
    )


def _admin_provider_payload() -> dict[str, object]:
    return {
        "providers": [
            {
                "id": "deepseek",
                "prefix": "deepseek",
                "enabled": True,
                "models": ["deepseek-chat", "deepseek-reasoner"],
                "health": {
                    "ok": True,
                    "status_code": 200,
                    "latency_ms": 3,
                    "detail": "upstream-secret-detail",
                },
                "breaker": {
                    "open": False,
                    "last_status": 200,
                    "last_error": "secret-last-error",
                },
                "rpm": {"limit": 20, "used": 3, "remaining": 17},
                "daily": {"limit": 0, "used": 0, "remaining": None},
                "concurrency": {"limit": 2, "active": 0},
            }
        ]
    }


def test_gateway_up_with_admin_key_uses_admin_providers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "version": "9.9.9",
                    "uptime_seconds": 125,
                    "providers": 2,
                },
            )
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready", "providers": {}})
        if request.url.path == "/admin/providers":
            assert request.headers["x-admin-key"] == ADMIN
            return httpx.Response(200, json=_admin_provider_payload())
        raise AssertionError(f"unexpected path {request.url.path}")

    monkeypatch.setattr(status, "_new_client", lambda: _client_for(handler))
    data = status.collect(cwd=tmp_path)

    gateway = data["gateway"]
    assert gateway["url"] == "http://127.0.0.1:18080"
    assert gateway["up"] is True
    assert gateway["status"] == "ok"
    assert gateway["version"] == "9.9.9"
    assert gateway["uptime_seconds"] == 125
    assert gateway["provider_count"] == 2
    assert gateway["ready"] is True
    assert gateway["source"] == "admin"
    deepseek = next(item for item in data["providers"] if item["id"] == "deepseek")
    assert deepseek["health"]["ok"] is True
    assert deepseek["breaker"]["last_status"] == 200
    assert deepseek["rpm"] == {"limit": 20, "used": 3, "remaining": 17}
    assert deepseek["model_count"] == 2
    rendered = json.dumps(data)
    assert "upstream-secret-detail" not in rendered
    assert "secret-last-error" not in rendered
    assert data["aliases"] == [
        {"name": "auto", "targets": ["deepseek/deepseek-chat", "qwen/qwen3-max"]}
    ]
    assert data["default_alias"] == "auto"
    assert data["config"]["error"] is None
    # JSON-safe: no dataclasses, secrets or response objects.
    json.dumps(data)


def test_strict_passes_when_gateway_is_ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready", "providers": {}})
        if request.url.path == "/admin/providers":
            return httpx.Response(200, json=_admin_provider_payload())
        raise AssertionError(f"unexpected path {request.url.path}")

    monkeypatch.setattr(status, "_new_client", lambda: _client_for(handler))

    assert status.main(["--strict", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["gateway"]["checked"] is True
    assert payload["gateway"]["up"] is True
    assert payload["gateway"]["ready"] is True


def test_admin_403_falls_back_to_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready"})
        if request.url.path == "/admin/providers":
            return httpx.Response(403, json={"error": {"code": "admin_authorization_error"}})
        if request.url.path == "/v1/models":
            assert request.headers["authorization"] == f"Bearer {KEY}"
            assert "x-admin-key" not in request.headers
            return httpx.Response(
                200,
                json={"object": "list", "data": [{"id": "auto"}, {"id": "coding"}]},
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    monkeypatch.setattr(status, "_new_client", lambda: _client_for(handler))
    data = status.collect(cwd=tmp_path)

    assert data["gateway"]["source"] == "models"
    assert data["gateway"]["model_count"] == 2
    assert "2 model(s)" in status.render(data)


def test_no_admin_key_falls_back_to_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path, admin_key="")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready"})
        if request.url.path == "/admin/providers":
            raise AssertionError("admin endpoint must not be called without a key")
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "auto"}]})
        raise AssertionError(f"unexpected path {request.url.path}")

    monkeypatch.setattr(status, "_new_client", lambda: _client_for(handler))
    data = status.collect(cwd=tmp_path)
    assert data["gateway"]["source"] == "models"
    assert data["gateway"]["model_count"] == 1


def test_host_port_invalid_fp_port_falls_back_for_display() -> None:
    assert status._host_port(None, {"FP_PORT": "abc"}) == ("127.0.0.1", 8080)
    assert status._host_port(None, {"FP_PORT": "70000"}) == ("127.0.0.1", 8080)


def test_gateway_down_keeps_local_data_and_strict_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(status, "_new_client", lambda: _client_for(handler))
    data = status.collect(cwd=tmp_path)
    assert data["gateway"]["up"] is False
    assert data["gateway"]["ready"] is False
    assert data["providers"]
    assert all(provider["enabled"] for provider in data["providers"])
    assert "DOWN" in status.render(data)

    assert status.main(["--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["gateway"]["up"] is False
    assert output["providers"]

    assert status.main(["--strict", "--json"]) == 1
    capsys.readouterr()


def test_no_network_makes_no_http_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    def fail() -> httpx.Client:
        raise AssertionError("--no-network must not create an HTTP client")

    monkeypatch.setattr(status, "_new_client", fail)
    assert status.main(["--no-network", "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["gateway"]["checked"] is False
    assert output["gateway"]["up"] is None
    assert output["gateway"]["ready"] is None
    assert output["providers"]


def test_no_network_skips_http_safety_check_for_non_loopback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path, extra={"FP_HOST": "192.0.2.10"})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        status,
        "_new_client",
        lambda: pytest.fail("--no-network must not create an HTTP client"),
    )

    assert status.main(["--no-network", "--json"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["gateway"]["url"] == "http://192.0.2.10:18080"
    assert payload["gateway"]["checked"] is False
    assert KEY not in captured.out + captured.err


def test_strict_fails_when_gateway_state_is_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    def fail() -> httpx.Client:
        raise AssertionError("--no-network must not create an HTTP client")

    monkeypatch.setattr(status, "_new_client", fail)
    assert status.main(["--no-network", "--strict", "--json"]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["gateway"]["checked"] is False
    assert output["providers"]
    assert all(provider["enabled"] for provider in output["providers"])


def test_bad_flag_with_json_prints_json(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        status.main(["--json", "--nope"])
    assert info.value.code == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "unrecognized arguments" in payload["error"]


def test_auth_store_and_gigachat_states_without_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)
    _write_store(tmp_path, entries={"deepseek": {"token": "d" * 40, "expires_at": 1}})
    monkeypatch.setenv("GIGA_AUTH_KEY", GIGA_SECRET)
    monkeypatch.setenv("GIGA_CA_BUNDLE", str(tmp_path / "missing-ca.pem"))

    data = status.collect(cwd=tmp_path, include_network=False)
    auth = data["auth"]
    assert auth["providers"]["deepseek"] == {
        "configured": True,
        "token_length": 40,
        "expired": True,
        "has_cookies": False,
    }
    assert auth["providers"]["qwen"]["configured"] is False
    assert auth["providers"]["glm"]["configured"] is False
    assert auth["gigachat"]["credentials"] == "SET"
    assert auth["gigachat"]["ca_bundle"] == "MISSING"
    assert auth["gigachat"]["ca_bundle_path"].endswith("missing-ca.pem")

    human = status.render(data)
    machine = json.dumps(data)
    for output in (human, machine):
        assert GIGA_SECRET not in output
        assert KEY not in output
        assert ADMIN not in output
        assert "cookie-secret-value" not in output


@pytest.mark.parametrize("expires_at", [1_700_000_000_000, 10**20, float("inf"), float("nan")])
def test_status_cli_tolerates_implausible_expiry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    expires_at: int | float,
) -> None:
    _setup(tmp_path)
    _write_store(tmp_path, entries={"deepseek": {"token": "d" * 40, "expires_at": expires_at}})
    monkeypatch.chdir(tmp_path)

    code = status.main(["--no-network", "--json"])

    captured = capsys.readouterr()
    assert "Traceback" not in captured.out + captured.err
    assert code == 0
    payload = json.loads(captured.out)
    provider = payload["auth"]["providers"]["deepseek"]
    assert provider["configured"] is True
    assert provider["expired"] is False
    assert payload["auth"]["error"] is None


def test_yandex_status_from_store_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path)
    key = "test-yandex-key"
    folder = "folder-1"
    _write_store(
        tmp_path,
        entries={"yandex": {"api_key": key, "folder_id": folder}},
    )

    store_data = status.collect(cwd=tmp_path, include_network=False)
    store_yandex = store_data["auth"]["providers"]["yandex"]
    assert store_yandex["configured"] is True
    assert store_yandex["has_api_key"] is True
    assert store_yandex["has_folder_id"] is True
    assert store_yandex["source"] == "store"

    monkeypatch.setenv("YANDEX_API_KEY", "env-yandex-key")
    monkeypatch.setenv("YANDEX_FOLDER_ID", "env-folder")
    env_data = status.collect(cwd=tmp_path, include_network=False)
    env_yandex = env_data["auth"]["providers"]["yandex"]
    assert env_yandex["configured"] is True
    assert env_yandex["source"] == "env"

    for data in (store_data, env_data):
        human = status.render(data)
        machine = json.dumps(data)
        for output in (human, machine):
            assert "test-yandex-key" not in output
            assert "env-yandex-key" not in output
            assert "folder-1" not in output
            assert "env-folder" not in output
    rendered = status.render(env_data)
    assert "yandex" in rendered
    assert "api_key=yes" in rendered
    assert "folder=yes" in rendered
    assert "source=env" in rendered


def test_yandex_auth_state_source_priority() -> None:
    store = yandex_auth_state(
        store_api_key="store-key",
        store_folder_id="store-folder",
    )
    assert store["configured"] is True
    assert store["source"] == "store"

    env = yandex_auth_state(
        env_api_key="env-key",
        env_folder_id="env-folder",
        config_api_key="config-key",
        config_folder_id="config-folder",
        store_api_key="store-key",
        store_folder_id="store-folder",
    )
    assert env["configured"] is True
    assert env["source"] == "env"

    config = yandex_auth_state(
        config_api_key="config-key",
        config_folder_id="config-folder",
    )
    assert config["configured"] is True
    assert config["source"] == "config"

    partial = yandex_auth_state(store_api_key="store-key")
    assert partial["configured"] is False
    assert partial["has_api_key"] is True
    assert partial["has_folder_id"] is False

    placeholder = yandex_auth_state(
        env_api_key="replace-with-a-yandex-key",
        env_folder_id="folder-1",
    )
    assert placeholder["configured"] is False
    assert placeholder["has_api_key"] is False


def test_gigachat_fp_aliases_are_recognized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)
    ca_path = tmp_path / "giga-ca.pem"
    ca_path.write_text(TEST_CA_PEM, encoding="utf-8")
    monkeypatch.setenv("FP_GIGA_AUTH_KEY", GIGA_SECRET)
    monkeypatch.setenv("FP_GIGA_CA_BUNDLE", str(ca_path))

    data = status.collect(cwd=tmp_path, include_network=False)
    auth = data["auth"]

    assert auth["gigachat"] == {
        "credentials": "SET",
        "ca_bundle": "OK",
        "ca_bundle_path": str(ca_path),
    }
    assert GIGA_SECRET not in json.dumps(data)


def test_gigachat_blank_process_canonical_does_not_use_fp_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)
    ca_path = tmp_path / "giga-ca.pem"
    ca_path.write_text(TEST_CA_PEM, encoding="utf-8")
    # A blank process-environment value is an explicit empty value and wins
    # over the alias (and over .env); it must not silently re-enable GigaChat.
    env = dict(os.environ)
    env.update(
        {
            "GIGA_AUTH_KEY": "",
            "GIGA_CA_BUNDLE": "",
            "FP_GIGA_AUTH_KEY": GIGA_SECRET,
            "FP_GIGA_CA_BUNDLE": str(ca_path),
        }
    )
    monkeypatch.setattr(os, "environ", env)

    gigachat = status.collect(cwd=tmp_path, include_network=False)["auth"]["gigachat"]

    assert gigachat == {
        "credentials": "MISSING",
        "ca_bundle": "MISSING",
        "ca_bundle_path": None,
    }


def test_gigachat_all_blank_names_are_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)
    env = dict(os.environ)
    env.update(
        {
            "GIGA_AUTH_KEY": "",
            "GIGA_CA_BUNDLE": "",
            "FP_GIGA_AUTH_KEY": "",
            "FP_GIGA_CA_BUNDLE": "",
        }
    )
    monkeypatch.setattr(os, "environ", env)

    gigachat = status.collect(cwd=tmp_path, include_network=False)["auth"]["gigachat"]

    assert gigachat == {
        "credentials": "MISSING",
        "ca_bundle": "MISSING",
        "ca_bundle_path": None,
    }


def test_env_example_empty_canonical_with_fp_alias_end_to_end(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    template = (root / ".env.example").read_text(encoding="utf-8")
    assert "GIGA_AUTH_KEY=\n" in template
    assert "GIGA_CA_BUNDLE=\n" in template
    ca_path = tmp_path / "giga-ca.pem"
    ca_path.write_text(TEST_CA_PEM, encoding="utf-8")
    _write_providers(tmp_path)
    (tmp_path / ".env").write_text(
        template.replace("FP_API_KEYS=\n", f"FP_API_KEYS={KEY}\n", 1)
        + f"FP_GIGA_AUTH_KEY={GIGA_SECRET}\nFP_GIGA_CA_BUNDLE={ca_path}\n",
        encoding="utf-8",
    )

    gigachat = status.collect(cwd=tmp_path, include_network=False)["auth"]["gigachat"]
    assert gigachat["credentials"] == "SET"
    assert gigachat["ca_bundle"] == "OK"

    env_file_values = up._read_dotenv(tmp_path / ".env")
    assert up.ca_needed({}, env_file_values) is False


def test_gigachat_fp_client_pair_alias_is_recognized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)
    monkeypatch.setenv("FP_GIGA_CLIENT_ID", "client-id")
    assert (
        status.collect(cwd=tmp_path, include_network=False)["auth"]["gigachat"]["credentials"]
        == "INCOMPLETE"
    )

    monkeypatch.setenv("FP_GIGA_CLIENT_SECRET", "client-secret")
    assert (
        status.collect(cwd=tmp_path, include_network=False)["auth"]["gigachat"]["credentials"]
        == "SET"
    )


def test_gigachat_canonical_name_wins_over_fp_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)
    valid = tmp_path / "valid-ca.pem"
    valid.write_text(TEST_CA_PEM, encoding="utf-8")
    monkeypatch.setenv("FP_GIGA_AUTH_KEY", GIGA_SECRET)
    monkeypatch.setenv("GIGA_CA_BUNDLE", str(tmp_path / "missing-ca.pem"))
    monkeypatch.setenv("FP_GIGA_CA_BUNDLE", str(valid))

    gigachat = status.collect(cwd=tmp_path, include_network=False)["auth"]["gigachat"]

    assert gigachat["credentials"] == "SET"
    assert gigachat["ca_bundle"] == "MISSING"
    assert gigachat["ca_bundle_path"].endswith("missing-ca.pem")


def test_auth_store_missing_is_graceful(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path, store=False)
    data = status.collect(cwd=tmp_path, include_network=False)
    assert data["auth"]["providers"]["deepseek"]["configured"] is False
    assert data["auth"]["error"] is None
    assert "GIGA" not in json.dumps(data["auth"])


def test_client_limits_come_from_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_CLIENT_RPM": "7",
            "FP_CLIENT_DAILY_REQUESTS": "70",
            "FP_ANONYMOUS_DAILY_REQUESTS": "11",
            "FP_CLIENT_MAX_CONCURRENCY": "3",
            "FP_GLOBAL_RPM": "17",
            "FP_GLOBAL_MAX_CONCURRENCY": "9",
        },
    )
    data = status.collect(cwd=tmp_path, include_network=False)
    assert data["limits"] == {
        "client_rpm": 7,
        "client_daily_requests": 70,
        "anonymous_daily_requests": 11,
        "client_max_concurrency": 3,
        "global_rpm": 17,
        "global_max_concurrency": 9,
    }


def test_status_fallback_helpers_read_lowercase_dotenv(tmp_path: Path) -> None:
    providers_path = _write_providers(tmp_path)
    _write_env(
        tmp_path,
        {
            "fp_host": "localhost",
            "fp_port": "19090",
            "fp_client_rpm": "5",
            "fp_admin_api_key": ADMIN,
            "fp_api_keys": KEY,
            "fp_providers_file": str(providers_path),
            "fp_default_alias": "auto",
        },
    )
    raw, _error = status._read_env(tmp_path)

    assert status._host_port(None, raw) == ("localhost", 19090)
    assert status._limit(raw, "client_rpm") == 5
    assert status._admin_key(None, raw) == ADMIN
    assert status._client_key(None, raw) == KEY
    config, providers_file, default_alias, config_error = status._local_config(tmp_path, None, raw)
    assert config_error is None
    assert config is not None
    assert providers_file == providers_path
    assert default_alias == "auto"


def test_collect_fallback_reads_lowercase_dotenv_when_settings_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    providers_path = _write_providers(tmp_path)
    _write_env(
        tmp_path,
        {
            "fp_host": "localhost",
            "fp_port": "19090",
            "fp_api_keys": KEY,
            "fp_providers_file": str(providers_path),
            "fp_default_alias": "auto",
            "fp_global_rpm": "17",
        },
    )
    monkeypatch.setattr(status, "_load_settings", lambda env_file: (None, "invalid settings"))

    data = status.collect(cwd=tmp_path, include_network=False)

    assert data["gateway"]["url"] == "http://localhost:19090"
    assert data["settings"]["error"] == "invalid settings"
    assert data["default_alias"] == "auto"
    assert data["config"]["providers_file"] == str(providers_path)
    assert data["limits"]["global_rpm"] == 17


def test_invalid_json_is_graceful(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, text="not-json")
        if request.url.path == "/readyz":
            return httpx.Response(200, text="still-not-json")
        if request.url.path == "/admin/providers":
            return httpx.Response(200, text="broken admin json")
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"object": "list", "data": [{"id": "auto"}]})
        raise AssertionError(f"unexpected path {request.url.path}")

    monkeypatch.setattr(status, "_new_client", lambda: _client_for(handler))
    data = status.collect(cwd=tmp_path)
    assert data["gateway"]["up"] is True
    assert data["gateway"]["status"] == "ok"
    assert data["gateway"]["source"] == "models"
    assert "FreeProxyAPI status" in status.render(data)


def test_base_url_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "override.test"
        assert request.url.port == 1234
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready"})
        if request.url.path == "/admin/providers":
            return httpx.Response(200, json={"providers": []})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": []})
        raise AssertionError(f"unexpected path {request.url.path}")

    monkeypatch.setattr(status, "_new_client", lambda: _client_for(handler))
    assert (
        status.main(
            [
                "--base-url",
                "http://override.test:1234",
                "--allow-insecure-http",
                "--json",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    output = json.loads(captured.out)
    assert output["gateway"]["url"] == "http://override.test:1234"
    assert "warning:" in captured.err
    assert KEY not in captured.err
    assert ADMIN not in captured.err


def test_strict_fails_when_no_provider_is_enabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    _write_providers(tmp_path, enabled=False)
    monkeypatch.chdir(tmp_path)
    assert status.main(["--no-network", "--strict", "--json"]) == 1
    output = json.loads(capsys.readouterr().out)
    assert all(not provider["enabled"] for provider in output["providers"])


def test_non_utf8_providers_config_is_graceful(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    (tmp_path / "config" / "providers.json").write_bytes(b'{"version": 1, "providers": [\xff]}')
    monkeypatch.chdir(tmp_path)

    assert status.main(["--no-network", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["config"]["error"]
    assert "UTF-8" in data["config"]["error"]
    assert data["providers"] == []

    human = status.render(status.collect(cwd=tmp_path, include_network=False))
    assert "ERROR" in human
    assert "config" in human.lower()
    assert "UTF-8" in human


@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: 1)() == 0,
    reason="root can read files with mode 000",
)
@requires_posix
def test_unreadable_env_file_is_graceful(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env_path = _setup(tmp_path)
    env_path.chmod(0o000)
    monkeypatch.chdir(tmp_path)

    assert status.main(["--no-network", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["settings"]["error"]
    assert "Permission denied" in data["settings"]["error"]

    human = status.render(status.collect(cwd=tmp_path, include_network=False))
    assert "ERROR" in human
    assert "Settings" in human


def test_base_url_userinfo_is_rejected_without_echo(
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret_user = "statususer-secret"
    secret_pass = "statuspass-secret"

    with pytest.raises(SystemExit) as excinfo:
        status.main(["--base-url", f"http://{secret_user}:{secret_pass}@127.0.0.1:18080", "--json"])

    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert secret_user not in output
    assert secret_pass not in output
    assert "credentials" in output


@pytest.mark.parametrize(
    "value",
    [
        "http://host.example/path",
        "http://host.example:not-a-port",
        "ftp://host.example",
        "http://host.example?query=1",
        "http://host.example#fragment",
    ],
)
def test_base_url_rejects_non_bare_targets(value: str) -> None:
    with pytest.raises(ValueError):
        status._normalise_base_url(value)


def test_strict_fails_when_readyz_is_not_ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(
                503,
                json={"status": "degraded", "providers": {"qwen": {"ok": False}}},
            )
        if request.url.path == "/admin/providers":
            return httpx.Response(403, json={"error": {"code": "admin_authorization_error"}})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "auto"}]})
        raise AssertionError(f"unexpected path {request.url.path}")

    monkeypatch.setattr(status, "_new_client", lambda: _client_for(handler))

    assert status.main(["--strict", "--json"]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["gateway"]["up"] is True
    assert output["gateway"]["ready"] is False
    assert "qwen" in output["gateway"]["ready_reason"]

    assert status.main(["--json"]) == 0
    capsys.readouterr()


def test_admin_source_reason_distinguishes_missing_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, admin_key="")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready"})
        if request.url.path == "/admin/providers":
            raise AssertionError("admin endpoint must not be called without a key")
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "auto"}]})
        raise AssertionError(f"unexpected path {request.url.path}")

    monkeypatch.setattr(status, "_new_client", lambda: _client_for(handler))
    data = status.collect(cwd=tmp_path)

    assert data["gateway"]["source"] == "models"
    assert data["gateway"]["admin"]["configured"] is False
    human = status.render(data)
    assert "no admin key configured" in human


def test_admin_source_reason_distinguishes_http_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready"})
        if request.url.path == "/admin/providers":
            return httpx.Response(404)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "auto"}]})
        raise AssertionError(f"unexpected path {request.url.path}")

    monkeypatch.setattr(status, "_new_client", lambda: _client_for(handler))
    data = status.collect(cwd=tmp_path)

    assert data["gateway"]["source"] == "models"
    assert data["gateway"]["admin"]["status"] == 404
    assert data["gateway"]["admin"]["error"] == "HTTP 404"
    assert "HTTP 404" in status.render(data)


def test_admin_source_reason_distinguishes_invalid_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready"})
        if request.url.path == "/admin/providers":
            return httpx.Response(200, text="not-json")
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "auto"}]})
        raise AssertionError(f"unexpected path {request.url.path}")

    monkeypatch.setattr(status, "_new_client", lambda: _client_for(handler))
    data = status.collect(cwd=tmp_path)

    assert data["gateway"]["source"] == "models"
    assert data["gateway"]["admin"]["accepted"] is True
    assert data["gateway"]["admin"]["error"] == "invalid payload"
    assert "invalid payload" in status.render(data)


def test_empty_admin_provider_list_is_still_admin_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready"})
        if request.url.path == "/admin/providers":
            return httpx.Response(200, json={"providers": []})
        if request.url.path == "/v1/models":
            raise AssertionError("accepted admin response must not fall back to /v1/models")
        raise AssertionError(f"unexpected path {request.url.path}")

    monkeypatch.setattr(status, "_new_client", lambda: _client_for(handler))
    data = status.collect(cwd=tmp_path)

    assert data["gateway"]["source"] == "admin"
    assert data["gateway"]["admin"]["accepted"] is True
    assert data["gateway"]["admin"]["provider_count"] == 0
    assert "no providers reported" in status.render(data)


def test_egress_proxy_defaults_to_off(tmp_path: Path) -> None:
    _setup(tmp_path)

    data = status.collect(cwd=tmp_path, include_network=False)

    assert data["egress_proxy"] == {
        "mode": "off",
        "configured": 0,
        "providers": [],
        "provider_policies": [],
        "regions": {},
        "error": None,
    }
    human = status.render(data)
    assert "Egress proxy" in human
    assert "Mode       off" in human
    assert "Configured 0" in human
    assert "Providers  none" in human


def test_egress_proxy_reports_mode_count_and_opt_in(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": (
                "http://proxy-user:proxy-pass@proxy-one.example:8080,http://proxy-two.example:8081"
            ),
        },
    )
    _write_providers(tmp_path, egress_proxy=True, egress_browser=True)

    data = status.collect(cwd=tmp_path, include_network=False)

    assert data["egress_proxy"] == {
        "mode": "egress",
        "configured": 2,
        "providers": ["deepseek", "qwen"],
        "provider_policies": [
            {
                "id": "deepseek",
                "allow_hosts": None,
                "region": None,
                "browser": False,
                "auth": "direct",
            },
            {
                "id": "qwen",
                "allow_hosts": None,
                "region": None,
                "browser": True,
                "auth": "direct",
            },
        ],
        "regions": {},
        "error": None,
    }
    human = status.render(data)
    machine = json.dumps(data)
    for output in (human, machine):
        assert "proxy-user" not in output
        assert "proxy-pass" not in output
        assert "proxy-one.example" not in output
        assert "proxy-two.example" not in output
    assert "Egress proxy" in human
    assert "deepseek, qwen" in human


def test_egress_provider_policies_mark_auth_direct_without_secrets(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy-user:proxy-pass@proxy-one.example:8080",
        },
    )
    _write_providers(tmp_path, egress_proxy=True, egress_browser=True)

    data = status.collect(cwd=tmp_path, include_network=False)
    policies = data["egress_proxy"]["provider_policies"]

    assert policies
    assert all(policy["auth"] == "direct" for policy in policies)
    assert all(
        set(policy) == {"id", "allow_hosts", "region", "browser", "auth"} for policy in policies
    )
    human = status.render(data)
    machine = json.dumps(data)
    for output in (human, machine):
        assert "proxy-user" not in output
        assert "proxy-pass" not in output
        assert "proxy-one.example" not in output
    assert "auth direct" in human


def test_egress_proxy_reports_destination_allowlist(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )
    _write_providers(
        tmp_path,
        egress_proxy=True,
        egress_allow_hosts=["Chat.DeepSeek.com.", "*.deepseek.com"],
    )

    data = status.collect(cwd=tmp_path, include_network=False)

    assert data["egress_proxy"]["provider_policies"] == [
        {
            "id": "deepseek",
            "allow_hosts": ["chat.deepseek.com", "*.deepseek.com"],
            "region": None,
            "browser": False,
            "auth": "direct",
        },
        {
            "id": "qwen",
            "allow_hosts": None,
            "region": None,
            "browser": False,
            "auth": "direct",
        },
    ]
    human = status.render(data)
    assert "chat.deepseek.com" in human
    assert "*.deepseek.com" in human


def test_egress_proxy_reports_regions_and_provider_region(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
            "FP_PROXY_REGIONS": '{"http://proxy.example:8080": "EU"}',
        },
    )
    _write_providers(tmp_path, egress_proxy=True, egress_region="eu")

    data = status.collect(cwd=tmp_path, include_network=False)

    assert data["egress_proxy"]["regions"] == {"http://proxy.example:8080": "eu"}
    assert data["egress_proxy"]["provider_policies"] == [
        {
            "id": "deepseek",
            "allow_hosts": None,
            "region": "eu",
            "browser": False,
            "auth": "direct",
        },
        {
            "id": "qwen",
            "allow_hosts": None,
            "region": None,
            "browser": False,
            "auth": "direct",
        },
    ]
    human = status.render(data)
    assert "http://proxy.example:8080 -> eu" in human
    assert "region eu" in human
    assert "proxy-pass" not in human


def test_egress_proxy_invalid_url_reports_error_without_secrets(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy-user:proxy-pass@proxy.example:8080/path",
        },
    )

    data = status.collect(cwd=tmp_path, include_network=False)
    egress = data["egress_proxy"]

    assert egress["mode"] == "egress"
    assert egress["configured"] == 0
    assert egress["error"]
    assert "proxy entry 1" in egress["error"]
    for output in (json.dumps(data), status.render(data)):
        assert "proxy-user" not in output
        assert "proxy-pass" not in output
        assert "proxy.example" not in output


def test_egress_proxy_private_url_reports_policy_error_when_enabled(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://127.0.0.1:3128",
        },
    )
    _write_providers(tmp_path, egress_proxy=True)

    data = status.collect(cwd=tmp_path, include_network=False)
    egress = data["egress_proxy"]

    assert egress["mode"] == "egress"
    assert egress["configured"] == 1
    assert egress["error"]
    assert "private or local" in egress["error"]
    assert "127.0.0.1:3128" not in json.dumps(data)
    assert "127.0.0.1:3128" not in status.render(data)


def test_egress_proxy_private_url_is_not_error_when_mode_off(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "off",
            "FP_PROXY_URLS": "http://127.0.0.1:3128",
        },
    )
    _write_providers(tmp_path, egress_proxy=True)

    data = status.collect(cwd=tmp_path, include_network=False)
    egress = data["egress_proxy"]

    assert egress["mode"] == "off"
    assert egress["configured"] == 1
    assert egress["error"] is None


def test_egress_proxy_private_url_is_allowed_when_opted_in(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://127.0.0.1:3128",
            "FP_PROXY_ALLOW_PRIVATE": "true",
        },
    )
    _write_providers(tmp_path, egress_proxy=True)

    data = status.collect(cwd=tmp_path, include_network=False)
    egress = data["egress_proxy"]

    assert egress["mode"] == "egress"
    assert egress["configured"] == 1
    assert egress["error"] is None


def test_egress_raw_fallback_env_keys_are_case_insensitive() -> None:
    payload = status._egress_payload(
        None,
        None,
        {
            "fp_proxy_mode": "egress",
            "fp_proxy_urls": "http://127.0.0.1:3128",
            "fp_proxy_allow_private": "true",
        },
    )

    assert payload["mode"] == "egress"
    assert payload["configured"] == 1
    assert payload["error"] is None


def test_egress_raw_fallback_private_flag_still_defaults_to_false() -> None:
    payload = status._egress_payload(
        None,
        None,
        {
            "fp_proxy_mode": "egress",
            "fp_proxy_urls": "http://127.0.0.1:3128",
        },
    )

    assert payload["configured"] == 1
    assert payload["error"] is not None
    assert "private or local" in payload["error"]


def test_egress_raw_fallback_parses_proxy_regions() -> None:
    payload = status._egress_payload(
        None,
        None,
        {
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
            "FP_PROXY_REGIONS": '{"http://proxy.example:8080": "EU"}',
        },
    )

    assert payload["regions"] == {"http://proxy.example:8080": "eu"}
    assert payload["error"] is None
