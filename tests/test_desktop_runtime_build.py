from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import stat
import sys
import tarfile
import urllib.parse
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
DESKTOP_DIR = ROOT / "packaging" / "desktop"

pytestmark = pytest.mark.skipif(
    sys.platform not in ("win32", "linux"),
    reason="desktop runtime builds only on Windows and Linux",
)


def _load(name: str, filename: str) -> Any:
    path = DESKTOP_DIR / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


build_runtime = _load("desktop_build_runtime", "build_runtime.py")
smoke_runtime = _load("desktop_smoke_runtime", "smoke_runtime.py")


ALLOWED_ARCHIVE_URL = (
    "https://github.com/astral-sh/python-build-standalone/releases/download/20261215/archive.tar.gz"
)


def _tar_gz(members: list[tuple[str, bytes | None, str, int]]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data, kind, mode in members:
            info = tarfile.TarInfo(name)
            info.mode = mode
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = (data or b"target").decode("utf-8")
                archive.addfile(info)
            elif kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = (data or b"target").decode("utf-8")
                archive.addfile(info)
            elif kind == "fifo":
                info.type = tarfile.FIFOTYPE
                archive.addfile(info)
            else:
                payload = data or b""
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Pins and platform mapping


def test_runtime_pins_schema_and_expected_values() -> None:
    pins = build_runtime.load_pins()

    assert pins["schema_version"] == 1
    assert pins["release"] == "20261215"
    assert pins["python_version"] == "3.12.16"
    assert pins["variant"] == "install_only_stripped"
    expected = {
        "linux-x64": (
            "x86_64-unknown-linux-gnu",
            31_010_528,
            "482ab7e324d42b0701f9ae88a8a86e9591b84a9a89d69e91d760796474609aad",
        ),
        "windows-x64": (
            "x86_64-pc-windows-msvc",
            22_404_750,
            "51ce1061f62891598a63d3adefd55d4e6381ac82f2d2dbc7fe352511789831da",
        ),
    }
    for platform_key, (triple, size, sha256) in expected.items():
        asset = build_runtime.asset_for(platform_key, pins)
        assert asset["platform"] == platform_key.split("-")[0]
        assert asset["arch"] == "x64"
        assert asset["triple"] == triple
        assert asset["size"] == size
        assert asset["sha256"] == sha256
        assert len(asset["sha256"]) == 64
        assert asset["filename"].startswith("cpython-3.12.16+20261215-")
        assert triple in asset["filename"]
        assert asset["url"].startswith(
            "https://github.com/astral-sh/python-build-standalone/releases/download/20261215/"
        )
        assert urllib.parse.unquote(asset["url"]).endswith("/" + asset["filename"])


def test_pins_validation_rejects_bad_files(tmp_path: Path) -> None:
    with pytest.raises(build_runtime.BuildError):
        build_runtime.load_pins(tmp_path / "missing.json")
    bad = tmp_path / "pins.json"
    bad.write_text("{broken", encoding="utf-8")
    with pytest.raises(build_runtime.BuildError):
        build_runtime.load_pins(bad)
    pins = json.loads((DESKTOP_DIR / "runtime_pins.json").read_text(encoding="utf-8"))
    pins["assets"]["linux-x64"]["sha256"] = "abc"
    bad.write_text(json.dumps(pins), encoding="utf-8")
    with pytest.raises(build_runtime.BuildError):
        build_runtime.load_pins(bad)


def test_platform_mapping_and_host_restriction(monkeypatch: pytest.MonkeyPatch) -> None:
    assert build_runtime.runtime_entrypoint("windows-x64") == "python/python.exe"
    assert build_runtime.runtime_entrypoint("linux-x64") == "python/bin/python3"
    with pytest.raises(build_runtime.BuildError):
        build_runtime.runtime_entrypoint("macos")

    host = build_runtime.host_platform()
    assert build_runtime.resolve_platform() == host
    assert build_runtime.resolve_platform(host) == host
    other = "linux-x64" if host == "windows-x64" else "windows-x64"
    with pytest.raises(build_runtime.BuildError, match="does not match host"):
        build_runtime.resolve_platform(other)
    with pytest.raises(build_runtime.BuildError, match="unsupported --platform"):
        build_runtime.resolve_platform("solaris")

    monkeypatch.setattr(build_runtime.platform, "system", lambda: "Windows")
    monkeypatch.setattr(build_runtime.platform, "machine", lambda: "AMD64")
    assert build_runtime.host_platform() == "windows-x64"
    monkeypatch.setattr(build_runtime.platform, "system", lambda: "Linux")
    monkeypatch.setattr(build_runtime.platform, "machine", lambda: "x86_64")
    assert build_runtime.host_platform() == "linux-x64"
    monkeypatch.setattr(build_runtime.platform, "system", lambda: "Darwin")
    with pytest.raises(build_runtime.BuildError):
        build_runtime.host_platform()


def test_verify_archive_and_download_verification(tmp_path: Path) -> None:
    payload = b"pinned-archive-bytes"
    digest = hashlib.sha256(payload).hexdigest()
    asset = {"size": len(payload), "sha256": digest}
    archive = tmp_path / "archive.tar.gz"
    archive.write_bytes(payload)
    build_runtime.verify_archive(archive, asset)

    with pytest.raises(build_runtime.BuildError, match="size mismatch"):
        build_runtime.verify_archive(archive, {**asset, "size": len(payload) + 1})
    with pytest.raises(build_runtime.BuildError, match="sha256 mismatch"):
        build_runtime.verify_archive(archive, {**asset, "sha256": "0" * 64})

    class FakeResponse:
        def __init__(self, content: bytes) -> None:
            self._stream = io.BytesIO(content)

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, size: int = -1) -> bytes:
            return self._stream.read(size)

    destination = tmp_path / "cache" / "archive.tar.gz"
    result = build_runtime.download_archive(
        {
            "url": ALLOWED_ARCHIVE_URL,
            "filename": "archive.tar.gz",
            "size": len(payload),
            "sha256": digest,
        },
        destination,
        opener=lambda request, timeout: FakeResponse(payload),
    )
    assert result == destination
    assert destination.read_bytes() == payload

    bad_destination = tmp_path / "cache" / "bad.tar.gz"
    with pytest.raises(build_runtime.BuildError, match="sha256 mismatch"):
        build_runtime.download_archive(
            {
                "url": ALLOWED_ARCHIVE_URL,
                "filename": "bad.tar.gz",
                "size": len(payload),
                "sha256": "0" * 64,
            },
            bad_destination,
            opener=lambda request, timeout: FakeResponse(payload),
        )
    assert not bad_destination.exists()
    assert not list(bad_destination.parent.glob("*.part"))


# ---------------------------------------------------------------------------
# Safe extraction / tree helpers


def test_safe_extract_tar_regular_and_permissions(tmp_path: Path) -> None:
    archive = tmp_path / "pbs.tar.gz"
    archive.write_bytes(
        _tar_gz(
            [
                ("python/", None, "dir", 0o755),
                ("python/bin/python3", b"binary", "file", 0o755),
                ("python/LICENSE.txt", b"license", "file", 0o644),
            ]
        )
    )
    destination = tmp_path / "stage"

    build_runtime.safe_extract_tar(archive, destination)

    python = destination / "python" / "bin" / "python3"
    assert python.read_bytes() == b"binary"
    assert (destination / "python" / "LICENSE.txt").read_bytes() == b"license"
    if os.name != "nt":
        assert stat.S_IMODE(python.stat().st_mode) & 0o111


def test_safe_extract_tar_accepts_internal_relative_links(tmp_path: Path) -> None:
    archive = tmp_path / "pbs-linux.tar.gz"
    archive.write_bytes(
        _tar_gz(
            [
                # The symlink appears before its target to prove extraction
                # order independence (links are materialized after all files).
                ("python/bin/python3", b"python3.12", "symlink", 0o777),
                ("python/bin/python3.12", b"python-bin", "file", 0o755),
                ("python/bin/python3-link", b"python3", "symlink", 0o777),
                ("python/lib/libpython3.12.so", b"libpython3.12.so.1.0", "symlink", 0o777),
                ("python/lib/libpython3.12.so.1.0", b"libpython", "file", 0o755),
                ("python/share/terminfo/1/x", b"../a/target", "symlink", 0o777),
                ("python/share/terminfo/a/target", b"terminfo", "file", 0o644),
                ("python/hard-copy", b"python/bin/python3.12", "hardlink", 0o644),
            ]
        )
    )
    destination = tmp_path / "stage"

    build_runtime.safe_extract_tar(archive, destination)

    python3 = destination / "python" / "bin" / "python3"
    assert not python3.is_symlink()
    assert python3.read_bytes() == b"python-bin"
    assert (destination / "python" / "bin" / "python3-link").read_bytes() == b"python-bin"
    lib = destination / "python" / "lib" / "libpython3.12.so"
    assert not lib.is_symlink()
    assert lib.read_bytes() == b"libpython"
    assert (destination / "python" / "share" / "terminfo" / "1" / "x").read_bytes() == b"terminfo"
    assert (destination / "python" / "hard-copy").read_bytes() == b"python-bin"
    if os.name != "nt":
        assert stat.S_IMODE(python3.stat().st_mode) & 0o111


@pytest.mark.parametrize(
    "member",
    [
        ("../evil", b"bad", "file", 0o644),
        ("/abs/evil", b"bad", "file", 0o644),
        ("python/../../evil", b"bad", "file", 0o644),
        ("python/link", b"../../outside", "symlink", 0o777),
        ("python/link", b"/etc/passwd", "symlink", 0o777),
        ("python/hardlink", b"../outside", "hardlink", 0o644),
        ("python/hardlink", b"/etc/passwd", "hardlink", 0o644),
        ("python/hardlink", b"missing-target", "hardlink", 0o644),
        ("python/fifo", None, "fifo", 0o644),
    ],
)
def test_safe_extract_tar_rejects_unsafe(
    tmp_path: Path, member: tuple[str, bytes | None, str, int]
) -> None:
    archive = tmp_path / "evil.tar.gz"
    archive.write_bytes(_tar_gz([member]))

    with pytest.raises(build_runtime.BuildError):
        build_runtime.safe_extract_tar(archive, tmp_path / "stage")
    assert not (tmp_path / "evil").exists()


def test_safe_extract_tar_rejects_escaping_symlink_chain(tmp_path: Path) -> None:
    archive = tmp_path / "chain.tar.gz"
    archive.write_bytes(
        _tar_gz(
            [
                ("python/a", b"b", "symlink", 0o777),
                ("python/b", b"../../outside", "symlink", 0o777),
                ("python/outside", b"data", "file", 0o644),
            ]
        )
    )
    with pytest.raises(build_runtime.BuildError, match="escapes extraction root"):
        build_runtime.safe_extract_tar(archive, tmp_path / "stage")
    assert not (tmp_path / "outside").exists()


def test_strip_runtime_tree_and_copy_pbs_licenses(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    cache_dir = runtime / "python" / "Lib" / "__pycache__"
    cache_dir.mkdir(parents=True)
    (cache_dir / "module.pyc").write_bytes(b"cache")
    (runtime / "python" / "Lib" / "module.py").write_text("x = 1\n", encoding="utf-8")
    (runtime / "python" / "Lib" / "orphan.pyo").write_bytes(b"cache")
    (runtime / "python" / "LICENSE.txt").write_text("PSF license\n", encoding="utf-8")

    copied = build_runtime.copy_pbs_licenses(runtime)
    assert [path.name for path in copied] == ["PYTHON_LICENSE.txt"]
    assert (runtime / "PYTHON_LICENSE.txt").read_text(encoding="utf-8") == "PSF license\n"

    removed = build_runtime.strip_runtime_tree(runtime)
    assert removed == 3
    assert not cache_dir.exists()
    assert not (runtime / "python" / "Lib" / "orphan.pyo").exists()
    assert (runtime / "python" / "Lib" / "module.py").is_file()


def _fake_asset_repo(root: Path) -> None:
    for relative in build_runtime.RUNTIME_ASSET_FILES:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(relative.as_posix() + "\n", encoding="utf-8")


def test_copy_runtime_assets_uses_explicit_allowlist_and_skips_extra_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _fake_asset_repo(repo)
    extra = repo / "examples" / "untracked-extra.jsonc"
    extra.write_text("not bundled\n", encoding="utf-8")
    monkeypatch.setattr(build_runtime, "REPO_ROOT", repo)
    stage = tmp_path / "stage"

    build_runtime._copy_runtime_assets(stage)  # noqa: SLF001

    copied = sorted(
        path.relative_to(stage).as_posix() for path in stage.rglob("*") if path.is_file()
    )
    expected = sorted(relative.as_posix() for relative in build_runtime.RUNTIME_ASSET_FILES)
    assert copied == expected
    assert not (stage / "examples" / "untracked-extra.jsonc").exists()


def test_copy_runtime_assets_rejects_link_like_and_special_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _fake_asset_repo(repo)
    monkeypatch.setattr(build_runtime, "REPO_ROOT", repo)
    linked = repo / "examples" / "opencode.jsonc"
    monkeypatch.setattr(build_runtime, "_is_link_like", lambda path: path == linked)
    with pytest.raises(build_runtime.BuildError, match="link or junction"):
        build_runtime._copy_runtime_assets(tmp_path / "stage-link")  # noqa: SLF001

    monkeypatch.setattr(build_runtime, "_is_link_like", lambda path: False)
    special = repo / "examples" / "opencode.demo.jsonc"
    special.unlink()
    special.mkdir()
    with pytest.raises(build_runtime.BuildError, match="not a regular file"):
        build_runtime._copy_runtime_assets(tmp_path / "stage-special")  # noqa: SLF001


def test_write_runtime_zip_deterministic_entries(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    (runtime / "python").mkdir(parents=True)
    (runtime / "python" / "python.exe").write_bytes(b"exe")
    (runtime / "config").mkdir()
    (runtime / "config" / "providers.json").write_text("{}\n", encoding="utf-8")
    (runtime / "runtime_manifest.json").write_text('{"schema_version":1}\n', encoding="utf-8")
    if os.name != "nt":
        (runtime / "python" / "bin").mkdir()
        launcher = runtime / "python" / "bin" / "python3"
        launcher.write_bytes(b"bin")
        launcher.chmod(0o755)

    first = tmp_path / "one.zip"
    second = tmp_path / "two.zip"
    count_one = build_runtime.write_runtime_zip(runtime, first)
    count_two = build_runtime.write_runtime_zip(runtime, second)

    expected_names = sorted(
        [
            "config/providers.json",
            "python/python.exe",
            "runtime_manifest.json",
            *(["python/bin/python3"] if os.name != "nt" else []),
        ]
    )
    assert count_one == count_two == len(expected_names)
    assert first.read_bytes() == second.read_bytes()
    with zipfile.ZipFile(first) as archive:
        names = archive.namelist()
        assert names == sorted(names)
        assert names == expected_names
        for info in archive.infolist():
            assert info.date_time == build_runtime.ZIP_TIMESTAMP
        exe_info = archive.getinfo("python/python.exe")
        assert (exe_info.external_attr >> 16) & 0o111
        if os.name != "nt":
            launcher_info = archive.getinfo("python/bin/python3")
            assert (launcher_info.external_attr >> 16) & 0o111


def test_write_runtime_zip_rejects_symlink_in_tree(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "file.txt").write_text("ok", encoding="utf-8")
    try:
        (runtime / "link.txt").symlink_to(runtime / "file.txt")
    except OSError:
        pytest.skip("cannot create symlink in this environment")
    with pytest.raises(build_runtime.BuildError):
        build_runtime.write_runtime_zip(runtime, tmp_path / "runtime.zip")


def test_manifest_payload_has_versions_pins_and_no_secrets() -> None:
    pins = build_runtime.load_pins()
    asset = build_runtime.asset_for("linux-x64", pins)
    manifest = build_runtime._manifest_payload(  # noqa: SLF001
        platform_key="linux-x64",
        pins=pins,
        asset=asset,
        freeproxy_version="0.1.0",
        file_count=12,
        built_at="2026-12-23T00:00:00Z",
    )

    assert manifest["schema_version"] == 1
    assert manifest["platform"] == "linux-x64"
    assert manifest["entrypoint"] == "python/bin/python3"
    assert manifest["python_version"] == "3.12.16"
    assert manifest["freeproxy_version"] == "0.1.0"
    assert manifest["file_count"] == 12
    assert manifest["built_at"] == "2026-12-23T00:00:00Z"
    assert manifest["pins"]["release"] == "20261215"
    assert manifest["pins"]["sha256"] == asset["sha256"]
    assert manifest["pins"]["size"] == asset["size"]
    rendered = json.dumps(manifest).lower()
    for forbidden in ("secret", "token", "password", "cookie", "api_key"):
        assert forbidden not in rendered


# ---------------------------------------------------------------------------
# CLI / error surface


def test_build_runtime_cli_rejects_cross_platform(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    host = build_runtime.host_platform()
    other = "linux-x64" if host == "windows-x64" else "windows-x64"

    assert build_runtime.main(["--platform", other]) == 1
    err = capsys.readouterr().err
    assert "error:" in err
    assert "does not match host" in err


def test_build_runtime_cli_refuses_existing_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "runtime.zip"
    target.write_bytes(b"existing")

    assert build_runtime.main(["--output", str(target)]) == 1
    err = capsys.readouterr().err
    assert "output already exists" in err
    assert "--force" in err


# ---------------------------------------------------------------------------
# Smoke script


def _fake_runtime_tree(root: Path, platform_key: str) -> Path:
    relative = "python/python.exe" if platform_key == "windows-x64" else "python/bin/python3"
    python = root / relative
    python.parent.mkdir(parents=True)
    python.write_text("fake python", encoding="utf-8")
    if os.name != "nt":
        python.chmod(0o755)
    module = root / "python" / "Lib" / "site-packages" / "freeproxy" / "__init__.py"
    module.parent.mkdir(parents=True)
    module.write_text("__version__ = '0.1.0'\n", encoding="utf-8")
    return python


def test_smoke_script_extract_and_checks_with_fake_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    platform_key = build_runtime.host_platform()
    entrypoint = "python/python.exe" if platform_key == "windows-x64" else "python/bin/python3"
    archive = tmp_path / "runtime.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        info = zipfile.ZipInfo(entrypoint)
        info.external_attr = (stat.S_IFREG | 0o755) << 16
        bundle.writestr(info, "fake python")
        bundle.writestr("python/Lib/site-packages/freeproxy/__init__.py", "__version__='0.1.0'\n")
        bundle.writestr(
            "runtime_manifest.json",
            json.dumps({"schema_version": 1, "entrypoint": entrypoint}),
        )
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append((list(command), dict(kwargs)))
        runtime_root = Path(kwargs["cwd"])
        if "-m" in command:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"schema_version": 1, "ok": True}) + "\n",
                stderr="",
            )
        module = runtime_root / "python" / "Lib" / "site-packages" / "freeproxy" / "__init__.py"
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "version": "0.1.0",
                    "dist_version": "0.1.0",
                    "file": str(module),
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(smoke_runtime.subprocess, "run", fake_run)

    assert smoke_runtime.main([str(archive), "--relocate"]) == 0
    captured = capsys.readouterr()
    assert "runtime smoke test passed: freeproxy 0.1.0" in captured.out
    assert "relocation smoke test passed" in captured.out
    assert len(calls) == 4
    assert calls[0][0][1:] == ["-m", "freeproxy.contract.cli", "status", "--no-network"]
    assert "env" in calls[0][1]
    assert calls[0][1]["env"]["FP_HOME"] == calls[1][1]["env"]["FP_HOME"]
    assert calls[0][1]["env"]["FP_HOME"] != calls[2][1]["env"]["FP_HOME"]
    assert "VIRTUAL_ENV" not in calls[0][1]["env"]
    assert not any(name.startswith("UV_") for name in calls[0][1]["env"])


def test_smoke_status_envelope_mismatch_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime_root = tmp_path / "runtime"
    python = _fake_runtime_tree(runtime_root, build_runtime.host_platform())

    def fake_run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout='{"schema_version":1,"ok":false}\n', stderr="")

    monkeypatch.setattr(smoke_runtime.subprocess, "run", fake_run)
    with pytest.raises(smoke_runtime.SmokeError, match="envelope mismatch"):
        smoke_runtime.run_status_check(runtime_root, python=python, home=tmp_path / "home")


def test_smoke_import_outside_runtime_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime_root = tmp_path / "runtime"
    python = _fake_runtime_tree(runtime_root, build_runtime.host_platform())
    outside = tmp_path / "outside" / "freeproxy" / "__init__.py"
    outside.parent.mkdir(parents=True)
    outside.write_text("__version__='0.1.0'\n", encoding="utf-8")

    def fake_run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"version": "0.1.0", "dist_version": "0.1.0", "file": str(outside)}),
            stderr="",
        )

    monkeypatch.setattr(smoke_runtime.subprocess, "run", fake_run)
    with pytest.raises(smoke_runtime.SmokeError, match="outside"):
        smoke_runtime.run_import_check(runtime_root, python=python, home=tmp_path / "home")


def test_smoke_extract_rejects_traversal_and_symlink(tmp_path: Path) -> None:
    traversal = tmp_path / "traversal.zip"
    with zipfile.ZipFile(traversal, "w") as bundle:
        bundle.writestr("../evil", "bad")
    with pytest.raises(smoke_runtime.SmokeError):
        smoke_runtime.extract_runtime(traversal, tmp_path / "out")
    assert not (tmp_path / "evil").exists()

    symlink = tmp_path / "symlink.zip"
    with zipfile.ZipFile(symlink, "w") as bundle:
        info = zipfile.ZipInfo("python/link")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        bundle.writestr(info, "target")
    with pytest.raises(smoke_runtime.SmokeError, match="symlink"):
        smoke_runtime.extract_runtime(symlink, tmp_path / "out2")


def test_smoke_cli_missing_archive_returns_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert smoke_runtime.main([str(tmp_path / "missing.zip")]) == 1
    assert "archive not found" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# OSError wrapping


def test_ensure_archive_cache_dir_is_regular_file_is_build_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cache_file = tmp_path / "cache"
    cache_file.write_text("not a directory", encoding="utf-8")
    pins = build_runtime.load_pins()
    asset = build_runtime.asset_for(build_runtime.host_platform(), pins)

    with pytest.raises(build_runtime.BuildError, match="cache directory"):
        build_runtime.ensure_archive(asset, cache_dir=cache_file)

    output = tmp_path / "runtime.zip"
    code = build_runtime.main(["--cache-dir", str(cache_file), "--output", str(output)])
    assert code == 1
    err = capsys.readouterr().err
    assert "error:" in err
    assert "cache directory" in err
    assert "Traceback" not in err
    assert not output.exists()


def test_download_archive_wraps_directory_and_temp_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b"archive-bytes"
    asset = {
        "url": ALLOWED_ARCHIVE_URL,
        "filename": "archive.tar.gz",
        "size": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")
    with pytest.raises(build_runtime.BuildError, match="download directory"):
        build_runtime.download_archive(
            asset,
            blocker / "archive.tar.gz",
            opener=lambda request, timeout: SimpleNamespace(read=lambda size: b""),
        )

    def fail_mkstemp(*args: Any, **kwargs: Any) -> Any:
        raise OSError(28, "No space")

    monkeypatch.setattr(build_runtime.tempfile, "mkstemp", fail_mkstemp)
    with pytest.raises(build_runtime.BuildError, match="temporary file"):
        build_runtime.download_archive(
            asset,
            tmp_path / "cache" / "archive.tar.gz",
            opener=lambda request, timeout: SimpleNamespace(read=lambda size: b""),
        )


def test_build_runtime_wraps_stage_creation_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        build_runtime,
        "ensure_archive",
        lambda *args, **kwargs: tmp_path / "archive.tar.gz",
    )
    monkeypatch.setattr(build_runtime, "_uv_executable", lambda: "uv")

    def fail_mkdtemp(*args: Any, **kwargs: Any) -> str:
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(build_runtime.tempfile, "mkdtemp", fail_mkdtemp)
    with pytest.raises(build_runtime.BuildError, match="staging directory"):
        build_runtime.build_runtime(output=tmp_path / "runtime.zip")


def test_download_archive_rejects_disallowed_final_response_url(
    tmp_path: Path,
) -> None:
    payload = b"archive-bytes"
    asset = {
        "url": ALLOWED_ARCHIVE_URL,
        "filename": "archive.tar.gz",
        "size": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }

    class RedirectedResponse:
        def __enter__(self) -> RedirectedResponse:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def geturl(self) -> str:
            return "https://evil.example/archive.tar.gz"

        def read(self, size: int = -1) -> bytes:
            return payload

    destination = tmp_path / "cache" / "archive.tar.gz"
    with pytest.raises(build_runtime.BuildError, match="host is not allowed"):
        build_runtime.download_archive(
            asset,
            destination,
            opener=lambda request, timeout: RedirectedResponse(),
        )
    assert not destination.exists()
    assert not list(destination.parent.glob("*.part"))


# ---------------------------------------------------------------------------
# Archive limits, names, URL allowlist and smoke env


@pytest.mark.parametrize(
    "name",
    [
        "CON",
        "con.txt",
        "dir/PRN",
        "AUX.log",
        "dir/NUL",
        "COM1",
        "dir/com9.txt",
        "LPT1",
        "lpt9.ext",
        "trailing.",
        "dir/trailing ",
        "file:stream",
        "dir/file:ads",
        "C:evil",
        "python//evil",
        "python/./evil",
        "./evil",
        ".",
        "..",
        "python/..",
        "",
        "/abs/evil",
        "//server/share/evil",
        "\\\\server\\share\\evil",
        "C:/evil",
        "C:\\evil",
    ],
)
def test_archive_name_rejects_unsafe_components(name: str) -> None:
    with pytest.raises(build_runtime.BuildError):
        build_runtime.safe_archive_name(name)
    with pytest.raises(smoke_runtime.SmokeError):
        smoke_runtime.safe_archive_name(name)


def test_archive_name_accepts_normal_paths_and_directory_trailing_slash() -> None:
    for name, normalized in [
        ("python/bin/python3.12", "python/bin/python3.12"),
        ("python/share/terminfo/a/target", "python/share/terminfo/a/target"),
        ("python/", "python"),
    ]:
        assert build_runtime.safe_archive_name(name) == normalized
        assert smoke_runtime.safe_archive_name(name) == normalized


def test_safe_extract_tar_enforces_member_and_size_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(build_runtime, "MAX_ARCHIVE_MEMBERS", 2)
    too_many = tmp_path / "too-many.tar.gz"
    too_many.write_bytes(
        _tar_gz(
            [
                ("python/a", b"a", "file", 0o644),
                ("python/b", b"b", "file", 0o644),
                ("python/c", b"c", "file", 0o644),
            ]
        )
    )
    with pytest.raises(build_runtime.BuildError, match="too many members"):
        build_runtime.safe_extract_tar(too_many, tmp_path / "stage-many")

    monkeypatch.setattr(build_runtime, "MAX_ARCHIVE_MEMBERS", 100)
    monkeypatch.setattr(build_runtime, "MAX_ARCHIVE_TOTAL_BYTES", 5)
    oversized = tmp_path / "oversized.tar.gz"
    oversized.write_bytes(_tar_gz([("python/a", b"123456", "file", 0o644)]))
    with pytest.raises(build_runtime.BuildError, match="size limit"):
        build_runtime.safe_extract_tar(oversized, tmp_path / "stage-bytes")


def test_smoke_extract_runtime_enforces_member_and_size_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def write_zip(path: Path, entries: dict[str, bytes]) -> None:
        with zipfile.ZipFile(path, "w") as bundle:
            for name, data in entries.items():
                bundle.writestr(name, data)

    monkeypatch.setattr(smoke_runtime, "MAX_ARCHIVE_MEMBERS", 2)
    too_many = tmp_path / "many.zip"
    write_zip(too_many, {"a": b"1", "b": b"2", "c": b"3"})
    with pytest.raises(smoke_runtime.SmokeError, match="too many members"):
        smoke_runtime.extract_runtime(too_many, tmp_path / "out-many")

    monkeypatch.setattr(smoke_runtime, "MAX_ARCHIVE_MEMBERS", 100)
    monkeypatch.setattr(smoke_runtime, "MAX_ARCHIVE_TOTAL_BYTES", 5)
    oversized = tmp_path / "big.zip"
    write_zip(oversized, {"a": b"123456"})
    with pytest.raises(smoke_runtime.SmokeError, match="size limit"):
        smoke_runtime.extract_runtime(oversized, tmp_path / "out-big")


def test_smoke_extract_prechecks_zip_entry_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "many.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        for name in ("a", "b", "c"):
            bundle.writestr(name, "data")
    monkeypatch.setattr(smoke_runtime, "MAX_ARCHIVE_MEMBERS", 2)
    monkeypatch.setattr(
        smoke_runtime.zipfile,
        "ZipFile",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must precheck")),
    )

    with pytest.raises(smoke_runtime.SmokeError, match="too many members"):
        smoke_runtime.extract_runtime(archive, tmp_path / "out")


def test_extractors_reject_device_and_ads_member_names(tmp_path: Path) -> None:
    archive = tmp_path / "device.tar.gz"
    archive.write_bytes(_tar_gz([("CON", b"bad", "file", 0o644)]))
    with pytest.raises(build_runtime.BuildError):
        build_runtime.safe_extract_tar(archive, tmp_path / "stage-device")

    bad_zip = tmp_path / "ads.zip"
    with zipfile.ZipFile(bad_zip, "w") as bundle:
        bundle.writestr("foo:stream", "bad")
    with pytest.raises(smoke_runtime.SmokeError):
        smoke_runtime.extract_runtime(bad_zip, tmp_path / "out-ads")


def test_pinned_and_download_url_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed_pinned = ALLOWED_ARCHIVE_URL
    assert build_runtime.validate_pinned_url(allowed_pinned) == allowed_pinned
    allowed_redirect = "https://objects.githubusercontent.com/release/archive?token=t"
    assert build_runtime.validate_download_url(allowed_redirect) == allowed_redirect
    assert (
        build_runtime.validate_download_url(
            "https://release-assets.githubusercontent.com/release/archive"
        )
        == "https://release-assets.githubusercontent.com/release/archive"
    )

    bad_urls = [
        "http://github.com/astral-sh/python-build-standalone/releases/download/20261215/a",
        "https://evil.example/astral-sh/python-build-standalone/releases/download/20261215/a",
        "https://user:pass@github.com/astral-sh/python-build-standalone/releases/download/20261215/a",
        "https://github.com:8443/astral-sh/python-build-standalone/releases/download/20261215/a",
        "https://github.com/other/repo/releases/download/20261215/a",
        "https://github.com/astral-sh/python-build-standalone/releases/download/20261215/a?x=1",
        "https://github.com/astral-sh/python-build-standalone/releases/download/20261215/a#frag",
    ]
    for url in bad_urls:
        with pytest.raises(build_runtime.BuildError):
            build_runtime.validate_pinned_url(url)
        with pytest.raises(build_runtime.BuildError):
            build_runtime.validate_download_url(url)

    with pytest.raises(build_runtime.BuildError):
        build_runtime.validate_pinned_url(allowed_redirect)

    handler = build_runtime._ValidatingRedirectHandler()  # noqa: SLF001
    import email.message
    import urllib.request

    request = urllib.request.Request(allowed_pinned)
    redirected = handler.redirect_request(
        request,
        None,
        302,
        "Found",
        email.message.Message(),
        allowed_redirect,
    )
    assert redirected is not None
    assert redirected.full_url == allowed_redirect
    with pytest.raises(build_runtime.BuildError, match="host is not allowed"):
        handler.redirect_request(
            request,
            None,
            302,
            "Found",
            email.message.Message(),
            "https://evil.example/archive",
        )

    pins = json.loads((DESKTOP_DIR / "runtime_pins.json").read_text(encoding="utf-8"))
    pins_path = tmp_path / "bad-pins.json"
    for bad_url in bad_urls:
        pins["assets"]["linux-x64"]["url"] = bad_url
        pins_path.write_text(json.dumps(pins), encoding="utf-8")
        with pytest.raises(build_runtime.BuildError):
            build_runtime.load_pins(pins_path)


def test_smoke_runtime_env_is_strict_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sensitive = {
        "FP_API_KEYS": "secret-gateway-key",
        "FP_ADMIN_API_KEY": "secret-admin-key",
        "GIGA_AUTH_KEY": "secret-giga-key",
        "YANDEX_API_KEY": "secret-yandex-key",
        "OPENAI_API_KEY": "secret-openai-key",
        "FREEPROXY_API_KEY": "secret-client-key",
        "HTTP_PROXY": "http://user:pass@proxy.example:8080",
        "HTTPS_PROXY": "http://user:pass@proxy.example:8080",
        "ALL_PROXY": "http://user:pass@proxy.example:8080",
        "PYTHONPATH": "/tmp/ambient-python",
        "VIRTUAL_ENV": "/tmp/ambient-venv",
        "UV_INDEX_URL": "https://user:pass@index.example/simple",
    }
    for name, value in sensitive.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("TEMP", str(tmp_path / "tmp"))

    env = smoke_runtime._runtime_env(tmp_path / "home")  # noqa: SLF001
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["TEMP"] == str(tmp_path / "tmp")
    assert env["FP_HOME"] == str(tmp_path / "home")
    assert env["PYTHONNOUSERSITE"] == "1"
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    for name in sensitive:
        assert name not in env
    assert all(
        key.upper() in smoke_runtime._RUNTIME_ENV_NAMES  # noqa: SLF001
        or key.upper() in {"FP_HOME", "PYTHONNOUSERSITE", "PYTHONDONTWRITEBYTECODE"}
        for key in env
    )


def test_smoke_real_runner_receives_allowlisted_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime_root = tmp_path / "runtime"
    _fake_runtime_tree(runtime_root, build_runtime.host_platform())
    monkeypatch.setenv("OPENAI_API_KEY", "secret-openai-key")
    monkeypatch.setenv("GIGA_AUTH_KEY", "secret-giga-key")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:8080")
    seen_envs: list[dict[str, str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        seen_envs.append(dict(kwargs["env"]))
        if "-m" in command:
            return SimpleNamespace(
                returncode=0,
                stdout='{"schema_version":1,"ok":true}\n',
                stderr="",
            )
        module = runtime_root / "python" / "Lib" / "site-packages" / "freeproxy" / "__init__.py"
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"version": "0.1.0", "dist_version": "0.1.0", "file": str(module)}),
            stderr="",
        )

    monkeypatch.setattr(smoke_runtime.subprocess, "run", fake_run)
    smoke_runtime.check_runtime(runtime_root, home=tmp_path / "home")
    assert len(seen_envs) == 2
    for env in seen_envs:
        for forbidden in ("OPENAI_API_KEY", "GIGA_AUTH_KEY", "HTTP_PROXY", "FP_API_KEYS"):
            assert forbidden not in env
        assert env["FP_HOME"] == str(tmp_path / "home")
