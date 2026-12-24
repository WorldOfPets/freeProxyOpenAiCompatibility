"""Runtime-layout asset lookups for the bundled desktop runtime.

The desktop runtime archive places ``config/providers.json``,
``.env.example`` and ``examples/opencode.jsonc`` at its root, next to
``python/`` (``sys.prefix``) and ``runtime_manifest.json`` instead of a
source checkout with ``pyproject.toml``.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from freeproxy import opencode, paths, up
from freeproxy.contract import cli as contract_cli


@pytest.fixture(autouse=True)
def clean_runtime_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in list(os.environ):
        if name.upper().startswith(("FP_", "GIGA_", "YANDEX_")):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(opencode, "_SYSTEM_CONFIG_PATHS", ())
    monkeypatch.setattr(shutil, "which", lambda name: None)


def _make_runtime(tmp_path: Path) -> tuple[Path, Path]:
    runtime = tmp_path / "runtime"
    python_dir = runtime / "python"
    python_dir.mkdir(parents=True)
    (runtime / "runtime_manifest.json").write_text(
        json.dumps({"schema_version": 1, "entrypoint": "python/bin/python3"}) + "\n",
        encoding="utf-8",
    )
    (runtime / "config").mkdir()
    (runtime / "examples").mkdir()
    return runtime, python_dir


def _run_ctl(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict, str]:
    code = contract_cli.main(list(argv))
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.endswith("\n")
    assert captured.out.count("\n") == 1
    return code, json.loads(captured.out), captured.out


def test_runtime_root_is_none_in_a_checkout() -> None:
    assert paths.runtime_root() is None
    assert paths.runtime_asset("config", "providers.json") is None


def test_init_uses_runtime_providers_and_env_templates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime, python_dir = _make_runtime(tmp_path)
    providers_bytes = b'{"schema_version": 1, "runtime_marker": "providers"}\n'
    (runtime / "config" / "providers.json").write_bytes(providers_bytes)
    env_example = "# runtime-env-template-marker\nFP_HOST=127.0.0.1\nFP_PORT=8123\nFP_API_KEYS=\n"
    (runtime / ".env.example").write_text(env_example, encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("FP_HOME", str(home))
    monkeypatch.chdir(home)
    monkeypatch.setattr(paths.sys, "prefix", str(python_dir))

    assert paths.runtime_root() == runtime.resolve()
    assert up._template_text(home) == env_example

    code, payload, out = _run_ctl(capsys, "init")

    assert code == 0, out
    assert payload["command"] == "init"
    assert payload["data"]["config"]["action"] == "created"
    assert (home / "config" / "providers.json").read_bytes() == providers_bytes
    env_text = (home / ".env").read_text(encoding="utf-8")
    assert "# runtime-env-template-marker" in env_text
    assert "FP_HOST=127.0.0.1" in env_text
    assert payload["data"]["env"]["client_key_configured"] is True


def test_init_without_runtime_manifest_keeps_checkout_behaviour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime, python_dir = _make_runtime(tmp_path)
    (runtime / "runtime_manifest.json").unlink()
    (runtime / "config" / "providers.json").write_text("{}\n", encoding="utf-8")
    (runtime / ".env.example").write_text("FP_API_KEYS=runtime-only\n", encoding="utf-8")
    loose = tmp_path / "loose"
    loose.mkdir()
    monkeypatch.setenv("FP_HOME", str(loose))
    monkeypatch.chdir(loose)
    monkeypatch.setattr(paths.sys, "prefix", str(python_dir))

    # Without a manifest the runtime root must not be consulted; the loose
    # FP_HOME falls back to the embedded template instead of runtime assets.
    assert paths.runtime_root() is None
    assert paths.runtime_asset(".env.example") is None
    assert up._template_text(loose) == up.FALLBACK_ENV


def test_opencode_example_and_configure_use_runtime_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime, python_dir = _make_runtime(tmp_path)
    example = runtime / "examples" / "opencode.jsonc"
    example.write_text('{\n  // runtime-example-marker\n  "provider": {}\n}\n', encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("FP_HOME", str(home))
    monkeypatch.chdir(home)
    monkeypatch.setattr(paths.sys, "prefix", str(python_dir))

    assert opencode._example_path() == example.resolve()

    code, payload, out = _run_ctl(capsys, "opencode", "configure")

    assert code == 0, out
    assert payload["command"] == "opencode configure"
    assert (home / "opencode.jsonc").is_file()
    assert ".opencode" in payload["data"]["plugin"].replace("\\", "/")
    assert (home / ".opencode" / "plugins" / "freeproxy-sticky" / "index.ts").is_file()


def test_runtime_asset_rejects_symlinked_manifest(tmp_path: Path) -> None:
    if not hasattr(os, "symlink") or sys.platform == "win32":
        pytest.skip("symlinks are not reliably available on this host")
    runtime, python_dir = _make_runtime(tmp_path)
    real = tmp_path / "real-manifest.json"
    real.write_text("{}", encoding="utf-8")
    manifest = runtime / "runtime_manifest.json"
    manifest.unlink()
    manifest.symlink_to(real)
    original = sys.prefix
    try:
        sys.prefix = str(python_dir)
        assert paths.runtime_root() is None
    finally:
        sys.prefix = original
