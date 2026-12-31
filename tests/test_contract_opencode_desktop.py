from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from freeproxy import opencode, opencode_install, opencode_launch, state
from freeproxy.contract import cli as contract_cli
from freeproxy.contract import commands, desktop
from freeproxy.sanitize import safe_path

KEY = "client-key-0123456789abcdef"


@pytest.fixture(autouse=True)
def clean_desktop_opencode_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in list(os.environ):
        if name.upper().startswith(("FP_", "GIGA_", "YANDEX_")) or name.upper() in {
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
        }:
            monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    state_dir = tmp_path / "state"
    monkeypatch.setenv("FP_HOME", str(home))
    monkeypatch.setenv("FP_STATE_DIR", str(state_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(opencode, "_SYSTEM_CONFIG_PATHS", ())
    monkeypatch.setattr(opencode_install, "avx2_available", lambda: True)
    monkeypatch.setattr(shutil, "which", lambda name: None)


def _run_ctl(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any], str]:
    code = contract_cli.main(list(argv))
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.endswith("\n")
    assert captured.out.count("\n") == 1
    payload = json.loads(captured.out)
    return code, payload, captured.out


def _tar_bytes(members: list[tuple[str, bytes, str]]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data, kind in members:
            info = tarfile.TarInfo(name)
            if kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = data.decode("utf-8")
                archive.addfile(info)
            elif kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = data.decode("utf-8")
                archive.addfile(info)
            else:
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _zip_bytes(members: list[tuple[str, bytes, str]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data, kind in members:
            info = zipfile.ZipInfo(name)
            if kind == "symlink":
                info.create_system = 3
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
            else:
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | 0o755) << 16
            archive.writestr(info, data)
    return buffer.getvalue()


def _metadata(
    asset: str,
    payload: bytes,
    *,
    version: str = "1.2.3",
    url: str | None = None,
    sha256: str | None = None,
    size: int | None = None,
) -> dict[str, Any]:
    digest = sha256 if sha256 is not None else hashlib.sha256(payload).hexdigest()
    actual_size = size if size is not None else len(payload)
    asset_url = (
        url
        if url is not None
        else f"https://github.com/opencode-ai/opencode/releases/download/v{version}/{asset}"
    )
    return {
        "version": version,
        "assets": {
            asset: {
                "url": asset_url,
                "sha256": digest,
                "size": actual_size,
            }
        },
    }


def _real_metadata(
    payload: bytes,
    *,
    version: str = "2.6.7",
    sha256: str | None = None,
    size: int | None = None,
) -> dict[str, Any]:
    digest = sha256 if sha256 is not None else hashlib.sha256(payload).hexdigest()
    actual_size = size if size is not None else len(payload)
    names = (
        opencode_install.LINUX_X64_ASSET,
        opencode_install.LINUX_X64_BASELINE_ASSET,
        opencode_install.WINDOWS_X64_ASSET,
        opencode_install.WINDOWS_X64_BASELINE_ASSET,
    )
    return {
        "channel": "latest",
        "name": "cli",
        "distribution": "opencode",
        "version": version,
        "metadata": {
            "files": {
                name: {
                    "url": f"https://opencode.ai/files/bin/{version}/{name}",
                    "sha256": digest,
                    "size": actual_size,
                }
                for name in names
            }
        },
    }


def _transport_asset_entries(metadata: dict[str, Any]) -> dict[str, Any]:
    block = metadata.get("metadata")
    if isinstance(block, dict) and isinstance(block.get("files"), dict):
        return block["files"]
    assets = metadata.get("assets", {})
    return assets if isinstance(assets, dict) else {}


def _mock_http(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> None:
    def factory() -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(handler),
            timeout=3.0,
            follow_redirects=False,
            trust_env=False,
        )

    monkeypatch.setattr(opencode_install, "_new_client", factory)


def _install_transport(
    metadata: dict[str, Any],
    *,
    payload: bytes | None = None,
    metadata_raw: bytes | None = None,
    metadata_status: int = 200,
    download_status: int = 200,
    download_url: str | None = None,
) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == opencode_install.RELEASE_URL:
            if metadata_raw is not None:
                return httpx.Response(metadata_status, content=metadata_raw)
            return httpx.Response(metadata_status, json=metadata)
        assets = _transport_asset_entries(metadata)
        for entry in assets.values():
            if not isinstance(entry, dict):
                continue
            url = download_url or entry.get("url")
            if str(request.url) == url:
                assert payload is not None
                return httpx.Response(download_status, content=payload)
        raise AssertionError(f"unexpected request {request.url}")

    return handler


def _write_executable(path: Path, content: str = "#!/bin/sh\necho 1.2.3\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o755)
    return path


def _assert_download_lock_free(state_dir: Path) -> None:
    lock = opencode_install.acquire_download_lock(state_dir)
    lock.release()


def _fake_probe_popen(
    monkeypatch: pytest.MonkeyPatch,
    *,
    output: bytes = b"",
    returncode: int | None = 0,
    calls: list[list[str]] | None = None,
) -> list[Any]:
    created: list[Any] = []

    class FakePopen:
        def __init__(self, command: list[str], **kwargs: Any) -> None:
            self.command = list(command)
            self.kwargs = dict(kwargs)
            self.stdout = io.BytesIO(output)
            self.returncode = returncode
            self.killed = 0
            if calls is not None:
                calls.append(self.command)
            created.append(self)

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            if self.returncode is None:
                raise subprocess.TimeoutExpired(self.command, timeout or 0)
            return self.returncode

        def kill(self) -> None:
            self.killed += 1
            self.returncode = -9

    monkeypatch.setattr(commands.subprocess, "Popen", FakePopen)
    return created


# ---------------------------------------------------------------------------
# Release metadata / asset selection


@pytest.mark.parametrize(
    ("platform_name", "machine", "avx2", "expected"),
    [
        ("linux", "x86_64", True, opencode_install.LINUX_X64_ASSET),
        ("linux", "x86_64", None, opencode_install.LINUX_X64_ASSET),
        ("linux", "x86_64", False, opencode_install.LINUX_X64_BASELINE_ASSET),
        ("win32", "AMD64", True, opencode_install.WINDOWS_X64_ASSET),
        ("win32", "x86_64", False, opencode_install.WINDOWS_X64_BASELINE_ASSET),
    ],
)
def test_select_asset_name_platform_and_avx2(
    platform_name: str, machine: str, avx2: bool | None, expected: str
) -> None:
    assert (
        opencode_install.select_asset_name(
            platform_name=platform_name,
            machine=machine,
            avx2=avx2,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("platform_name", "machine"),
    [("darwin", "x86_64"), ("linux", "arm64"), ("win32", "aarch64")],
)
def test_select_asset_name_rejects_unsupported(platform_name: str, machine: str) -> None:
    with pytest.raises(opencode_install.OpenCodeInstallError) as info:
        opencode_install.select_asset_name(platform_name=platform_name, machine=machine, avx2=True)
    assert info.value.code == "opencode_release_failed"


def test_linux_avx2_detection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cpu = tmp_path / "cpuinfo"
    monkeypatch.setattr(opencode_install, "PROC_CPUINFO", cpu)

    cpu.write_text("processor : 0\nflags : fpu avx avx2\n", encoding="utf-8")
    assert opencode_install._linux_avx2() is True
    cpu.write_text("processor : 0\nflags : fpu avx\n", encoding="utf-8")
    assert opencode_install._linux_avx2() is False
    cpu.write_text("processor : 0\n", encoding="utf-8")
    assert opencode_install._linux_avx2() is None
    monkeypatch.setattr(opencode_install, "PROC_CPUINFO", tmp_path / "missing")
    assert opencode_install._linux_avx2() is None


def test_windows_avx2_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    class FeatureApi:
        def __call__(self, feature: int) -> int:
            calls.append(feature)
            return 1

    feature = FeatureApi()
    fake_ctypes = SimpleNamespace(
        windll=SimpleNamespace(kernel32=SimpleNamespace(IsProcessorFeaturePresent=feature))
    )
    monkeypatch.setitem(sys.modules, "ctypes", fake_ctypes)

    assert opencode_install._windows_avx2() is True
    assert calls == [40]

    class FailingFeature:
        def __call__(self, feature: int) -> int:
            raise OSError("feature probe failed")

    monkeypatch.setitem(
        sys.modules,
        "ctypes",
        SimpleNamespace(
            windll=SimpleNamespace(
                kernel32=SimpleNamespace(IsProcessorFeaturePresent=FailingFeature())
            )
        ),
    )
    assert opencode_install._windows_avx2() is None


def test_release_info_success_fields_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asset = opencode_install.LINUX_X64_ASSET
    payload = b"release-binary"
    metadata = _metadata(asset, payload)
    monkeypatch.setattr(opencode_install, "select_asset_name", lambda: asset)
    _mock_http(monkeypatch, _install_transport(metadata, payload=payload))

    code, result, _out = _run_ctl(capsys, "opencode", "release-info")

    assert code == 0
    assert result["command"] == "opencode release-info"
    data = result["data"]
    assert data == {
        "version": "1.2.3",
        "asset": asset,
        "url": metadata["assets"][asset]["url"],
        "sha256": hashlib.sha256(payload).hexdigest(),
        "size": len(payload),
        "install_dir": safe_path(opencode_install.managed_root() / "1.2.3"),
        "installed": False,
        "installed_version": None,
    }
    assert str(tmp_path) not in _out


def test_release_info_accepts_metadata_files_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asset = opencode_install.LINUX_X64_ASSET
    payload = b"release-binary"
    metadata = _real_metadata(payload)
    entry = metadata["metadata"]["files"][asset]
    monkeypatch.setattr(opencode_install, "select_asset_name", lambda: asset)
    _mock_http(monkeypatch, _install_transport(metadata, payload=payload))

    code, result, _out = _run_ctl(capsys, "opencode", "release-info")

    assert code == 0
    assert result["command"] == "opencode release-info"
    assert result["data"] == {
        "version": "2.6.7",
        "asset": asset,
        "url": entry["url"],
        "sha256": hashlib.sha256(payload).hexdigest(),
        "size": len(payload),
        "install_dir": safe_path(opencode_install.managed_root() / "2.6.7"),
        "installed": False,
        "installed_version": None,
    }
    assert str(tmp_path) not in _out


def test_release_metadata_uses_metadata_files_primary_and_validates_envelope() -> None:
    payload = b"x"
    data = _real_metadata(payload)
    data["assets"] = {
        opencode_install.LINUX_X64_ASSET: {
            "url": "https://github.com/legacy.example/asset",
            "sha256": "f" * 64,
            "size": 999,
        }
    }

    parsed = opencode_install.parse_release_metadata(data)

    expected = data["metadata"]["files"]
    assert parsed == {"version": "2.6.7", "assets": expected}

    for bad in (
        {**data, "name": "desktop"},
        {**data, "distribution": "other"},
        {**data, "metadata": {"files": []}},
        {**data, "metadata": "bad"},
    ):
        with pytest.raises(opencode_install.OpenCodeInstallError) as excinfo:
            opencode_install.parse_release_metadata(bad)
        assert excinfo.value.code == "opencode_release_failed"


@pytest.mark.parametrize(
    ("metadata_raw", "needle"),
    [
        (b"{broken", "not valid JSON"),
        (b"[]", "JSON object"),
        (
            json.dumps({"version": "../bad", "assets": {}}).encode(),
            "version",
        ),
    ],
)
def test_release_info_bad_metadata_is_typed_error(
    metadata_raw: bytes,
    needle: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _mock_http(monkeypatch, _install_transport({}, metadata_raw=metadata_raw))

    code, payload, _out = _run_ctl(capsys, "opencode", "release-info")

    assert code == 1
    assert payload["command"] == "opencode release-info"
    assert payload["error"]["code"] == "opencode_release_failed"
    assert needle.lower() in payload["error"]["message"].lower()


@pytest.mark.parametrize(
    ("url", "sha256", "size"),
    [
        ("http://github.com/a", "a" * 64, 10),
        ("https://evil.example/a", "a" * 64, 10),
        ("https://github.com:8443/a", "a" * 64, 10),
        ("https://github.com/a", "abc", 10),
        ("https://github.com/a", "g" * 64, 10),
        ("https://github.com/a", "a" * 64, 0),
        ("https://github.com/a", "a" * 64, True),
    ],
)
def test_release_metadata_asset_validation(url: str, sha256: Any, size: Any) -> None:
    data = {
        "version": "1.2.3",
        "assets": {
            opencode_install.LINUX_X64_ASSET: {
                "url": url,
                "sha256": sha256,
                "size": size,
            }
        },
    }
    with pytest.raises(opencode_install.OpenCodeInstallError) as info:
        opencode_install.parse_release_metadata(data)
    assert info.value.code == "opencode_release_failed"


def test_release_info_network_error_and_http_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def failed(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline")

    _mock_http(monkeypatch, failed)
    code, payload, _out = _run_ctl(capsys, "opencode", "release-info")
    assert code == 1
    assert payload["error"]["code"] == "opencode_release_failed"

    _mock_http(monkeypatch, _install_transport({}, metadata_status=503))
    code, payload, _out = _run_ctl(capsys, "opencode", "release-info")
    assert code == 1
    assert payload["error"]["code"] == "opencode_release_failed"


# ---------------------------------------------------------------------------
# Managed install, checksum, extraction, progress and cancellation


def test_install_tar_success_writes_current_and_resolves_managed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asset = opencode_install.LINUX_X64_ASSET
    payload = _tar_bytes([("package/bin/opencode", b"binary-content", "file")])
    metadata = _metadata(asset, payload, version="2.3.4")
    monkeypatch.setattr(opencode_install, "select_asset_name", lambda: asset)
    _mock_http(monkeypatch, _install_transport(metadata, payload=payload))
    probes: list[list[str]] = []
    _fake_probe_popen(monkeypatch, output=b"opencode 2.3.4\n", calls=probes)

    code, payload_out, out = _run_ctl(capsys, "opencode", "install")

    assert code == 0
    assert payload_out["command"] == "opencode install"
    data = payload_out["data"]
    target = opencode_install.managed_binary_path("2.3.4")
    assert data == {
        "version": "2.3.4",
        "asset": asset,
        "url": metadata["assets"][asset]["url"],
        "sha256": metadata["assets"][asset]["sha256"],
        "size": len(payload),
        "install_dir": safe_path(opencode_install.managed_root() / "2.3.4"),
        "installed": True,
        "installed_version": "2.3.4",
    }
    assert target.is_file()
    assert target.read_text(encoding="utf-8") == "binary-content"
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o755
    current = json.loads(opencode_install.current_path().read_text(encoding="utf-8"))
    assert set(current) == {"version", "asset", "path", "sha256", "installed_at"}
    assert current["version"] == "2.3.4"
    assert current["asset"] == asset
    assert current["path"] == str(target)
    assert current["sha256"] == metadata["assets"][asset]["sha256"]
    assert current["installed_at"].endswith("Z")
    assert KEY not in out
    assert str(tmp_path) not in out

    progress = json.loads((tmp_path / "state" / "download.json").read_text(encoding="utf-8"))
    assert progress == {
        "kind": "opencode",
        "state": "done",
        "downloaded_bytes": len(payload),
        "total_bytes": len(payload),
    }
    assert not (tmp_path / "state" / "download.cancel").exists()
    _assert_download_lock_free(tmp_path / "state")
    managed_files = list(opencode_install.managed_root().rglob("*"))
    assert not [item for item in managed_files if item.name.endswith((".part", ".tmp"))]

    code, status_out, _out = _run_ctl(capsys, "opencode", "status")
    assert code == 0
    status_data = status_out["data"]
    assert status_data["found"] is True
    assert status_data["source"] == "managed"
    assert status_data["binary"] == safe_path(target)
    assert status_data["version"] == "2.3.4"
    assert probes and probes[-1][0] == str(target)

    code, info_out, _out = _run_ctl(capsys, "opencode", "release-info")
    assert code == 0
    assert info_out["data"]["installed"] is True
    assert info_out["data"]["installed_version"] == "2.3.4"


def test_install_tar_success_with_metadata_files_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asset = opencode_install.LINUX_X64_ASSET
    payload = _tar_bytes([("package/bin/opencode", b"real-schema-binary", "file")])
    metadata = _real_metadata(payload)
    monkeypatch.setattr(opencode_install, "select_asset_name", lambda: asset)
    _mock_http(monkeypatch, _install_transport(metadata, payload=payload))
    _fake_probe_popen(monkeypatch, output=b"opencode 2.6.7\n")

    code, payload_out, out = _run_ctl(capsys, "opencode", "install")

    assert code == 0
    entry = metadata["metadata"]["files"][asset]
    data = payload_out["data"]
    assert data["version"] == "2.6.7"
    assert data["asset"] == asset
    assert data["url"] == entry["url"]
    assert data["sha256"] == hashlib.sha256(payload).hexdigest()
    assert data["size"] == len(payload)
    target = opencode_install.managed_binary_path("2.6.7")
    assert target.read_text(encoding="utf-8") == "real-schema-binary"
    assert str(tmp_path) not in out


def test_install_zip_success_uses_opencode_exe_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asset = opencode_install.WINDOWS_X64_ASSET
    payload = _zip_bytes([("opencode.exe", b"windows-binary", "file")])
    metadata = _metadata(asset, payload)
    monkeypatch.setattr(opencode_install, "select_asset_name", lambda: asset)
    _mock_http(monkeypatch, _install_transport(metadata, payload=payload))

    code, payload_out, _out = _run_ctl(capsys, "opencode", "install")

    assert code == 0
    assert payload_out["data"]["installed"] is True
    assert opencode_install.managed_binary_path("1.2.3").read_text(encoding="utf-8") == (
        "windows-binary"
    )


def test_install_checksum_mismatch_removes_temp_and_no_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asset = opencode_install.LINUX_X64_ASSET
    payload = b"downloaded-bytes"
    metadata = _metadata(asset, payload, sha256="0" * 64)
    monkeypatch.setattr(opencode_install, "select_asset_name", lambda: asset)
    _mock_http(monkeypatch, _install_transport(metadata, payload=payload))

    code, payload_out, _out = _run_ctl(capsys, "opencode", "install")

    assert code == 1
    assert payload_out["error"]["code"] == "opencode_checksum_failed"
    assert not opencode_install.current_path().exists()
    assert not (opencode_install.managed_root() / "1.2.3").exists()
    assert not list(opencode_install.managed_root().rglob("*.part"))
    progress = json.loads((tmp_path / "state" / "download.json").read_text(encoding="utf-8"))
    assert progress["state"] == "failed"
    _assert_download_lock_free(tmp_path / "state")


def test_install_size_mismatch_and_download_http_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asset = opencode_install.LINUX_X64_ASSET
    payload = b"short"
    metadata = _metadata(asset, payload, size=100)
    monkeypatch.setattr(opencode_install, "select_asset_name", lambda: asset)
    _mock_http(monkeypatch, _install_transport(metadata, payload=payload))

    code, payload_out, _out = _run_ctl(capsys, "opencode", "install")
    assert code == 1
    assert payload_out["error"]["code"] == "opencode_checksum_failed"

    _mock_http(
        monkeypatch,
        _install_transport(metadata, payload=payload, download_status=404),
    )
    code, payload_out, _out = _run_ctl(capsys, "opencode", "install")
    assert code == 1
    assert payload_out["error"]["code"] == "opencode_download_failed"


def test_install_download_network_error_maps_to_download_failed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asset = opencode_install.LINUX_X64_ASSET
    metadata = _metadata(asset, b"x")
    monkeypatch.setattr(opencode_install, "select_asset_name", lambda: asset)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == opencode_install.RELEASE_URL:
            return httpx.Response(200, json=metadata)
        raise httpx.WriteError("broken stream", request=request)

    _mock_http(monkeypatch, handler)
    code, payload_out, _out = _run_ctl(capsys, "opencode", "install")
    assert code == 1
    assert payload_out["error"]["code"] == "opencode_download_failed"


def test_install_metadata_network_error_maps_to_download_failed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def failed(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline")

    _mock_http(monkeypatch, failed)
    code, payload_out, _out = _run_ctl(capsys, "opencode", "install")
    assert code == 1
    assert payload_out["error"]["code"] == "opencode_download_failed"


@pytest.mark.parametrize(
    ("asset", "payload"),
    [
        (
            opencode_install.LINUX_X64_ASSET,
            _tar_bytes([("../evil", b"bad", "file")]),
        ),
        (
            opencode_install.LINUX_X64_ASSET,
            _tar_bytes([("opencode", b"target", "symlink")]),
        ),
        (
            opencode_install.LINUX_X64_ASSET,
            _tar_bytes([("opencode", b"target", "hardlink")]),
        ),
        (
            opencode_install.WINDOWS_X64_ASSET,
            _zip_bytes([("../evil.exe", b"bad", "file")]),
        ),
        (
            opencode_install.WINDOWS_X64_ASSET,
            _zip_bytes([("opencode.exe", b"target", "symlink")]),
        ),
    ],
)
def test_install_rejects_unsafe_archives(
    asset: str,
    payload: bytes,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    metadata = _metadata(asset, payload)
    monkeypatch.setattr(opencode_install, "select_asset_name", lambda: asset)
    _mock_http(monkeypatch, _install_transport(metadata, payload=payload))

    code, payload_out, _out = _run_ctl(capsys, "opencode", "install")

    assert code == 1
    assert payload_out["error"]["code"] == "opencode_install_failed"
    assert not opencode_install.current_path().exists()
    assert not (opencode_install.managed_root() / "1.2.3").exists()
    assert not list(opencode_install.managed_root().rglob("*.part"))


class _CancelAfterFirstChunk(httpx.SyncByteStream):
    def __iter__(self) -> Any:
        yield b"first-chunk"
        opencode_install.request_download_cancel()
        yield b"second-chunk"


def test_download_cancel_cleans_temp_and_reports_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asset = opencode_install.LINUX_X64_ASSET
    payload = b"first-chunksecond-chunk"
    metadata = _metadata(asset, payload)
    monkeypatch.setattr(opencode_install, "select_asset_name", lambda: asset)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == opencode_install.RELEASE_URL:
            return httpx.Response(200, json=metadata)
        return httpx.Response(200, stream=_CancelAfterFirstChunk())

    _mock_http(monkeypatch, handler)

    code, payload_out, _out = _run_ctl(capsys, "opencode", "install")

    assert code == 1
    assert payload_out["error"]["code"] == "download_cancelled"
    assert not opencode_install.current_path().exists()
    assert not (opencode_install.managed_root() / "1.2.3").exists()
    assert not list(opencode_install.managed_root().rglob("*.part"))
    progress = json.loads((tmp_path / "state" / "download.json").read_text(encoding="utf-8"))
    assert progress["state"] == "cancelled"
    assert progress["downloaded_bytes"] == len(b"first-chunk")
    assert not (tmp_path / "state" / "download.cancel").exists()


def test_download_status_cancel_and_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload, _out = _run_ctl(capsys, "download", "status")
    assert code == 0
    assert payload["command"] == "download status"
    assert payload["data"] == {
        "kind": None,
        "state": "idle",
        "downloaded_bytes": 0,
        "total_bytes": 0,
    }

    code, payload, _out = _run_ctl(capsys, "download", "cancel")
    assert code == 0
    assert payload["command"] == "download cancel"
    assert payload["data"] == {"cancel_requested": True}
    assert (tmp_path / "state" / "download.cancel").is_file()

    progress = {
        "kind": "opencode",
        "state": "downloading",
        "downloaded_bytes": 12,
        "total_bytes": 100,
    }
    (tmp_path / "state" / "download.json").write_text(json.dumps(progress), encoding="utf-8")
    code, payload, _out = _run_ctl(capsys, "download", "status")
    assert code == 0
    assert payload["data"] == progress

    lock = opencode_install.acquire_download_lock(tmp_path / "state")
    try:
        asset = opencode_install.LINUX_X64_ASSET
        payload_bytes = _tar_bytes([("opencode", b"binary", "file")])
        metadata = _metadata(asset, payload_bytes)
        monkeypatch.setattr(opencode_install, "select_asset_name", lambda: asset)
        _mock_http(monkeypatch, _install_transport(metadata, payload=payload_bytes))

        code, payload_out, _out = _run_ctl(capsys, "opencode", "install")
    finally:
        lock.release()
    assert code == 1
    assert payload_out["error"]["code"] == "download_busy"
    assert payload_out["error"]["message"] == "another download is already running."


def test_download_rejects_link_like_state_parent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(opencode_install, "is_link_like", lambda path: path.name == "state")
    code, payload, _out = _run_ctl(capsys, "download", "status")
    assert code == 1
    assert payload["error"]["code"] == "state_error"
    code, payload, _out = _run_ctl(capsys, "download", "cancel")
    assert code == 1
    assert payload["error"]["code"] == "state_error"


def test_install_rejects_link_like_data_parent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asset = opencode_install.LINUX_X64_ASSET
    payload_bytes = _tar_bytes([("opencode", b"binary", "file")])
    metadata = _metadata(asset, payload_bytes)
    monkeypatch.setattr(opencode_install, "select_asset_name", lambda: asset)
    _mock_http(monkeypatch, _install_transport(metadata, payload=payload_bytes))
    monkeypatch.setattr(opencode_install, "is_link_like", lambda path: path.name == "opencode")
    code, payload_out, _out = _run_ctl(capsys, "opencode", "install")
    assert code == 1
    assert payload_out["error"]["code"] == "opencode_install_failed"


def test_download_status_invalid_json_is_state_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "download.json").write_text("{broken", encoding="utf-8")

    code, payload, _out = _run_ctl(capsys, "download", "status")

    assert code == 1
    assert payload["error"]["code"] == "state_error"


# ---------------------------------------------------------------------------
# Binary path settings and resolution


def test_set_path_and_clear_path_validate_and_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    suffix = ".exe" if os.name == "nt" else ""
    binary = _write_executable(tmp_path / "tools" / f"opencode{suffix}")
    calls: list[list[str]] = []
    _fake_probe_popen(monkeypatch, output=b"opencode 1.2.3\n", calls=calls)

    code, payload, out = _run_ctl(capsys, "opencode", "set-path", str(binary))

    assert code == 0
    assert payload["command"] == "opencode set-path"
    data = payload["data"]
    assert data["found"] is True
    assert data["source"] == "manual"
    assert data["binary"] == safe_path(binary)
    assert data["version"] == "1.2.3"
    assert calls == [[str(binary), "--version"]]
    assert str(tmp_path) not in out
    settings = desktop.load_settings()
    assert settings["opencode_path"] == str(binary)

    code, payload, _out = _run_ctl(capsys, "opencode", "status")
    assert code == 0
    assert payload["data"]["source"] == "manual"
    assert payload["data"]["binary"] == safe_path(binary)

    code, payload, _out = _run_ctl(capsys, "opencode", "clear-path")
    assert code == 0
    assert payload["command"] == "opencode clear-path"
    assert payload["data"]["found"] is False
    assert payload["data"]["source"] is None
    assert desktop.load_settings()["opencode_path"] is None


def test_set_path_rejects_relative_directory_and_bad_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = tmp_path / "adir"
    directory.mkdir()
    suffix = ".exe" if os.name == "nt" else ""
    binary = _write_executable(tmp_path / f"opencode{suffix}")

    for value in ("relative/opencode", str(directory)):
        code, payload, _out = _run_ctl(capsys, "opencode", "set-path", value)
        assert code == 1
        assert payload["error"]["code"] == "opencode_invalid_binary"

    if os.name != "nt":
        non_exec = tmp_path / "plain-file"
        non_exec.write_text("not executable", encoding="utf-8")
        non_exec.chmod(0o644)
        code, payload, _out = _run_ctl(capsys, "opencode", "set-path", str(non_exec))
        assert code == 1
        assert payload["error"]["code"] == "opencode_invalid_binary"

    _fake_probe_popen(monkeypatch, output=b"not a version\n")
    code, payload, _out = _run_ctl(capsys, "opencode", "set-path", str(binary))
    assert code == 1
    assert payload["error"]["code"] == "opencode_invalid_binary"
    assert desktop.load_settings()["opencode_path"] is None


def test_invalid_stored_manual_path_warns_and_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    desktop.update_settings({"opencode_path": str(tmp_path / "missing-opencode")})

    code, payload, _out = _run_ctl(capsys, "opencode", "status")

    assert code == 0
    assert payload["data"]["found"] is False
    assert payload["data"]["binary"] is None
    assert payload["data"]["source"] is None
    assert payload["warnings"]
    assert any("opencode_path" in item for item in payload["warnings"])

    suffix = ".exe" if os.name == "nt" else ""
    fallback = _write_executable(tmp_path / f"path-opencode{suffix}")
    monkeypatch.setattr(shutil, "which", lambda name: str(fallback))

    code, payload, _out = _run_ctl(capsys, "opencode", "status")
    assert code == 0
    assert payload["data"]["source"] == "path"
    assert payload["data"]["binary"] == safe_path(fallback)
    assert payload["warnings"]


def test_prepare_and_build_command_prefer_manual_and_managed_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    suffix = ".exe" if os.name == "nt" else ""
    manual = _write_executable(tmp_path / f"manual-opencode{suffix}")
    desktop.update_settings({"opencode_path": str(manual)})
    monkeypatch.setattr(shutil, "which", lambda name: None)

    resolution = opencode.resolve_binary()
    assert resolution.path == str(manual)
    assert resolution.source == "manual"
    assert resolution.warning is None
    assert opencode.build_command(None, model=None, standalone=True)[0] == str(manual)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".env").write_text(
        f"FP_HOST=127.0.0.1\nFP_PORT=8080\nFP_API_KEYS={KEY}\n",
        encoding="utf-8",
    )

    def gateway(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v1/models":
            assert request.headers.get("Authorization") == f"Bearer {KEY}"
            return httpx.Response(200, json={"data": []})
        raise AssertionError(request.url)

    monkeypatch.setattr(
        opencode,
        "_new_client",
        lambda: httpx.Client(
            transport=httpx.MockTransport(gateway),
            timeout=3.0,
            follow_redirects=False,
            trust_env=False,
        ),
    )
    monkeypatch.setattr(opencode, "_opencode_config_base_urls", lambda *a, **k: [])
    monkeypatch.setattr(opencode, "_example_path", lambda: None)

    plan, _notes = opencode.prepare(cwd=workspace, dry_run=True)
    assert plan.command[0] == str(manual)

    managed_target = opencode_install.managed_binary_path("9.9.9")
    managed_target.parent.mkdir(parents=True, exist_ok=True)
    managed_target.write_text("managed", encoding="utf-8")
    if os.name != "nt":
        managed_target.chmod(0o755)
    opencode_install.current_path().write_text(
        json.dumps(
            {
                "version": "9.9.9",
                "asset": opencode_install.LINUX_X64_ASSET,
                "path": str(managed_target),
                "sha256": "a" * 64,
                "installed_at": "2026-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    desktop.update_settings({"opencode_path": None})

    resolution = opencode.resolve_binary()
    assert resolution.path == str(managed_target)
    assert resolution.source == "managed"


# ---------------------------------------------------------------------------
# Terminal launch


def _plan(workspace: str = "/work space", *, portable: bool = True) -> dict[str, Any]:
    return {
        "python": "/usr/bin/python3",
        "workspace": workspace,
        "launcher_args": ["--model", "freeproxy/auto"],
        "portable": portable,
    }


def test_linux_terminal_order_and_argv() -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def which(name: str) -> str | None:
        return f"/usr/bin/{name}"

    def popen(argv: list[str], **kwargs: Any) -> None:
        calls.append((list(argv), kwargs))
        if len(calls) < 3:
            raise OSError("terminal unavailable")

    result = opencode_launch.launch_in_terminal(
        _plan(),
        platform_name="linux",
        which=which,
        popen=popen,
    )

    assert result == {"opened": True, "terminal": "gnome-terminal"}
    assert [item[0][0] for item in calls] == [
        "/usr/bin/xdg-terminal-exec",
        "/usr/bin/x-terminal-emulator",
        "/usr/bin/gnome-terminal",
    ]
    assert calls[0][0][1:3] == ["--", "/usr/bin/python3"]
    assert calls[1][0][1:3] == ["-e", "/usr/bin/python3"]
    expected_tail = [
        "/usr/bin/python3",
        "-I",
        "-m",
        "freeproxy.opencode",
        "--allow-non-tty",
        "--model",
        "freeproxy/auto",
    ]
    assert calls[2][0][2:] == expected_tail
    assert calls[2][1]["cwd"] == "/work space"
    assert calls[2][1]["env"]["FP_HOME"] == "/work space"
    assert calls[2][1]["start_new_session"] is True


def test_linux_all_terminal_candidates_fail_fallback_command() -> None:
    seen: list[tuple[str, list[str]]] = []

    def which(name: str) -> str | None:
        if name in {"xdg-terminal-exec", "x-terminal-emulator", "gnome-terminal"}:
            return f"/opt/bin/{name}"
        return None

    def popen(argv: list[str], **kwargs: Any) -> None:
        seen.append((argv[0], list(argv[1:])))
        raise OSError("cannot spawn")

    result = opencode_launch.launch_in_terminal(
        _plan(), platform_name="linux", which=which, popen=popen
    )

    assert len(seen) == 3
    assert result["opened"] is False
    assert "terminal" not in result
    assert result["reason"] == "no supported terminal could be started"
    fallback = result["fallback_command"]
    assert "cd '/work space'" in fallback
    assert "FP_HOME='/work space'" in fallback
    assert "/usr/bin/python3 -I -m freeproxy.opencode --allow-non-tty" in fallback
    assert "freeproxy/auto" in fallback


def test_windows_terminal_wt_then_powershell_and_quoting() -> None:
    workspace = r"C:\work's space"
    plan = _plan(workspace)
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def which(name: str) -> str | None:
        return {
            "wt.exe": r"C:\Windows\wt.exe",
            "powershell.exe": r"C:\Windows\powershell.exe",
        }.get(name)

    def popen(argv: list[str], **kwargs: Any) -> None:
        calls.append((list(argv), kwargs))
        if len(calls) == 1:
            raise OSError("wt failed")

    result = opencode_launch.launch_in_terminal(
        plan, platform_name="win32", which=which, popen=popen
    )

    assert result == {"opened": True, "terminal": "powershell.exe"}
    assert len(calls) == 2
    wt_argv = calls[0][0]
    ps_argv = calls[1][0]
    assert wt_argv[:7] == [
        r"C:\Windows\wt.exe",
        "new-tab",
        "--",
        "powershell.exe",
        "-NoLogo",
        "-NoExit",
        "-NoProfile",
    ]
    assert ps_argv[:7] == [
        r"C:\Windows\powershell.exe",
        "-NoLogo",
        "-NoExit",
        "-NoProfile",
        "-Command",
        wt_argv[-1],
    ]
    script = wt_argv[-1]
    assert "Set-Location -LiteralPath 'C:\\work''s space'" in script
    assert "$env:FP_HOME = 'C:\\work''s space'" in script
    assert "& '/usr/bin/python3' -I -m freeproxy.opencode --allow-non-tty" in script
    assert "'--model' 'freeproxy/auto'" in script
    assert calls[1][1]["cwd"] == workspace
    assert calls[1][1]["env"]["FP_HOME"] == workspace
    assert calls[1][1]["creationflags"] == getattr(subprocess, "CREATE_NEW_CONSOLE", 0)


def test_windows_no_terminal_returns_fallback_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _plan(r"C:\workspace")
    plan["client_key"] = True
    monkeypatch.setenv("FREEPROXY_API_KEY", "secret-client-key-0123456789")
    monkeypatch.setenv("FP_API_KEYS", "gateway-client-key-0123456789")
    monkeypatch.setenv("FP_ADMIN_API_KEY", "admin-key-0123456789")
    monkeypatch.setenv("GIGA_AUTH_KEY", "giga-key-0123456789")
    monkeypatch.setenv("YANDEX_API_KEY", "yandex-key-0123456789")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy-user:proxy-secret@proxy.example:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy-user:proxy-secret@proxy.example:8080")
    monkeypatch.setenv("ALL_PROXY", "http://proxy-user:proxy-secret@proxy.example:8080")
    monkeypatch.setenv("NO_PROXY", "localhost")

    result = opencode_launch.launch_in_terminal(
        plan, platform_name="win32", which=lambda name: None, popen=lambda *a, **k: None
    )

    assert result["opened"] is False
    assert result["reason"] == "no supported terminal found on PATH"
    fallback = result["fallback_command"]
    assert "Set-Location -LiteralPath 'C:\\workspace'" in fallback
    assert "$env:FP_HOME = 'C:\\workspace'" in fallback
    assert "& '/usr/bin/python3' -I -m freeproxy.opencode --allow-non-tty" in fallback
    assert "secret-client-key-0123456789" not in fallback
    assert "proxy-secret" not in fallback
    env = opencode_launch._terminal_env(plan)  # noqa: SLF001
    for forbidden in (
        "FREEPROXY_API_KEY",
        "FP_API_KEYS",
        "FP_ADMIN_API_KEY",
        "GIGA_AUTH_KEY",
        "YANDEX_API_KEY",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
    ):
        assert forbidden not in env
    assert "proxy-secret" not in str(env)
    assert env["FP_HOME"] == r"C:\workspace"


def test_non_portable_launch_leaves_fp_home_inherited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = str(tmp_path / "project")
    plan = _plan(workspace, portable=False)
    monkeypatch.delenv("FP_HOME", raising=False)
    monkeypatch.setenv("FP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("FP_API_KEYS", "gateway-secret-0123456789")
    calls: list[dict[str, Any]] = []

    def which(name: str) -> str | None:
        return f"/usr/bin/{name}"

    def popen(argv: list[str], **kwargs: Any) -> None:
        calls.append(kwargs)

    result = opencode_launch.launch_in_terminal(
        plan, platform_name="linux", which=which, popen=popen
    )

    assert result == {"opened": True, "terminal": "xdg-terminal-exec"}
    env = calls[0]["env"]
    assert "FP_HOME" not in env
    assert env["FP_STATE_DIR"] == str(tmp_path / "state")
    assert "FP_API_KEYS" not in env
    fallback = opencode_launch.fallback_command(plan, platform_name="linux")
    assert "FP_HOME=" not in fallback
    assert "python3 -I -m freeproxy.opencode" in fallback
    windows_script = opencode_launch.fallback_command(plan, platform_name="win32")
    assert "$env:FP_HOME" not in windows_script
    assert "-I -m freeproxy.opencode" in windows_script

    # The child resolves the same manual binary as the parent in this layout.
    suffix = ".exe" if os.name == "nt" else ""
    manual = _write_executable(tmp_path / ("manual-opencode" + suffix))
    desktop.update_settings({"opencode_path": str(manual)})
    parent = opencode.resolve_binary()
    assert parent.path == str(manual)
    for key in ("FP_HOME",):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FP_STATE_DIR", str(tmp_path / "state"))
    child = opencode.resolve_binary()
    assert child.path == parent.path
    assert child.source == "manual"


def test_cli_launch_fallback_keeps_paths_usable_and_maps_internal_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_data = {
        "python": str(sys.executable),
        "workspace": str(Path.cwd()),
        "launcher_args": ["--model", "freeproxy/auto"],
    }
    monkeypatch.setattr(
        commands,
        "_opencode_launch_plan_data",
        lambda args, root: (plan_data, []),
    )
    monkeypatch.setattr(
        opencode_launch,
        "launch_in_terminal",
        lambda plan: {
            "opened": False,
            "fallback_command": (
                f"cd {plan['workspace']} && FP_HOME={plan['workspace']} "
                f"{plan['python']} -m freeproxy.opencode --allow-non-tty"
            ),
            "reason": "no terminal",
        },
    )

    code, payload, out = _run_ctl(capsys, "opencode", "launch")

    assert code == 0
    assert payload["command"] == "opencode launch"
    assert payload["data"]["opened"] is False
    assert str(Path.cwd()) in payload["data"]["fallback_command"]
    assert json.dumps(str(Path.cwd()))[1:-1] in out
    assert KEY not in out

    monkeypatch.setattr(
        opencode_launch,
        "launch_in_terminal",
        lambda plan: (_ for _ in ()).throw(RuntimeError("secret 123")),
    )
    code, payload, out = _run_ctl(capsys, "opencode", "launch")
    assert code == 1
    assert payload["error"]["code"] == "opencode_launch_failed"
    assert "secret 123" not in out


# ---------------------------------------------------------------------------
# Hardening regressions


def test_install_accepts_gzip_encoded_response_raw_hash_and_rejects_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    asset = opencode_install.LINUX_X64_ASSET
    payload = _tar_bytes([("package/bin/opencode", b"binary-content", "file")])
    metadata = _metadata(asset, payload, version="3.0.0")
    monkeypatch.setattr(opencode_install, "select_asset_name", lambda: asset)

    def gzip_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == opencode_install.RELEASE_URL:
            return httpx.Response(200, json=metadata)
        return httpx.Response(
            200,
            stream=httpx.ByteStream(payload),
            headers={"Content-Encoding": "gzip"},
        )

    _mock_http(monkeypatch, gzip_handler)
    code, payload_out, _out = _run_ctl(capsys, "opencode", "install")

    assert code == 0
    assert payload_out["data"]["installed"] is True
    assert (
        opencode_install.managed_binary_path("3.0.0").read_text(encoding="utf-8")
        == "binary-content"
    )

    wrong = _metadata(asset, payload, version="3.0.1", sha256="0" * 64)

    def mismatch_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == opencode_install.RELEASE_URL:
            return httpx.Response(200, json=wrong)
        return httpx.Response(
            200,
            stream=httpx.ByteStream(payload),
            headers={"Content-Encoding": "gzip"},
        )

    _mock_http(monkeypatch, mismatch_handler)
    code, payload_out, _out = _run_ctl(capsys, "opencode", "install")
    assert code == 1
    assert payload_out["error"]["code"] == "opencode_checksum_failed"


def test_release_metadata_size_cap(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    oversized = (
        b'{"version":"1.2.3","assets":{"opencode-linux-x64.tar.gz":'
        b'{"url":"https://github.com/a","sha256":"' + b"a" * 64 + b'","size":1}}}'
    )
    oversized = oversized + b" " * (opencode_install.MAX_RELEASE_METADATA_BYTES + 1)
    _mock_http(monkeypatch, _install_transport({}, metadata_raw=oversized))

    code, payload, _out = _run_ctl(capsys, "opencode", "release-info")

    assert code == 1
    assert payload["error"]["code"] == "opencode_release_failed"
    assert "too large" in payload["error"]["message"]


@pytest.mark.parametrize("budget", ["members", "bytes", "zip-members", "zip-bytes"])
def test_install_archive_budgets_are_enforced(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    budget: str,
) -> None:
    asset = (
        opencode_install.WINDOWS_X64_ASSET
        if budget.startswith("zip")
        else opencode_install.LINUX_X64_ASSET
    )
    if budget in {"members", "zip-members"}:
        if budget == "members":
            members = [
                ("package/bin/opencode", b"binary", "file"),
                ("package/a", b"a", "file"),
                ("package/b", b"b", "file"),
            ]
            payload = _tar_bytes(members)
        else:
            payload = _zip_bytes(
                [
                    ("opencode.exe", b"binary", "file"),
                    ("a", b"a", "file"),
                    ("b", b"b", "file"),
                ]
            )
        monkeypatch.setattr(opencode_install, "MAX_ARCHIVE_MEMBERS", 2)
    else:
        if budget == "bytes":
            payload = _tar_bytes([("package/bin/opencode", b"binary-content", "file")])
        else:
            payload = _zip_bytes([("opencode.exe", b"binary-content", "file")])
        monkeypatch.setattr(opencode_install, "MAX_ARCHIVE_EXTRACTED_BYTES", 5)
    metadata = _metadata(asset, payload)
    monkeypatch.setattr(opencode_install, "select_asset_name", lambda: asset)
    _mock_http(monkeypatch, _install_transport(metadata, payload=payload))

    code, payload_out, _out = _run_ctl(capsys, "opencode", "install")

    assert code == 1
    assert payload_out["error"]["code"] == "opencode_install_failed"
    assert not opencode_install.current_path().exists()


def test_install_keyboard_interrupt_writes_cancelled_progress_and_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asset = opencode_install.LINUX_X64_ASSET
    payload = b"downloaded-bytes"
    metadata = _metadata(asset, payload)
    monkeypatch.setattr(opencode_install, "select_asset_name", lambda: asset)
    _mock_http(monkeypatch, _install_transport(metadata, payload=payload))

    def interrupt(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(opencode_install, "_install_binary", interrupt)

    with pytest.raises(KeyboardInterrupt):
        opencode_install.install_opencode()

    progress = json.loads((tmp_path / "state" / "download.json").read_text(encoding="utf-8"))
    assert progress["state"] == "cancelled"
    assert not list(opencode_install.managed_root().rglob("*.part"))
    assert not (tmp_path / "state" / "download.cancel").exists()
    _assert_download_lock_free(tmp_path / "state")


def test_install_binary_keyboard_interrupt_removes_extract_temp_and_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("FP_STATE_DIR", str(tmp_path / "state"))
    archive = tmp_path / "asset.tar.gz"
    archive.write_bytes(_tar_bytes([("package/bin/opencode", b"binary-content", "file")]))
    calls = 0

    def cancel_check() -> None:
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        opencode_install._install_binary(  # noqa: SLF001
            archive,
            "1.2.3",
            opencode_install.LINUX_X64_ASSET,
            cancel_check,
        )

    version_dir = opencode_install.managed_root() / "1.2.3"
    assert not version_dir.exists()
    assert not list(opencode_install.managed_root().rglob("*.tmp"))


def test_download_cancel_replaces_atomically_and_rejects_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FP_STATE_DIR", str(tmp_path / "state"))
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    cancel_path = state_dir / opencode_install.DOWNLOAD_CANCEL_FILENAME
    cancel_path.write_text("old-content\n", encoding="utf-8")
    before = cancel_path.stat().st_ino if os.name == "posix" else None

    data = opencode_install.request_download_cancel()
    assert data == {"cancel_requested": True}
    assert cancel_path.read_text(encoding="utf-8") == "1\n"
    if before is not None:
        assert cancel_path.stat().st_ino != before
    assert not list(state_dir.glob("*.tmp"))

    monkeypatch.setattr(
        opencode_install, "is_link_like", lambda path: path.name == "download.cancel"
    )
    with pytest.raises(opencode_install.OpenCodeInstallError) as info:
        opencode_install.request_download_cancel()
    assert info.value.code == "state_error"


def test_download_status_rejects_non_regular_state_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FP_STATE_DIR", str(tmp_path / "state"))
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "download.json").mkdir()
    with pytest.raises(opencode_install.OpenCodeInstallError) as info:
        opencode_install.read_download_progress()
    assert info.value.code == "state_error"

    monkeypatch.setenv("FP_STATE_DIR", str(tmp_path / "state-as-file"))
    (tmp_path / "state-as-file").write_text("not a directory", encoding="utf-8")
    with pytest.raises(opencode_install.OpenCodeInstallError) as info:
        opencode_install.read_download_progress()
    assert info.value.code == "state_error"


def test_download_lock_is_advisory_and_release_does_not_steal(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    first = opencode_install.acquire_download_lock(state_dir)
    with pytest.raises(opencode_install.OpenCodeInstallError) as info:
        opencode_install.acquire_download_lock(state_dir)
    assert info.value.code == "download_busy"
    first.release()

    second = opencode_install.acquire_download_lock(state_dir)
    try:
        assert (state_dir / "download.lock").is_file()
    finally:
        second.release()


def test_download_lock_concurrent_thread_gets_download_busy(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    held = opencode_install.acquire_download_lock(state_dir)
    results: list[str] = []
    errors: list[BaseException] = []

    def contender() -> None:
        try:
            lock = opencode_install.acquire_download_lock(state_dir)
        except opencode_install.OpenCodeInstallError as exc:
            results.append(exc.code)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        else:
            lock.release()
            results.append("acquired")

    thread = threading.Thread(target=contender)
    try:
        thread.start()
        thread.join(timeout=5)
    finally:
        held.release()
    assert not errors
    assert not thread.is_alive()
    assert results == ["download_busy"]


def test_acquire_file_lock_does_not_modify_preexisting_empty_file(tmp_path: Path) -> None:
    path = tmp_path / "desktop.lock"
    path.write_bytes(b"")

    lock = state.acquire_file_lock(path, timeout_seconds=0)
    lock.release()

    assert path.read_bytes() == b""


@pytest.mark.skipif(os.name != "posix", reason="hardlink ownership check is POSIX-only")
def test_acquire_file_lock_rejects_hardlinked_lock_file(tmp_path: Path) -> None:
    real = tmp_path / "real.lock"
    real.write_text("1\n", encoding="utf-8")
    link = tmp_path / "lock.lock"
    os.link(real, link)

    with pytest.raises(state.FileLockError, match="multiple links"):
        state.acquire_file_lock(link, timeout_seconds=0)


def test_opencode_progress_throttle_limits_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter([10.0, 10.05, 10.19, 10.20])
    monkeypatch.setattr(opencode_install.time, "monotonic", lambda: next(clock))
    throttle = opencode_install._ProgressThrottle()  # noqa: SLF001

    assert [throttle.should_write() for _ in range(4)] == [True, False, False, True]


def test_zip_extract_prechecks_entry_count_before_zipfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "many.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        for name in ("a", "b", "c"):
            bundle.writestr(name, "data")
    monkeypatch.setattr(opencode_install, "MAX_ARCHIVE_MEMBERS", 2)
    monkeypatch.setattr(
        opencode_install.zipfile,
        "ZipFile",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must precheck")),
    )

    with pytest.raises(opencode_install.OpenCodeInstallError, match="too many entries"):
        opencode_install._extract_zip_binary(  # noqa: SLF001
            archive,
            tmp_path / "version",
            cancel_check=lambda: None,
        )


def test_remove_download_file_retries_and_keeps_failed_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "download.part"
    path.write_text("data", encoding="utf-8")
    real_unlink = Path.unlink
    attempts = 0

    def flaky_unlink(self: Path, *args: Any, **kwargs: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PermissionError("busy")
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    assert opencode_install._remove_download_file(path) is None  # noqa: SLF001
    assert not path.exists()

    stuck = tmp_path / "stuck.part"
    stuck.write_text("data", encoding="utf-8")

    def always_busy(self: Path, *args: Any, **kwargs: Any) -> None:
        raise PermissionError("busy")

    monkeypatch.setattr(Path, "unlink", always_busy)
    monkeypatch.setattr(opencode_install, "CLEANUP_RETRY_ATTEMPTS", 2)
    assert opencode_install._remove_download_file(stuck) == stuck  # noqa: SLF001


def test_set_path_rejects_symlink_like_and_stores_canonical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    suffix = ".exe" if os.name == "nt" else ""
    binary = _write_executable(tmp_path / "tools" / f"opencode{suffix}")
    calls: list[list[str]] = []
    _fake_probe_popen(monkeypatch, output=b"opencode 1.2.3\n", calls=calls)

    non_canonical = binary.parent / ".." / binary.parent.name / binary.name
    code, payload, _out = _run_ctl(capsys, "opencode", "set-path", str(non_canonical))
    assert code == 0
    assert calls[-1][0] == str(binary.resolve())
    assert desktop.load_settings()["opencode_path"] == str(binary.resolve())

    monkeypatch.setattr(opencode_install, "is_link_like", lambda path: path == binary.resolve())
    code, payload, _out = _run_ctl(capsys, "opencode", "set-path", str(binary))
    assert code == 1
    assert payload["error"]["code"] == "opencode_invalid_binary"


def test_probe_opencode_version_output_is_capped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    binary = _write_executable(tmp_path / ("opencode" + (".exe" if os.name == "nt" else "")))
    desktop.update_settings({"opencode_path": str(binary)})
    output = b"1.2.3\n" + b"x" * (commands.OPENCODE_VERSION_OUTPUT_LIMIT + 1000)
    created = _fake_probe_popen(monkeypatch, output=output, returncode=None)

    code, payload, _out = _run_ctl(capsys, "opencode", "status")

    assert code == 0
    assert payload["data"]["version"] is None
    assert payload["warnings"] == ["opencode --version output exceeded limit"]
    assert created and created[0].killed >= 1


def _confirmed_install_args(metadata: dict[str, Any], asset: str) -> list[str]:
    entry = metadata["assets"][asset]
    return [
        "opencode",
        "install",
        "--expected-version",
        str(metadata["version"]),
        "--expected-asset",
        asset,
        "--expected-url",
        str(entry["url"]),
        "--expected-sha256",
        str(entry["sha256"]),
        "--expected-size",
        str(entry["size"]),
    ]


@pytest.mark.parametrize("changed", ["version", "asset", "url", "sha256", "size"])
def test_install_refuses_changed_preview_before_asset_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changed: str,
) -> None:
    asset = opencode_install.LINUX_X64_ASSET
    payload = _tar_bytes([("package/bin/opencode", b"fixture", "file")])
    metadata = _metadata(asset, payload, version="2.3.4")
    argv = _confirmed_install_args(metadata, asset)
    index = argv.index(f"--expected-{changed}") + 1
    argv[index] = "1" if changed == "size" else "different"
    transport = _install_transport(metadata, payload=payload)

    def metadata_only(request: httpx.Request) -> httpx.Response:
        assert str(request.url) != metadata["assets"][asset]["url"]
        return transport(request)

    monkeypatch.setattr(opencode_install, "select_asset_name", lambda: asset)
    _mock_http(monkeypatch, metadata_only)
    code, envelope, _out = _run_ctl(capsys, *argv)
    assert code == 1
    assert envelope["error"]["code"] == "opencode_release_changed"
    assert not opencode_install.current_path().exists()


def test_install_accepts_unchanged_preview(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asset = opencode_install.LINUX_X64_ASSET
    payload = _tar_bytes([("package/bin/opencode", b"fixture", "file")])
    metadata = _metadata(asset, payload, version="2.3.4")
    monkeypatch.setattr(opencode_install, "select_asset_name", lambda: asset)
    _mock_http(monkeypatch, _install_transport(metadata, payload=payload))
    code, envelope, _out = _run_ctl(capsys, *_confirmed_install_args(metadata, asset))
    assert code == 0
    assert envelope["data"]["installed"] is True


def test_install_refuses_partial_preview_before_fetch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        opencode_install, "install_opencode", lambda **_kwargs: pytest.fail("unexpected fetch")
    )
    code, envelope, _out = _run_ctl(capsys, "opencode", "install", "--expected-version", "1.2.3")
    assert code == 2
    assert envelope["error"]["code"] == "usage_error"
