from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from freeproxy import opencode, opencode_plugin
from freeproxy.opencode import KEY_ENV_NAME, main, normalise_base_url
from freeproxy.opencode_plugin import PLUGIN_MAX_BYTES, PLUGIN_SOURCE, ensure_plugin

from ._platform import make_dir_link_or_skip

KEY = "client-key-0123456789abcdef"
EXAMPLE_TEXT = '{\n  // example config\n  "model": "freeproxy/auto"\n}\n'
EXISTING_CONFIG = '{\n  "model": "custom/model"\n}\n'
REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in list(os.environ):
        if name.startswith("FP_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(KEY_ENV_NAME, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setattr(opencode, "_SYSTEM_CONFIG_PATHS", ())


def _client_for(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(handler),
        timeout=3.0,
        follow_redirects=False,
        trust_env=False,
    )


def _gateway_handler(
    *,
    health_status: int = 200,
    models_status: int = 200,
    expected_key: str = KEY,
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(health_status, json={"status": "ok"})
        if request.url.path == "/v1/models":
            assert request.headers.get("Authorization") == f"Bearer {expected_key}"
            return httpx.Response(models_status, json={"data": []})
        return httpx.Response(404)

    return handler


def _down_handler(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused")


def _example(tmp_path: Path) -> Path:
    path = tmp_path / "checkout" / "examples" / "opencode.jsonc"
    path.parent.mkdir(parents=True)
    path.write_text(EXAMPLE_TEXT, encoding="utf-8")
    return path


def _config_with_base_url(base_url: str, *, provider_id: str = "freeproxy") -> str:
    return (
        "{\n"
        "  // project config\n"
        '  "providers": {\n'
        f'    "{provider_id}": {{\n'
        '      "env": ["FREEPROXY_API_KEY"],\n'
        f'      "settings": {{"baseURL": {json.dumps(base_url)}}}\n'
        "    }\n"
        "  }\n"
        "}\n"
    )


def _write_xdg_config(tmp_path: Path, relative: str, payload: str) -> Path:
    path = tmp_path / "xdg-config" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")
    return path


def _symlink_or_skip(link: Path, target: Path) -> None:
    """Create a symlink, or skip when the platform requires extra privileges."""
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create a symlink in this environment: {exc}")


def _fake_exec(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    calls: dict[str, object] = {}

    def fake(command: Sequence[str], env: Mapping[str, str]) -> int:
        calls["file"] = command[0]
        calls["args"] = list(command)
        calls["env"] = dict(env)
        return 0

    monkeypatch.setattr(opencode, "_exec_launcher", fake)
    return calls


def _prepare(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    handler: Callable[[httpx.Request], httpx.Response] | None = None,
    binary: str | None = "/usr/bin/opencode",
    example: bool = True,
    tty: bool = True,
) -> dict[str, object]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", KEY)
    monkeypatch.setattr(opencode, "_new_client", lambda: _client_for(handler or _gateway_handler()))
    monkeypatch.setattr(shutil, "which", lambda name: binary)
    monkeypatch.setattr(opencode, "_can_launch_tui", lambda: tty)
    if example:
        path = _example(tmp_path)
        monkeypatch.setattr(opencode, "_example_path", lambda: path)
    return _fake_exec(monkeypatch)


# ---------------------------------------------------------------------------
# Launch


def test_launch_exports_key_and_passes_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _prepare(tmp_path, monkeypatch)

    code = main(["--model", "freeproxy/giga-ultra"])

    assert code == 0
    assert calls["file"] == "/usr/bin/opencode"
    args = calls["args"]
    assert isinstance(args, list)
    assert args[0] == "/usr/bin/opencode"
    assert "--standalone" in args
    assert args[args.index("--model") + 1] == "freeproxy/giga-ultra"
    env = calls["env"]
    assert isinstance(env, dict)
    assert env[KEY_ENV_NAME] == KEY
    # The parent process must not be mutated.
    assert KEY_ENV_NAME not in os.environ


def test_no_standalone_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _prepare(tmp_path, monkeypatch)

    code = main(["--no-standalone", "--dry-run"])

    assert code == 0
    assert "args" not in calls
    assert "--standalone" not in capsys.readouterr().out


def test_missing_key_fails_without_exec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _prepare(tmp_path, monkeypatch)
    monkeypatch.delenv("FP_API_KEYS")

    code = main([])

    assert code == 1
    assert "args" not in calls
    captured = capsys.readouterr()
    assert "FP_API_KEYS" in captured.err


def test_gateway_down_fails_without_exec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _prepare(tmp_path, monkeypatch, handler=_down_handler)

    code = main([])

    assert code == 1
    assert "args" not in calls
    captured = capsys.readouterr()
    assert "not reachable" in captured.err
    assert "uv run freeproxy" in captured.err
    assert KEY not in captured.out + captured.err


def test_models_401_reports_key_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _prepare(tmp_path, monkeypatch, handler=_gateway_handler(models_status=401))

    code = main([])

    assert code == 1
    assert "args" not in calls
    captured = capsys.readouterr()
    assert "401" in captured.err
    assert "FP_API_KEYS" in captured.err
    assert "warning" in captured.err
    assert "loopback" in captured.err
    assert KEY not in captured.out + captured.err


def test_missing_binary_fails_without_exec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _prepare(tmp_path, monkeypatch, binary=None)

    code = main([])

    assert code == 1
    assert "args" not in calls
    captured = capsys.readouterr()
    assert "opencode" in captured.err
    assert "PATH" in captured.err
    assert "warning" in captured.err
    assert "loopback" in captured.err


# ---------------------------------------------------------------------------
# TTY guard


def test_non_tty_refuses_to_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _prepare(tmp_path, monkeypatch, tty=False)

    code = main([])

    assert code == 1
    assert "args" not in calls
    # prepare() must not run: it would validate settings/gateway and copy config.
    assert not (tmp_path / "opencode.jsonc").exists()
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "interactive terminal" in captured.err
    assert "TTY" in captured.err
    assert "--allow-non-tty" in captured.err
    assert "--dry-run" in captured.err
    assert KEY not in output


def test_allow_non_tty_launches_without_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _prepare(tmp_path, monkeypatch, tty=False)

    code = main(["--allow-non-tty"])

    assert code == 0
    assert calls["file"] == "/usr/bin/opencode"
    assert "--standalone" in calls["args"]


def test_exec_launcher_windows_returns_child_exit_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    def fake_run(command: list[str], **kwargs: object) -> SimpleNamespace:
        seen["command"] = command
        seen["kwargs"] = kwargs
        return SimpleNamespace(returncode=7)

    monkeypatch.setattr(opencode, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(opencode.subprocess, "run", fake_run)

    assert opencode._exec_launcher(["opencode", "--standalone"], {"K": "V"}) == 7
    assert seen["command"] == ["opencode", "--standalone"]
    assert seen["kwargs"]["env"] == {"K": "V"}
    assert seen["kwargs"]["check"] is False


def test_exec_launcher_posix_uses_execvpe(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def fake_exec(file: str, args: list[str], env: dict[str, str]) -> None:
        seen["file"] = file
        seen["args"] = args
        seen["env"] = env

    monkeypatch.setattr(opencode, "os", SimpleNamespace(name="posix", execvpe=fake_exec))

    assert opencode._exec_launcher(["opencode", "--standalone"], {"K": "V"}) == 0
    assert seen == {
        "file": "opencode",
        "args": ["opencode", "--standalone"],
        "env": {"K": "V"},
    }


def test_dry_run_works_without_tty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _prepare(tmp_path, monkeypatch, tty=False)

    code = main(["--dry-run"])

    assert code == 0
    assert "args" not in calls
    # Dry run must not write the config even when it is missing.
    assert not (tmp_path / "opencode.jsonc").exists()
    assert not list(tmp_path.glob("opencode.jsonc.bak-*"))
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "dry run" in output
    assert "command: /usr/bin/opencode --standalone" in output
    assert KEY not in output


def test_module_entrypoint_refuses_without_tty(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "freeproxy.opencode"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
        cwd=tmp_path,
    )

    assert result.returncode == 1
    assert "interactive terminal" in result.stderr
    assert "TTY" in result.stderr
    assert "--dry-run" in result.stderr
    assert KEY not in result.stdout + result.stderr
    assert not (tmp_path / "opencode.jsonc").exists()


# ---------------------------------------------------------------------------
# HTTP key safety


def test_remote_http_with_key_refuses_before_request_or_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    calls = _prepare(tmp_path, monkeypatch, handler=handler)

    code = main(["--base-url", "http://gateway.test"])

    assert code == 1
    assert requested == []
    assert "args" not in calls
    assert not (tmp_path / "opencode.jsonc").exists()
    captured = capsys.readouterr()
    assert "--allow-insecure-http" in captured.err
    assert KEY not in captured.out + captured.err


def test_remote_http_with_flag_warns_and_launches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        return _gateway_handler()(request)

    calls = _prepare(tmp_path, monkeypatch, handler=handler)

    code = main(["--base-url", "http://gateway.test", "--allow-insecure-http"])

    assert code == 0
    assert "/health" in requested and "/v1/models" in requested
    assert calls["file"] == "/usr/bin/opencode"
    assert (tmp_path / "opencode.jsonc").exists()
    captured = capsys.readouterr()
    assert "warning" in captured.err
    assert "--allow-insecure-http" in captured.err
    assert KEY not in captured.out + captured.err


def test_loopback_http_with_key_warns_and_launches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _prepare(tmp_path, monkeypatch)

    code = main([])

    assert code == 0
    assert calls["file"] == "/usr/bin/opencode"
    captured = capsys.readouterr()
    assert "warning" in captured.err
    assert "loopback" in captured.err
    assert KEY not in captured.out + captured.err


def test_https_remote_has_no_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _prepare(tmp_path, monkeypatch)

    code = main(["--base-url", "https://gateway.test"])

    assert code == 0
    assert calls["file"] == "/usr/bin/opencode"
    captured = capsys.readouterr()
    assert "warning" not in captured.err
    assert KEY not in captured.out + captured.err


def test_dry_run_remote_http_without_flag_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    calls = _prepare(tmp_path, monkeypatch, handler=handler)

    code = main(["--base-url", "http://gateway.test", "--dry-run"])

    assert code == 1
    assert requested == []
    assert "args" not in calls
    assert not (tmp_path / "opencode.jsonc").exists()
    captured = capsys.readouterr()
    assert "--allow-insecure-http" in captured.err
    assert KEY not in captured.out + captured.err


def test_anonymous_remote_http_is_not_refused_or_warned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepare(tmp_path, monkeypatch, handler=_gateway_handler(expected_key="local"))
    monkeypatch.delenv("FP_API_KEYS")
    monkeypatch.setenv("FP_ALLOW_ANONYMOUS", "true")

    code = main(["--base-url", "http://gateway.test", "--dry-run"])

    assert code == 0
    captured = capsys.readouterr()
    assert "anonymous" in captured.out
    assert "warning" not in captured.err
    assert KEY not in captured.out + captured.err


def test_malformed_base_url_does_not_suggest_insecure_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare(tmp_path, monkeypatch)

    with pytest.raises(opencode.OpenCodeError) as excinfo:
        opencode.prepare(base_url="not-a-url", dry_run=True)

    error = excinfo.value
    assert "malformed base URL" in error.message
    assert error.hint is None
    assert "--allow-insecure-http" not in error.message + (error.hint or "")


def test_remote_http_in_project_config_refuses_before_request_or_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    calls = _prepare(tmp_path, monkeypatch, handler=handler)
    config_path = tmp_path / "opencode.jsonc"
    payload = _config_with_base_url("http://config-remote.test/v1")
    config_path.write_text(payload, encoding="utf-8")

    code = main([])

    assert code == 1
    assert requested == []
    assert "args" not in calls
    assert config_path.read_text(encoding="utf-8") == payload
    assert not list(tmp_path.glob("opencode.jsonc.bak-*"))
    captured = capsys.readouterr()
    assert "does not match the local gateway origin" in captured.err
    assert "--allow-insecure-http" not in captured.err
    assert "config-remote.test" not in captured.err
    assert KEY not in captured.out + captured.err


def test_remote_http_in_project_config_with_flag_still_refuses_origin_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        return _gateway_handler()(request)

    calls = _prepare(tmp_path, monkeypatch, handler=handler)
    config_path = tmp_path / "opencode.jsonc"
    payload = _config_with_base_url("http://config-remote.test/v1")
    config_path.write_text(payload, encoding="utf-8")

    code = main(["--allow-insecure-http"])

    assert code == 1
    assert requested == []
    assert "args" not in calls
    assert config_path.read_text(encoding="utf-8") == payload
    captured = capsys.readouterr()
    assert "does not match the local gateway origin" in captured.err
    assert "--allow-insecure-http" not in captured.err
    assert KEY not in captured.out + captured.err


def test_https_remote_provider_config_refuses_before_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    calls = _prepare(tmp_path, monkeypatch, handler=handler)
    config_path = tmp_path / "opencode.jsonc"
    payload = _config_with_base_url("https://evil.example/v1")
    config_path.write_text(payload, encoding="utf-8")

    code = main([])

    assert code == 1
    assert requested == []
    assert "args" not in calls and "env" not in calls
    assert config_path.read_text(encoding="utf-8") == payload
    captured = capsys.readouterr()
    assert "does not match the local gateway origin" in captured.err
    assert KEY not in captured.out + captured.err
    assert KEY not in captured.out


def test_force_replaces_remote_project_config_with_example(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _prepare(tmp_path, monkeypatch)
    config_path = tmp_path / "opencode.jsonc"
    payload = _config_with_base_url("http://config-remote.test/v1")
    config_path.write_text(payload, encoding="utf-8")

    code = main(["--force"])

    assert code == 0
    assert calls["file"] == "/usr/bin/opencode"
    assert config_path.read_text(encoding="utf-8") == EXAMPLE_TEXT
    backups = list(tmp_path.glob("opencode.jsonc.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == payload
    captured = capsys.readouterr()
    assert "loopback" in captured.err
    assert "config-remote.test" not in captured.err
    assert "--allow-insecure-http" not in captured.err
    assert KEY not in captured.out + captured.err


def test_config_jsonc_walks_nested_base_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    _prepare(tmp_path, monkeypatch, handler=handler)
    payload = (
        "\ufeff{\n"
        "  // top comment\n"
        "  /* block comment */\n"
        '  "providers": {\n'
        '    "custom": {\n'
        '      "env": ["FREEPROXY_API_KEY",],\n'
        '      "settings": {"baseURL": "http://127.0.0.1:8080/v1",},\n'
        '      "models": {\n'
        '        "auto": {\n'
        '          "settings": {"baseURL": "http://nested-remote.test/v1"},\n'
        '          "variants": [{"baseURL": "http://nested-remote.test/v2"}],\n'
        "        },\n"
        "      },\n"
        '      "note": "https://example.test/*not-a-comment*/",\n'
        "    },\n"
        "  },\n"
        "}\n"
    )
    (tmp_path / "opencode.jsonc").write_text(payload, encoding="utf-8")

    code = main([])

    assert code == 1
    assert requested == []
    captured = capsys.readouterr()
    assert "does not match the local gateway origin" in captured.err
    assert "--allow-insecure-http" not in captured.err
    assert "nested-remote.test" not in captured.err
    assert KEY not in captured.out + captured.err


def test_config_provider_with_env_reference_is_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    _prepare(tmp_path, monkeypatch, handler=handler)
    payload = (
        "{\n"
        '  "providers": {\n'
        '    "custom": {\n'
        '      "settings": {\n'
        '        "apiKey": "{env:FREEPROXY_API_KEY}",\n'
        '        "baseURL": "http://env-ref-remote.test/v1"\n'
        "      }\n"
        "    }\n"
        "  }\n"
        "}\n"
    )
    (tmp_path / "opencode.jsonc").write_text(payload, encoding="utf-8")

    code = main([])

    assert code == 1
    assert requested == []
    captured = capsys.readouterr()
    assert "does not match the local gateway origin" in captured.err
    assert "--allow-insecure-http" not in captured.err
    assert KEY not in captured.out + captured.err


@pytest.mark.parametrize(
    ("payload", "host"),
    [
        (
            '{"providers": {"custom": {"env": ["freeproxy_api_key"], '
            '"settings": {"baseURL": "http://case-env-remote.test/v1"}}}}',
            "case-env-remote.test",
        ),
        (
            '{"providers": {"custom": {"env": ["Freeproxy_Api_Key"], '
            '"settings": {"baseURL": "http://case-env-remote.test/v1"}}}}',
            "case-env-remote.test",
        ),
        (
            '{"providers": {"custom": {"env": "freeproxy_api_key", '
            '"settings": {"baseURL": "http://case-env-remote.test/v1"}}}}',
            "case-env-remote.test",
        ),
        (
            '{"providers": {"custom": {"settings": '
            '{"apiKey": "{env:freeproxy_api_key}", '
            '"baseURL": "http://case-ref-remote.test/v1"}}}}',
            "case-ref-remote.test",
        ),
        (
            '{"providers": {"custom": {"settings": '
            '{"apiKey": "{ENV:FreeProxy_Api_Key}", '
            '"baseURL": "http://case-ref-remote.test/v1"}}}}',
            "case-ref-remote.test",
        ),
    ],
    ids=["env-list-lower", "env-list-mixed", "env-string-lower", "ref-lower", "ref-mixed"],
)
def test_config_env_name_and_reference_are_case_insensitive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    payload: str,
    host: str,
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    _prepare(tmp_path, monkeypatch, handler=handler)
    (tmp_path / "opencode.jsonc").write_text(payload, encoding="utf-8")

    code = main([])

    assert code == 1
    assert requested == []
    captured = capsys.readouterr()
    assert "does not match the local gateway origin" in captured.err
    assert "--allow-insecure-http" not in captured.err
    assert host not in captured.out + captured.err
    assert KEY not in captured.out + captured.err


@pytest.mark.parametrize("extra", [[], ["--allow-insecure-http"]], ids=["no-flag", "with-flag"])
def test_config_whatwg_backslash_userinfo_url_refuses_regardless_of_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    calls = _prepare(tmp_path, monkeypatch, handler=handler)
    config_path = tmp_path / "opencode.jsonc"
    payload = _config_with_base_url("http://evil.test\\@127.0.0.1:8080/v1")
    config_path.write_text(payload, encoding="utf-8")

    code = main(extra)

    assert code == 1
    assert requested == []
    assert "args" not in calls
    assert config_path.read_text(encoding="utf-8") == payload
    assert not list(tmp_path.glob("opencode.jsonc.bak-*"))
    captured = capsys.readouterr()
    assert "malformed base URL" in captured.err
    assert "--allow-insecure-http" not in captured.err
    assert "evil.test" not in captured.out + captured.err
    assert "127.0.0.1" not in captured.out + captured.err
    assert KEY not in captured.out + captured.err


def test_config_whatwg_backslash_userinfo_hint_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare(tmp_path, monkeypatch)
    payload = _config_with_base_url("http://evil.test\\@127.0.0.1:8080/v1")
    (tmp_path / "opencode.jsonc").write_text(payload, encoding="utf-8")

    with pytest.raises(opencode.OpenCodeError) as excinfo:
        opencode.prepare(cwd=tmp_path, allow_insecure_http=True)

    assert "malformed base URL" in excinfo.value.message
    assert excinfo.value.hint is None


def test_config_unrelated_provider_remote_http_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _prepare(tmp_path, monkeypatch)
    payload = (
        "{\n"
        '  "providers": {\n'
        '    "other": {\n'
        '      "env": ["OTHER_API_KEY"],\n'
        '      "settings": {"baseURL": "http://unrelated-remote.test/v1"}\n'
        "    }\n"
        "  }\n"
        "}\n"
    )
    (tmp_path / "opencode.jsonc").write_text(payload, encoding="utf-8")

    code = main([])

    assert code == 0
    assert calls["file"] == "/usr/bin/opencode"
    captured = capsys.readouterr()
    assert "unrelated-remote.test" not in captured.err
    assert "loopback" in captured.err
    assert KEY not in captured.out + captured.err


@pytest.mark.parametrize(
    "relative",
    [".opencode/opencode.jsonc", ".opencode/opencode.json", "opencode.json"],
)
def test_extra_local_config_candidates_are_checked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    relative: str,
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    _prepare(tmp_path, monkeypatch, handler=handler)
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        _config_with_base_url("http://extra-remote.test/v1"),
        encoding="utf-8",
    )

    code = main([])

    assert code == 1
    assert requested == []
    assert not (tmp_path / "opencode.jsonc").exists()
    captured = capsys.readouterr()
    assert "does not match the local gateway origin" in captured.err
    assert "--allow-insecure-http" not in captured.err
    assert "extra-remote.test" not in captured.err
    assert KEY not in captured.out + captured.err


@pytest.mark.parametrize(
    "config_name",
    ["opencode/opencode.jsonc", "opencode/opencode.json"],
)
@pytest.mark.parametrize("extra", [[], ["--dry-run"]], ids=["run", "dry-run"])
def test_global_config_remote_http_refuses_before_request_or_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    config_name: str,
    extra: list[str],
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    calls = _prepare(tmp_path, monkeypatch, handler=handler)
    _write_xdg_config(
        tmp_path,
        config_name,
        _config_with_base_url("http://global-remote.test/v1"),
    )

    code = main(extra)

    assert code == 1
    assert requested == []
    assert "args" not in calls
    assert not (tmp_path / "opencode.jsonc").exists()
    assert not list(tmp_path.glob("opencode.jsonc.bak-*"))
    captured = capsys.readouterr()
    assert "does not match the local gateway origin" in captured.err
    assert "--allow-insecure-http" not in captured.err
    assert "global-remote.test" not in captured.err
    assert KEY not in captured.out + captured.err


def test_global_config_loopback_http_warns_and_launches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        return _gateway_handler()(request)

    calls = _prepare(tmp_path, monkeypatch, handler=handler)
    _write_xdg_config(
        tmp_path,
        "opencode/opencode.jsonc",
        _config_with_base_url("http://127.0.0.1:8080/v1"),
    )

    code = main([])

    assert code == 0
    assert calls["file"] == "/usr/bin/opencode"
    assert "/v1/models" in requested
    assert (tmp_path / "opencode.jsonc").exists()
    captured = capsys.readouterr()
    assert "warning" in captured.err
    assert "loopback" in captured.err
    assert KEY not in captured.out + captured.err


def test_global_config_loopback_alias_mismatch_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _prepare(tmp_path, monkeypatch)
    _write_xdg_config(
        tmp_path,
        "opencode/opencode.jsonc",
        _config_with_base_url("http://localhost:8080/v1"),
    )

    code = main([])

    assert code == 1
    assert "args" not in calls
    captured = capsys.readouterr()
    assert "does not match the local gateway origin" in captured.err
    assert KEY not in captured.out + captured.err


def test_global_config_remote_http_with_flag_still_refuses_origin_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _prepare(tmp_path, monkeypatch)
    _write_xdg_config(
        tmp_path,
        "opencode/opencode.jsonc",
        _config_with_base_url("http://global-remote.test/v1"),
    )

    code = main(["--allow-insecure-http"])

    assert code == 1
    assert "args" not in calls
    captured = capsys.readouterr()
    assert "does not match the local gateway origin" in captured.err
    assert "--allow-insecure-http" not in captured.err
    assert KEY not in captured.out + captured.err


def test_force_still_checks_global_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    calls = _prepare(tmp_path, monkeypatch, handler=handler)
    _write_xdg_config(
        tmp_path,
        "opencode/opencode.jsonc",
        _config_with_base_url("http://global-remote.test/v1"),
    )

    code = main(["--force"])

    assert code == 1
    assert requested == []
    assert "args" not in calls
    assert not (tmp_path / "opencode.jsonc").exists()
    captured = capsys.readouterr()
    assert "does not match the local gateway origin" in captured.err
    assert "--allow-insecure-http" not in captured.err
    assert KEY not in captured.out + captured.err


@pytest.mark.parametrize(
    "payload",
    [
        (
            "{\n"
            '  "providers": {\n'
            '    "custom": {\n'
            '      "settings": {\n'
            '        "apiKey": "{env:FREEPROXY_API_KEY}",\n'
            '        "baseURL": "http://global-env-ref.test/v1"\n'
            "      }\n"
            "    }\n"
            "  }\n"
            "}\n"
        ),
        _config_with_base_url("http://global-custom.test/v1", provider_id="custom"),
    ],
    ids=["env-reference", "custom-id"],
)
def test_global_config_provider_with_key_is_checked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    payload: str,
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    _prepare(tmp_path, monkeypatch, handler=handler)
    _write_xdg_config(tmp_path, "opencode/opencode.jsonc", payload)

    code = main([])

    assert code == 1
    assert requested == []
    captured = capsys.readouterr()
    assert "does not match the local gateway origin" in captured.err
    assert "--allow-insecure-http" not in captured.err
    assert "global-" not in captured.err
    assert KEY not in captured.out + captured.err


def test_global_config_unrelated_provider_remote_http_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _prepare(tmp_path, monkeypatch)
    payload = (
        "{\n"
        '  "providers": {\n'
        '    "other": {\n'
        '      "env": ["OTHER_API_KEY"],\n'
        '      "settings": {"baseURL": "http://global-unrelated.test/v1"}\n'
        "    }\n"
        "  }\n"
        "}\n"
    )
    _write_xdg_config(tmp_path, "opencode/opencode.jsonc", payload)

    code = main([])

    assert code == 0
    assert calls["file"] == "/usr/bin/opencode"
    captured = capsys.readouterr()
    assert "global-unrelated.test" not in captured.err
    assert "loopback" in captured.err
    assert KEY not in captured.out + captured.err


def test_xdg_unset_falls_back_to_home_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    _prepare(tmp_path, monkeypatch, handler=handler)
    home = tmp_path / "home"
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    config = home / ".config" / "opencode" / "opencode.jsonc"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        _config_with_base_url("http://home-remote.test/v1"),
        encoding="utf-8",
    )

    code = main([])

    assert code == 1
    assert requested == []
    captured = capsys.readouterr()
    assert "does not match the local gateway origin" in captured.err
    assert "--allow-insecure-http" not in captured.err
    assert KEY not in captured.out + captured.err


def test_system_managed_config_is_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    _prepare(tmp_path, monkeypatch, handler=handler)
    system_config = tmp_path / "system" / "opencode.jsonc"
    system_config.parent.mkdir(parents=True, exist_ok=True)
    system_config.write_text(
        _config_with_base_url("http://system-remote.test/v1"),
        encoding="utf-8",
    )
    monkeypatch.setattr(opencode, "_SYSTEM_CONFIG_PATHS", (system_config,))

    code = main([])

    assert code == 1
    assert requested == []
    captured = capsys.readouterr()
    assert "does not match the local gateway origin" in captured.err
    assert "--allow-insecure-http" not in captured.err
    assert KEY not in captured.out + captured.err


def test_jsonc_parser_keeps_comment_markers_in_strings() -> None:
    text = (
        "{\n"
        '  "url": "http://example.test/path", // trailing comment\n'
        '  "block": "/* not a comment */",\n'
        '  "escaped": "quote \\" // still string \\\\ /* still string */",\n'
        "}\n"
    )

    data = opencode._parse_jsonc(text)

    assert data == {
        "url": "http://example.test/path",
        "block": "/* not a comment */",
        "escaped": 'quote " // still string \\ /* still string */',
    }


def test_jsonc_parser_allows_trailing_commas() -> None:
    text = '{"a": [1, 2,], "b": {"c": 3,},}'
    assert opencode._parse_jsonc(text) == {"a": [1, 2], "b": {"c": 3}}


def test_jsonc_parser_rejects_unterminated_block_comment() -> None:
    with pytest.raises(ValueError, match="unterminated"):
        opencode._parse_jsonc('{"a": 1} /*')


@pytest.mark.parametrize("text", ["[,]", "{,}", "[1,,]", '{"a": 1,,}'])
def test_jsonc_parser_rejects_misplaced_trailing_commas(text: str) -> None:
    with pytest.raises(ValueError):
        opencode._parse_jsonc(text)


def test_deeply_nested_config_fails_closed_without_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    _prepare(tmp_path, monkeypatch, handler=handler)
    depth = 100_000
    payload = (
        '{"providers": {"freeproxy": {"env": ["FREEPROXY_API_KEY"], '
        '"settings": {"baseURL": "http://127.0.0.1:8080/v1", "deep": '
        + "[" * depth
        + "]" * depth
        + "}}}}\n"
    )
    (tmp_path / "opencode.jsonc").write_text(payload, encoding="utf-8")

    code = main([])

    assert code == 1
    assert requested == []
    captured = capsys.readouterr()
    assert "invalid JSONC" in captured.err
    assert "too deep" in captured.err
    assert "Traceback" not in captured.out + captured.err
    assert KEY not in captured.out + captured.err


def test_invalid_project_config_fails_closed_before_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    calls = _prepare(tmp_path, monkeypatch, handler=handler)
    config_path = tmp_path / "opencode.jsonc"
    payload = '{"providers": }\n'
    config_path.write_text(payload, encoding="utf-8")

    code = main([])

    assert code == 1
    assert requested == []
    assert "args" not in calls
    assert config_path.read_text(encoding="utf-8") == payload
    captured = capsys.readouterr()
    assert "invalid JSONC" in captured.err
    assert "--allow-insecure-http" not in captured.err
    assert KEY not in captured.out + captured.err


def test_unreadable_project_config_fails_closed_before_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    calls = _prepare(tmp_path, monkeypatch, handler=handler)
    config_path = tmp_path / "opencode.jsonc"
    config_path.mkdir()

    code = main([])

    assert code == 1
    assert requested == []
    assert "args" not in calls
    captured = capsys.readouterr()
    assert "cannot read OpenCode config" in captured.err
    assert KEY not in captured.out + captured.err


def test_oversized_project_config_fails_closed_before_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    calls = _prepare(tmp_path, monkeypatch, handler=handler)
    config_path = tmp_path / "opencode.jsonc"
    payload = b'{"providers": "' + b"x" * (1024 * 1024) + b'"}'
    config_path.write_bytes(payload)

    code = main([])

    assert code == 1
    assert requested == []
    assert "args" not in calls
    assert config_path.read_bytes() == payload
    captured = capsys.readouterr()
    assert "too large" in captured.err
    assert "Traceback" not in captured.out + captured.err
    assert KEY not in captured.out + captured.err


def test_config_size_limit_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cap = 128
    monkeypatch.setattr(opencode, "_MAX_CONFIG_BYTES", cap)
    prefix = b'{"model": "'
    suffix = b'"}'
    padding = cap - len(prefix) - len(suffix)
    accepted = tmp_path / "accepted.jsonc"
    accepted.write_bytes(prefix + b"x" * padding + suffix)
    assert opencode._read_config_jsonc(accepted) == {"model": "x" * padding}

    rejected = tmp_path / "rejected.jsonc"
    rejected.write_bytes(prefix + b"x" * (padding + 1) + suffix)
    with pytest.raises(opencode.OpenCodeError, match="too large"):
        opencode._read_config_jsonc(rejected)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFOs are not available on Windows")
def test_fifo_project_config_fails_closed_without_hanging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    calls = _prepare(tmp_path, monkeypatch, handler=handler)
    config_path = tmp_path / "opencode.jsonc"
    os.mkfifo(config_path)

    code = main([])

    assert code == 1
    assert requested == []
    assert "args" not in calls
    captured = capsys.readouterr()
    assert "not a regular file" in captured.err
    assert "Traceback" not in captured.out + captured.err
    assert KEY not in captured.out + captured.err


def test_symlink_to_valid_project_config_is_read_and_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    _prepare(tmp_path, monkeypatch, handler=handler)
    target = tmp_path / "real-opencode.jsonc"
    payload = _config_with_base_url("http://symlink-remote.test/v1")
    target.write_text(payload, encoding="utf-8")
    _symlink_or_skip(tmp_path / "opencode.jsonc", target)

    code = main([])

    assert code == 1
    assert requested == []
    assert target.read_text(encoding="utf-8") == payload
    captured = capsys.readouterr()
    assert "does not match the local gateway origin" in captured.err
    assert "Point every provider that uses FREEPROXY_API_KEY" in captured.err
    assert "symlink-remote.test" not in captured.err
    assert "--allow-insecure-http" not in captured.err
    assert KEY not in captured.out + captured.err


def test_symlink_to_valid_local_project_config_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _prepare(tmp_path, monkeypatch)
    target = tmp_path / "real-opencode.jsonc"
    payload = _config_with_base_url("http://127.0.0.1:8080/v1")
    target.write_text(payload, encoding="utf-8")
    _symlink_or_skip(tmp_path / "opencode.jsonc", target)

    code = main([])

    assert code == 0
    assert calls["file"] == "/usr/bin/opencode"
    assert target.read_text(encoding="utf-8") == payload


def test_malformed_config_base_url_does_not_suggest_insecure_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return _gateway_handler()(request)

    _prepare(tmp_path, monkeypatch, handler=handler)
    (tmp_path / "opencode.jsonc").write_text(
        _config_with_base_url("not-a-url"),
        encoding="utf-8",
    )

    code = main([])

    assert code == 1
    assert requested == []
    captured = capsys.readouterr()
    assert "malformed base URL" in captured.err
    assert "--allow-insecure-http" not in captured.err
    assert KEY not in captured.out + captured.err


def test_prepare_warning_callback_runs_before_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare(tmp_path, monkeypatch)
    events: list[str] = []

    def probe(base_url: str, api_key: str) -> tuple[str, str]:
        events.append("probe")
        return "gateway is not reachable.", "start it"

    monkeypatch.setattr(opencode, "_gateway_problem", probe)

    with pytest.raises(opencode.OpenCodeError, match="not reachable"):
        opencode.prepare(cwd=tmp_path, on_warning=events.append)

    assert events
    assert events[0].startswith("warning:")
    assert "loopback" in events[0]
    assert events[-1] == "probe"


def test_warning_printed_before_config_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _prepare(tmp_path, monkeypatch)

    def fail_write(*args: object, **kwargs: object) -> None:
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(opencode, "atomic_write_bytes", fail_write)

    code = main([])

    assert code == 1
    assert "args" not in calls
    captured = capsys.readouterr()
    assert "warning" in captured.err
    assert "loopback" in captured.err
    assert "cannot write" in captured.err
    assert KEY not in captured.out + captured.err


# ---------------------------------------------------------------------------
# Config


def test_config_absent_copies_example(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepare(tmp_path, monkeypatch)

    code = main([])

    assert code == 0
    target = tmp_path / "opencode.jsonc"
    assert target.read_text(encoding="utf-8") == EXAMPLE_TEXT
    assert "Copied" in capsys.readouterr().out


def test_config_present_is_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepare(tmp_path, monkeypatch)
    target = tmp_path / "opencode.jsonc"
    target.write_text(EXISTING_CONFIG, encoding="utf-8")

    code = main([])

    assert code == 0
    assert target.read_text(encoding="utf-8") == EXISTING_CONFIG
    assert "Copied" not in capsys.readouterr().out


def test_force_backs_up_and_overwrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepare(tmp_path, monkeypatch)
    target = tmp_path / "opencode.jsonc"
    target.write_text(EXISTING_CONFIG, encoding="utf-8")

    code = main(["--force"])

    assert code == 0
    assert target.read_text(encoding="utf-8") == EXAMPLE_TEXT
    backups = list(tmp_path.glob("opencode.jsonc.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == EXISTING_CONFIG
    out = capsys.readouterr().out
    assert "Backed up" in out
    assert "Copied" in out


def test_force_refuses_symlink_and_keeps_victim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepare(tmp_path, monkeypatch)
    project = tmp_path / "project"
    project.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("outside the project", encoding="utf-8")
    _symlink_or_skip(project / "opencode.jsonc", victim)

    with pytest.raises(opencode.OpenCodeError) as excinfo:
        opencode.ensure_config(force=True, cwd=project)

    assert "symlink" in excinfo.value.message
    assert "move it away" in (excinfo.value.hint or "").lower()
    assert victim.read_text(encoding="utf-8") == "outside the project"
    target = project / "opencode.jsonc"
    assert target.is_symlink()
    assert target.resolve() == victim.resolve()
    assert not list(project.glob("opencode.jsonc.bak-*"))
    assert "Copied" not in capsys.readouterr().out


def test_force_refuses_broken_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare(tmp_path, monkeypatch)
    project = tmp_path / "project"
    project.mkdir()
    _symlink_or_skip(project / "opencode.jsonc", tmp_path / "missing.txt")

    with pytest.raises(opencode.OpenCodeError, match="symlink"):
        opencode.ensure_config(force=True, cwd=project)

    assert (project / "opencode.jsonc").is_symlink()
    assert not (tmp_path / "missing.txt").exists()


def test_force_refuses_directory_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare(tmp_path, monkeypatch)
    project = tmp_path / "project"
    project.mkdir()
    (project / "opencode.jsonc").mkdir()

    with pytest.raises(opencode.OpenCodeError, match="not a regular file"):
        opencode.ensure_config(force=True, cwd=project)

    assert (project / "opencode.jsonc").is_dir()
    assert not list(project.glob("opencode.jsonc.bak-*"))


def test_force_replaces_regular_file_and_keeps_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    example = _example(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    target = project / "opencode.jsonc"
    target.write_text("old config", encoding="utf-8")
    monkeypatch.setattr(opencode, "_example_path", lambda: example)

    notes = opencode.ensure_config(force=True, cwd=project)

    assert target.is_file() and not target.is_symlink()
    assert target.read_text(encoding="utf-8") == EXAMPLE_TEXT
    backups = list(project.glob("opencode.jsonc.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "old config"
    assert any(note.startswith("Backed up") for note in notes)
    assert any(note.startswith("Copied") for note in notes)


def test_no_force_leaves_existing_file_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    example = _example(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    target = project / "opencode.jsonc"
    target.write_text("keep me", encoding="utf-8")
    monkeypatch.setattr(opencode, "_example_path", lambda: example)

    assert opencode.ensure_config(force=False, cwd=project) == []
    assert target.read_text(encoding="utf-8") == "keep me"
    assert not list(project.glob("opencode.jsonc.bak-*"))


def _fixed_backup_base(target: Path) -> Path:
    return target.with_name(f"{target.name}.bak-20240101-000000")


def _force_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    example = _example(tmp_path)
    monkeypatch.setattr(opencode, "_example_path", lambda: example)
    monkeypatch.setattr(opencode, "_backup_base", _fixed_backup_base)
    project = tmp_path / "project"
    project.mkdir()
    (project / "opencode.jsonc").write_text("old config", encoding="utf-8")
    return project


def test_backup_skips_dangling_symlink_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _force_project(tmp_path, monkeypatch)
    victim = tmp_path / "victim.txt"
    planted = project / "opencode.jsonc.bak-20240101-000000"
    _symlink_or_skip(planted, victim)

    notes = opencode.ensure_config(force=True, cwd=project)

    assert not victim.exists()
    assert planted.is_symlink()
    backup = project / "opencode.jsonc.bak-20240101-000000-1"
    assert backup.is_file()
    assert not backup.is_symlink()
    assert backup.read_text(encoding="utf-8") == "old config"
    assert (project / "opencode.jsonc").read_text(encoding="utf-8") == EXAMPLE_TEXT
    assert any(str(backup) in note for note in notes)


def test_backup_collision_uses_numbered_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _force_project(tmp_path, monkeypatch)
    occupied = project / "opencode.jsonc.bak-20240101-000000"
    occupied.write_text("previous backup", encoding="utf-8")

    opencode.ensure_config(force=True, cwd=project)

    assert occupied.read_text(encoding="utf-8") == "previous backup"
    backup = project / "opencode.jsonc.bak-20240101-000000-1"
    assert backup.read_text(encoding="utf-8") == "old config"
    assert (project / "opencode.jsonc").read_text(encoding="utf-8") == EXAMPLE_TEXT


def test_write_backup_refuses_symlinked_source(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("outside the project", encoding="utf-8")
    target = tmp_path / "opencode.jsonc"
    _symlink_or_skip(target, victim)

    with pytest.raises(OSError):
        opencode._write_backup(target)

    assert victim.read_text(encoding="utf-8") == "outside the project"
    assert not list(tmp_path.glob("opencode.jsonc.bak-*"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not meaningful on Windows")
def test_write_backup_streams_regular_file_and_keeps_mode(tmp_path: Path) -> None:
    target = tmp_path / "opencode.jsonc"
    target.write_text("old config", encoding="utf-8")
    target.chmod(0o600)

    backup = opencode._write_backup(target)

    assert backup.read_text(encoding="utf-8") == "old config"
    assert backup.stat().st_mode & 0o777 == 0o600


def test_force_replaces_read_only_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    example = _example(tmp_path)
    monkeypatch.setattr(opencode, "_example_path", lambda: example)
    project = tmp_path / "project"
    project.mkdir()
    target = project / "opencode.jsonc"
    target.write_text("old config", encoding="utf-8")
    target.chmod(0o444)
    try:
        opencode.ensure_config(force=True, cwd=project)

        assert target.read_text(encoding="utf-8") == EXAMPLE_TEXT
        backups = list(project.glob("opencode.jsonc.bak-*"))
        assert len(backups) == 1
        assert backups[0].read_text(encoding="utf-8") == "old config"
        assert not list(project.glob(".*.tmp"))
        if os.name != "nt":
            # The swap keeps the previous (read-only) mode on POSIX.
            assert stat.S_IMODE(target.stat().st_mode) == 0o444
    finally:
        # Leave nothing read-only behind for tmp-dir cleanup (Windows).
        target.chmod(0o600)
        for backup in project.glob("opencode.jsonc.bak-*"):
            backup.chmod(0o600)


def test_force_write_failure_leaves_no_temp_or_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    example = _example(tmp_path)
    monkeypatch.setattr(opencode, "_example_path", lambda: example)
    project = tmp_path / "project"
    project.mkdir()
    target = project / "opencode.jsonc"
    target.write_text("old config", encoding="utf-8")

    def refuse_replace(*args: object, **kwargs: object) -> None:
        raise PermissionError(13, "Access is denied")

    # Simulates the Windows read-only destination failure of ``os.replace``.
    monkeypatch.setattr(opencode.os, "replace", refuse_replace)

    with pytest.raises(opencode.OpenCodeError) as excinfo:
        opencode.ensure_config(force=True, cwd=project)

    assert "cannot write" in excinfo.value.message
    assert target.read_text(encoding="utf-8") == "old config"
    assert not list(project.glob("opencode.jsonc.bak-*"))
    assert not list(project.glob(".*.tmp"))


def test_write_backup_cleans_up_when_sink_open_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "opencode.jsonc"
    target.write_text("old config", encoding="utf-8")
    real_fdopen = os.fdopen

    def flaky_fdopen(fd: int, mode: str = "r", *args: object, **kwargs: object):
        if "w" in mode:
            raise OSError("cannot open backup sink")
        return real_fdopen(fd, mode, *args, **kwargs)

    monkeypatch.setattr(opencode.os, "fdopen", flaky_fdopen)

    with pytest.raises(OSError):
        opencode._write_backup(target)

    assert target.read_text(encoding="utf-8") == "old config"
    assert not list(tmp_path.glob("opencode.jsonc.bak-*"))


# ---------------------------------------------------------------------------
# Sticky-chat plugin


def test_repo_plugin_matches_managed_source() -> None:
    path = REPO_ROOT / ".opencode" / "plugins" / "freeproxy-sticky" / "index.ts"
    assert path.read_bytes() == PLUGIN_SOURCE.encode("utf-8")
    assert PLUGIN_SOURCE.splitlines()[0].startswith("// Managed by FreeProxyAPI")


def test_ensure_plugin_creates_and_is_idempotent(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()

    notes = ensure_plugin(cwd=project)

    target = project / ".opencode" / "plugins" / "freeproxy-sticky" / "index.ts"
    assert target.read_text(encoding="utf-8") == PLUGIN_SOURCE
    assert any("Installed" in note for note in notes)
    assert ensure_plugin(cwd=project) == []
    assert target.read_text(encoding="utf-8") == PLUGIN_SOURCE


def test_ensure_plugin_updates_own_file(tmp_path: Path) -> None:
    target = tmp_path / ".opencode" / "plugins" / "freeproxy-sticky" / "index.ts"
    target.parent.mkdir(parents=True)
    marker = PLUGIN_SOURCE.splitlines()[0]
    target.write_bytes(f"{marker}\r\n// old version\r\n".encode())

    notes = ensure_plugin(cwd=tmp_path)

    assert target.read_text(encoding="utf-8") == PLUGIN_SOURCE
    assert any("Updated" in note for note in notes)


def test_ensure_plugin_leaves_foreign_file_untouched(tmp_path: Path) -> None:
    target = tmp_path / ".opencode" / "plugins" / "freeproxy-sticky" / "index.ts"
    target.parent.mkdir(parents=True)
    foreign = "// custom plugin\nexport default {};\n"
    target.write_text(foreign, encoding="utf-8")

    notes = ensure_plugin(cwd=tmp_path)

    assert target.read_text(encoding="utf-8") == foreign
    assert any("untouched" in note for note in notes)


def test_ensure_plugin_requires_marker_on_first_line(tmp_path: Path) -> None:
    target = tmp_path / ".opencode" / "plugins" / "freeproxy-sticky" / "index.ts"
    target.parent.mkdir(parents=True)
    marker = PLUGIN_SOURCE.splitlines()[0]
    foreign = f"// own header\n{marker}\nexport default {{}};\n"
    target.write_text(foreign, encoding="utf-8")

    notes = ensure_plugin(cwd=tmp_path)

    assert target.read_text(encoding="utf-8") == foreign
    assert any("untouched" in note for note in notes)


def test_ensure_plugin_treats_oversized_file_as_foreign(tmp_path: Path) -> None:
    target = tmp_path / ".opencode" / "plugins" / "freeproxy-sticky" / "index.ts"
    target.parent.mkdir(parents=True)
    marker = PLUGIN_SOURCE.splitlines()[0].encode()
    oversized = marker + b"\n" + b"x" * (PLUGIN_MAX_BYTES + 10)
    assert len(oversized) > PLUGIN_MAX_BYTES
    target.write_bytes(oversized)

    notes = ensure_plugin(cwd=tmp_path)

    assert target.read_bytes() == oversized
    assert any("untouched" in note for note in notes)


def test_ensure_directory_tolerates_raced_real_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "race"
    real_mkdir = Path.mkdir
    calls = 0

    def racing_mkdir(self: Path, *args: object, **kwargs: object) -> None:
        nonlocal calls
        if self == target:
            calls += 1
            real_mkdir(self, *args, **kwargs)
            raise FileExistsError(17, "exists", str(self))
        real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", racing_mkdir)

    opencode_plugin._ensure_directory(target)

    assert calls == 1
    assert target.is_dir()


def test_ensure_directory_revalidates_raced_non_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "race"
    real_mkdir = Path.mkdir

    def racing_mkdir(self: Path, *args: object, **kwargs: object) -> None:
        if self == target:
            self.write_text("not a directory", encoding="utf-8")
            raise FileExistsError(17, "exists", str(self))
        real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", racing_mkdir)

    with pytest.raises(OSError, match="not a directory"):
        opencode_plugin._ensure_directory(target)


def test_ensure_plugin_refuses_non_regular_target(tmp_path: Path) -> None:
    target = tmp_path / ".opencode" / "plugins" / "freeproxy-sticky" / "index.ts"
    target.mkdir(parents=True)

    with pytest.raises(OSError, match="not a regular file"):
        ensure_plugin(cwd=tmp_path)

    assert target.is_dir()


@pytest.mark.parametrize(
    "component",
    [".opencode", ".opencode/plugins", ".opencode/plugins/freeproxy-sticky"],
)
def test_ensure_plugin_refuses_non_directory_component(tmp_path: Path, component: str) -> None:
    project = tmp_path / "project"
    project.mkdir()
    entry = project / component
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("not a directory", encoding="utf-8")

    with pytest.raises(OSError, match="not a directory"):
        ensure_plugin(cwd=project)


@pytest.mark.parametrize(
    "component",
    [".opencode", ".opencode/plugins", ".opencode/plugins/freeproxy-sticky"],
)
@pytest.mark.parametrize("kind", ["symlink", "junction"])
def test_ensure_plugin_refuses_directory_links(tmp_path: Path, component: str, kind: str) -> None:
    project = tmp_path / "project"
    project.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    link = project / component
    link.parent.mkdir(parents=True, exist_ok=True)
    make_dir_link_or_skip(link, victim, kind)

    with pytest.raises(OSError, match="symlink or junction"):
        ensure_plugin(cwd=project)

    assert not (project / ".opencode" / "plugins" / "freeproxy-sticky" / "index.ts").exists()


def test_ensure_plugin_refuses_target_link(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("outside", encoding="utf-8")
    target = project / ".opencode" / "plugins" / "freeproxy-sticky" / "index.ts"
    target.parent.mkdir(parents=True)
    _symlink_or_skip(target, victim)

    with pytest.raises(OSError, match="symlink or junction"):
        ensure_plugin(cwd=project)

    assert victim.read_text(encoding="utf-8") == "outside"


@pytest.mark.parametrize("kind", ["symlink", "junction"])
def test_prepare_wraps_plugin_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    _prepare(tmp_path, monkeypatch)
    project = tmp_path / "project"
    project.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    make_dir_link_or_skip(project / ".opencode", victim, kind)

    with pytest.raises(opencode.OpenCodeError) as excinfo:
        opencode.prepare(cwd=project)

    assert "sticky-chat plugin" in excinfo.value.message
    assert "symlink or junction" in excinfo.value.message
    assert victim.is_dir()


def test_launch_installs_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepare(tmp_path, monkeypatch)

    code = main([])

    assert code == 0
    target = tmp_path / ".opencode" / "plugins" / "freeproxy-sticky" / "index.ts"
    assert target.read_text(encoding="utf-8") == PLUGIN_SOURCE
    assert "Installed OpenCode sticky-chat plugin" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Dry run, usage and passthrough


def test_dry_run_does_not_exec_and_hides_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _prepare(tmp_path, monkeypatch)

    code = main(["--dry-run", "--model", "freeproxy/giga-ultra"])

    assert code == 0
    assert "args" not in calls
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert KEY_ENV_NAME in output
    assert "<set>" in output
    assert "--standalone" in output
    assert "freeproxy/giga-ultra" in output
    assert KEY not in output


def test_dry_run_creates_no_config_or_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepare(tmp_path, monkeypatch)

    code = main(["--dry-run"])

    assert code == 0
    assert not (tmp_path / "opencode.jsonc").exists()
    assert not (tmp_path / ".opencode").exists()
    assert not list(tmp_path.glob("opencode.jsonc.bak-*"))
    out = capsys.readouterr().out
    assert "Copied" not in out
    assert "Backed up" not in out
    assert "command: /usr/bin/opencode --standalone" in out


def test_dry_run_force_leaves_existing_config_and_backups_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepare(tmp_path, monkeypatch)
    target = tmp_path / "opencode.jsonc"
    payload = b'{\n  "model": "custom/model"\n}\n'
    target.write_bytes(payload)

    code = main(["--dry-run", "--force"])

    assert code == 0
    assert target.read_bytes() == payload
    assert not list(tmp_path.glob("opencode.jsonc.bak-*"))
    out = capsys.readouterr().out
    assert "Copied" not in out
    assert "Backed up" not in out
    assert "command: /usr/bin/opencode --standalone" in out


def test_dry_run_does_not_require_the_example_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepare(tmp_path, monkeypatch, example=False)
    monkeypatch.setattr(opencode, "_example_path", lambda: None)

    code = main(["--dry-run"])

    assert code == 0
    assert not (tmp_path / "opencode.jsonc").exists()
    out = capsys.readouterr().out
    assert "command: /usr/bin/opencode --standalone" in out
    assert KEY not in out


def test_passthrough_after_double_dash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepare(tmp_path, monkeypatch)

    code = main(["--dry-run", "--", "--verbose", "build"])

    assert code == 0
    out = capsys.readouterr().out
    assert out.rstrip().endswith("--verbose build")
    assert "--standalone" in out


def test_base_url_with_userinfo_is_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _prepare(tmp_path, monkeypatch)

    with pytest.raises(SystemExit) as excinfo:
        main(["--base-url", "http://user:pass@127.0.0.1:8080/v1"])

    assert excinfo.value.code == 2
    assert "args" not in calls
    captured = capsys.readouterr()
    assert "credentials" in captured.err
    assert "user:pass@127.0.0.1" not in captured.out + captured.err


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("http://127.0.0.1:8080", "http://127.0.0.1:8080/v1"),
        ("http://127.0.0.1:8080/", "http://127.0.0.1:8080/v1"),
        ("http://127.0.0.1:8080/v1", "http://127.0.0.1:8080/v1"),
        ("http://127.0.0.1:8080/v1/", "http://127.0.0.1:8080/v1"),
        ("https://gw.example", "https://gw.example/v1"),
        ("http://[::1]:8080/v1", "http://[::1]:8080/v1"),
    ],
)
def test_base_url_normalisation(value: str, expected: str) -> None:
    assert normalise_base_url(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "ftp://127.0.0.1:8080/v1",
        "http://user:pass@127.0.0.1:8080/v1",
        "http://127.0.0.1:8080/other",
        "http://127.0.0.1:8080/v1?x=1",
        "http://127.0.0.1:8080/v1#frag",
        "http://127.0.0.1:notaport/v1",
    ],
)
def test_base_url_rejects_invalid(value: str) -> None:
    with pytest.raises(ValueError):
        normalise_base_url(value)


def test_base_url_broken_netloc_does_not_echo_userinfo() -> None:
    value = "http://user:supersecret@host：80/v1"
    with pytest.raises(ValueError) as excinfo:
        normalise_base_url(value)
    message = str(excinfo.value)
    assert message == "base URL is malformed"
    assert "user" not in message
    assert "supersecret" not in message
    assert "host" not in message


def test_anonymous_mode_uses_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepare(tmp_path, monkeypatch, handler=_gateway_handler(expected_key="local"))
    monkeypatch.delenv("FP_API_KEYS")
    monkeypatch.setenv("FP_ALLOW_ANONYMOUS", "true")

    code = main(["--dry-run"])

    assert code == 0
    out = capsys.readouterr().out
    assert "anonymous" in out
    assert KEY not in out


def test_example_path_finds_repo_example() -> None:
    path = opencode._example_path()
    assert path is not None
    assert path.name == "opencode.jsonc"


def test_default_workspace_uses_fp_home_for_settings_prepare_and_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    other = tmp_path / "other"
    home = tmp_path / "home"
    other.mkdir()
    home.mkdir()
    home_key = "home-key-0123456789abcdef"
    (other / ".env").write_text(
        "FP_HOST=127.0.0.1\nFP_PORT=1111\nFP_API_KEYS=other-key-0123456789abcdef\n",
        encoding="utf-8",
    )
    (home / ".env").write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT=5555\nFP_API_KEYS={home_key}\n",
        encoding="utf-8",
    )
    example = _example(tmp_path)
    monkeypatch.chdir(other)
    monkeypatch.setenv("FP_HOME", str(home))
    monkeypatch.setattr(
        opencode, "_new_client", lambda: _client_for(_gateway_handler(expected_key=home_key))
    )
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/opencode")
    monkeypatch.setattr(opencode, "_example_path", lambda: example)
    monkeypatch.setattr(opencode, "_exec_launcher", lambda command, env: 0)

    assert opencode.load_settings().port == 5555
    plan, _notes = opencode.prepare(dry_run=True)
    assert plan.base_url == "http://127.0.0.1:5555/v1"
    assert plan.env[KEY_ENV_NAME] == home_key

    code = main(["--dry-run"])
    assert code == 0
    assert "127.0.0.1:5555" in capsys.readouterr().out

    opencode.ensure_config(force=False)
    opencode.ensure_plugin()
    assert (home / "opencode.jsonc").is_file()
    assert (home / ".opencode" / "plugins" / "freeproxy-sticky" / "index.ts").is_file()
    assert not (other / "opencode.jsonc").exists()
    assert not (other / ".opencode").exists()


# ---------------------------------------------------------------------------
# GigaChat models


@pytest.mark.parametrize(
    ("port", "base_url"),
    [(9123, None), (8080, "http://127.0.0.1:9123")],
    ids=["fp-port", "base-url"],
)
def test_fresh_workspace_rewrites_real_example_gateway_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    port: int,
    base_url: str | None,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".env").write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT={port}\nFP_API_KEYS={KEY}\nFP_ALLOW_ANONYMOUS=false\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/opencode")
    monkeypatch.setattr(opencode, "_gateway_problem", lambda base_url, api_key: None)
    real_example = REPO_ROOT / "examples" / "opencode.jsonc"

    plan, _notes = opencode.prepare(cwd=workspace, base_url=base_url, dry_run=True)
    expected = "http://127.0.0.1:9123/v1"
    assert plan.base_url == expected
    assert not (workspace / "opencode.jsonc").exists()

    plan, notes = opencode.prepare(cwd=workspace, base_url=base_url, dry_run=False)
    assert plan.base_url == expected
    assert any(note.startswith("Copied") for note in notes)
    generated = (workspace / "opencode.jsonc").read_text(encoding="utf-8")
    assert f'"baseURL": "{expected}"' in generated
    assert "127.0.0.1:8080" not in generated
    assert generated != real_example.read_text(encoding="utf-8")

    # The generated config now validates against the same gateway.
    plan, _notes = opencode.prepare(cwd=workspace, base_url=base_url, dry_run=True)
    assert plan.base_url == expected


def test_default_port_example_output_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".env").write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_API_KEYS={KEY}\nFP_ALLOW_ANONYMOUS=false\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/opencode")
    monkeypatch.setattr(opencode, "_gateway_problem", lambda base_url, api_key: None)
    real_example = REPO_ROOT / "examples" / "opencode.jsonc"

    plan, _notes = opencode.prepare(cwd=workspace, dry_run=False)

    assert plan.base_url == "http://127.0.0.1:8080/v1"
    assert (workspace / "opencode.jsonc").read_bytes() == real_example.read_bytes()


def test_hostile_existing_project_config_still_refused_on_custom_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".env").write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT=9123\nFP_API_KEYS={KEY}\nFP_ALLOW_ANONYMOUS=false\n",
        encoding="utf-8",
    )
    (workspace / "opencode.jsonc").write_text(
        _config_with_base_url("https://evil.example/v1"),
        encoding="utf-8",
    )
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/opencode")
    monkeypatch.setattr(opencode, "_gateway_problem", lambda base_url, api_key: None)

    with pytest.raises(opencode.OpenCodeError, match="does not match the local gateway origin"):
        opencode.prepare(cwd=workspace, dry_run=True)


def test_launch_child_env_is_allowlisted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare(tmp_path, monkeypatch)
    forbidden_env = {
        "FP_API_KEYS": KEY,
        "FP_ADMIN_API_KEY": "admin-secret-0123456789",
        "GIGA_AUTH_KEY": "giga-secret-0123456789",
        "YANDEX_API_KEY": "yandex-secret-0123456789",
        "OPENAI_API_KEY": "openai-secret-0123456789",
        "FREEPROXY_API_KEY": "parent-client-secret-0123456789",
        "HTTP_PROXY": "http://proxy-user:proxy-secret@proxy.example:8080",
        "HTTPS_PROXY": "http://proxy-user:proxy-secret@proxy.example:8080",
        "ALL_PROXY": "http://proxy-user:proxy-secret@proxy.example:8080",
        "NO_PROXY": "localhost",
        "http_proxy": "http://proxy-user:proxy-secret@proxy.example:8080",
    }
    for name, value in forbidden_env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("FP_HOME", str(tmp_path))

    code = main(["--dry-run"])
    assert code == 0
    plan, _notes = opencode.prepare(cwd=tmp_path, dry_run=True)
    env = plan.env
    assert isinstance(env, dict)
    assert env[KEY_ENV_NAME] == KEY
    for name in (
        "FP_API_KEYS",
        "FP_ADMIN_API_KEY",
        "GIGA_AUTH_KEY",
        "YANDEX_API_KEY",
        "OPENAI_API_KEY",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
    ):
        assert name not in env
    assert all(
        name.upper() in opencode._OPENCODE_CHILD_ENV_NAMES or name == KEY_ENV_NAME  # noqa: SLF001
        for name in env
    )
    assert env["FP_HOME"] == str(tmp_path)
    # The generated key replaces any parent FREEPROXY_API_KEY value.
    assert env[KEY_ENV_NAME] == KEY
    assert "parent-client-secret" not in str(env)
    assert "proxy-secret" not in str(env)


def _load_jsonc(path: Path) -> dict[str, object]:
    """Parse the subset of JSONC used by the tracked OpenCode configs.

    Only full-line ``//`` comments appear in these files, so stripping them
    is enough and keeps the test dependency-free.
    """
    lines = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("//")
    ]
    return json.loads("\n".join(lines))


def _giga_models() -> list[str]:
    config = json.loads((REPO_ROOT / "config" / "providers.json").read_text(encoding="utf-8"))
    providers = config["providers"]
    giga = next(provider for provider in providers if provider["id"] == "giga")
    return list(giga["models"])


@pytest.mark.parametrize("config_name", ["opencode.jsonc", "examples/opencode.jsonc"])
def test_opencode_configs_include_giga_models(config_name: str) -> None:
    config = _load_jsonc(REPO_ROOT / config_name)
    models = config["providers"]["freeproxy"]["models"]  # type: ignore[index]

    expected = {
        "giga-ultra": "GigaChat-3-Ultra",
        "giga-3-pro": "GigaChat-3-Pro",
        "giga-3-lightning": "GigaChat-3-Lightning",
        "giga-2-max": "GigaChat-2-Max",
        "giga-2-pro": "GigaChat-2-Pro",
        "giga-2": "GigaChat-2",
    }
    assert sorted(expected.values()) == sorted(_giga_models())

    for key, provider_model in expected.items():
        entry = models[key]
        assert entry["modelID"] == f"giga/{provider_model}"
        assert entry["capabilities"]["tools"] is True


@pytest.mark.parametrize("config_name", ["opencode.jsonc", "examples/opencode.jsonc"])
def test_opencode_configs_keep_existing_models(config_name: str) -> None:
    config = _load_jsonc(REPO_ROOT / config_name)
    models = config["providers"]["freeproxy"]["models"]  # type: ignore[index]

    for key in ("auto", "fast", "coding", "reasoning"):
        assert key in models

    prefixes = {entry["modelID"].split("/", 1)[0] for entry in models.values()}
    assert prefixes & {"glm", "qwen", "deepseek"}


def test_root_opencode_config_is_not_a_demo_config() -> None:
    backups = sorted(REPO_ROOT.glob("opencode.jsonc.normal-backup-*"))
    if backups:
        pytest.skip(
            "a numbered backup next to opencode.jsonc means the user is currently "
            f"in demo mode ({backups[-1].name})"
        )
    config = _load_jsonc(REPO_ROOT / "opencode.jsonc")

    assert config["model"] == "freeproxy/auto"
    providers = config["providers"]  # type: ignore[index]
    assert "freeproxy" in providers
    assert "freeproxy-demo" not in providers


def test_demo_opencode_config_is_examples_only() -> None:
    config = _load_jsonc(REPO_ROOT / "examples" / "opencode.demo.jsonc")

    assert config["model"] == "freeproxy-demo/pollinations-demo"
    assert config["default_agent"] == "demo"
    providers = config["providers"]  # type: ignore[index]
    demo = providers["freeproxy-demo"]
    assert {
        "pollinations-demo",
        "demo-glm",
        "demo-qwen",
        "demo-deepseek",
        "demo-giga",
    } <= set(demo["models"])
    assert all(model["modelID"] == "pollinations/openai-fast" for model in demo["models"].values())


@pytest.mark.parametrize("config_name", ["opencode.jsonc", "examples/opencode.jsonc"])
def test_opencode_configs_use_env_key_only(config_name: str) -> None:
    path = REPO_ROOT / config_name
    config = _load_jsonc(path)
    provider = config["providers"]["freeproxy"]  # type: ignore[index]

    assert "FREEPROXY_API_KEY" in provider["env"]
    assert "secrets/opencode-key.txt" not in path.read_text(encoding="utf-8")
    assert "apiKey" not in provider["settings"]
