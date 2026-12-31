from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("actual", "expected"),
    [
        (r"\\?\C:\Users\runner\file", r"c:/users/runner/file"),
        (r"\\?\UNC\server\share\file", r"\\server\share\file"),
    ],
)
def test_windows_symlink_target_key_normalizes_extended_paths(actual: str, expected: str) -> None:
    from tests._platform import _link_target_key

    assert _link_target_key(actual, windows=True) == _link_target_key(expected, windows=True)


def test_windows_symlink_target_key_does_not_resolve_parent_components() -> None:
    from tests._platform import _link_target_key

    assert _link_target_key(r"\\?\C:\root\..\outside", windows=True) != (
        _link_target_key(r"C:\outside", windows=True)
    )


def test_posix_symlink_target_key_preserves_literal_target() -> None:
    from tests._platform import _link_target_key

    target = "/tmp/root/../outside"
    assert _link_target_key(target, windows=False) == target


def _load_packaging_module(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / "packaging" / filename)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load packaging/{filename}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_portable_launchers_cover_pyproject_scripts(tmp_path: Path) -> None:
    """Every console script must ship a launcher in both portable archives."""
    build_portable = _load_packaging_module("portable_build", "build_portable.py")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    # Entry points that intentionally have no portable launcher. This stays
    # empty: the portable archive is a supported install path, so every command
    # advertised by pyproject.toml must exist there too.
    intentional_exceptions: set[str] = set()
    entrypoints = set(project["project"]["scripts"]) - intentional_exceptions
    assert entrypoints

    for platform_tag, suffix in (("windows-x64", ".cmd"), ("linux-x64", "")):
        dest = tmp_path / platform_tag
        dest.mkdir()
        build_portable._write_launchers(dest, platform_tag)
        missing = sorted(name for name in entrypoints if not (dest / f"{name}{suffix}").is_file())
        assert not missing, f"{platform_tag} archive is missing launchers for {missing}"

    # A launcher can exist under the right name yet point at a wrong or swapped
    # module. Do not compare module strings with pyproject: LAUNCHERS["freeproxy"]
    # deliberately maps to the package (its __main__), not freeproxy.main:cli.
    # Importability via find_spec catches typos for every launcher instead.
    unresolvable = sorted(
        name
        for name in entrypoints
        if importlib.util.find_spec(build_portable.LAUNCHERS[name]) is None
    )
    assert not unresolvable, f"launchers point at unimportable modules: {unresolvable}"


def _run_bootstrap_probe(
    tmp_path: Path,
    *,
    dotenv_values: dict[str, str] | None,
    bundled_playwright: bool,
) -> dict[str, Any]:
    """Run the real bootstrap script with a minimal venv and capture its env."""
    root = tmp_path / "root"
    home = tmp_path / "home"
    root.mkdir()
    home.mkdir()
    windows = sys.platform == "win32"
    script_name = "_bootstrap.cmd" if windows else "_bootstrap.sh"
    shutil.copy2(ROOT / "packaging" / "portable" / script_name, root / script_name)
    (root / "freeproxyapi-0.1.0-py3-none-any.whl").write_bytes(b"wheel")
    (root / "requirements.txt").write_text(
        "./freeproxyapi-0.1.0-py3-none-any.whl\n", encoding="utf-8"
    )
    if bundled_playwright:
        (root / "ms-playwright").mkdir()
    if windows:
        (root / "restrict-acl.ps1").write_text("exit 0\n", encoding="utf-8")
    # ``uv pip sync`` runs the probe executable with the first argument ``pip``;
    # a local no-op script lets the real interpreter act as the stub uv.
    (root / "pip").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(home / "venv")],
        check=True,
        capture_output=True,
        text=True,
    )
    (home / "probe_env.py").write_text(
        "import json, os\n"
        "from freeproxy import paths\n"
        "names = (\n"
        "    'FP_PROVIDERS_FILE',\n"
        "    'FP_AUTH_STORE_PATH',\n"
        "    'FP_AUTH_BROWSER_DIR',\n"
        "    'PLAYWRIGHT_BROWSERS_PATH',\n"
        ")\n"
        "data = {name: os.environ.get(name) for name in names}\n"
        "data['effective'] = {\n"
        "    'providers_file': str(paths.working_dir() / 'config' / 'providers.json'),\n"
        "    'auth_store_path': str(paths.auth_store_path()),\n"
        "    'auth_browser_dir': str(paths.auth_browser_dir()),\n"
        "}\n"
        "print(json.dumps(data))\n",
        encoding="utf-8",
    )
    if dotenv_values is not None:
        (home / ".env").write_text(
            "".join(f"{key}={value}\n" for key, value in dotenv_values.items()),
            encoding="utf-8",
        )

    env = dict(os.environ)
    for name in list(env):
        if name.startswith(("FP_", "GIGA_", "UV_")) or name in {
            "FREEPROXY_BROWSER",
            "PLAYWRIGHT_BROWSERS_PATH",
            "XDG_DATA_HOME",
            "XDG_STATE_HOME",
        }:
            env.pop(name)
    env["FP_HOME"] = str(home)
    env["FP_UV"] = sys.executable
    env["FREEPROXY_MODULE"] = "probe_env"
    existing_pythonpath = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(ROOT / "src") + (
        os.pathsep + existing_pythonpath if existing_pythonpath else ""
    )

    command = ["cmd", "/c", str(root / script_name)] if windows else ["sh", str(root / script_name)]
    completed = subprocess.run(
        command,
        cwd=str(root),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    payload_lines = [line for line in completed.stdout.splitlines() if line.startswith("{")]
    assert payload_lines, completed.stdout + completed.stderr
    return json.loads(payload_lines[-1])


def test_portable_bootstrap_honors_dotenv_paths(tmp_path: Path) -> None:
    alternate = tmp_path / "alternate"
    alternate.mkdir()
    values = {
        "FP_PROVIDERS_FILE": str(alternate / "providers.json"),
        "FP_AUTH_STORE_PATH": str(alternate / "tokens.json"),
        "FP_AUTH_BROWSER_DIR": str(alternate / "browser"),
        "PLAYWRIGHT_BROWSERS_PATH": str(alternate / "ms-playwright"),
    }

    result = _run_bootstrap_probe(
        tmp_path,
        dotenv_values=values,
        bundled_playwright=True,
    )

    # Python reads these three from $FP_HOME/.env; exporting defaults would
    # shadow them in the child process.
    assert result["FP_PROVIDERS_FILE"] is None
    assert result["FP_AUTH_STORE_PATH"] is None
    assert result["FP_AUTH_BROWSER_DIR"] is None
    assert result["PLAYWRIGHT_BROWSERS_PATH"] == values["PLAYWRIGHT_BROWSERS_PATH"]
    assert result["effective"] == {
        "providers_file": str(tmp_path / "home" / "config" / "providers.json"),
        "auth_store_path": str(tmp_path / "home" / "secrets" / "tokens.json"),
        "auth_browser_dir": str(tmp_path / "home" / "secrets" / "browser"),
    }


@pytest.mark.parametrize("bundled_playwright", [True, False])
def test_portable_bootstrap_defaults_without_dotenv(
    tmp_path: Path, bundled_playwright: bool
) -> None:
    result = _run_bootstrap_probe(
        tmp_path,
        dotenv_values=None,
        bundled_playwright=bundled_playwright,
    )

    assert result["FP_PROVIDERS_FILE"] is None
    assert result["FP_AUTH_STORE_PATH"] is None
    assert result["FP_AUTH_BROWSER_DIR"] is None
    expected_playwright = (
        tmp_path / "root" / "ms-playwright"
        if bundled_playwright
        else tmp_path / "home" / "ms-playwright"
    )
    assert result["PLAYWRIGHT_BROWSERS_PATH"] == str(expected_playwright)
    assert result["effective"] == {
        "providers_file": str(tmp_path / "home" / "config" / "providers.json"),
        "auth_store_path": str(tmp_path / "home" / "secrets" / "tokens.json"),
        "auth_browser_dir": str(tmp_path / "home" / "secrets" / "browser"),
    }


def _minimal_bom() -> dict[str, Any]:
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "version": 1,
        "metadata": {
            "component": {
                "type": "library",
                "bom-ref": "freeproxyapi-1@0.1.0",
                "name": "freeproxyapi",
                "version": "0.1.0",
            }
        },
        "components": [],
        "dependencies": [{"ref": "freeproxyapi-1@0.1.0", "dependsOn": []}],
    }


def _archive_payload() -> dict[str, bytes]:
    wheel_name = "freeproxyapi-0.1.0-py3-none-any.whl"
    wheel = b"unit-test wheel bytes"
    wheel_hash = hashlib.sha256(wheel).hexdigest()
    return {
        "uv.exe": b"pinned uv executable",
        "uv-version.txt": b"0.13.6\n",
        "requirements.txt": (f"./{wheel_name} \\\n    --hash=sha256:{wheel_hash}\n").encode(),
        wheel_name: wheel,
        "config/providers.json": b'{"providers":[]}\n',
        "ms-playwright/chromium-1255/chrome.exe": b"chromium executable bytes",
    }


@pytest.mark.parametrize("archive_kind", ["zip", "tar.gz"])
def test_sbom_inventories_exact_archive_files(tmp_path: Path, archive_kind: str) -> None:
    make_sbom = _load_packaging_module("portable_make_sbom", "make_sbom.py").make_sbom
    extension = "zip" if archive_kind == "zip" else "tar.gz"
    archive = tmp_path / f"freeproxyapi-0.1.0-windows-x64-browser.{extension}"
    payload = _archive_payload()
    if archive_kind == "zip":
        with zipfile.ZipFile(archive, "w") as bundle:
            for name, content in payload.items():
                bundle.writestr(name, content)
    else:
        with tarfile.open(archive, "w:gz") as bundle:
            for name, content in payload.items():
                item = tarfile.TarInfo(name)
                item.size = len(content)
                bundle.addfile(item, io.BytesIO(content))

    sbom_path = make_sbom(archive, base_bom=_minimal_bom())
    bom = json.loads(sbom_path.read_text(encoding="utf-8"))
    assert bom["bomFormat"] == "CycloneDX"
    assert bom["specVersion"] == "1.5"
    root_component = bom["metadata"]["component"]
    wheel_name = "freeproxyapi-0.1.0-py3-none-any.whl"
    assert {
        "alg": "SHA-256",
        "content": hashlib.sha256(payload[wheel_name]).hexdigest(),
    } in root_component["hashes"]

    components = {component["name"]: component for component in bom["components"]}
    assert components["uv"]["version"] == "0.13.6"
    assert components["uv"]["hashes"][0]["content"] == hashlib.sha256(payload["uv.exe"]).hexdigest()
    assert "ms-playwright/chromium-1255/chrome.exe" in components
    assert "config/providers.json" in components
    assert "requirements.txt" in components
    assert all(component.get("hashes") for component in components.values())
    assert bom["metadata"]["properties"][0]["value"] == archive.name


def test_sbom_rejects_archive_without_hash_pinned_wheel(tmp_path: Path) -> None:
    make_sbom = _load_packaging_module("portable_make_sbom", "make_sbom.py").make_sbom
    archive = tmp_path / "freeproxyapi-0.1.0-windows-x64-core.zip"
    payload = _archive_payload()
    payload["requirements.txt"] = b"./freeproxyapi-0.1.0-py3-none-any.whl\n"
    with zipfile.ZipFile(archive, "w") as bundle:
        for name, content in payload.items():
            bundle.writestr(name, content)

    with pytest.raises(SystemExit, match="does not pin"):
        make_sbom(archive, base_bom=_minimal_bom())


def test_sbom_rejects_missing_archive_before_uv(tmp_path: Path) -> None:
    make_sbom = _load_packaging_module("portable_make_sbom", "make_sbom.py").make_sbom
    missing = tmp_path / "missing.zip"

    with pytest.raises(SystemExit, match="archive not found"):
        make_sbom(missing)


def test_sbom_rejects_broken_archive_before_uv(tmp_path: Path) -> None:
    make_sbom = _load_packaging_module("portable_make_sbom", "make_sbom.py").make_sbom
    archive = tmp_path / "broken.zip"
    archive.write_bytes(b"not a zip archive")

    with pytest.raises(SystemExit, match="invalid archive"):
        make_sbom(archive)


def _run_sbom_cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    module = _load_packaging_module("portable_make_sbom", "make_sbom.py")
    monkeypatch.setattr(sys, "argv", ["make_sbom.py", *argv])
    return module.main()


def test_sbom_cli_reports_missing_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "missing.zip"

    assert _run_sbom_cli(monkeypatch, str(missing)) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"error: archive not found: {missing}\n"
    assert "Traceback" not in captured.err


def test_sbom_cli_reports_non_file_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    directory = tmp_path / "archive.zip"
    directory.mkdir()

    assert _run_sbom_cli(monkeypatch, str(directory)) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"error: archive is not a file: {directory}\n"
    assert "Traceback" not in captured.err


@pytest.mark.parametrize(
    ("name", "payload"),
    [("broken.zip", b"not a zip archive"), ("broken.tar.gz", b"not a gzip archive")],
)
def test_sbom_cli_reports_broken_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    payload: bytes,
) -> None:
    archive = tmp_path / name
    archive.write_bytes(payload)

    assert _run_sbom_cli(monkeypatch, str(archive)) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith(f"error: invalid archive: {archive}: ")
    assert "Traceback" not in captured.err


def _run_checksums_cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    module = _load_packaging_module("portable_make_checksums", "make_checksums.py")
    monkeypatch.setattr(sys, "argv", ["make_checksums.py", *argv])
    return module.main()


def test_checksums_cli_reports_missing_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "missing"

    assert _run_checksums_cli(monkeypatch, str(missing)) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"error: directory not found: {missing}\n"
    assert "Traceback" not in captured.err


def test_checksums_cli_reports_non_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    file_path = tmp_path / "SHA256SUMS"
    file_path.write_text("", encoding="utf-8")

    assert _run_checksums_cli(monkeypatch, str(file_path)) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"error: not a directory: {file_path}\n"
    assert "Traceback" not in captured.err


def test_checksums_cli_requires_directory(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run_checksums_cli(monkeypatch)

    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage:" in captured.err
    assert "Traceback" not in captured.err


def test_checksums_cli_writes_sha256sums(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    archive = tmp_path / "freeproxyapi-0.1.0-linux-x64-core.tar.gz"
    archive.write_bytes(b"archive bytes")
    sbom = tmp_path / "freeproxyapi-0.1.0-linux-x64-core.cdx.json"
    sbom.write_text("{}\n", encoding="utf-8")

    assert _run_checksums_cli(monkeypatch, str(tmp_path)) == 0

    expected = "".join(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
        for path in sorted((archive, sbom))
    )
    assert (tmp_path / "SHA256SUMS").read_text(encoding="utf-8") == expected
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == f"wrote {tmp_path / 'SHA256SUMS'} (2 files)\n"


def _run_smoke_cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    module = _load_packaging_module("portable_smoke", "smoke_portable.py")
    monkeypatch.setattr(sys, "argv", ["smoke_portable.py", *argv])
    return module.main()


def test_smoke_cli_reports_missing_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "missing.zip"

    assert _run_smoke_cli(monkeypatch, str(missing)) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"error: archive not found: {missing}\n"
    assert "Traceback" not in captured.err


def test_smoke_cli_reports_non_file_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    directory = tmp_path / "archive.zip"
    directory.mkdir()

    assert _run_smoke_cli(monkeypatch, str(directory)) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"error: archive is not a file: {directory}\n"
    assert "Traceback" not in captured.err


def test_smoke_cli_requires_archive_or_extracted(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run_smoke_cli(monkeypatch)

    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage:" in captured.err
    assert "Traceback" not in captured.err


def test_smoke_cli_reports_missing_extracted_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "extracted"

    assert _run_smoke_cli(monkeypatch, "--extracted", str(missing)) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"error: extracted directory not found: {missing}\n"
    assert "Traceback" not in captured.err


def test_smoke_cli_reports_non_directory_extracted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    file_path = tmp_path / "extracted"
    file_path.write_text("", encoding="utf-8")

    assert _run_smoke_cli(monkeypatch, "--extracted", str(file_path)) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"error: extracted path is not a directory: {file_path}\n"
    assert "Traceback" not in captured.err


@pytest.mark.parametrize(
    ("name", "payload"),
    [("broken.zip", b"not a zip archive"), ("broken.tar.gz", b"not a gzip archive")],
)
def test_smoke_cli_reports_broken_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    payload: bytes,
) -> None:
    archive = tmp_path / name
    archive.write_bytes(payload)

    assert _run_smoke_cli(monkeypatch, str(archive)) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith(f"error: invalid archive: {archive}: ")
    assert "Traceback" not in captured.err


def test_smoke_tar_extraction_rejects_path_traversal(tmp_path: Path) -> None:
    smoke = _load_packaging_module("portable_smoke", "smoke_portable.py")
    archive = tmp_path / "malicious.tar.gz"
    destination = tmp_path / "extract"
    outside = tmp_path / "escape.txt"
    content = b"must not be written"
    with tarfile.open(archive, "w:gz") as bundle:
        member = tarfile.TarInfo("../escape.txt")
        member.size = len(content)
        bundle.addfile(member, io.BytesIO(content))

    with pytest.raises(smoke.SmokeError, match="unsafe archive"):
        smoke._extract(archive, destination)
    assert not outside.exists()


def test_smoke_zip_extraction_rejects_path_traversal(tmp_path: Path) -> None:
    smoke = _load_packaging_module("portable_smoke", "smoke_portable.py")
    archive = tmp_path / "malicious.zip"
    destination = tmp_path / "extract"
    outside = tmp_path / "escape.txt"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("../escape.txt", "must not be written")

    with pytest.raises(smoke.SmokeError, match="escapes"):
        smoke._extract(archive, destination)
    assert not outside.exists()


def test_smoke_cli_reports_zip_path_traversal_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    archive = tmp_path / "malicious.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("../escape.txt", "must not be written")

    assert _run_smoke_cli(monkeypatch, str(archive)) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith(f"error: unsafe archive: {archive}: ")
    assert "escapes" in captured.err
    assert "Traceback" not in captured.err
    assert not (tmp_path / "escape.txt").exists()


def test_smoke_cli_reports_tar_path_traversal_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    archive = tmp_path / "malicious.tar.gz"
    content = b"must not be written"
    with tarfile.open(archive, "w:gz") as bundle:
        member = tarfile.TarInfo("../escape.txt")
        member.size = len(content)
        bundle.addfile(member, io.BytesIO(content))

    assert _run_smoke_cli(monkeypatch, str(archive)) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith(f"error: unsafe archive: {archive}: ")
    assert "Traceback" not in captured.err
    assert not (tmp_path / "escape.txt").exists()


def test_portable_readme_layout_mentions_browser_directory() -> None:
    build_portable = _load_packaging_module("portable_build", "build_portable.py")
    layout_lines = [
        line for line in build_portable.README_TEMPLATE.splitlines() if "ms-playwright/" in line
    ]
    assert any("browser archive only" in line for line in layout_lines)


@pytest.mark.skipif(os.name == "nt", reason="systemd installer is POSIX-only")
def test_systemd_installer_escapes_values_by_directive(tmp_path: Path) -> None:
    archive = tmp_path / 'bundle $ percent% amp& pipe| slash\\ quote"'
    config = tmp_path / "xdg config"
    fake_bin = tmp_path / "bin"
    archive.mkdir()
    fake_bin.mkdir()
    config.mkdir()
    launcher = archive / "freeproxy"
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher.chmod(0o755)
    shutil.copy2(ROOT / "packaging/portable/install-systemd.sh", archive)
    systemd_dir = archive / "systemd"
    systemd_dir.mkdir()
    shutil.copy2(ROOT / "packaging/portable/freeproxy.service", systemd_dir)
    installer = archive / "install-systemd.sh"
    installer.chmod(0o755)
    fake_systemctl = fake_bin / "systemctl"
    fake_systemctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_systemctl.chmod(0o755)

    fp_home = str(tmp_path / 'data $ percent% amp& pipe| slash\\ quote"')
    environment = dict(os.environ)
    environment["FP_HOME"] = fp_home
    environment["XDG_CONFIG_HOME"] = str(config)
    environment["PATH"] = str(fake_bin) + os.pathsep + environment.get("PATH", "")
    subprocess.run([str(installer)], cwd=archive, env=environment, check=True)

    unit = (config / "systemd/user/freeproxy.service").read_text(encoding="utf-8")

    def unit_escape(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")

    assert f'Environment="FP_HOME={unit_escape(fp_home)}"' in unit
    assert f'ReadWritePaths="{unit_escape(fp_home)}"' in unit
    assert f'Environment="FP_LAUNCHER={unit_escape(str(launcher))}"' in unit
    assert """ExecStart=/bin/sh -c 'exec "$$FP_LAUNCHER"'""" in unit
    assert "$$" not in unit.split("Environment=", 1)[1].splitlines()[0]
    assert "$$" not in unit.split("ReadWritePaths=", 1)[1].splitlines()[0]
    analyzer = shutil.which("systemd-analyze")
    if analyzer:
        subprocess.run(
            [analyzer, "verify", str(config / "systemd/user/freeproxy.service")],
            check=True,
            capture_output=True,
            text=True,
        )


def _acl_test_dir(prefix: str = "acl-test-") -> Path:
    """Create a fresh ACL test dir only under %TEMP%/opencode/acl-test-*."""
    temp_root = Path(os.environ.get("TEMP") or tempfile.gettempdir()) / "opencode"
    temp_root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=temp_root))


def _force_remove_tree(path: Path) -> None:
    """Remove a test tree even when fixtures carry ReadOnly/Hidden/System."""
    if not path.exists():
        return
    if os.name == "nt":
        clear_flags = (
            stat.FILE_ATTRIBUTE_READONLY | stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM
        )
        for root, dirs, files in os.walk(path, topdown=False):
            for name in files:
                entry = Path(root) / name
                try:
                    attributes = _windows_file_attributes(entry)
                    if attributes & clear_flags:
                        _windows_set_file_attributes(entry, attributes & ~clear_flags)
                except OSError:
                    pass
            for name in dirs:
                entry = Path(root) / name
                try:
                    attributes = _windows_file_attributes(entry)
                    if attributes & stat.FILE_ATTRIBUTE_READONLY:
                        _windows_set_file_attributes(
                            entry, attributes & ~stat.FILE_ATTRIBUTE_READONLY
                        )
                except OSError:
                    pass
    shutil.rmtree(path, ignore_errors=True)


def _icacls_exe() -> str:
    executable = Path(os.environ["SYSTEMROOT"]) / "System32" / "icacls.exe"
    assert executable.is_file()
    return str(executable)


def _windows_long_path(path: Path) -> str:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    kernel32.GetLongPathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    kernel32.GetLongPathNameW.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    length = kernel32.GetLongPathNameW(str(path), buffer, len(buffer))
    assert length > 0
    return buffer.value[:length]


def _windows_short_path(path: Path) -> str:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    kernel32.GetShortPathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    kernel32.GetShortPathNameW.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    length = kernel32.GetShortPathNameW(str(path), buffer, len(buffer))
    assert length > 0
    return buffer.value[:length]


def _free_drive_letter() -> str | None:
    import ctypes

    mask = ctypes.windll.kernel32.GetLogicalDrives()
    for index in range(3, 26):  # D: through Z:
        if not (mask & (1 << index)):
            return chr(ord("A") + index)
    return None


def _powershell_acl_command(acl_script: Path, path: Path) -> list[str]:
    return [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(acl_script),
        "-Path",
        str(path),
    ]


def _run_acl_dot_source_probe(body: str) -> subprocess.CompletedProcess[str]:
    acl_script = str(ROOT / "packaging/portable/restrict-acl.ps1").replace("'", "''")
    base = _acl_test_dir()
    try:
        probe = base / "probe.ps1"
        probe.write_text(
            f"$ErrorActionPreference = 'Stop'\n. '{acl_script}' -Path 'unused'\n" + body,
            encoding="utf-8-sig",
        )
        environment = dict(os.environ)
        environment["FP_ACL_TEST_ROOT"] = str(base)
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(probe),
            ],
            env=environment,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        return completed
    finally:
        _force_remove_tree(base)


def _powershell_acl_target_query(path: Path, expression: str) -> str:
    environment = dict(os.environ)
    environment["FP_ACL_TARGET"] = str(path)
    completed = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            (
                "$target = $env:FP_ACL_TARGET; "
                "$item = Get-Item -LiteralPath $target -Force; "
                "$acl = if ($item.PSIsContainer) { "
                "[System.IO.Directory]::GetAccessControl($target) } else { "
                "[System.IO.File]::GetAccessControl($target) }; " + expression
            ),
        ],
        env=environment,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return completed.stdout.strip()


def _acl_sids(path: Path) -> set[str]:
    output = _powershell_acl_target_query(
        path,
        "$acl.GetAccessRules($true, $true, "
        "[System.Security.Principal.SecurityIdentifier]) | "
        "ForEach-Object { $_.IdentityReference.Value }",
    )
    return {line.strip() for line in output.splitlines() if line.strip()}


def _acl_owner(path: Path) -> str:
    return _powershell_acl_target_query(
        path,
        "$acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value",
    )


def _acl_sddl(path: Path) -> str:
    return _powershell_acl_target_query(
        path,
        "$acl.GetSecurityDescriptorSddlForm("
        "[System.Security.AccessControl.AccessControlSections]::All)",
    )


def _windows_file_attributes(path: Path) -> int:
    return int(os.stat(path).st_file_attributes)


def _windows_set_file_attributes(path: Path, attributes: int) -> None:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    kernel32.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    kernel32.SetFileAttributesW.restype = wintypes.BOOL
    assert kernel32.SetFileAttributesW(str(path), attributes)


def _assert_private_repaired_file(path: Path, home: Path) -> None:
    me = _powershell_acl_target_query(
        home,
        "[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value",
    ).strip()
    allowed = {me, "S-1-5-18", "S-1-5-32-544"}
    sids = _acl_sids(path)
    assert sids <= allowed, sids
    assert me in sids
    assert _acl_owner(path) in allowed
    marker = home / ".freeproxy-acl-v2"
    assert marker.is_file()
    assert os.stat(marker).st_nlink == 1
    assert marker.read_text(encoding="utf-8").startswith("private-acl-v2|")


def _grant_current_user_full_control(path: Path) -> None:
    environment = dict(os.environ)
    environment["FP_ACL_GRANT_TARGET"] = str(path)
    command = (
        "$ErrorActionPreference = 'Stop'\n"
        "$path = $env:FP_ACL_GRANT_TARGET\n"
        "$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User\n"
        "$isDir = Test-Path -LiteralPath $path -PathType Container\n"
        "$security = if ($isDir) {\n"
        "  New-Object System.Security.AccessControl.DirectorySecurity\n"
        "} else {\n"
        "  New-Object System.Security.AccessControl.FileSecurity\n"
        "}\n"
        "$security.SetAccessRuleProtection($true, $false)\n"
        "$inherit = if ($isDir) {\n"
        "  [System.Security.AccessControl.InheritanceFlags]::ContainerInherit -bor\n"
        "    [System.Security.AccessControl.InheritanceFlags]::ObjectInherit\n"
        "} else { [System.Security.AccessControl.InheritanceFlags]::None }\n"
        "$rule = New-Object System.Security.AccessControl.FileSystemAccessRule(\n"
        "  $me,\n"
        "  [System.Security.AccessControl.FileSystemRights]::FullControl,\n"
        "  $inherit,\n"
        "  [System.Security.AccessControl.PropagationFlags]::None,\n"
        "  [System.Security.AccessControl.AccessControlType]::Allow\n"
        ")\n"
        "$security.AddAccessRule($rule)\n"
        "if ($isDir) {\n"
        "  [System.IO.Directory]::SetAccessControl($path, $security)\n"
        "} else {\n"
        "  [System.IO.File]::SetAccessControl($path, $security)\n"
        "}\n"
    )
    completed = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            command,
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def _run_powershell_acl_setup(base: Path, script_text: str, **paths: Path) -> None:
    script = base / "setup_access.ps1"
    script.write_text(script_text, encoding="utf-8-sig")
    environment = dict(os.environ)
    for key, value in paths.items():
        environment[key] = str(value)
    completed = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL integration test")
def test_windows_acl_normalizes_preexisting_protected_children() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "private-home"
        secrets = home / "secrets"
        nested = secrets / "legacy"
        nested.mkdir(parents=True)
        env_file = home / ".env"
        token_file = nested / "tokens.json"
        env_file.write_text("FP_API_KEYS=keep-this\n", encoding="utf-8")
        token_file.write_text('{"token":"keep-this"}\n', encoding="utf-8")

        everyone = "*S-1-1-0"
        icacls = _icacls_exe()
        subprocess.run(
            [icacls, str(home), "/grant", f"{everyone}:(OI)(CI)F", "/T", "/C"],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [icacls, str(env_file), "/inheritance:r", "/grant", f"{everyone}:F"],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [icacls, str(token_file), "/inheritance:r", "/grant", f"{everyone}:F"],
            check=True,
            capture_output=True,
            text=True,
        )

        acl_command = _powershell_acl_command(acl_script, home)
        # Both invocations repair ACLs; the v2 marker is a fingerprint, not a skip.
        subprocess.run(
            acl_command,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [icacls, str(env_file), "/grant", f"{everyone}:F"],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            acl_command,
            check=True,
            capture_output=True,
            text=True,
        )

        check_acl = r"""
$ErrorActionPreference = 'Stop'
$blocked = @('S-1-1-0', 'S-1-5-11', 'S-1-5-32-545')
$allowedOwners = @(
    ([System.Security.Principal.WindowsIdentity]::GetCurrent()).User.Value,
    'S-1-5-18',
    'S-1-5-32-544'
)
$root = $env:FP_ACL_TEST_ROOT
$paths = @($root, (Join-Path $root '.env'), (Join-Path $root 'secrets'),
           (Join-Path $root 'secrets/legacy'),
           (Join-Path $root 'secrets/legacy/tokens.json'))
foreach ($path in $paths) {
    $item = Get-Item -LiteralPath $path -Force
    if ($item.PSIsContainer) {
        $acl = [System.IO.Directory]::GetAccessControl($path)
    } else {
        $acl = [System.IO.File]::GetAccessControl($path)
    }
    $owner = $acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value
    if ($owner -notin $allowedOwners) { throw "unexpected owner $owner on $path" }
    $rules = $acl.GetAccessRules(
        $true,
        $true,
        [Security.Principal.SecurityIdentifier]
    )
    foreach ($rule in $rules) {
        $sid = $rule.IdentityReference.Value
        if ($sid -in $blocked) { throw "public ACL remains on $path ($sid)" }
    }
}
"""
        environment = dict(os.environ)
        environment["FP_ACL_TEST_ROOT"] = str(home)
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", check_acl],
            env=environment,
            check=True,
            capture_output=True,
            text=True,
        )
        assert env_file.read_text(encoding="utf-8") == "FP_API_KEYS=keep-this\n"
        assert token_file.read_text(encoding="utf-8") == '{"token":"keep-this"}\n'
        assert (home / ".freeproxy-acl-v2").is_file()
    finally:
        _force_remove_tree(base)


def test_portable_bootstrap_uses_absolute_powershell_and_no_bare_fallback() -> None:
    text = (ROOT / "packaging/portable/_bootstrap.cmd").read_text(encoding="utf-8")
    assert r"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" in text
    assert '"%PS_EXE%" -NoProfile' in text
    assert "\npowershell " not in text.replace("\r\n", "\n").lower()


def test_portable_bootstrap_forces_uv_copy_link_mode() -> None:
    text = (ROOT / "packaging/portable/_bootstrap.cmd").read_text(encoding="utf-8")
    normalized = text.replace("\r\n", "\n")
    assert 'set "UV_LINK_MODE=copy"' in normalized
    assert normalized.count("--link-mode copy") == 2
    assert '"%UV_EXE%" venv "%VENV%" --python 3.12 --link-mode copy' in normalized
    assert (
        '"%UV_EXE%" pip sync --require-hashes --only-binary=:all: --link-mode copy '
        '--python "%PYTHON%" requirements.txt'
    ) in normalized


def test_restrict_acl_script_uses_handle_based_acl_marker_v2() -> None:
    text = (ROOT / "packaging/portable/restrict-acl.ps1").read_text(encoding="utf-8")
    assert "icacls" not in text.lower()
    assert "CreateFileW" in text
    assert "GetSecurityInfo" in text
    assert "SetSecurityInfo" in text
    assert "GetFinalPathNameByHandleW" in text
    assert "FILE_FLAG_OPEN_REPARSE_POINT" in text
    assert "SetAccessRuleProtection" in text
    assert "NormalizeTree" in text
    assert "InitializeAcl" in text
    assert "WriteOwner" in text
    assert "WriteSecurityDescriptor" in text
    assert "Test-PrivateOwnerSid" in text
    assert "Test-MarkerOwnerAllowed" in text
    assert "Test-DangerousRootPath" in text
    assert "Test-SamePath" in text
    assert "Get-CanonicalLongPath" in text
    assert "GetLongPathNameW" in text
    assert "Remove-LegacyMarker" in text
    assert "New-PrivateRootSecurity" in text
    assert "AssertIdentity" in text
    assert "PrepareTree" in text
    assert "OpenPinnedDirectory" in text
    assert "NumberOfLinks" in text
    assert ".freeproxy-acl-v2" in text
    assert "private-acl-v2" in text
    assert "fast path" not in text.lower()
    assert "markerIsTrusted" not in text


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL dot-source helper test")
def test_windows_acl_dot_source_helpers() -> None:
    acl_script = str(ROOT / "packaging/portable/restrict-acl.ps1").replace("'", "''")
    base = _acl_test_dir()
    try:
        probe = base / "helpers_probe.ps1"
        probe.write_text(
            "$ErrorActionPreference = 'Stop'\n"
            f". '{acl_script}' -Path 'unused'\n"
            "$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value\n"
            "if (-not (Test-PrivateOwnerSid -Sid $me)) { throw 'current user must be allowed' }\n"
            "if (-not (Test-PrivateOwnerSid -Sid 'S-1-5-18')) { throw 'SYSTEM must be allowed' }\n"
            "if (-not (Test-PrivateOwnerSid -Sid 'S-1-5-32-544')) { throw 'Administrators must be allowed' }\n"
            "foreach ($sid in @('S-1-5-11', 'S-1-5-32-545', 'S-1-1-0')) {\n"
            '  if (Test-PrivateOwnerSid -Sid $sid) { throw "disallowed owner accepted: $sid" }\n'
            "}\n"
            "foreach ($sid in @($me, 'S-1-5-18', 'S-1-5-32-544')) {\n"
            "  if (-not (Test-MarkerOwnerAllowed -Sid $sid)) {\n"
            '    throw "allowed marker owner rejected: $sid"\n'
            "  }\n"
            "}\n"
            "foreach ($sid in @('S-1-5-11', 'S-1-5-32-545', 'S-1-1-0')) {\n"
            '  if (Test-MarkerOwnerAllowed -Sid $sid) { throw "disallowed marker owner accepted: $sid" }\n'
            "}\n"
            "$protected = @('C:\\Users\\alice', 'C:\\Users\\alice\\AppData\\Local', "
            "'C:\\Users\\alice\\AppData\\Roaming', 'C:\\Users\\alice\\AppData\\Local\\Temp')\n"
            "foreach ($danger in @('C:\\Users\\alice', 'c:\\users\\ALICE', 'C:\\Users', "
            "'C:\\Users\\alice\\AppData', 'C:\\Users\\alice\\AppData\\Local', "
            "'C:\\Users\\alice\\AppData\\Roaming', 'C:\\Users\\alice\\AppData\\Local\\Temp', "
            "'c:\\users\\alice\\appdata\\local\\temp')) {\n"
            "  if (-not (Test-DangerousRootPath -Candidate $danger -ProtectedPaths $protected)) {\n"
            '    throw "dangerous root not rejected: $danger"\n'
            "  }\n"
            "}\n"
            "foreach ($safe in @('C:\\Users\\alice\\AppData\\Local\\FreeProxyAPI\\data', "
            "'C:\\Users\\alice\\data', 'C:\\Users\\alice2', 'C:\\Users\\alice2\\data', "
            "'D:\\data\\FreeProxyAPI\\data', "
            "'C:\\Users\\alice\\AppData\\Local\\Temp\\opencode\\data')) {\n"
            "  if (Test-DangerousRootPath -Candidate $safe -ProtectedPaths $protected) {\n"
            '    throw "safe path rejected: $safe"\n'
            "  }\n"
            "}\n"
            "$ownerSid = [System.Security.Principal.SecurityIdentifier]::new($me)\n"
            "$security = New-PrivateRootSecurity -OwnerSid $ownerSid\n"
            "$rules = @($security.GetAccessRules($true, $true, "
            "[System.Security.Principal.SecurityIdentifier]))\n"
            "$currentFull = @($rules | Where-Object {\n"
            "  $_.IdentityReference.Value -eq $me -and "
            "$_.AccessControlType -eq [System.Security.AccessControl.AccessControlType]::Allow -and "
            "$_.FileSystemRights -eq [System.Security.AccessControl.FileSystemRights]::FullControl\n"
            "})\n"
            "if ($currentFull.Count -ne 1) { throw 'root DACL missing current user FullControl' }\n"
            "if (-not $security.AreAccessRulesProtected) { throw 'root DACL must be protected' }\n"
            'if ($rules.Count -ne 3) { throw "expected 3 root DACL rules, got $($rules.Count)" }\n'
            "if ($security.GetOwner([System.Security.Principal.SecurityIdentifier]).Value -ne $me) {\n"
            "  throw 'root DACL owner mismatch'\n"
            "}\n"
            "$cyrillicPath = 'C:\\Temp\\данные-тест\\FreeProxyAPI\\data'\n"
            "$expected = Get-MarkerContent -OwnerSidValue $me -FullPath $cyrillicPath\n"
            'if ($expected -ne "private-acl-v2|$me|$cyrillicPath`n") {\n'
            "  throw 'marker content mismatch'\n"
            "}\n"
            "if (-not (Test-SamePath -Left '\\\\?\\C:\\Temp\\data' -Right 'c:\\temp\\data')) {\n"
            "  throw 'extended prefix normalization mismatch'\n"
            "}\n"
            "Write-Output 'acl helpers ok'\n",
            encoding="utf-8-sig",
        )
        environment = dict(os.environ)
        environment["FP_ACL_TEST_ROOT"] = str(base)
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(probe),
            ],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert "acl helpers ok" in completed.stdout
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL root handle lock test")
def test_windows_acl_root_handle_blocks_rename_and_allows_rw_share() -> None:
    completed = _run_acl_dot_source_probe(
        "$parent = Join-Path $env:FP_ACL_TEST_ROOT 'P'\n"
        "$data = Join-Path $parent 'data'\n"
        "New-Item -ItemType Directory -Path $data -Force | Out-Null\n"
        "$flags = [FreeproxyFsNative]::FILE_FLAG_BACKUP_SEMANTICS -bor "
        "[FreeproxyFsNative]::FILE_FLAG_OPEN_REPARSE_POINT\n"
        "$share = [FreeproxyFsNative]::FILE_SHARE_READ -bor "
        "[FreeproxyFsNative]::FILE_SHARE_WRITE -bor "
        "[FreeproxyFsNative]::FILE_SHARE_DELETE\n"
        "$reader = [FreeproxyFsNative]::CreateFileW($data, "
        "[FreeproxyFsNative]::GENERIC_READ -bor [FreeproxyFsNative]::GENERIC_WRITE, "
        "$share, [IntPtr]::Zero, [FreeproxyFsNative]::OPEN_EXISTING, "
        "$flags, [IntPtr]::Zero)\n"
        "if ($reader.IsInvalid) { throw 'r/w share holder open failed' }\n"
        "try {\n"
        "  $handle = [FreeproxyFsNative]::OpenAcl($data, $null, $null, $true, $false)\n"
        "  try {\n"
        "    $movedPath = $data + '-moved'\n"
        "    $moveBlocked = $false\n"
        "    try { [System.IO.Directory]::Move($data, $movedPath) } catch { $moveBlocked = $true }\n"
        "    if (-not $moveBlocked) { throw 'root rename succeeded while handle was open' }\n"
        "    $deleteBlocked = $false\n"
        "    try { [System.IO.Directory]::Delete($data) } catch { $deleteBlocked = $true }\n"
        "    if (-not $deleteBlocked) { throw 'root delete succeeded while handle was open' }\n"
        "  } finally { $handle.Dispose() }\n"
        "  [System.IO.Directory]::Move($data, ($data + '-moved'))\n"
        "} finally { $reader.Dispose() }\n"
        "Write-Output 'root handle lock ok'\n"
    )
    assert "root handle lock ok" in completed.stdout


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL pinned child directory test")
def test_windows_acl_pinned_child_directory_blocks_rename() -> None:
    completed = _run_acl_dot_source_probe(
        "$parent = Join-Path $env:FP_ACL_TEST_ROOT 'P'\n"
        "$child = Join-Path $parent 'child'\n"
        "New-Item -ItemType Directory -Path $child -Force | Out-Null\n"
        "$handle = [FreeproxyFsNative]::OpenPinnedDirectory($child, $parent, 'child')\n"
        "try {\n"
        "  $blocked = $false\n"
        "  try { [System.IO.Directory]::Move($child, ($child + '-moved')) } "
        "catch { $blocked = $true }\n"
        "  if (-not $blocked) { throw 'child rename succeeded while pinned handle was open' }\n"
        "} finally { $handle.Dispose() }\n"
        "[System.IO.Directory]::Move($child, ($child + '-moved'))\n"
        "Write-Output 'pinned child ok'\n"
    )
    assert "pinned child ok" in completed.stdout


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL identity check test")
def test_windows_acl_identity_check_detects_path_swap() -> None:
    completed = _run_acl_dot_source_probe(
        "$parent = Join-Path $env:FP_ACL_TEST_ROOT 'P'\n"
        "$data = Join-Path $parent 'data'\n"
        "$other = Join-Path $parent 'other-data'\n"
        "$file = Join-Path $parent 'plain.txt'\n"
        "New-Item -ItemType Directory -Path $data -Force | Out-Null\n"
        "New-Item -ItemType Directory -Path $other -Force | Out-Null\n"
        "Set-Content -LiteralPath $file -Value 'x' -Encoding ASCII\n"
        "$handle = [FreeproxyFsNative]::OpenAcl($data, $null, $null, $true, $false)\n"
        "try {\n"
        "  [FreeproxyFsNative]::AssertIdentity($handle, $data)\n"
        "  # The no-DELETE-share root handle also blocks parent/root renames.\n"
        "  $parentMoveBlocked = $false\n"
        "  try { [System.IO.Directory]::Move($parent, ($parent + '-old')) } "
        "catch { $parentMoveBlocked = $true }\n"
        "  if (-not $parentMoveBlocked) { throw 'parent rename succeeded while root handle was open' }\n"
        "  $missing = $data + '-missing'\n"
        "  foreach ($candidate in @($other, $missing, $file)) {\n"
        "    $detected = $false\n"
        "    try { [FreeproxyFsNative]::AssertIdentity($handle, $candidate) } "
        "catch { $detected = $true }\n"
        '    if (-not $detected) { throw "identity mismatch was not rejected: $candidate" }\n'
        "  }\n"
        "} finally { $handle.Dispose() }\n"
        "Write-Output 'identity check ok'\n"
    )
    assert "identity check ok" in completed.stdout


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL marker hard link test")
def test_windows_acl_hardlinked_marker_replaced_without_touching_victim() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "data"
        home.mkdir()
        victim_v2 = base / "victim-v2.txt"
        victim_v1 = base / "victim-v1.txt"
        victim_v2.write_text("victim v2\n", encoding="utf-8")
        victim_v1.write_text("victim v1\n", encoding="utf-8")
        icacls = _icacls_exe()
        for victim in (victim_v1, victim_v2):
            subprocess.run(
                [icacls, str(victim), "/grant", "*S-1-1-0:F"],
                check=True,
                capture_output=True,
                text=True,
            )
        victim_v2_sids = _acl_sids(victim_v2)
        victim_v1_sids = _acl_sids(victim_v1)
        assert "S-1-1-0" in victim_v2_sids
        assert "S-1-1-0" in victim_v1_sids
        os.link(victim_v2, home / ".freeproxy-acl-v2")
        os.link(victim_v1, home / ".freeproxy-acl-v1")

        completed = subprocess.run(
            _powershell_acl_command(acl_script, home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert victim_v2.read_text(encoding="utf-8") == "victim v2\n"
        assert victim_v1.read_text(encoding="utf-8") == "victim v1\n"
        assert _acl_sids(victim_v2) == victim_v2_sids
        assert _acl_sids(victim_v1) == victim_v1_sids
        assert victim_v2.stat().st_nlink == 1
        assert victim_v1.stat().st_nlink == 1
        marker = home / ".freeproxy-acl-v2"
        assert marker.is_file()
        assert os.stat(marker).st_nlink == 1
        assert marker.read_text(encoding="utf-8").startswith("private-acl-v2|")
        assert not (home / ".freeproxy-acl-v1").exists()
    finally:
        _force_remove_tree(base)


@pytest.mark.parametrize("location", ["root", "venv", "v1-root"])
@pytest.mark.skipif(os.name != "nt", reason="Windows ACL read-only marker hard link test")
def test_windows_acl_unlinks_readonly_hardlinked_marker(location: str) -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "data"
        home.mkdir()
        if location == "venv":
            (home / "venv").mkdir()
        victim = base / "victim-readonly.txt"
        victim.write_text("readonly marker victim\n", encoding="utf-8")
        icacls = _icacls_exe()
        subprocess.run(
            [icacls, str(victim), "/grant", "*S-1-1-0:F"],
            check=True,
            capture_output=True,
            text=True,
        )
        _windows_set_file_attributes(
            victim,
            _windows_file_attributes(victim) | stat.FILE_ATTRIBUTE_READONLY,
        )
        victim_sddl = _acl_sddl(victim)
        victim_attributes = _windows_file_attributes(victim)
        assert victim_attributes & stat.FILE_ATTRIBUTE_READONLY
        marker_name = ".freeproxy-acl-v1" if location == "v1-root" else ".freeproxy-acl-v2"
        linked_marker = home / "venv" / marker_name if location == "venv" else home / marker_name
        os.link(victim, linked_marker)
        assert victim.stat().st_nlink == 2

        completed = subprocess.run(
            _powershell_acl_command(acl_script, home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert victim.read_text(encoding="utf-8") == "readonly marker victim\n"
        assert _acl_sddl(victim) == victim_sddl
        assert _windows_file_attributes(victim) == victim_attributes
        assert victim.stat().st_nlink == 1
        if location == "v1-root":
            assert not linked_marker.exists()
        elif location == "venv":
            # Only root markers are special; a nested marker is an ordinary
            # venv file and must be copied, not unlinked.
            assert linked_marker.read_text(encoding="utf-8") == "readonly marker victim\n"
            assert linked_marker.stat().st_nlink == 1
            assert _windows_file_attributes(linked_marker) == victim_attributes
        marker = home / ".freeproxy-acl-v2"
        assert marker.is_file()
        assert os.stat(marker).st_nlink == 1
        assert marker.read_text(encoding="utf-8").startswith("private-acl-v2|")
        assert not list(home.rglob(".fp-*.tmp"))
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL hardlinked child rejection test")
def test_windows_acl_rejects_hardlinked_child_without_touching_victim() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "data"
        home.mkdir()
        victim = base / "victim.txt"
        victim.write_text("victim\n", encoding="utf-8")
        icacls = _icacls_exe()
        subprocess.run(
            [icacls, str(victim), "/grant", "*S-1-1-0:F"],
            check=True,
            capture_output=True,
            text=True,
        )
        victim_sids = _acl_sids(victim)
        assert "S-1-1-0" in victim_sids
        os.link(victim, home / "linked.txt")

        completed = subprocess.run(
            _powershell_acl_command(acl_script, home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode != 0, completed.stdout + completed.stderr
        assert "hard-linked" in (completed.stdout + completed.stderr).lower()
        assert victim.read_text(encoding="utf-8") == "victim\n"
        assert _acl_sids(victim) == victim_sids
        assert victim.stat().st_nlink == 2
        assert not (home / ".freeproxy-acl-v2").exists()
    finally:
        _force_remove_tree(base)


@pytest.mark.parametrize("location", ["venv", "uv-cache"])
@pytest.mark.skipif(os.name != "nt", reason="Windows ACL hard link repair test")
def test_windows_acl_repairs_hardlinked_dependency_file(location: str) -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "data"
        target_dir = home / location / "nested"
        target_dir.mkdir(parents=True)
        victim = base / "victim.txt"
        victim.write_text("victim payload\n", encoding="utf-8")
        icacls = _icacls_exe()
        subprocess.run(
            [icacls, str(victim), "/grant", "*S-1-1-0:F"],
            check=True,
            capture_output=True,
            text=True,
        )
        victim_sids = _acl_sids(victim)
        victim_sddl = _acl_sddl(victim)
        assert "S-1-1-0" in victim_sids
        original_mtime = 1_600_000_000
        os.utime(victim, (original_mtime, original_mtime))
        if location == "uv-cache":
            _windows_set_file_attributes(
                victim,
                _windows_file_attributes(victim)
                | stat.FILE_ATTRIBUTE_READONLY
                | stat.FILE_ATTRIBUTE_HIDDEN
                | stat.FILE_ATTRIBUTE_SYSTEM,
            )
        linked = target_dir / "shared.pyd"
        os.link(victim, linked)
        assert linked.stat().st_nlink == 2
        victim_attributes = _windows_file_attributes(victim)
        victim_before = victim.stat()
        # Reading the shared object may refresh LastAccessTime; creation and
        # last-write times must stay untouched.
        victim_times = (victim_before.st_mtime_ns, victim_before.st_ctime_ns)

        completed = subprocess.run(
            _powershell_acl_command(acl_script, home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        victim_after = victim.stat()
        assert _windows_file_attributes(victim) == victim_attributes
        assert (victim_after.st_mtime_ns, victim_after.st_ctime_ns) == victim_times
        assert victim.read_text(encoding="utf-8") == "victim payload\n"
        assert victim_after.st_nlink == 1
        assert _acl_sids(victim) == victim_sids
        assert _acl_sddl(victim) == victim_sddl
        assert linked.is_file()
        assert linked.read_text(encoding="utf-8") == "victim payload\n"
        assert linked.stat().st_nlink == 1
        assert _windows_file_attributes(linked) == victim_attributes
        assert int(linked.stat().st_mtime) == original_mtime
        if location == "uv-cache":
            assert victim_attributes & stat.FILE_ATTRIBUTE_READONLY
            assert victim_attributes & stat.FILE_ATTRIBUTE_HIDDEN
            assert victim_attributes & stat.FILE_ATTRIBUTE_SYSTEM
            assert _windows_file_attributes(linked) & stat.FILE_ATTRIBUTE_READONLY
            assert _windows_file_attributes(linked) & stat.FILE_ATTRIBUTE_HIDDEN
            assert _windows_file_attributes(linked) & stat.FILE_ATTRIBUTE_SYSTEM
        assert not list(target_dir.glob(".fp-*.tmp"))
        _assert_private_repaired_file(linked, home)
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL private temp DACL test")
def test_windows_acl_repair_temp_created_with_protected_private_dacl() -> None:
    completed = _run_acl_dot_source_probe(
        "$parent = Join-Path $env:FP_ACL_TEST_ROOT 'broad-parent'\n"
        "[System.IO.Directory]::CreateDirectory($parent) | Out-Null\n"
        "$icacls = Join-Path $env:SystemRoot 'System32\\icacls.exe'\n"
        "& $icacls $parent /grant '*S-1-1-0:(OI)(CI)R' | Out-Null\n"
        "if ($LASTEXITCODE -ne 0) { throw 'icacls grant failed' }\n"
        "$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value\n"
        "$parentAcl = [System.IO.Directory]::GetAccessControl($parent)\n"
        "$parentSids = @($parentAcl.GetAccessRules($true, $true, "
        "[System.Security.Principal.SecurityIdentifier]) | "
        "ForEach-Object { $_.IdentityReference.Value })\n"
        "if ($parentSids -notcontains 'S-1-1-0') { throw 'parent is not broad' }\n"
        "$temp = New-PrivateRepairTemp -ParentFinal $parent\n"
        "if (-not $temp.Created) { throw 'temp file was not created by this call' }\n"
        "$leaf = [System.IO.Path]::GetFileName($temp.Path)\n"
        "if ($leaf -notmatch '^\\.fp-[0-9a-f]{8}\\.tmp$') {\n"
        '  throw "unexpected temp name: $leaf"\n'
        "}\n"
        "$acl = [System.IO.File]::GetAccessControl($temp.Path)\n"
        "if (-not $acl.AreAccessRulesProtected) { throw 'temp DACL is not protected' }\n"
        "$owner = $acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value\n"
        "# Elevated tokens make Administrators the default owner of new objects.\n"
        "$allowed = @($me, 'S-1-5-18', 'S-1-5-32-544')\n"
        'if ($allowed -notcontains $owner) { throw "unexpected temp owner: $owner" }\n'
        "$rules = @($acl.GetAccessRules($true, $true, "
        "[System.Security.Principal.SecurityIdentifier]))\n"
        "if ($rules.Count -ne 3) {\n"
        '  throw "expected 3 explicit temp rules, got $($rules.Count)"\n'
        "}\n"
        "$currentFull = $false\n"
        "foreach ($rule in $rules) {\n"
        "  $sid = $rule.IdentityReference.Value\n"
        '  if ($allowed -notcontains $sid) { throw "unexpected temp SID: $sid" }\n'
        "  if ($rule.IsInherited) { throw 'temp DACL has an inherited rule' }\n"
        "  if ($rule.AccessControlType -ne "
        "[System.Security.AccessControl.AccessControlType]::Allow) {\n"
        "    throw 'temp DACL has a deny rule'\n"
        "  }\n"
        "  if ($rule.FileSystemRights -ne "
        "[System.Security.AccessControl.FileSystemRights]::FullControl) {\n"
        '    throw "temp DACL lacks FullControl for $sid"\n'
        "  }\n"
        "  if ($rule.FileSystemRights -ne "
        "[System.Security.AccessControl.FileSystemRights]::FullControl) {\n"
        '    throw "temp DACL lacks FullControl for $sid"\n'
        "  }\n"
        "  if ($sid -eq $me) { $currentFull = $true }\n"
        "}\n"
        "if (-not $currentFull) { throw 'temp DACL is missing current user FullControl' }\n"
        "$sddl = $acl.GetSecurityDescriptorSddlForm('All')\n"
        "if (-not $sddl.Contains('D:P(')) { throw \"temp SDDL is not protected: $sddl\" }\n"
        # SDDL may abbreviate a machine's built-in administrator SID (LA).
        # Parse it instead of comparing its textual spelling.
        "$descriptor = [System.Security.AccessControl.RawSecurityDescriptor]::new($sddl)\n"
        "$seen = @($descriptor.DiscretionaryAcl | ForEach-Object {\n"
        "  if ($_.AceQualifier -ne "
        "[System.Security.AccessControl.AceQualifier]::AccessAllowed -or "
        "$_.AccessMask -ne [int][System.Security.AccessControl.FileSystemRights]::FullControl) {\n"
        "    throw 'temp SDDL has an ACE without FullControl allow rights'\n"
        "  }\n"
        "  $_.SecurityIdentifier.Value\n"
        "})\n"
        "foreach ($sid in $allowed) {\n"
        '  if ($seen -notcontains $sid) { throw "temp SDDL misses $sid" }\n'
        "}\n"
        "if ($seen -contains 'S-1-1-0') { throw 'temp SDDL inherited Everyone' }\n"
        "$temp.Handle.Dispose()\n"
        "Remove-Item -LiteralPath $temp.Path -Force\n"
        "Write-Output 'private temp ok'\n"
    )
    assert "private temp ok" in completed.stdout


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL broad parent repair test")
def test_windows_acl_repairs_hardlinked_file_under_broad_parent_directory() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "data"
        parent = home / "venv"
        target_dir = parent / "nested"
        target_dir.mkdir(parents=True)
        icacls = _icacls_exe()
        subprocess.run(
            [icacls, str(parent), "/grant", "*S-1-1-0:(OI)(CI)R"],
            check=True,
            capture_output=True,
            text=True,
        )
        assert "S-1-1-0" in _acl_sids(parent)
        victim = base / "victim.txt"
        victim.write_text("broad parent payload\n", encoding="utf-8")
        victim_sddl = _acl_sddl(victim)
        linked = target_dir / "shared.pyd"
        os.link(victim, linked)
        assert victim.stat().st_nlink == 2

        completed = subprocess.run(
            _powershell_acl_command(acl_script, home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert linked.read_text(encoding="utf-8") == "broad parent payload\n"
        assert linked.stat().st_nlink == 1
        assert victim.read_text(encoding="utf-8") == "broad parent payload\n"
        assert victim.stat().st_nlink == 1
        assert _acl_sddl(victim) == victim_sddl
        assert "S-1-1-0" not in _acl_sids(linked)
        assert not list(target_dir.glob(".fp-*.tmp"))
        _assert_private_repaired_file(linked, home)
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL interrupted repair test")
def test_windows_acl_interrupted_repair_preserves_original_name() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "data"
        target_dir = home / "venv" / "nested"
        target_dir.mkdir(parents=True)
        victim = base / "victim.txt"
        victim.write_text("interruption payload\n", encoding="utf-8")
        linked = target_dir / "shared.pyd"
        os.link(victim, linked)
        original_sddl = _acl_sddl(victim)

        # Exit the PowerShell host without executing finally blocks, immediately
        # before the atomic rename. The old name must still be present.
        source = acl_script.read_text(encoding="utf-8-sig")
        anchor = "temp.Handle.RenameEntry(targetPath, true);"
        assert source.count(anchor) == 1
        scratch_script = base / "restrict-acl-interrupted.ps1"
        scratch_script.write_text(
            source.replace(anchor, "Environment.Exit(73);\n            " + anchor),
            encoding="utf-8-sig",
        )
        completed = subprocess.run(
            _powershell_acl_command(scratch_script, home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode == 73, completed.stdout + completed.stderr
        assert linked.read_text(encoding="utf-8") == "interruption payload\n"
        assert linked.stat().st_nlink == 2
        assert victim.stat().st_nlink == 2
        assert _acl_sddl(victim) == original_sddl
        assert not list(target_dir.glob(".fp-bak-*.tmp"))
        # A terminated process can leave an unused private temporary copy.
        assert list(target_dir.glob(".fp-*.tmp"))
        assert not (home / ".freeproxy-acl-v2").exists()
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS alternate stream test")
def test_windows_acl_rejects_named_streams_before_replacing_hard_link() -> None:
    base = _acl_test_dir()
    try:
        home = base / "data"
        target_dir = home / "venv"
        target_dir.mkdir(parents=True)
        victim = base / "victim.txt"
        victim.write_text("payload", encoding="utf-8")
        stream = str(victim) + ":metadata"
        with open(stream, "w", encoding="utf-8") as handle:
            handle.write("metadata")
        linked = target_dir / "shared.pyd"
        os.link(victim, linked)
        completed = subprocess.run(
            _powershell_acl_command(ROOT / "packaging/portable/restrict-acl.ps1", home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode != 0
        assert "named streams" in completed.stdout + completed.stderr
        assert linked.stat().st_nlink == 2
        with open(str(linked) + ":metadata", encoding="utf-8") as handle:
            assert handle.read() == "metadata"
        assert linked.read_text(encoding="utf-8") == "payload"
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL shared hard link repair test")
def test_windows_acl_repairs_single_object_linked_into_venv_and_uv_cache() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "data"
        (home / "venv").mkdir(parents=True)
        (home / "uv-cache").mkdir(parents=True)
        victim = base / "victim.bin"
        payload = b"shared object bytes\n"
        victim.write_bytes(payload)
        icacls = _icacls_exe()
        subprocess.run(
            [icacls, str(victim), "/grant", "*S-1-1-0:F"],
            check=True,
            capture_output=True,
            text=True,
        )
        victim_sddl = _acl_sddl(victim)
        victim_attributes = _windows_file_attributes(victim)
        cache_link = home / "uv-cache" / "a.bin"
        venv_link = home / "venv" / "b.bin"
        os.link(victim, cache_link)
        os.link(victim, venv_link)
        assert victim.stat().st_nlink == 3
        victim_before = victim.stat()
        victim_times = (victim_before.st_mtime_ns, victim_before.st_ctime_ns)

        completed = subprocess.run(
            _powershell_acl_command(acl_script, home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        victim_after = victim.stat()
        assert _windows_file_attributes(victim) == victim_attributes
        assert (victim_after.st_mtime_ns, victim_after.st_ctime_ns) == victim_times
        assert victim.read_bytes() == payload
        assert _acl_sddl(victim) == victim_sddl
        assert victim.stat().st_nlink == 1
        assert cache_link.read_bytes() == payload
        assert venv_link.read_bytes() == payload
        assert cache_link.stat().st_nlink == 1
        assert venv_link.stat().st_nlink == 1
        cache_link.write_bytes(b"changed\n")
        assert venv_link.read_bytes() == payload
        assert victim.read_bytes() == payload
        _assert_private_repaired_file(cache_link, home)
        _assert_private_repaired_file(venv_link, home)
    finally:
        _force_remove_tree(base)


@pytest.mark.parametrize(
    "relative",
    ["venv2/nested/link.bin", "xvenv/link.bin"],
)
@pytest.mark.skipif(os.name != "nt", reason="Windows ACL hard link allow-list boundary test")
def test_windows_acl_rejects_hardlink_outside_venv_allowlist(relative: str) -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "data"
        home.mkdir()
        victim = base / "victim.txt"
        victim.write_text("outside allow-list\n", encoding="utf-8")
        icacls = _icacls_exe()
        subprocess.run(
            [icacls, str(victim), "/grant", "*S-1-1-0:F"],
            check=True,
            capture_output=True,
            text=True,
        )
        victim_sddl = _acl_sddl(victim)
        victim_attributes = _windows_file_attributes(victim)
        linked = home / relative
        linked.parent.mkdir(parents=True, exist_ok=True)
        os.link(victim, linked)

        completed = subprocess.run(
            _powershell_acl_command(acl_script, home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode != 0, completed.stdout + completed.stderr
        assert "hard-linked" in (completed.stdout + completed.stderr).lower()
        assert victim.read_text(encoding="utf-8") == "outside allow-list\n"
        assert _acl_sddl(victim) == victim_sddl
        assert _windows_file_attributes(victim) == victim_attributes
        assert victim.stat().st_nlink == 2
        assert linked.read_text(encoding="utf-8") == "outside allow-list\n"
        assert linked.stat().st_nlink == 2
        assert not (home / ".freeproxy-acl-v2").exists()
        assert not list(linked.parent.glob(".fp-*.tmp"))
    finally:
        _force_remove_tree(base)


@pytest.mark.parametrize("location", ["VENV", "UV-CACHE"])
@pytest.mark.skipif(os.name != "nt", reason="Windows ACL hard link allow-list case test")
def test_windows_acl_repairs_uppercase_venv_and_cache_paths(location: str) -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "data"
        target_dir = home / location / "nested"
        target_dir.mkdir(parents=True)
        victim = base / "victim.txt"
        victim.write_text("uppercase payload\n", encoding="utf-8")
        linked = target_dir / "shared.pyd"
        os.link(victim, linked)

        completed = subprocess.run(
            _powershell_acl_command(acl_script, home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert linked.read_text(encoding="utf-8") == "uppercase payload\n"
        assert linked.stat().st_nlink == 1
        assert victim.read_text(encoding="utf-8") == "uppercase payload\n"
        assert victim.stat().st_nlink == 1
        assert not list(target_dir.glob(".fp-*.tmp"))
        _assert_private_repaired_file(linked, home)
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL marker inside venv test")
def test_windows_acl_marker_hardlink_inside_venv_is_copied() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "data"
        (home / "venv").mkdir(parents=True)
        victim = base / "victim.txt"
        victim.write_text("marker victim\n", encoding="utf-8")
        icacls = _icacls_exe()
        subprocess.run(
            [icacls, str(victim), "/grant", "*S-1-1-0:F"],
            check=True,
            capture_output=True,
            text=True,
        )
        victim_sddl = _acl_sddl(victim)
        victim_attributes = _windows_file_attributes(victim)
        linked_marker = home / "venv" / ".freeproxy-acl-v2"
        os.link(victim, linked_marker)

        completed = subprocess.run(
            _powershell_acl_command(acl_script, home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert linked_marker.is_file()
        assert linked_marker.read_text(encoding="utf-8") == "marker victim\n"
        assert linked_marker.stat().st_nlink == 1
        assert victim.read_text(encoding="utf-8") == "marker victim\n"
        assert _acl_sddl(victim) == victim_sddl
        assert _windows_file_attributes(victim) == victim_attributes
        assert victim.stat().st_nlink == 1
        marker = home / ".freeproxy-acl-v2"
        assert marker.is_file()
        assert os.stat(marker).st_nlink == 1
        assert marker.read_text(encoding="utf-8").startswith("private-acl-v2|")
        assert not list((home / "venv").glob(".fp-*.tmp"))
    finally:
        _force_remove_tree(base)


@pytest.mark.parametrize(
    "relative",
    ["secrets/tokens.json", "config/providers.json", "state/gateway.log", ".env"],
)
@pytest.mark.skipif(os.name != "nt", reason="Windows ACL user data hard link rejection test")
def test_windows_acl_still_rejects_hardlinked_user_data(relative: str) -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "data"
        home.mkdir()
        linked = home / relative
        linked.parent.mkdir(parents=True, exist_ok=True)
        victim = base / "victim.txt"
        victim.write_text("user data\n", encoding="utf-8")
        icacls = _icacls_exe()
        subprocess.run(
            [icacls, str(victim), "/grant", "*S-1-1-0:F"],
            check=True,
            capture_output=True,
            text=True,
        )
        victim_sddl = _acl_sddl(victim)
        os.link(victim, linked)

        completed = subprocess.run(
            _powershell_acl_command(acl_script, home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode != 0, completed.stdout + completed.stderr
        assert "hard-linked" in (completed.stdout + completed.stderr).lower()
        assert victim.read_text(encoding="utf-8") == "user data\n"
        assert _acl_sddl(victim) == victim_sddl
        assert linked.read_text(encoding="utf-8") == "user data\n"
        assert linked.stat().st_nlink == 2
        assert victim.stat().st_nlink == 2
        assert not (home / ".freeproxy-acl-v2").exists()
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL unreadable hard link repair test")
def test_windows_acl_unreadable_hardlinked_venv_file_fails_closed_before_root_acl_write() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    linked = base / "data" / "venv" / "locked.pyd"
    try:
        home = base / "data"
        (home / "venv").mkdir(parents=True)
        victim = base / "victim.txt"
        victim.write_text("locked payload\n", encoding="utf-8")
        os.link(victim, linked)
        _run_powershell_acl_setup(
            base,
            "$ErrorActionPreference = 'Stop'\n"
            "$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User\n"
            "$target = $env:FP_ACL_SETUP_HARDLINK\n"
            "$security = New-Object System.Security.AccessControl.FileSecurity\n"
            "$security.SetOwner($me)\n"
            "$security.SetAccessRuleProtection($true, $false)\n"
            "$rule = New-Object System.Security.AccessControl.FileSystemAccessRule(\n"
            "  $me,\n"
            "  [System.Security.AccessControl.FileSystemRights]::ReadAttributes,\n"
            "  [System.Security.AccessControl.InheritanceFlags]::None,\n"
            "  [System.Security.AccessControl.PropagationFlags]::None,\n"
            "  [System.Security.AccessControl.AccessControlType]::Allow\n"
            ")\n"
            "$security.AddAccessRule($rule)\n"
            "[System.IO.File]::SetAccessControl($target, $security)\n",
            FP_ACL_SETUP_HARDLINK=linked,
        )
        root_sddl = _acl_sddl(home)
        child_sddl = _acl_sddl(linked)

        completed = subprocess.run(
            _powershell_acl_command(acl_script, home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode != 0, completed.stdout + completed.stderr
        output = (completed.stdout + completed.stderr).lower()
        assert "cannot open" in output or "access denied" in output, output
        assert _acl_sddl(home) == root_sddl
        assert _acl_sddl(linked) == child_sddl
        assert not (home / ".freeproxy-acl-v2").exists()
    finally:
        if linked.exists():
            _grant_current_user_full_control(linked)
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL hard link repair idempotence test")
def test_windows_acl_repaired_hardlink_tree_passes_second_run() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "data"
        target_dir = home / "venv" / "Lib"
        target_dir.mkdir(parents=True)
        victim = base / "victim.txt"
        victim.write_text("second run payload\n", encoding="utf-8")
        linked = target_dir / "module.py"
        os.link(victim, linked)
        acl_command = _powershell_acl_command(acl_script, home)
        for _ in range(2):
            completed = subprocess.run(
                acl_command,
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert completed.returncode == 0, completed.stdout + completed.stderr
            assert linked.read_text(encoding="utf-8") == "second run payload\n"
            assert linked.stat().st_nlink == 1
            assert victim.read_text(encoding="utf-8") == "second run payload\n"
            assert victim.stat().st_nlink == 1
        _assert_private_repaired_file(linked, home)
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows portable ACL profile upgrade test")
def test_windows_acl_upgrades_existing_portable_profile_with_hardlinked_venv() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "data"
        seeded = {
            ".env": "FP_API_KEYS=dummy-upgrade-key\n",
            "secrets/tokens.json": '{"token":"dummy"}\n',
            "config/providers.json": '{"providers":[]}\n',
            "state/gateway.log": "gateway started\n",
        }
        for relative, text in seeded.items():
            path = home / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        linked = home / "venv" / "Lib" / "module.py"
        linked.parent.mkdir(parents=True)
        victim = base / "victim.txt"
        victim.write_text("upgrade payload\n", encoding="utf-8")
        icacls = _icacls_exe()
        subprocess.run(
            [icacls, str(victim), "/grant", "*S-1-1-0:F"],
            check=True,
            capture_output=True,
            text=True,
        )
        victim_sddl = _acl_sddl(victim)
        os.link(victim, linked)
        acl_command = _powershell_acl_command(acl_script, home)
        for _ in range(2):
            completed = subprocess.run(
                acl_command,
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert completed.returncode == 0, completed.stdout + completed.stderr
            for relative, text in seeded.items():
                path = home / relative
                assert path.is_file()
                assert path.read_text(encoding="utf-8") == text
            assert linked.read_text(encoding="utf-8") == "upgrade payload\n"
            assert linked.stat().st_nlink == 1
            assert victim.read_text(encoding="utf-8") == "upgrade payload\n"
            assert _acl_sddl(victim) == victim_sddl
        _assert_private_repaired_file(linked, home)
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL inaccessible child fail-closed test")
def test_windows_acl_fails_closed_on_inaccessible_child_before_root_acl_write() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    child = base / "data" / "child.txt"
    child_content: str | None = None
    try:
        home = base / "data"
        home.mkdir()
        _run_powershell_acl_setup(
            base,
            "$ErrorActionPreference = 'Stop'\n"
            "$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User\n"
            "$homePath = $env:FP_ACL_SETUP_HOME\n"
            "$homeSecurity = New-Object System.Security.AccessControl.DirectorySecurity\n"
            "$homeSecurity.SetAccessRuleProtection($true, $false)\n"
            "$homeRule = New-Object System.Security.AccessControl.FileSystemAccessRule(\n"
            "  $me,\n"
            "  [System.Security.AccessControl.FileSystemRights]::FullControl,\n"
            "  [System.Security.AccessControl.InheritanceFlags]::None,\n"
            "  [System.Security.AccessControl.PropagationFlags]::None,\n"
            "  [System.Security.AccessControl.AccessControlType]::Allow\n"
            ")\n"
            "$homeSecurity.AddAccessRule($homeRule)\n"
            "[System.IO.Directory]::SetAccessControl($homePath, $homeSecurity)\n"
            "$childPath = Join-Path $homePath 'child.txt'\n"
            "[System.IO.File]::WriteAllText("
            '$childPath, "keep`n", [System.Text.UTF8Encoding]::new($false))\n'
            "$childSecurity = New-Object System.Security.AccessControl.FileSecurity\n"
            "$childSecurity.SetOwner($me)\n"
            "$childSecurity.SetAccessRuleProtection($false, $false)\n"
            "$systemRule = New-Object System.Security.AccessControl.FileSystemAccessRule(\n"
            "  [System.Security.Principal.SecurityIdentifier]::new('S-1-5-18'),\n"
            "  [System.Security.AccessControl.FileSystemRights]::FullControl,\n"
            "  [System.Security.AccessControl.InheritanceFlags]::None,\n"
            "  [System.Security.AccessControl.PropagationFlags]::None,\n"
            "  [System.Security.AccessControl.AccessControlType]::Allow\n"
            ")\n"
            "$childSecurity.AddAccessRule($systemRule)\n"
            "[System.IO.File]::SetAccessControl($childPath, $childSecurity)\n",
            FP_ACL_SETUP_HOME=home,
        )
        child = home / "child.txt"
        me = _powershell_acl_target_query(
            home,
            "[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value",
        ).strip()
        assert _acl_owner(child) == me
        assert _acl_sids(child) == {"S-1-5-18"}
        assert _powershell_acl_target_query(child, "$acl.AreAccessRulesProtected") == "False"
        root_sddl = _acl_sddl(home)
        child_sddl = _acl_sddl(child)

        completed = subprocess.run(
            _powershell_acl_command(acl_script, home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode != 0, completed.stdout + completed.stderr
        output = (completed.stdout + completed.stderr).lower()
        assert "cannot open" in output or "access denied" in output, output
        assert _acl_sddl(home) == root_sddl
        assert _acl_sddl(child) == child_sddl
        assert not (home / ".freeproxy-acl-v2").exists()
    finally:
        try:
            if child.exists():
                _grant_current_user_full_control(child)
                child_content = child.read_text(encoding="utf-8")
        finally:
            _force_remove_tree(base)
    assert child_content == "keep\n"


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL preflight access test")
def test_windows_acl_checks_normalization_rights_before_changing_root() -> None:
    base = _acl_test_dir()
    try:
        home = base / "data"
        home.mkdir()
        _run_powershell_acl_setup(
            base,
            "$ErrorActionPreference = 'Stop'\n"
            "$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User\n"
            "$child = Join-Path $env:FP_ACL_SETUP_HOME 'child.txt'\n"
            "[System.IO.File]::WriteAllText($child, 'keep')\n"
            "$acl = New-Object System.Security.AccessControl.FileSecurity\n"
            "$acl.SetOwner($me)\n"
            "$acl.SetAccessRuleProtection($true, $false)\n"
            "$allow = New-Object System.Security.AccessControl.FileSystemAccessRule("
            "$me, 'ReadAndExecute,ChangePermissions', 'Allow')\n"
            "$deny = New-Object System.Security.AccessControl.FileSystemAccessRule("
            "$me, 'TakeOwnership', 'Deny')\n"
            "$acl.AddAccessRule($allow)\n"
            "$acl.AddAccessRule($deny)\n"
            "[System.IO.File]::SetAccessControl($child, $acl)\n",
            FP_ACL_SETUP_HOME=home,
        )
        root_sddl = _acl_sddl(home)
        completed = subprocess.run(
            _powershell_acl_command(ROOT / "packaging/portable/restrict-acl.ps1", home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode != 0
        assert _acl_sddl(home) == root_sddl
        assert not (home / ".freeproxy-acl-v2").exists()
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL inaccessible directory fail-closed test")
def test_windows_acl_rejects_inaccessible_directory_with_hardlink_before_acl_write() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "data"
        home.mkdir()
        locked = home / "locked"
        locked.mkdir()
        victim = base / "victim-dir.txt"
        victim.write_text("victim dir link\n", encoding="utf-8")
        icacls = _icacls_exe()
        subprocess.run(
            [icacls, str(victim), "/grant", "*S-1-1-0:F"],
            check=True,
            capture_output=True,
            text=True,
        )
        os.link(victim, locked / "linked.txt")
        _run_powershell_acl_setup(
            base,
            "$ErrorActionPreference = 'Stop'\n"
            "$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User\n"
            "$homePath = $env:FP_ACL_SETUP_HOME\n"
            "$lockedPath = $env:FP_ACL_SETUP_LOCKED\n"
            "$lockedSecurity = New-Object System.Security.AccessControl.DirectorySecurity\n"
            "$lockedSecurity.SetAccessRuleProtection($false, $false)\n"
            "$lockedRule = New-Object System.Security.AccessControl.FileSystemAccessRule(\n"
            "  [System.Security.Principal.SecurityIdentifier]::new('S-1-5-18'),\n"
            "  [System.Security.AccessControl.FileSystemRights]::FullControl,\n"
            "  [System.Security.AccessControl.InheritanceFlags]::ContainerInherit,\n"
            "  [System.Security.AccessControl.PropagationFlags]::None,\n"
            "  [System.Security.AccessControl.AccessControlType]::Allow\n"
            ")\n"
            "$lockedSecurity.AddAccessRule($lockedRule)\n"
            "[System.IO.Directory]::SetAccessControl($lockedPath, $lockedSecurity)\n"
            "$homeSecurity = New-Object System.Security.AccessControl.DirectorySecurity\n"
            "$homeSecurity.SetAccessRuleProtection($true, $false)\n"
            "$homeRule = New-Object System.Security.AccessControl.FileSystemAccessRule(\n"
            "  $me,\n"
            "  [System.Security.AccessControl.FileSystemRights]::FullControl,\n"
            "  [System.Security.AccessControl.InheritanceFlags]::None,\n"
            "  [System.Security.AccessControl.PropagationFlags]::None,\n"
            "  [System.Security.AccessControl.AccessControlType]::Allow\n"
            ")\n"
            "$homeSecurity.AddAccessRule($homeRule)\n"
            "[System.IO.Directory]::SetAccessControl($homePath, $homeSecurity)\n",
            FP_ACL_SETUP_HOME=home,
            FP_ACL_SETUP_LOCKED=locked,
        )
        assert "S-1-1-0" in _acl_sids(victim)
        assert _acl_sids(locked) == {"S-1-5-18"}
        assert _powershell_acl_target_query(locked, "$acl.AreAccessRulesProtected") == "False"
        root_sddl = _acl_sddl(home)
        locked_sddl = _acl_sddl(locked)
        victim_sddl = _acl_sddl(victim)
        victim_content = victim.read_text(encoding="utf-8")

        try:
            completed = subprocess.run(
                _powershell_acl_command(acl_script, home),
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert completed.returncode != 0, completed.stdout + completed.stderr
            output = (completed.stdout + completed.stderr).lower()
            assert "cannot open" in output or "access denied" in output, output
            assert _acl_sddl(home) == root_sddl
            assert _acl_sddl(locked) == locked_sddl
            assert _acl_sddl(victim) == victim_sddl
            assert victim.read_text(encoding="utf-8") == victim_content
            assert not (home / ".freeproxy-acl-v2").exists()
        finally:
            if locked.exists():
                _grant_current_user_full_control(locked)
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL inaccessible hardlinked file test")
def test_windows_acl_rejects_inaccessible_hardlinked_file_before_acl_write() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "data"
        home.mkdir()
        victim = base / "victim-file.txt"
        victim.write_text("victim file link\n", encoding="utf-8")
        hardlink = home / "hard.txt"
        os.link(victim, hardlink)
        _run_powershell_acl_setup(
            base,
            "$ErrorActionPreference = 'Stop'\n"
            "$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User\n"
            "$homePath = $env:FP_ACL_SETUP_HOME\n"
            "$hardPath = $env:FP_ACL_SETUP_HARDLINK\n"
            "$hardSecurity = New-Object System.Security.AccessControl.FileSecurity\n"
            "$hardSecurity.SetAccessRuleProtection($false, $false)\n"
            "$hardRule = New-Object System.Security.AccessControl.FileSystemAccessRule(\n"
            "  [System.Security.Principal.SecurityIdentifier]::new('S-1-5-18'),\n"
            "  [System.Security.AccessControl.FileSystemRights]::FullControl,\n"
            "  [System.Security.AccessControl.InheritanceFlags]::None,\n"
            "  [System.Security.AccessControl.PropagationFlags]::None,\n"
            "  [System.Security.AccessControl.AccessControlType]::Allow\n"
            ")\n"
            "$hardSecurity.AddAccessRule($hardRule)\n"
            "[System.IO.File]::SetAccessControl($hardPath, $hardSecurity)\n"
            "$homeSecurity = New-Object System.Security.AccessControl.DirectorySecurity\n"
            "$homeSecurity.SetAccessRuleProtection($true, $false)\n"
            "$homeRule = New-Object System.Security.AccessControl.FileSystemAccessRule(\n"
            "  $me,\n"
            "  [System.Security.AccessControl.FileSystemRights]::FullControl,\n"
            "  [System.Security.AccessControl.InheritanceFlags]::None,\n"
            "  [System.Security.AccessControl.PropagationFlags]::None,\n"
            "  [System.Security.AccessControl.AccessControlType]::Allow\n"
            ")\n"
            "$homeSecurity.AddAccessRule($homeRule)\n"
            "[System.IO.Directory]::SetAccessControl($homePath, $homeSecurity)\n",
            FP_ACL_SETUP_HOME=home,
            FP_ACL_SETUP_HARDLINK=hardlink,
        )
        assert _acl_sids(hardlink) == {"S-1-5-18"}
        assert _acl_sids(victim) == {"S-1-5-18"}
        root_sddl = _acl_sddl(home)
        victim_sddl = _acl_sddl(victim)

        try:
            completed = subprocess.run(
                _powershell_acl_command(acl_script, home),
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert completed.returncode != 0, completed.stdout + completed.stderr
            output = (completed.stdout + completed.stderr).lower()
            assert "cannot open" in output or "access denied" in output, output
            assert _acl_sddl(home) == root_sddl
            assert _acl_sddl(victim) == victim_sddl
            assert not (home / ".freeproxy-acl-v2").exists()
        finally:
            if victim.exists():
                _grant_current_user_full_control(victim)
        assert victim.read_text(encoding="utf-8") == "victim file link\n"
        assert hardlink.stat().st_nlink == 2
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL dangerous-root test")
def test_windows_acl_rejects_dangerous_profile_roots_with_synthetic_env() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        profile = base / "profile"
        local = profile / "AppData" / "Local"
        roaming = profile / "AppData" / "Roaming"
        temp_root = local / "Temp"
        safe_target = local / "FreeProxyAPI" / "data"
        safe_temp_target = temp_root / "opencode" / "data"
        for directory in (safe_target, safe_temp_target, roaming):
            directory.mkdir(parents=True, exist_ok=True)
        environment = dict(os.environ)
        environment["USERPROFILE"] = str(profile)
        environment["LOCALAPPDATA"] = str(local)
        environment["APPDATA"] = str(roaming)
        environment["TEMP"] = str(temp_root)
        environment["TMP"] = str(temp_root)
        for dangerous in (profile, local, roaming, profile / "AppData", temp_root, base):
            completed = subprocess.run(
                _powershell_acl_command(acl_script, dangerous),
                env=environment,
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert completed.returncode != 0, f"{dangerous}: {completed.stdout}{completed.stderr}"
            output = (completed.stdout + completed.stderr).lower()
            assert "refusing to change acls" in output, output
            assert not (dangerous / ".freeproxy-acl-v2").exists()
        for safe in (safe_target, safe_temp_target):
            completed = subprocess.run(
                _powershell_acl_command(acl_script, safe),
                env=environment,
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert completed.returncode == 0, f"{safe}: {completed.stdout}{completed.stderr}"
            assert (safe / ".freeproxy-acl-v2").is_file()
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL 8.3 alias test")
def test_windows_acl_dangerous_root_rejects_8dot3_alias() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        profile = base / "profile"
        local = profile / "AppData" / "Local"
        roaming = profile / "AppData" / "Roaming"
        temp_root = local / "Temp"
        for directory in (local, roaming, temp_root):
            directory.mkdir(parents=True, exist_ok=True)
        short_profile = _windows_short_path(profile)
        if short_profile.lower() == str(profile).lower():
            pytest.skip("8.3 short path alias was not generated for this temp path")
        assert short_profile.lower() != str(profile).lower()
        environment = dict(os.environ)
        environment["USERPROFILE"] = str(profile)
        environment["LOCALAPPDATA"] = str(local)
        environment["APPDATA"] = str(roaming)
        environment["TEMP"] = str(temp_root)
        environment["TMP"] = str(temp_root)
        # Short alias as candidate, long env path.
        completed = subprocess.run(
            _powershell_acl_command(acl_script, Path(short_profile)),
            env=environment,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode != 0, completed.stdout + completed.stderr
        assert "refusing to change acls" in (completed.stdout + completed.stderr).lower()
        assert not (profile / ".freeproxy-acl-v2").exists()
        # Long candidate, short alias in protected env.
        short_environment = dict(environment)
        short_environment["USERPROFILE"] = short_profile
        completed = subprocess.run(
            _powershell_acl_command(acl_script, profile),
            env=short_environment,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode != 0, completed.stdout + completed.stderr
        assert "refusing to change acls" in (completed.stdout + completed.stderr).lower()
        assert not (profile / ".freeproxy-acl-v2").exists()
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL junction test")
def test_windows_acl_rejects_junction_ancestor() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        outside = base / "outside"
        target_data = outside / "data"
        target_data.mkdir(parents=True)
        link = base / "link"
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
            capture_output=True,
            text=True,
        )
        assert created.returncode == 0, created.stdout + created.stderr
        try:
            completed = subprocess.run(
                _powershell_acl_command(acl_script, link / "data"),
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert completed.returncode != 0, completed.stdout + completed.stderr
            output = (completed.stdout + completed.stderr).lower()
            assert "reparse" in output or "symbolic link or junction" in output
            assert not (target_data / ".freeproxy-acl-v2").exists()
        finally:
            subprocess.run(["cmd", "/c", "rmdir", str(link)], capture_output=True, text=True)
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL junction test")
def test_windows_acl_rejects_junction_child() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "home"
        outside = base / "outside"
        home.mkdir()
        outside.mkdir()
        (outside / "keep.txt").write_text("keep\n", encoding="utf-8")
        link = home / "linked"
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
            capture_output=True,
            text=True,
        )
        assert created.returncode == 0, created.stdout + created.stderr
        try:
            completed = subprocess.run(
                _powershell_acl_command(acl_script, home),
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert completed.returncode != 0, completed.stdout + completed.stderr
            output = (completed.stdout + completed.stderr).lower()
            assert "reparse" in output
            assert not (outside / ".freeproxy-acl-v2").exists()
            assert not (home / ".freeproxy-acl-v2").exists()
        finally:
            subprocess.run(["cmd", "/c", "rmdir", str(link)], capture_output=True, text=True)
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL v2 marker test")
def test_windows_acl_cyrillic_marker_v2_always_repairs() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "данные-кириллица"
        home.mkdir()
        files: list[Path] = []
        for index in range(100):
            folder = home / f"папка-{index % 10}"
            folder.mkdir(exist_ok=True)
            item = folder / f"file-{index}.txt"
            item.write_text("x\n", encoding="utf-8")
            files.append(item)
        icacls = _icacls_exe()
        child = files[0]
        subprocess.run(
            [icacls, str(child), "/inheritance:r", "/grant", "*S-1-1-0:F"],
            check=True,
            capture_output=True,
            text=True,
        )
        started = time.monotonic()
        first = subprocess.run(
            _powershell_acl_command(acl_script, home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        first_seconds = time.monotonic() - started
        assert first.returncode == 0, first.stdout + first.stderr
        marker = home / ".freeproxy-acl-v2"
        assert marker.is_file()
        raw_marker = marker.read_bytes()
        assert not raw_marker.startswith(b"\xef\xbb\xbf")
        marker_text = raw_marker.decode("utf-8")
        parts = marker_text.rstrip("\n").split("|", 2)
        assert parts[0] == "private-acl-v2"
        assert os.path.samefile(parts[2], home)
        assert os.path.normcase(parts[2]) == os.path.normcase(_windows_long_path(home))
        me = _powershell_acl_target_query(
            home,
            "[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value",
        ).strip()
        assert parts[1] == me
        assert _acl_owner(marker) in {me, "S-1-5-18", "S-1-5-32-544"}
        assert _acl_owner(home) in {me, "S-1-5-18", "S-1-5-32-544"}
        assert "S-1-1-0" not in _acl_sids(child)

        subprocess.run(
            [icacls, str(child), "/grant", "*S-1-1-0:F"],
            check=True,
            capture_output=True,
            text=True,
        )
        legacy = home / ".freeproxy-acl-v1"
        legacy.write_text("private-acl-v1|legacy|old\n", encoding="utf-8")
        assert "S-1-1-0" in _acl_sids(child)
        started = time.monotonic()
        second = subprocess.run(
            _powershell_acl_command(acl_script, home),
            capture_output=True,
            text=True,
            timeout=30,
        )
        second_seconds = time.monotonic() - started
        assert second.returncode == 0, second.stdout + second.stderr
        # Every invocation walks all descendants: the weakened child is fixed
        # and the marker is rewritten (never used as a skip).
        assert "S-1-1-0" not in _acl_sids(child)
        assert not legacy.exists()
        assert marker.read_bytes().decode("utf-8") == marker_text
        print(f"acl timings: first={first_seconds:.2f}s second={second_seconds:.2f}s")
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL extended-prefix test")
def test_windows_acl_accepts_extended_prefix_and_rejects_protected_extended() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "data"
        home.mkdir()
        extended_home = Path("\\\\?\\" + str(home))
        completed = subprocess.run(
            _powershell_acl_command(acl_script, extended_home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        marker = home / ".freeproxy-acl-v2"
        assert marker.is_file()
        marker_text = marker.read_text(encoding="utf-8")
        parts = marker_text.rstrip("\n").split("|", 2)
        assert parts[0] == "private-acl-v2"
        assert os.path.samefile(parts[2], home)
        assert "\\\\?\\" not in parts[2]

        profile = base / "profile"
        local = profile / "AppData" / "Local"
        roaming = profile / "AppData" / "Roaming"
        temp_root = local / "Temp"
        for directory in (local, roaming, temp_root):
            directory.mkdir(parents=True, exist_ok=True)
        environment = dict(os.environ)
        environment["USERPROFILE"] = str(profile)
        environment["LOCALAPPDATA"] = str(local)
        environment["APPDATA"] = str(roaming)
        environment["TEMP"] = str(temp_root)
        environment["TMP"] = str(temp_root)
        protected_extended = Path("\\\\?\\" + str(profile))
        completed = subprocess.run(
            _powershell_acl_command(acl_script, protected_extended),
            env=environment,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode != 0, completed.stdout + completed.stderr
        output = (completed.stdout + completed.stderr).lower()
        assert "refusing to change acls" in output, output
        assert not (profile / ".freeproxy-acl-v2").exists()
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL subst alias test")
def test_windows_acl_rejects_subst_aliases() -> None:
    letter = _free_drive_letter()
    if letter is None:
        pytest.skip("no free drive letter for subst alias test")
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    subst_root = f"{letter}:"
    try:
        data = base / "data"
        profile = base / "profile"
        (profile / "AppData" / "Local").mkdir(parents=True)
        (profile / "AppData" / "Roaming").mkdir(parents=True)
        data.mkdir()
        created = subprocess.run(
            ["subst", subst_root, str(base)],
            capture_output=True,
            text=True,
        )
        assert created.returncode == 0, created.stdout + created.stderr
        try:
            completed = subprocess.run(
                _powershell_acl_command(acl_script, Path(f"{letter}:\\data")),
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert completed.returncode != 0, completed.stdout + completed.stderr
            output = (completed.stdout + completed.stderr).lower()
            assert "reparse" in output or "symbolic link or junction" in output
            assert not (data / ".freeproxy-acl-v2").exists()

            environment = dict(os.environ)
            environment["USERPROFILE"] = str(profile)
            environment["LOCALAPPDATA"] = str(profile / "AppData" / "Local")
            environment["APPDATA"] = str(profile / "AppData" / "Roaming")
            environment["TEMP"] = str(profile / "AppData" / "Local" / "Temp")
            environment["TMP"] = str(profile / "AppData" / "Local" / "Temp")
            completed = subprocess.run(
                _powershell_acl_command(acl_script, Path(f"{letter}:\\profile")),
                env=environment,
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert completed.returncode != 0, completed.stdout + completed.stderr
            output = (completed.stdout + completed.stderr).lower()
            assert "reparse" in output or "symbolic link or junction" in output
            assert not (profile / ".freeproxy-acl-v2").exists()
        finally:
            cleanup = subprocess.run(
                ["subst", subst_root, "/D"],
                capture_output=True,
                text=True,
            )
            assert cleanup.returncode == 0, cleanup.stdout + cleanup.stderr
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows delete-data helper test")
def test_windows_delete_app_data_stops_fake_process_and_removes_dir() -> None:
    helper = ROOT / "packaging/portable/delete-app-data.ps1"
    base = _acl_test_dir()
    process = None
    try:
        data = base / "FreeProxyAPI" / "data"
        fake_dir = data / "runtime" / "python"
        fake_dir.mkdir(parents=True)
        fake_exe = fake_dir / "fake-gateway.exe"
        shutil.copy2(Path(os.environ["SYSTEMROOT"]) / "System32" / "ping.exe", fake_exe)
        short_base = _windows_short_path(base)
        short_exe = _windows_short_path(fake_exe)
        environment = dict(os.environ)
        environment["LOCALAPPDATA"] = (
            short_base if short_base.lower() != str(base).lower() else str(base)
        )
        launch_exe = short_exe if short_exe.lower() != str(fake_exe).lower() else str(fake_exe)
        process = subprocess.Popen(
            [launch_exe, "-n", "60", "127.0.0.1"],
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        time.sleep(0.7)
        assert process.poll() is None
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(helper),
                "-DataDir",
                str(data),
            ],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        process.wait(timeout=10)
        assert process.returncode is not None and process.returncode != 0
        assert not data.exists()
        assert (base / "FreeProxyAPI").is_dir()

        wrong = base / "wrong"
        wrong.mkdir()
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(helper),
                "-DataDir",
                str(wrong),
            ],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert completed.returncode != 0
        assert "Refusing to delete unexpected data directory" in (
            completed.stdout + completed.stderr
        )
        assert wrong.is_dir()

        linked_data = base / "FreeProxyAPI" / "data"
        linked_data.mkdir(parents=True)
        outside = base / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep\n", encoding="utf-8")
        link = linked_data / "linked"
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
            capture_output=True,
            text=True,
        )
        assert created.returncode == 0, created.stdout + created.stderr
        try:
            completed = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(helper),
                    "-DataDir",
                    str(linked_data),
                ],
                env=environment,
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert completed.returncode != 0
            output = (completed.stdout + completed.stderr).lower()
            assert "reparse" in output or "symbolic link or junction" in output
            assert linked_data.exists()
            assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep\n"
        finally:
            subprocess.run(["cmd", "/c", "rmdir", str(link)], capture_output=True, text=True)
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows delete-data process selection test")
def test_windows_delete_app_data_does_not_kill_external_descendants() -> None:
    base = _acl_test_dir()
    try:
        data = base / "FreeProxyAPI" / "data"
        data.mkdir(parents=True)
        inside = data / "gateway.exe"
        outside = base / "terminal.exe"
        inside.write_text("test", encoding="utf-8")
        outside.write_text("test", encoding="utf-8")
        fake_kill = base / "taskkill.ps1"
        log = base / "kill-args.txt"
        fake_kill.write_text(
            "param([Parameter(ValueFromRemainingArguments = $true)]$Rest)\n"
            "[System.IO.File]::WriteAllText($env:FP_KILL_LOG, ($Rest -join ' '))\n",
            encoding="utf-8-sig",
        )
        wrapper = base / "process-wrapper.ps1"
        wrapper.write_text(
            "$ErrorActionPreference = 'Stop'\n"
            "$script:listed = $false\n"
            "function Get-CimInstance {\n"
            "  param([string]$ClassName)\n"
            "  if ($script:listed) { return }\n"
            "  $script:listed = $true\n"
            "  [pscustomobject]@{ ProcessId = 12345; ExecutablePath = $env:FP_INSIDE }\n"
            "  [pscustomobject]@{ ProcessId = 12346; ParentProcessId = 12345;"
            " ExecutablePath = $env:FP_OUTSIDE }\n"
            "}\n"
            "function Join-Path {\n"
            "  param([string]$Path, [string]$ChildPath)\n"
            "  if ($ChildPath -eq 'System32\\taskkill.exe') { return $env:FP_KILL_SCRIPT }\n"
            "  Microsoft.PowerShell.Management\\Join-Path -Path $Path -ChildPath $ChildPath\n"
            "}\n"
            "& $env:FP_HELPER -DataDir $env:FP_DATA\n"
            "if ($LASTEXITCODE -is [int]) { exit $LASTEXITCODE }\n"
            "exit 0\n",
            encoding="utf-8-sig",
        )
        environment = dict(os.environ)
        environment.update(
            LOCALAPPDATA=str(base),
            FP_INSIDE=str(inside),
            FP_OUTSIDE=str(outside),
            FP_KILL_LOG=str(log),
            FP_KILL_SCRIPT=str(fake_kill),
            FP_HELPER=str(ROOT / "packaging/portable/delete-app-data.ps1"),
            FP_DATA=str(data),
        )
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(wrapper),
            ],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert log.read_text(encoding="utf-8-sig") == "/PID 12345 /F"
        assert not data.exists()
        assert outside.is_file()
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows delete-data slow snapshot test")
def test_windows_delete_app_data_starts_stop_timeout_after_first_kill() -> None:
    helper = ROOT / "packaging/portable/delete-app-data.ps1"
    base = _acl_test_dir()
    process = None
    try:
        data = base / "FreeProxyAPI" / "data"
        fake_dir = data / "runtime" / "python"
        fake_dir.mkdir(parents=True)
        fake_exe = fake_dir / "fake-gateway.exe"
        shutil.copy2(Path(os.environ["SYSTEMROOT"]) / "System32" / "ping.exe", fake_exe)
        short_base = _windows_short_path(base)
        short_exe = _windows_short_path(fake_exe)
        environment = dict(os.environ)
        environment["LOCALAPPDATA"] = (
            short_base if short_base.lower() != str(base).lower() else str(base)
        )
        launch_exe = short_exe if short_exe.lower() != str(fake_exe).lower() else str(fake_exe)
        process = subprocess.Popen(
            [launch_exe, "-n", "60", "127.0.0.1"],
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        time.sleep(0.7)
        assert process.poll() is None
        wrapper = base / "slow-cim-wrapper.ps1"
        wrapper.write_text(
            "$ErrorActionPreference = 'Stop'\n"
            "$script:slept = $false\n"
            "function Get-CimInstance {\n"
            "  param([string]$ClassName)\n"
            "  if (-not $script:slept) {\n"
            "    $script:slept = $true\n"
            "    Start-Sleep -Milliseconds 3000\n"
            "  }\n"
            "  Microsoft.PowerShell.Management\\Get-CimInstance -ClassName $ClassName @args\n"
            "}\n"
            "& $env:FP_DELETE_HELPER -DataDir $env:FP_DELETE_DATA -StopTimeoutSeconds 1\n"
            "if ($LASTEXITCODE -is [int]) { exit $LASTEXITCODE }\n"
            "exit 0\n",
            encoding="utf-8-sig",
        )
        environment["FP_DELETE_HELPER"] = str(helper)
        environment["FP_DELETE_DATA"] = str(data)
        started = time.monotonic()
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(wrapper),
            ],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )
        elapsed = time.monotonic() - started
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert elapsed < 12, f"slow snapshot run took {elapsed:.1f}s"
        process.wait(timeout=10)
        assert process.returncode is not None and process.returncode != 0
        assert not data.exists()
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows delete-data timeout test")
def test_windows_delete_app_data_stop_timeout_uses_configured_seconds() -> None:
    helper = ROOT / "packaging/portable/delete-app-data.ps1"
    base = _acl_test_dir()
    try:
        data = base / "FreeProxyAPI" / "data"
        fake_dir = data / "runtime" / "python"
        fake_dir.mkdir(parents=True)
        fake_exe = fake_dir / "fake-gateway.exe"
        fake_exe.write_text("fake process\n", encoding="utf-8")
        short_base = _windows_short_path(base)
        environment = dict(os.environ)
        environment["LOCALAPPDATA"] = (
            short_base if short_base.lower() != str(base).lower() else str(base)
        )
        fake_taskkill = base / "fake-taskkill.ps1"
        fake_taskkill.write_text(
            "param([Parameter(ValueFromRemainingArguments = $true)]$Rest)\nexit 0\n",
            encoding="utf-8-sig",
        )
        wrapper = base / "fake-process-wrapper.ps1"
        wrapper.write_text(
            "$ErrorActionPreference = 'Stop'\n"
            "function Get-CimInstance {\n"
            "  param([string]$ClassName)\n"
            "  [pscustomobject]@{\n"
            "    ProcessId = 999999\n"
            "    ExecutablePath = $env:FP_DELETE_FAKE_EXE\n"
            "  }\n"
            "}\n"
            "function Join-Path {\n"
            "  param([string]$Path, [string]$ChildPath)\n"
            "  if ($ChildPath -eq 'System32\\taskkill.exe') {\n"
            "    return $env:FP_DELETE_FAKE_TASKKILL\n"
            "  }\n"
            "  Microsoft.PowerShell.Management\\Join-Path -Path $Path -ChildPath $ChildPath\n"
            "}\n"
            "& $env:FP_DELETE_HELPER -DataDir $env:FP_DELETE_DATA -StopTimeoutSeconds 1\n"
            "if ($LASTEXITCODE -is [int]) { exit $LASTEXITCODE }\n"
            "exit 0\n",
            encoding="utf-8-sig",
        )
        environment["FP_DELETE_HELPER"] = str(helper)
        environment["FP_DELETE_DATA"] = str(data)
        environment["FP_DELETE_FAKE_EXE"] = str(fake_exe)
        environment["FP_DELETE_FAKE_TASKKILL"] = str(fake_taskkill)
        started = time.monotonic()
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(wrapper),
            ],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )
        elapsed = time.monotonic() - started
        assert completed.returncode != 0, completed.stdout + completed.stderr
        output = completed.stdout + completed.stderr
        assert "Processes still running from data directory (PIDs 999999)." in output
        assert data.is_dir()
        assert fake_exe.is_file()
        assert elapsed < 8, f"stop timeout took {elapsed:.1f}s instead of about 1s"
        rejected = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(helper),
                "-DataDir",
                str(data),
                "-StopTimeoutSeconds",
                "0",
            ],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert rejected.returncode != 0, rejected.stdout + rejected.stderr
        assert "StopTimeoutSeconds" in (rejected.stdout + rejected.stderr)
        assert data.is_dir()
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows delete-data junction test")
def test_windows_delete_app_data_rejects_junction_data_dir() -> None:
    helper = ROOT / "packaging/portable/delete-app-data.ps1"
    base = _acl_test_dir()
    try:
        local = base / "local"
        local.mkdir()
        outside = base / "outside"
        outside.mkdir()
        sentinel = outside / "sentinel.txt"
        sentinel.write_text("keep\n", encoding="utf-8")
        install = local / "FreeProxyAPI"
        install.mkdir()
        data_link = install / "data"
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(data_link), str(outside)],
            capture_output=True,
            text=True,
        )
        assert created.returncode == 0, created.stdout + created.stderr
        try:
            environment = dict(os.environ)
            environment["LOCALAPPDATA"] = str(local)
            completed = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(helper),
                    "-DataDir",
                    str(data_link),
                ],
                env=environment,
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert completed.returncode != 0, completed.stdout + completed.stderr
            output = (completed.stdout + completed.stderr).lower()
            assert "reparse" in output or "junction" in output or "symbolic link" in output
            assert outside.is_dir()
            assert sentinel.read_text(encoding="utf-8") == "keep\n"
        finally:
            subprocess.run(["cmd", "/c", "rmdir", str(data_link)], capture_output=True, text=True)

        local2 = base / "local2"
        local2.mkdir()
        outside_parent = base / "outside-parent"
        (outside_parent / "data").mkdir(parents=True)
        sentinel2 = outside_parent / "data" / "sentinel.txt"
        sentinel2.write_text("keep\n", encoding="utf-8")
        parent_link = local2 / "FreeProxyAPI"
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(parent_link), str(outside_parent)],
            capture_output=True,
            text=True,
        )
        assert created.returncode == 0, created.stdout + created.stderr
        try:
            environment = dict(os.environ)
            environment["LOCALAPPDATA"] = str(local2)
            completed = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(helper),
                    "-DataDir",
                    str(parent_link / "data"),
                ],
                env=environment,
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert completed.returncode != 0, completed.stdout + completed.stderr
            output = (completed.stdout + completed.stderr).lower()
            assert "reparse" in output or "junction" in output or "symbolic link" in output
            assert (outside_parent / "data").is_dir()
            assert sentinel2.read_text(encoding="utf-8") == "keep\n"
        finally:
            subprocess.run(["cmd", "/c", "rmdir", str(parent_link)], capture_output=True, text=True)
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL null DACL test")
def test_windows_acl_repairs_null_dacl_child() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "data"
        child_dir = home / "child"
        child_dir.mkdir(parents=True)
        child_file = child_dir / "file.txt"
        child_file.write_text("keep\n", encoding="utf-8")
        probe = base / "set_null_dacl.ps1"
        probe.write_text(
            "param([string]$Path)\n"
            "$ErrorActionPreference = 'Stop'\n"
            "Add-Type -TypeDefinition @'\n"
            "using System;\n"
            "using System.Runtime.InteropServices;\n"
            "public static class NullDaclNative {\n"
            '  [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]\n'
            "  static extern uint SetNamedSecurityInfoW(string pObjectName, int ObjectType,"
            " uint SecurityInfo, IntPtr psidOwner, IntPtr psidGroup, IntPtr pDacl, IntPtr pSacl);\n"
            "  public static void SetNull(string path) {\n"
            "    uint err = SetNamedSecurityInfoW(path, 1, 0x4, IntPtr.Zero, IntPtr.Zero,"
            " IntPtr.Zero, IntPtr.Zero);\n"
            "    if (err != 0) throw new System.ComponentModel.Win32Exception((int)err);\n"
            "  }\n"
            "}\n"
            "'@\n"
            "[NullDaclNative]::SetNull($Path)\n",
            encoding="utf-8",
        )
        for target in (child_dir, child_file):
            nulled = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(probe),
                    "-Path",
                    str(target),
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert nulled.returncode == 0, nulled.stdout + nulled.stderr
        completed = subprocess.run(
            _powershell_acl_command(acl_script, home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        me = _powershell_acl_target_query(
            home,
            "[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value",
        ).strip()
        allowed = {me, "S-1-5-18", "S-1-5-32-544"}
        for target in (child_dir, child_file):
            assert _acl_owner(target) in allowed
            sids = _acl_sids(target)
            assert sids and sids <= allowed, sids
        assert child_file.read_text(encoding="utf-8") == "keep\n"
    finally:
        _force_remove_tree(base)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL legacy marker test")
def test_windows_acl_old_v1_marker_forces_full_repair_and_is_removed() -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    base = _acl_test_dir()
    try:
        home = base / "legacy-home"
        child = home / "secrets" / "tokens.txt"
        child.parent.mkdir(parents=True)
        child.write_text("keep\n", encoding="utf-8")
        icacls = _icacls_exe()
        subprocess.run(
            [icacls, str(child), "/inheritance:r", "/grant", "*S-1-1-0:F"],
            check=True,
            capture_output=True,
            text=True,
        )
        old_marker = home / ".freeproxy-acl-v1"
        old_marker.write_text("private-acl-v1|legacy|old\n", encoding="utf-8")
        completed = subprocess.run(
            _powershell_acl_command(acl_script, home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert (home / ".freeproxy-acl-v2").is_file()
        assert not old_marker.exists()
        assert "S-1-1-0" not in _acl_sids(child)
    finally:
        _force_remove_tree(base)
