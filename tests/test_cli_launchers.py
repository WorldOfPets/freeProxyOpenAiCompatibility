"""Focused tests for the argv-aware console launchers (#150).

The launchers must never ignore their command line: ``--help``/``--version``
exit cleanly without side effects, invalid arguments fail with exit code 2, and
``--host``/``--port`` reach uvicorn as overrides.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from freeproxy import __version__, demo
from freeproxy import main as main_module
from freeproxy.errors import ConfigurationError
from scripts import run_upstreams

from .conftest import make_config, make_settings

ROOT = Path(__file__).resolve().parents[1]


# --- freeproxy: --help / --version -----------------------------------------


def _forbid_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_: Any, **__: Any) -> Any:
        raise AssertionError("launcher must not build settings or start uvicorn")

    monkeypatch.setattr(main_module, "Settings", _boom)
    monkeypatch.setattr(main_module.uvicorn, "run", _boom)


def test_freeproxy_help_exits_without_startup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _forbid_startup(monkeypatch)

    with pytest.raises(SystemExit) as exc_info:
        main_module.cli(["--help"])

    assert exc_info.value.code == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: freeproxy")
    assert "--host" in out
    assert "--port" in out
    assert "--version" in out


def test_freeproxy_version_exits_without_startup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _forbid_startup(monkeypatch)

    with pytest.raises(SystemExit) as exc_info:
        main_module.cli(["--version"])

    assert exc_info.value.code == 0
    assert f"freeproxy {__version__}" in capsys.readouterr().out


def test_python_m_freeproxy_help_exits_zero() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(ROOT / "src"), env.get("PYTHONPATH", "")) if part
    )
    completed = subprocess.run(
        [sys.executable, "-m", "freeproxy", "--help"],
        capture_output=True,
        env=env,
        check=False,
    )
    assert completed.returncode == 0
    assert b"usage: freeproxy" in completed.stdout


# --- freeproxy: invalid argv ------------------------------------------------


@pytest.mark.parametrize("port", ["0", "70000", "abc"])
def test_freeproxy_rejects_invalid_port(
    port: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _forbid_startup(monkeypatch)

    with pytest.raises(SystemExit) as exc_info:
        main_module.cli(["--port", port])

    assert exc_info.value.code == 2
    assert "port" in capsys.readouterr().err


@pytest.mark.parametrize("host", ["", "   "])
def test_freeproxy_rejects_blank_host(
    host: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _forbid_startup(monkeypatch)

    with pytest.raises(SystemExit) as exc_info:
        main_module.cli(["--host", host])

    assert exc_info.value.code == 2
    assert "host" in capsys.readouterr().err.lower()


def test_freeproxy_rejects_unknown_argument(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_startup(monkeypatch)

    with pytest.raises(SystemExit) as exc_info:
        main_module.cli(["--nope"])

    assert exc_info.value.code == 2


# --- freeproxy: overrides reach uvicorn ------------------------------------


class _FakeSettings:
    host = "127.0.0.1"
    port = 8080
    server_limit_concurrency = 128
    shutdown_timeout_seconds = 10.0

    @property
    def bind_host(self) -> str:
        return self.host

    def __init__(self, **overrides: Any) -> None:
        for key, value in overrides.items():
            setattr(self, key, value)


def _capture_uvicorn(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def fake_run(target: Any, **kwargs: Any) -> None:
        captured["target"] = target
        captured.update(kwargs)

    monkeypatch.setattr(main_module, "Settings", _FakeSettings)
    monkeypatch.setattr(main_module.uvicorn, "run", fake_run)
    return captured


def test_freeproxy_cli_passes_host_and_port_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _capture_uvicorn(monkeypatch)

    main_module.cli(["--host", "127.0.0.1", "--port", "18097"])

    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 18097
    assert callable(captured["target"])


def test_freeproxy_app_factory_reuses_overridden_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _capture_uvicorn(monkeypatch)
    built: list[Any] = []

    def fake_create_app(*, settings: Any, **kwargs: Any) -> Any:
        built.append(settings)
        return object()

    monkeypatch.setattr(main_module, "create_app", fake_create_app)

    main_module.cli(["--host", "0.0.0.0", "--port", "18097"])

    target = captured["target"]
    assert callable(target)
    assert built == []

    app = target()

    assert app is not None
    assert len(built) == 1
    assert built[0].host == "0.0.0.0"
    assert built[0].port == 18097


def test_freeproxy_legacy_main_keeps_settings_bind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _capture_uvicorn(monkeypatch)

    # main() must not parse pytest's sys.argv.
    main_module.main()

    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 8080
    assert callable(captured["target"])


# --- freeproxy: real Settings validation -----------------------------------


def _clear_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("FP_", "GIGA_")):
            monkeypatch.delenv(name, raising=False)


def test_freeproxy_cli_host_override_still_enforces_loopback_guard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A real Settings must reject --host 0.0.0.0 with anonymous access."""
    _clear_settings_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_ALLOW_ANONYMOUS", "true")
    started: list[dict[str, Any]] = []
    monkeypatch.setattr(main_module.uvicorn, "run", lambda *a, **k: started.append(k))

    with pytest.raises(SystemExit) as exc_info:
        main_module.cli(["--host", "0.0.0.0"])

    message = str(exc_info.value)
    assert started == []
    assert "Configuration error" in message
    assert "loopback" in message


def test_freeproxy_cli_real_settings_apply_host_and_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_settings_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_ALLOW_ANONYMOUS", "true")
    captured: dict[str, Any] = {}
    built: list[Any] = []

    def fake_run(target: Any, **kwargs: Any) -> None:
        captured["target"] = target
        captured.update(kwargs)

    def fake_create_app(*, settings: Any, **kwargs: Any) -> Any:
        built.append(settings)
        return object()

    monkeypatch.setattr(main_module.uvicorn, "run", fake_run)
    monkeypatch.setattr(main_module, "create_app", fake_create_app)

    main_module.cli(["--host", "127.0.0.1", "--port", "18097"])

    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 18097
    assert built == []
    captured["target"]()
    assert len(built) == 1
    assert built[0].host == "127.0.0.1"
    assert built[0].port == 18097
    assert built[0].allow_anonymous is True


def test_freeproxy_cli_empty_argv_keeps_settings_bind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _capture_uvicorn(monkeypatch)

    main_module.cli([])

    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 8080
    assert callable(captured["target"])


# --- freeproxy: create_app defense in depth --------------------------------


def test_create_app_rechecks_anonymous_loopback_invariant() -> None:
    valid = make_settings(allow_anonymous=True, api_keys="")
    copied = valid.model_copy(update={"host": "0.0.0.0"})

    with pytest.raises(ConfigurationError, match="loopback"):
        main_module.create_app(settings=copied, proxy_config=make_config())


def test_create_app_accepts_valid_anonymous_loopback_settings() -> None:
    app = main_module.create_app(
        settings=make_settings(allow_anonymous=True, api_keys=""),
        proxy_config=make_config(),
    )

    assert app.title == "FreeProxyAPI"


# --- freeproxy: --host control characters ----------------------------------


@pytest.mark.parametrize("host", ["127.0.0.1\nFAKE", "127.0.0.1 FAKE"], ids=["newline", "space"])
def test_freeproxy_rejects_host_with_inner_whitespace_or_control(
    host: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    started: list[dict[str, Any]] = []
    monkeypatch.setattr(main_module.uvicorn, "run", lambda *a, **k: started.append(k))

    with pytest.raises(SystemExit) as exc_info:
        main_module.cli(["--host", host])

    assert exc_info.value.code == 2
    assert started == []
    assert "whitespace or control characters" in capsys.readouterr().err


# --- freeproxy: CLI overrides beat env -------------------------------------


def test_freeproxy_cli_overrides_take_priority_over_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_settings_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", "test-key-0123456789abcdef")
    monkeypatch.setenv("FP_HOST", "10.0.0.1")
    monkeypatch.setenv("FP_PORT", "18098")
    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        main_module.uvicorn, "run", lambda target, **kwargs: captured.update(kwargs)
    )

    main_module.cli(["--host", "127.0.0.1", "--port", "18097"])

    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 18097


# --- freeproxy-demo ---------------------------------------------------------


def _forbid_demo_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_: Any, **__: Any) -> Any:
        raise AssertionError("demo launcher must not touch the checkout or spawn a child")

    monkeypatch.setattr(demo, "_checkout_root", _boom)
    monkeypatch.setattr(demo, "install_demo_config", _boom)
    monkeypatch.setattr(demo.subprocess, "call", _boom)


def test_demo_help_exits_without_side_effects(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _forbid_demo_side_effects(monkeypatch)

    with pytest.raises(SystemExit) as exc_info:
        demo.cli(["--help"])

    assert exc_info.value.code == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: freeproxy-demo")
    assert "--version" in out


def test_demo_version_exits_without_side_effects(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _forbid_demo_side_effects(monkeypatch)

    with pytest.raises(SystemExit) as exc_info:
        demo.cli(["--version"])

    assert exc_info.value.code == 0
    assert f"freeproxy-demo {__version__}" in capsys.readouterr().out


def test_demo_rejects_unknown_argument(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_demo_side_effects(monkeypatch)

    with pytest.raises(SystemExit) as exc_info:
        demo.cli(["--nope"])

    assert exc_info.value.code == 2


# --- scripts/run_upstreams.py ----------------------------------------------


def test_run_upstreams_help_does_not_spawn_subprocess(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _boom(*_: Any, **__: Any) -> Any:
        raise AssertionError("--help must not start the gateway")

    monkeypatch.setattr(run_upstreams.subprocess, "run", _boom)

    with pytest.raises(SystemExit) as exc_info:
        run_upstreams.main(["--help"])

    assert exc_info.value.code == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: run_upstreams.py")
    assert "Deprecated" in out


def test_run_upstreams_rejects_unknown_argument(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*_: Any, **__: Any) -> Any:
        raise AssertionError("unknown args must not start the gateway")

    monkeypatch.setattr(run_upstreams.subprocess, "run", _boom)

    with pytest.raises(SystemExit) as exc_info:
        run_upstreams.main(["--nope"])

    assert exc_info.value.code == 2


@pytest.mark.parametrize("returncode", [0, 1, 2])
def test_run_upstreams_propagates_child_exit_code(
    returncode: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, returncode)

    monkeypatch.setattr(run_upstreams.subprocess, "run", fake_run)

    with pytest.raises(SystemExit) as exc_info:
        run_upstreams.main([])

    assert exc_info.value.code == returncode
    assert calls == [[sys.executable, "-m", "freeproxy"]]


def test_run_upstreams_suppresses_keyboard_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _interrupt(*_: Any, **__: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(run_upstreams.subprocess, "run", _interrupt)

    # Ctrl-C reaches the gateway too; the launcher must not fail on top of it.
    run_upstreams.main([])


def test_run_upstreams_script_propagates_configuration_failure(tmp_path: Path) -> None:
    """A child that dies on bad config must not look like a successful start."""
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("FP_", "GIGA_", "YANDEX_"))
    }
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(ROOT / "src"), env.get("PYTHONPATH", "")) if part
    )
    env["FP_API_KEYS"] = "test-key-0123456789abcdef"
    env["FP_PORT"] = "abc"

    completed = subprocess.run(
        [sys.executable, os.fspath(ROOT / "scripts" / "run_upstreams.py")],
        capture_output=True,
        cwd=tmp_path,
        env=env,
        check=False,
        timeout=120,
    )

    output = completed.stdout + completed.stderr
    assert completed.returncode == 1
    assert b"Configuration error" in output


def test_run_upstreams_script_help_exits_zero() -> None:
    completed = subprocess.run(
        [sys.executable, os.fspath(ROOT / "scripts" / "run_upstreams.py"), "--help"],
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0
    assert b"usage: run_upstreams.py" in completed.stdout
