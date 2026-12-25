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
from pathlib import Path

import pytest

from freeproxy import demo, opencode, paths, up
from freeproxy.contract import cli as contract_cli
from freeproxy.contract import lifecycle


@pytest.fixture(autouse=True)
def clean_runtime_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in list(os.environ):
        if name.upper().startswith(("FP_", "GIGA_", "YANDEX_")):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(opencode, "_SYSTEM_CONFIG_PATHS", ())
    monkeypatch.setattr(shutil, "which", lambda name: None)


def _manifest(**overrides: object) -> dict[str, object]:
    windows = os.name == "nt"
    data: dict[str, object] = {
        "schema_version": 1,
        "platform": "windows-x64" if windows else "linux-x64",
        "entrypoint": "python/python.exe" if windows else "python/bin/python3",
        "python_version": "3.12.16",
        "freeproxy_version": "0.1.0",
        "built_at": "2026-12-24T21:38:57Z",
    }
    data.update(overrides)
    return data


def _make_runtime(tmp_path: Path, manifest: dict[str, object] | None = None) -> tuple[Path, Path]:
    runtime = tmp_path / "runtime"
    python_dir = runtime / "python"
    python_dir.mkdir(parents=True)
    (runtime / "runtime_manifest.json").write_text(
        json.dumps(_manifest() if manifest is None else manifest) + "\n",
        encoding="utf-8",
    )
    (runtime / "config").mkdir()
    (runtime / "examples").mkdir()
    return runtime, python_dir


def _fake_package(runtime: Path) -> Path:
    package = runtime / "python" / "lib" / "python3.12" / "site-packages" / "freeproxy"
    (package / "contract").mkdir(parents=True, exist_ok=True)
    return package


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
    package = _fake_package(runtime)
    providers_bytes = b'{"schema_version": 1, "runtime_marker": "providers"}\n'
    (runtime / "config" / "providers.json").write_bytes(providers_bytes)
    env_example = "# runtime-env-template-marker\nFP_HOST=127.0.0.1\nFP_PORT=8123\nFP_API_KEYS=\n"
    (runtime / ".env.example").write_text(env_example, encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("FP_HOME", str(home))
    monkeypatch.chdir(home)
    monkeypatch.setattr(paths.sys, "prefix", str(python_dir))
    monkeypatch.setattr(lifecycle, "__file__", str(package / "contract" / "lifecycle.py"))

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


def test_workspace_assets_take_precedence_over_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, python_dir = _make_runtime(tmp_path)
    package = _fake_package(runtime)
    (runtime / "config" / "providers.json").write_text('{"runtime": 1}\n', encoding="utf-8")
    (runtime / ".env.example").write_text("# runtime-template\n", encoding="utf-8")
    (runtime / "examples" / "opencode.jsonc").write_text('{"runtime": 1}\n', encoding="utf-8")
    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    (home / "examples").mkdir()
    (home / "pyproject.toml").write_text("[project]\nname='ws'\n", encoding="utf-8")
    (home / "config" / "providers.json").write_bytes(b'{"workspace": 1}\n')
    (home / ".env.example").write_text("# workspace-template\n", encoding="utf-8")
    workspace_example = home / "examples" / "opencode.jsonc"
    workspace_example.write_text('{"workspace": 1}\n', encoding="utf-8")
    monkeypatch.setenv("FP_HOME", str(home))
    monkeypatch.chdir(home)
    monkeypatch.setattr(paths.sys, "prefix", str(python_dir))
    monkeypatch.setattr(lifecycle, "__file__", str(package / "contract" / "lifecycle.py"))
    monkeypatch.setattr(opencode, "__file__", str(package / "opencode.py"))

    assert up._template_text(home) == "# workspace-template\n"
    target = home / "config" / "other.json"
    assert lifecycle._providers_template(home, target) == home / "config" / "providers.json"
    assert opencode._example_path() == workspace_example


def test_runtime_fallbacks_when_workspace_has_no_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, python_dir = _make_runtime(tmp_path)
    package = _fake_package(runtime)
    runtime_providers = runtime / "config" / "providers.json"
    runtime_providers.write_text('{"runtime": 1}\n', encoding="utf-8")
    (runtime / ".env.example").write_text("# runtime-only\n", encoding="utf-8")
    runtime_example = runtime / "examples" / "opencode.jsonc"
    runtime_example.write_text('{"runtime": 1}\n', encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("FP_HOME", str(home))
    monkeypatch.chdir(home)
    monkeypatch.setattr(paths.sys, "prefix", str(python_dir))
    monkeypatch.setattr(lifecycle, "__file__", str(package / "contract" / "lifecycle.py"))
    monkeypatch.setattr(opencode, "__file__", str(package / "opencode.py"))

    assert up._template_text(home) == "# runtime-only\n"
    target = home / "config" / "providers.json"
    assert lifecycle._providers_template(home, target) == runtime_providers
    assert opencode._example_path() == runtime_example


def test_opencode_example_and_configure_use_runtime_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime, python_dir = _make_runtime(tmp_path)
    package = _fake_package(runtime)
    example = runtime / "examples" / "opencode.jsonc"
    example.write_text('{\n  // runtime-example-marker\n  "provider": {}\n}\n', encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("FP_HOME", str(home))
    monkeypatch.chdir(home)
    monkeypatch.setattr(paths.sys, "prefix", str(python_dir))
    monkeypatch.setattr(opencode, "__file__", str(package / "opencode.py"))

    assert opencode._example_path() == example.resolve()

    code, payload, out = _run_ctl(capsys, "opencode", "configure")

    assert code == 0, out
    assert payload["command"] == "opencode configure"
    assert (home / "opencode.jsonc").is_file()
    assert ".opencode" in payload["data"]["plugin"].replace("\\", "/")
    assert (home / ".opencode" / "plugins" / "freeproxy-sticky" / "index.ts").is_file()


def test_init_without_runtime_manifest_keeps_checkout_behaviour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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

    assert paths.runtime_root() is None
    assert paths.runtime_asset(".env.example") is None
    assert up._template_text(loose) == up.FALLBACK_ENV


@pytest.mark.parametrize(
    "manifest",
    [
        {"schema_version": 2, "entrypoint": "python/python.exe", "platform": "linux-x64"},
        {"schema_version": True, "entrypoint": "python/python.exe", "platform": "linux-x64"},
        {"schema_version": 1, "platform": "linux-x64"},
        {"schema_version": 1, "entrypoint": "", "platform": "linux-x64"},
        {"schema_version": 1, "entrypoint": "../python", "platform": "linux-x64"},
        {"schema_version": 1, "entrypoint": "python/bin/python3"},
        {"schema_version": 1, "entrypoint": "python/bin/python3", "platform": ""},
        {
            "schema_version": 1,
            "entrypoint": "python/bin/python3",
            "platform": "linux-x64",
            "python_version": 312,
        },
    ],
)
def test_runtime_rejects_invalid_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest: dict[str, object]
) -> None:
    runtime, python_dir = _make_runtime(tmp_path, manifest)
    (runtime / "config" / "providers.json").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(paths.sys, "prefix", str(python_dir))

    assert paths.runtime_root() is None
    assert paths.runtime_asset("config", "providers.json") is None


def test_runtime_rejects_malformed_or_non_file_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, python_dir = _make_runtime(tmp_path)
    manifest = runtime / "runtime_manifest.json"
    monkeypatch.setattr(paths.sys, "prefix", str(python_dir))
    for payload in (b"not json", b"[]", b'{"schema_version":1}', b" " * (64 * 1024 + 1)):
        manifest.write_bytes(payload)
        assert paths.runtime_root() is None
    manifest.unlink()
    manifest.mkdir()
    assert paths.runtime_root() is None
    manifest.rmdir()
    manifest.write_text("{}\n", encoding="utf-8")
    assert paths.runtime_root() is None


def test_runtime_asset_rejects_links_escape_and_non_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, python_dir = _make_runtime(tmp_path)
    monkeypatch.setattr(paths.sys, "prefix", str(python_dir))
    providers = runtime / "config" / "providers.json"
    providers.write_text("{}\n", encoding="utf-8")
    outside = tmp_path / "outside.json"
    outside.write_text("secret\n", encoding="utf-8")

    assert paths.runtime_asset("config", "providers.json") == providers
    assert paths.runtime_asset("..", "outside.json") is None
    assert paths.runtime_asset("config", "..", "outside.json") is None
    assert paths.runtime_asset("config") is None
    assert paths.runtime_asset("") is None

    with monkeypatch.context() as temporary:
        temporary.setattr(paths, "is_link_like", lambda path: path == providers)
        assert paths.runtime_asset("config", "providers.json") is None

    if os.name != "nt" and hasattr(os, "symlink"):
        providers.unlink()
        providers.symlink_to(outside)
        assert paths.runtime_asset("config", "providers.json") is None
        providers.unlink()
        providers.write_text("{}\n", encoding="utf-8")
    elif os.name == "nt":
        providers.unlink()
        try:
            providers.symlink_to(outside)
        except OSError:
            pass
        else:
            assert paths.runtime_asset("config", "providers.json") is None
        providers.unlink(missing_ok=True)
        providers.write_text("{}\n", encoding="utf-8")


def test_runtime_asset_rejects_symlinked_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, python_dir = _make_runtime(tmp_path)
    manifest = runtime / "runtime_manifest.json"
    monkeypatch.setattr(paths.sys, "prefix", str(python_dir))
    if os.name != "nt" and hasattr(os, "symlink"):
        real = tmp_path / "real-manifest.json"
        real.write_text(json.dumps(_manifest()) + "\n", encoding="utf-8")
        manifest.unlink()
        manifest.symlink_to(real)
        assert paths.runtime_root() is None
    monkeypatch.setattr(paths, "is_link_like", lambda path: path == manifest)
    assert paths.runtime_root() is None


def test_demo_runtime_reads_template_from_runtime_and_writes_fp_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, python_dir = _make_runtime(tmp_path)
    package = _fake_package(runtime)
    template = b'{\n  "model": "freeproxy-demo/pollinations-demo"\n}\n'
    (runtime / "examples" / "opencode.demo.jsonc").write_bytes(template)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("FP_HOME", str(home))
    monkeypatch.chdir(home)
    monkeypatch.setattr(paths.sys, "prefix", str(python_dir))
    monkeypatch.setattr(demo, "__file__", str(package / "demo.py"))
    calls: list[tuple[list[str], dict[str, str], Path | None]] = []

    def fake_call(
        command: list[str], env: dict[str, str] | None = None, *, cwd: Path | None = None
    ) -> int:
        assert env is not None
        calls.append((command, env, cwd))
        return 0

    monkeypatch.setattr(demo.subprocess, "call", fake_call)

    assert demo.main() == 0

    assert (home / "opencode.jsonc").read_bytes() == template
    assert not (runtime / "opencode.jsonc").exists()
    assert not (runtime / ".env").exists()
    assert calls and calls[0][2] == home.resolve()
