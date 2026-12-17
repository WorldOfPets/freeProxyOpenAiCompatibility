from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from freeproxy import models

KEY = "client-key-0123456789abcdef"
UPSTREAM_SECRET = "fake-upstream-secret-value-123"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("FP_", "GIGA_", "UPSTREAM_")):
            monkeypatch.delenv(name, raising=False)


def _write_env(root: Path, providers_path: Path, *, host: str = "127.0.0.1") -> Path:
    values = {
        "FP_API_KEYS": KEY,
        "FP_HOST": host,
        "FP_PORT": "18080",
        "FP_PROVIDERS_FILE": str(providers_path),
        "UPSTREAM_KEY": UPSTREAM_SECRET,
    }
    path = root / ".env"
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    path.chmod(0o600)
    return path


def _write_config(root: Path, *, enabled: bool = True) -> Path:
    config = {
        "version": 1,
        "providers": [
            {
                "id": "giga",
                "name": "GigaChat",
                "base_url": "http://giga.local",
                "auth_mode": "none",
                "auth_required": False,
                "enabled": enabled,
                "models": ["GigaChat-Pro", "GigaChat-Max"],
                "default_model": "GigaChat-Pro",
            },
            {
                "id": "glm",
                "name": "GLM",
                "base_url": "http://glm.local",
                "allow_insecure_http": True,
                "auth_mode": "bearer",
                "api_key": "${UPSTREAM_KEY}",
                "models": ["glm-4.7"],
                "default_model": "glm-4.7",
            },
        ],
        "aliases": {"auto": ["giga/GigaChat-Pro", "glm/glm-4.7"]},
    }
    path = root / "config" / "providers.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def _setup(root: Path, *, enabled: bool = True) -> None:
    providers = _write_config(root, enabled=enabled)
    _write_env(root, providers)


def _client_for(handler) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(handler),
        timeout=1.0,
        follow_redirects=False,
        trust_env=False,
    )


def test_local_aliases_and_providers_rendered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    assert models.main(["--no-network"]) == 0
    output = capsys.readouterr().out

    assert "Alias'ы" in output
    assert "auto: giga/GigaChat-Pro -> glm/glm-4.7" in output
    assert "Модели по провайдерам" in output
    assert "giga  prefix=giga  enabled=да  моделей: 2" in output
    assert "GigaChat-Max" in output
    assert "glm  prefix=glm  enabled=да  моделей: 1" in output
    assert "default: auto" in output
    assert "Рекламируется шлюзом: не проверялось (--no-network)" in output
    assert KEY not in output
    assert UPSTREAM_SECRET not in output


def test_provider_filter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    assert models.main(["--no-network", "--provider", "giga"]) == 0
    output = capsys.readouterr().out
    assert "giga  prefix=giga" in output
    assert "GigaChat-Max" in output
    assert "prefix=glm" not in output
    assert "Моделей в конфиге: 2" in output


def test_aliases_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    assert models.main(["--no-network", "--aliases"]) == 0
    output = capsys.readouterr().out
    assert "auto: giga/GigaChat-Pro -> glm/glm-4.7" in output
    assert "Alias'ов: 1, default: auto" in output
    assert "Модели по провайдерам" not in output
    assert "GigaChat-Max" not in output


def test_gateway_up_reports_advertised_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/models"
        assert request.headers["authorization"] == f"Bearer {KEY}"
        assert "x-api-key" not in request.headers
        return httpx.Response(
            200,
            json={"object": "list", "data": [{"id": "auto"}, {"id": "glm/glm-4.7"}]},
        )

    monkeypatch.setattr(models, "_new_client", lambda: _client_for(handler))

    assert models.main(["--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["source"] == "gateway"
    assert payload["advertised"] == ["auto", "glm/glm-4.7"]
    assert "note" not in payload
    assert payload["default_alias"] == "auto"
    assert payload["aliases"] == {"auto": ["giga/GigaChat-Pro", "glm/glm-4.7"]}
    assert KEY not in json.dumps(payload)
    assert UPSTREAM_SECRET not in json.dumps(payload)

    assert models.main([]) == 0
    human = capsys.readouterr().out
    assert "Рекламируется шлюзом: 2" in human


def test_gateway_down_falls_back_to_local_with_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(models, "_new_client", lambda: _client_for(handler))

    assert models.main(["--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["source"] == "local"
    assert payload["advertised"] == []
    assert payload["providers"]

    assert models.main([]) == 0
    human = capsys.readouterr().out
    assert "Примечание: шлюз недоступен" in human
    assert "Рекламируется шлюзом: недоступно" in human


def test_gateway_http_error_falls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path)
    monkeypatch.setattr(
        models,
        "_new_client",
        lambda: _client_for(lambda request: httpx.Response(401, json={"error": "nope"})),
    )

    data = models.collect(cwd=tmp_path)
    assert data["source"] == "local"
    assert data["advertised"] == []
    assert "HTTP 401" in data["note"]


def test_no_network_makes_no_http_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    def fail() -> httpx.Client:
        raise AssertionError("--no-network must not create an HTTP client")

    monkeypatch.setattr(models, "_new_client", fail)
    assert models.main(["--no-network", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["source"] == "local"
    assert payload["advertised"] == []


def test_json_shape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path)
    monkeypatch.setattr(
        models,
        "_new_client",
        lambda: _client_for(lambda request: httpx.Response(200, json={"data": [{"id": "auto"}]})),
    )

    data = models.collect(cwd=tmp_path)
    assert set(data) == {
        "aliases",
        "providers",
        "advertised",
        "source",
        "default_alias",
        "note",
    }
    assert data["source"] == "gateway"
    assert set(data["providers"][0]) == {
        "id",
        "prefix",
        "enabled",
        "models",
        "default_model",
    }

    without_note = {key: value for key, value in data.items() if key != "note"}
    assert set(without_note) == {
        "aliases",
        "providers",
        "advertised",
        "source",
        "default_alias",
    }


def test_invalid_config_is_a_clear_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    (tmp_path / "config" / "providers.json").write_text("{not json", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert models.main(["--no-network"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "freeproxy-models: error: config:" in captured.err
    assert "Traceback" not in captured.err
    assert UPSTREAM_SECRET not in captured.err


def test_missing_settings_is_a_clear_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    assert models.main(["--no-network"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "freeproxy-models: error: settings:" in captured.err
    assert "Traceback" not in captured.err


def test_unknown_provider_is_a_usage_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    assert models.main(["--no-network", "--provider", "nope"]) == 2
    captured = capsys.readouterr()
    assert "unknown provider 'nope'" in captured.err
    assert "available: giga, glm" in captured.err


def test_bad_flag_exits_two() -> None:
    with pytest.raises(SystemExit) as info:
        models.main(["--nope"])
    assert info.value.code == 2


def test_bad_flag_with_json_prints_json(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        models.main(["--nope", "--json"])
    assert info.value.code == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "unrecognized arguments" in payload["error"]


def test_aliases_with_provider_is_usage_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit) as info:
        models.main(["--no-network", "--provider", "giga", "--aliases"])

    assert info.value.code == 2
    assert "mutually exclusive" in capsys.readouterr().err


def test_aliases_with_provider_json_is_usage_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit) as info:
        models.main(["--no-network", "--provider", "giga", "--aliases", "--json"])

    assert info.value.code == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "mutually exclusive" in payload["error"]


def test_aliases_with_json_is_ignored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    assert models.main(["--no-network", "--aliases", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["aliases"] == {"auto": ["giga/GigaChat-Pro", "glm/glm-4.7"]}


def test_json_after_double_dash_keeps_human_output(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as info:
        models.main(["--no-network", "--", "--json"])
    assert info.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "unrecognized arguments" in captured.err


def test_usage_error_with_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    assert models.main(["--no-network", "--provider", "nope", "--json"]) == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "unknown provider" in payload["error"]


def test_models_error_with_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    (tmp_path / "config" / "providers.json").write_text("{not json", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert models.main(["--no-network", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "config:" in payload["error"]


@pytest.mark.parametrize("as_json", [False, True])
def test_non_loopback_http_with_key_requires_flag_and_sends_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    as_json: bool,
) -> None:
    providers = _write_config(tmp_path)
    _write_env(tmp_path, providers, host="192.0.2.10")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        models,
        "_new_client",
        lambda: pytest.fail("unsafe target must not create an HTTP client"),
    )

    code = models.main(["--json"] if as_json else [])
    assert code == 2
    captured = capsys.readouterr()
    if as_json:
        assert captured.err == ""
        payload = json.loads(captured.out)
        assert payload["ok"] is False
        assert "allow-insecure-http" in payload["error"]
    else:
        assert "allow-insecure-http" in captured.err
    assert KEY not in captured.out + captured.err
    assert UPSTREAM_SECRET not in captured.out + captured.err


def test_non_loopback_http_with_flag_warns_and_requests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    providers = _write_config(tmp_path)
    _write_env(tmp_path, providers, host="192.0.2.10")
    monkeypatch.chdir(tmp_path)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        assert request.headers["authorization"] == f"Bearer {KEY}"
        return httpx.Response(200, json={"data": [{"id": "auto"}]})

    monkeypatch.setattr(models, "_new_client", lambda: _client_for(handler))

    assert models.main(["--allow-insecure-http", "--json"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["source"] == "gateway"
    assert payload["advertised"] == ["auto"]
    assert seen == ["/v1/models"]
    assert "warning:" in captured.err
    assert "plaintext HTTP" in captured.err
    assert KEY not in captured.out + captured.err
    assert UPSTREAM_SECRET not in captured.out + captured.err


def test_loopback_http_warns_and_requests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={"data": [{"id": "auto"}]})

    monkeypatch.setattr(models, "_new_client", lambda: _client_for(handler))

    assert models.main(["--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["source"] == "gateway"
    assert seen == ["/v1/models"]
    assert "warning:" in captured.err
    assert "plaintext HTTP" in captured.err
    assert KEY not in captured.out + captured.err
    assert UPSTREAM_SECRET not in captured.out + captured.err


def test_no_network_skips_http_safety_check_for_non_loopback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    providers = _write_config(tmp_path)
    _write_env(tmp_path, providers, host="192.0.2.10")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        models,
        "_new_client",
        lambda: pytest.fail("--no-network must not create an HTTP client"),
    )

    assert models.main(["--no-network", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["source"] == "local"
    assert captured.err == ""
