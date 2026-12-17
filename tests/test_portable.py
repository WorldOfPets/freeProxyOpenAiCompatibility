from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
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


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL integration test")
def test_windows_acl_normalizes_preexisting_protected_children(
    tmp_path: Path,
) -> None:
    acl_script = ROOT / "packaging/portable/restrict-acl.ps1"
    home = tmp_path / "private-home"
    secrets = home / "secrets"
    nested = secrets / "legacy"
    nested.mkdir(parents=True)
    env_file = home / ".env"
    token_file = nested / "tokens.json"
    env_file.write_text("FP_API_KEYS=keep-this\n", encoding="utf-8")
    token_file.write_text('{"token":"keep-this"}\n', encoding="utf-8")

    everyone = "*S-1-1-0"
    subprocess.run(
        ["icacls.exe", str(home), "/grant", f"{everyone}:(OI)(CI)F", "/T", "/C"],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["icacls.exe", str(env_file), "/inheritance:r", "/grant", f"{everyone}:F"],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["icacls.exe", str(token_file), "/inheritance:r", "/grant", f"{everyone}:F"],
        check=True,
        capture_output=True,
        text=True,
    )

    acl_command = [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(acl_script),
        "-Path",
        str(home),
    ]
    # First invocation recursively repairs ACLs; the second validates the
    # trusted-marker fast path without relying on the PowerShell Get-Acl module.
    for _ in range(2):
        subprocess.run(
            acl_command,
            check=True,
            capture_output=True,
            text=True,
        )

    check_acl = r"""
$ErrorActionPreference = 'Stop'
$blocked = @('S-1-1-0', 'S-1-5-11', 'S-1-5-32-545')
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
    assert (home / ".freeproxy-acl-v1").is_file()
