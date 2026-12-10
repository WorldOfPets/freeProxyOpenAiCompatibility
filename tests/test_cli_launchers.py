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
from scripts import run_upstreams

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

    def model_copy(self, *, update: dict[str, Any]) -> _FakeSettings:
        clone = type(self)()
        for key, value in update.items():
            setattr(clone, key, value)
        return clone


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


def test_run_upstreams_script_help_exits_zero() -> None:
    completed = subprocess.run(
        [sys.executable, os.fspath(ROOT / "scripts" / "run_upstreams.py"), "--help"],
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0
    assert b"usage: run_upstreams.py" in completed.stdout
