"""Managed OpenCode installs, release metadata and download progress.

This module backs the desktop ``opencode release-info/install`` and
``download status/cancel`` commands.  It never stores secrets: only release
metadata, a checksum, a path and download byte counters are written below the
data directory (``paths.app_home()/opencode``) and state directory
(``paths.state_dir()``).  Archives are checked before extraction and only the
expected executable entry is written.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import stat
import struct
import sys
import tarfile
import tempfile
import time
import zipfile
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from . import paths, state
from .fslinks import chmod_no_follow, fchmod_fd, is_link_like
from .sanitize import safe_path

RELEASE_URL = "https://opencode.ai/update/api/latest/cli/opencode"
RELEASE_TIMEOUT_SECONDS = 10.0
DOWNLOAD_TIMEOUT_SECONDS = 60.0
MAX_REDIRECTS = 5
MAX_RELEASE_METADATA_BYTES = 64 * 1024
MAX_OPENCODE_ASSET_BYTES = 512 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 1024
MAX_ARCHIVE_EXTRACTED_BYTES = 512 * 1024 * 1024
MAX_STATE_BYTES = 64 * 1024
CLEANUP_RETRY_ATTEMPTS = 3
CLEANUP_RETRY_SECONDS = 0.05
PROGRESS_WRITE_INTERVAL_SECONDS = 0.2
PROC_CPUINFO = Path("/proc/cpuinfo")
ALLOWED_RELEASE_HOSTS = frozenset(
    {
        "opencode.ai",
        "github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
        "raw.githubusercontent.com",
        "codeload.github.com",
    }
)
LINUX_X64_ASSET = "opencode-linux-x64.tar.gz"
LINUX_X64_BASELINE_ASSET = "opencode-linux-x64-baseline.tar.gz"
WINDOWS_X64_ASSET = "opencode-windows-x64.zip"
WINDOWS_X64_BASELINE_ASSET = "opencode-windows-x64-baseline.zip"
MANAGED_DIR_NAME = "opencode"
CURRENT_FILENAME = "current.json"
DOWNLOAD_STATE_FILENAME = "download.json"
DOWNLOAD_CANCEL_FILENAME = "download.cancel"
DOWNLOAD_LOCK_FILENAME = "download.lock"
DOWNLOAD_STATES = frozenset(
    {"downloading", "verifying", "installing", "done", "failed", "cancelled"}
)
_SAFE_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_TAR_MEMBER_NAMES = frozenset({"opencode", "package/bin/opencode"})
_ZIP_MEMBER_NAME = "opencode.exe"


class OpenCodeInstallError(Exception):
    """A typed OpenCode install/launch failure with a safe message."""

    def __init__(
        self,
        code: str,
        message: str,
        hint: str | None = None,
        *,
        network: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.network = network


class _DownloadCancelled(Exception):
    """Internal cancellation signal; converted to ``download_cancelled``."""


@dataclass(frozen=True)
class BinaryResolution:
    path: str | None
    source: str | None
    warning: str | None = None


def managed_root() -> Path:
    """Return the per-user managed OpenCode directory under the data root."""
    return paths.app_home() / MANAGED_DIR_NAME


def current_path() -> Path:
    return managed_root() / CURRENT_FILENAME


def download_state_path() -> Path:
    return paths.state_dir() / DOWNLOAD_STATE_FILENAME


def download_cancel_path() -> Path:
    return paths.state_dir() / DOWNLOAD_CANCEL_FILENAME


def download_lock_path() -> Path:
    return paths.state_dir() / DOWNLOAD_LOCK_FILENAME


def binary_name(platform_name: str | None = None) -> str:
    name = (platform_name if platform_name is not None else sys.platform).lower()
    return "opencode.exe" if name.startswith("win") else "opencode"


def managed_binary_path(version: str) -> Path:
    return managed_root() / version / binary_name()


def is_valid_binary_file(path: Path, *, require_absolute: bool = True) -> bool:
    """True for an absolute regular executable file (links/directories rejected)."""
    if require_absolute and not path.is_absolute():
        return False
    try:
        info = path.lstat()
    except (OSError, ValueError):
        return False
    if is_link_like(path) or stat.S_ISLNK(info.st_mode):
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    if os.name == "nt":
        return path.suffix.lower() in {".exe", ".cmd", ".bat"}
    return bool(info.st_mode & 0o111)


def canonical_binary_path(raw_path: str | Path) -> Path | None:
    """Validate a manual binary path without following links; return canonical path."""
    try:
        candidate = Path(raw_path)
    except (TypeError, ValueError):
        return None
    if not candidate.is_absolute():
        return None
    if state.first_link_like_ancestor(candidate, is_link_like) is not None:
        return None
    if not is_valid_binary_file(candidate, require_absolute=True):
        return None
    try:
        canonical = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if not is_valid_binary_file(canonical, require_absolute=True):
        return None
    return canonical


def _link_error(code: str, message: str) -> OpenCodeInstallError:
    return OpenCodeInstallError(
        code,
        message,
        "Replace the link/junction with a regular path and retry.",
    )


def _reject_link_path(path: Path, code: str) -> None:
    if state.first_link_like_ancestor(path, is_link_like) is not None:
        raise _link_error(code, "refusing to use an OpenCode path through a link or junction.")


def _ensure_safe_dir(directory: Path, code: str) -> None:
    _reject_link_path(directory, code)
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        raise OpenCodeInstallError(
            code,
            f"cannot prepare an OpenCode directory ({exc.strerror or type(exc).__name__}).",
            "Check the directory permissions.",
        ) from None
    _reject_link_path(directory, code)
    try:
        info = directory.lstat()
    except OSError as exc:
        raise OpenCodeInstallError(
            code,
            f"cannot inspect an OpenCode directory ({exc.strerror or type(exc).__name__}).",
            "Check the directory permissions.",
        ) from None
    if is_link_like(directory) or not stat.S_ISDIR(info.st_mode):
        raise OpenCodeInstallError(
            code,
            "the OpenCode directory path is not a regular directory.",
            "Remove the conflicting entry and retry.",
        )
    if os.name != "nt":
        chmod_no_follow(directory, 0o700)


def _read_regular_bytes(path: Path, code: str, *, limit: int = MAX_STATE_BYTES) -> bytes | None:
    _reject_link_path(path, code)
    try:
        info = path.lstat()
    except FileNotFoundError:
        parent = path.parent
        try:
            parent_info = parent.lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise OpenCodeInstallError(
                code,
                f"cannot inspect an OpenCode directory ({exc.strerror or type(exc).__name__}).",
                "Check the state directory permissions.",
            ) from None
        if is_link_like(parent) or not stat.S_ISDIR(parent_info.st_mode):
            raise OpenCodeInstallError(
                code,
                "the OpenCode state path is not a directory.",
                "Remove the conflicting file and retry.",
            ) from None
        return None
    except OSError as exc:
        raise OpenCodeInstallError(
            code,
            f"cannot inspect an OpenCode file ({exc.strerror or type(exc).__name__}).",
            "Check the file permissions.",
        ) from None
    if is_link_like(path):
        raise _link_error(code, "refusing to read an OpenCode file through a link or junction.")
    if not stat.S_ISREG(info.st_mode):
        raise OpenCodeInstallError(code, "the OpenCode path is not a regular file.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise OpenCodeInstallError(
            code,
            f"cannot read an OpenCode file ({exc.strerror or type(exc).__name__}).",
            "Check the file permissions.",
        ) from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise OpenCodeInstallError(code, "the OpenCode path is not a regular file.")
        if info.st_size > limit:
            raise OpenCodeInstallError(code, "the OpenCode file is too large.")
        handle = os.fdopen(descriptor, "rb")
        descriptor = -1
        with handle:
            raw = handle.read(limit + 1)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(raw) > limit:
        raise OpenCodeInstallError(code, "the OpenCode file is too large.")
    return raw


def _atomic_write_bytes(path: Path, payload: bytes, *, code: str, mode: int = 0o600) -> None:
    _ensure_safe_dir(path.parent, code)
    _reject_link_path(path, code)
    if os.path.lexists(path) and (is_link_like(path) or not path.is_file()):
        raise OpenCodeInstallError(code, "refusing to replace a non-regular OpenCode file.")
    try:
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
        )
    except OSError as exc:
        raise OpenCodeInstallError(
            code,
            f"cannot create an OpenCode temporary file ({exc.strerror or type(exc).__name__}).",
            "Check the directory permissions.",
        ) from None
    temp_path = Path(temp_name)
    try:
        fchmod_fd(descriptor, mode)
        handle = os.fdopen(descriptor, "wb")
        descriptor = -1
        with handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        chmod_no_follow(temp_path, mode)
        _reject_link_path(path, code)
        if os.path.lexists(path) and (is_link_like(path) or not path.is_file()):
            raise OpenCodeInstallError(code, "refusing to replace a non-regular OpenCode file.")
        os.replace(temp_path, path)
    except OSError as exc:
        if descriptor >= 0:
            with suppress(OSError):
                os.close(descriptor)
        with suppress(OSError):
            temp_path.unlink()
        raise OpenCodeInstallError(
            code,
            f"cannot write an OpenCode file ({exc.strerror or type(exc).__name__}).",
            "Check the directory permissions.",
        ) from None
    except BaseException:
        if descriptor >= 0:
            with suppress(OSError):
                os.close(descriptor)
        with suppress(OSError):
            temp_path.unlink()
        raise


def _atomic_write_json(
    path: Path, data: Mapping[str, Any], *, code: str, mode: int = 0o600
) -> None:
    payload = (json.dumps(dict(data), indent=2, ensure_ascii=True) + "\n").encode("utf-8")
    _atomic_write_bytes(path, payload, code=code, mode=mode)


def _parse_current(raw: bytes) -> tuple[dict[str, Any] | None, str | None]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        return None, "managed OpenCode install metadata is not valid JSON."
    if not isinstance(data, dict):
        return None, "managed OpenCode install metadata is not an object."
    version = data.get("version")
    if not isinstance(version, str) or not _SAFE_VERSION_RE.fullmatch(version):
        return None, "managed OpenCode install metadata has an invalid version."
    return data, None


def _managed_installation() -> tuple[Path | None, str | None, str | None]:
    """Return ``(binary_path, version, warning)`` for the managed install."""
    path = current_path()
    try:
        raw = _read_regular_bytes(path, "state_error")
    except OpenCodeInstallError:
        return None, None, "managed OpenCode install metadata is unreadable; ignoring it."
    if raw is None:
        return None, None, None
    data, warning = _parse_current(raw)
    if data is None:
        return None, None, warning
    version = str(data["version"])
    binary = managed_root() / version / binary_name()
    try:
        _reject_link_path(binary, "state_error")
    except OpenCodeInstallError:
        return None, version, "managed OpenCode binary path uses a link; ignoring it."
    if not is_valid_binary_file(binary, require_absolute=False):
        return None, version, "managed OpenCode binary is missing or not executable; ignoring it."
    return binary, version, None


def resolve_binary(
    *,
    manual_path: str | None = None,
    warning: str | None = None,
) -> BinaryResolution:
    """Resolve OpenCode binary: manual setting, managed install, then PATH."""
    notes: list[str] = []
    if warning:
        notes.append(warning)
    if manual_path is not None:
        candidate = Path(manual_path)
        if (
            manual_path.strip()
            and candidate.is_absolute()
            and state.first_link_like_ancestor(candidate, is_link_like) is None
            and is_valid_binary_file(candidate, require_absolute=True)
        ):
            return BinaryResolution(
                path=str(candidate),
                source="manual",
                warning="; ".join(notes) or None,
            )
        notes.append("configured opencode_path is missing or not an executable file; ignoring it.")
    managed, _version, managed_warning = _managed_installation()
    if managed_warning:
        notes.append(managed_warning)
    if managed is not None:
        return BinaryResolution(
            path=str(managed),
            source="managed",
            warning="; ".join(notes) or None,
        )
    found = shutil.which("opencode")
    if found:
        return BinaryResolution(path=found, source="path", warning="; ".join(notes) or None)
    return BinaryResolution(path=None, source=None, warning="; ".join(notes) or None)


def _linux_avx2() -> bool | None:
    try:
        text = PROC_CPUINFO.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    found_flags = False
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        if not separator:
            continue
        if key.strip().lower() not in {"flags", "features"}:
            continue
        found_flags = True
        if "avx2" in {token.lower() for token in value.split()}:
            return True
    return False if found_flags else None


def _windows_avx2() -> bool | None:
    try:
        import ctypes
    except ImportError:  # pragma: no cover - ctypes is in the stdlib
        return None
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None
    try:
        kernel32 = windll.kernel32
        probe = getattr(kernel32, "IsProcessorFeaturePresent", None)
        if probe is None:
            return None
        return bool(probe(40))
    except (AttributeError, OSError, TypeError, ValueError):
        return None


def avx2_available() -> bool | None:
    """Return CPU AVX2 support when detectable, else ``None`` (use standard)."""
    platform_name = sys.platform.lower()
    if platform_name.startswith("linux"):
        return _linux_avx2()
    if platform_name in {"win32", "cygwin"}:
        return _windows_avx2()
    return None


def select_asset_name(
    *,
    platform_name: str | None = None,
    machine: str | None = None,
    avx2: bool | None = None,
) -> str:
    """Pick the release asset for the current OS/arch and CPU capability."""
    os_name = (platform_name if platform_name is not None else sys.platform).lower()
    arch = (machine if machine is not None else platform.machine()).lower()
    if arch not in {"x86_64", "amd64", "x64"}:
        raise OpenCodeInstallError(
            "opencode_release_failed",
            f"unsupported CPU architecture for OpenCode downloads: {arch or 'unknown'}.",
        )
    if os_name.startswith("linux"):
        standard = LINUX_X64_ASSET
        baseline = LINUX_X64_BASELINE_ASSET
    elif os_name.startswith("win"):
        standard = WINDOWS_X64_ASSET
        baseline = WINDOWS_X64_BASELINE_ASSET
    else:
        raise OpenCodeInstallError(
            "opencode_release_failed",
            f"unsupported platform for OpenCode downloads: {os_name or 'unknown'}.",
        )
    if avx2 is None:
        avx2 = avx2_available()
    return baseline if avx2 is False else standard


def _validate_https_url(url: object, *, code: str) -> str:
    if not isinstance(url, str) or not url or any(ch.isspace() for ch in url):
        raise OpenCodeInstallError(code, "OpenCode release URL is invalid.")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise OpenCodeInstallError(code, "OpenCode release URL is invalid.") from None
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise OpenCodeInstallError(code, "OpenCode release URL must use https.")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise OpenCodeInstallError(code, "OpenCode release URL must not contain credentials.")
    if parts.hostname.lower().rstrip(".") not in ALLOWED_RELEASE_HOSTS:
        raise OpenCodeInstallError(code, "OpenCode release URL host is not allowed.")
    try:
        port = parts.port
    except ValueError:
        raise OpenCodeInstallError(code, "OpenCode release URL has an invalid port.") from None
    if port not in {None, 443}:
        raise OpenCodeInstallError(code, "OpenCode release URL port is not allowed.")
    return url


def _validate_asset_entry(name: str, entry: object) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise OpenCodeInstallError(
            "opencode_release_failed",
            f"OpenCode release asset {name!r} has an invalid entry.",
        )
    url = _validate_https_url(entry.get("url"), code="opencode_release_failed")
    sha = entry.get("sha256")
    if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha):
        raise OpenCodeInstallError(
            "opencode_release_failed",
            f"OpenCode release asset {name!r} has an invalid sha256.",
        )
    size = entry.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise OpenCodeInstallError(
            "opencode_release_failed",
            f"OpenCode release asset {name!r} has an invalid size.",
        )
    return {"url": url, "sha256": sha.lower(), "size": size}


def _parse_asset_container(
    raw: object, *, field: str, allow_list: bool
) -> dict[str, dict[str, Any]]:
    assets: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for name, entry in raw.items():
            if not isinstance(name, str) or not name or len(name) > 200:
                raise OpenCodeInstallError(
                    "opencode_release_failed",
                    "OpenCode release metadata has an invalid asset name.",
                )
            assets[name] = _validate_asset_entry(name, entry)
    elif allow_list and isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                raise OpenCodeInstallError(
                    "opencode_release_failed",
                    "OpenCode release metadata has an invalid asset entry.",
                )
            name = item.get("name")
            if not isinstance(name, str) or not name or len(name) > 200:
                raise OpenCodeInstallError(
                    "opencode_release_failed",
                    "OpenCode release metadata has an invalid asset name.",
                )
            assets[name] = _validate_asset_entry(name, item)
    else:
        raise OpenCodeInstallError(
            "opencode_release_failed", f"OpenCode release metadata has an invalid {field} field."
        )
    if not assets:
        raise OpenCodeInstallError(
            "opencode_release_failed", "OpenCode release metadata has no assets."
        )
    return assets


def parse_release_metadata(data: object) -> dict[str, Any]:
    """Validate release metadata and return ``{version, assets}``.

    The current OpenCode endpoint nests assets under ``metadata.files``; older
    metadata used a top-level ``assets`` object or list.  ``metadata.files`` is
    primary and the legacy field remains a fallback when no files map is given.
    """
    if not isinstance(data, dict):
        raise OpenCodeInstallError(
            "opencode_release_failed", "OpenCode release metadata is not a JSON object."
        )
    version = data.get("version")
    if not isinstance(version, str) or not _SAFE_VERSION_RE.fullmatch(version):
        raise OpenCodeInstallError(
            "opencode_release_failed", "OpenCode release metadata has an invalid version."
        )
    if "name" in data:
        name = data.get("name")
        if not isinstance(name, str) or name != "cli":
            raise OpenCodeInstallError(
                "opencode_release_failed", "OpenCode release metadata has an invalid name."
            )
    if "distribution" in data:
        distribution = data.get("distribution")
        if not isinstance(distribution, str) or distribution != "opencode":
            raise OpenCodeInstallError(
                "opencode_release_failed",
                "OpenCode release metadata has an invalid distribution.",
            )
    metadata = data.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        raise OpenCodeInstallError(
            "opencode_release_failed", "OpenCode release metadata has an invalid metadata field."
        )
    if isinstance(metadata, dict) and "files" in metadata:
        assets = _parse_asset_container(
            metadata.get("files"), field="metadata.files", allow_list=False
        )
    elif "assets" in data:
        assets = _parse_asset_container(data.get("assets"), field="assets", allow_list=True)
    else:
        raise OpenCodeInstallError(
            "opencode_release_failed", "OpenCode release metadata has an invalid assets field."
        )
    return {"version": version, "assets": assets}


def _client_for(transport: httpx.BaseTransport | None, *, timeout: float) -> httpx.Client:
    if transport is not None:
        return httpx.Client(
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        )
    client = _new_client()
    client.timeout = httpx.Timeout(timeout)
    return client


def _new_client() -> httpx.Client:
    return httpx.Client(
        timeout=RELEASE_TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
    )


def fetch_release_metadata(transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    try:
        with (
            _client_for(transport, timeout=RELEASE_TIMEOUT_SECONDS) as client,
            client.stream("GET", RELEASE_URL) as response,
        ):
            if not 200 <= response.status_code < 300:
                raise OpenCodeInstallError(
                    "opencode_release_failed",
                    f"GET OpenCode release metadata -> HTTP {response.status_code}.",
                    "Retry later or check network access.",
                    network=True,
                )
            chunks: list[bytes] = []
            size = 0
            try:
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > MAX_RELEASE_METADATA_BYTES:
                        raise OpenCodeInstallError(
                            "opencode_release_failed",
                            "OpenCode release metadata is too large.",
                        )
                    chunks.append(chunk)
            except OpenCodeInstallError:
                raise
            except (httpx.HTTPError, OSError, ValueError) as exc:
                raise OpenCodeInstallError(
                    "opencode_release_failed",
                    f"cannot fetch OpenCode release metadata ({type(exc).__name__}).",
                    "Check the network connection and retry.",
                    network=True,
                ) from None
    except OpenCodeInstallError:
        raise
    except (httpx.HTTPError, OSError, ValueError) as exc:
        raise OpenCodeInstallError(
            "opencode_release_failed",
            f"cannot fetch OpenCode release metadata ({type(exc).__name__}).",
            "Check the network connection and retry.",
            network=True,
        ) from None
    try:
        data = json.loads(b"".join(chunks))
    except (UnicodeError, ValueError):
        raise OpenCodeInstallError(
            "opencode_release_failed",
            "OpenCode release metadata is not valid JSON.",
        ) from None
    return parse_release_metadata(data)


def _select_asset(metadata: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    assets = metadata.get("assets")
    if not isinstance(assets, Mapping):
        raise OpenCodeInstallError(
            "opencode_release_failed", "OpenCode release metadata has no assets."
        )
    name = select_asset_name()
    entry = assets.get(name)
    if not isinstance(entry, Mapping):
        raise OpenCodeInstallError(
            "opencode_release_failed",
            f"OpenCode release has no asset {name} for this platform.",
        )
    return name, dict(entry)


def release_info(transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    metadata = fetch_release_metadata(transport)
    version = str(metadata["version"])
    asset_name, entry = _select_asset(metadata)
    binary, installed_version, _warning = _managed_installation()
    install_dir = managed_root() / version
    return {
        "version": version,
        "asset": asset_name,
        "url": str(entry["url"]),
        "sha256": str(entry["sha256"]),
        "size": int(entry["size"]),
        "install_dir": safe_path(install_dir),
        "installed": binary is not None and installed_version == version,
        "installed_version": installed_version,
    }


def _timestamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_current(
    version: str,
    asset: str,
    target: Path,
    sha256: str,
) -> None:
    data = {
        "version": version,
        "asset": asset,
        "path": str(target),
        "sha256": sha256,
        "installed_at": _timestamp(),
    }
    _atomic_write_json(current_path(), data, code="opencode_install_failed")


def _read_progress() -> dict[str, Any] | None:
    raw = _read_regular_bytes(download_state_path(), "state_error")
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise OpenCodeInstallError(
            "state_error", "OpenCode download state is not valid JSON."
        ) from None
    if not isinstance(data, dict):
        raise OpenCodeInstallError("state_error", "OpenCode download state is not an object.")
    kind = data.get("kind")
    status_value = data.get("state")
    downloaded = data.get("downloaded_bytes")
    total = data.get("total_bytes")
    if kind is not None and not isinstance(kind, str):
        raise OpenCodeInstallError("state_error", "OpenCode download state has an invalid kind.")
    if not isinstance(status_value, str) or status_value not in DOWNLOAD_STATES:
        raise OpenCodeInstallError("state_error", "OpenCode download state is invalid.")
    if downloaded is not None and (
        isinstance(downloaded, bool) or not isinstance(downloaded, int) or downloaded < 0
    ):
        raise OpenCodeInstallError("state_error", "OpenCode download progress counter is invalid.")
    if total is not None and (isinstance(total, bool) or not isinstance(total, int) or total < 0):
        raise OpenCodeInstallError("state_error", "OpenCode download progress counter is invalid.")
    return {
        "kind": kind,
        "state": status_value,
        "downloaded_bytes": downloaded,
        "total_bytes": total,
    }


def read_download_progress() -> dict[str, Any]:
    progress = _read_progress()
    if progress is None:
        return {
            "kind": None,
            "state": "idle",
            "downloaded_bytes": 0,
            "total_bytes": 0,
        }
    return progress


def _progress_value(value: int | None) -> int | None:
    return None if value is None else max(0, int(value))


def _write_progress(
    state_dir: Path,
    status_value: str,
    downloaded: int | None,
    total: int | None,
    *,
    kind: str = "opencode",
) -> None:
    _atomic_write_json(
        state_dir / DOWNLOAD_STATE_FILENAME,
        {
            "kind": kind,
            "state": status_value,
            "downloaded_bytes": _progress_value(downloaded),
            "total_bytes": _progress_value(total),
        },
        code="state_error",
    )


def _write_progress_quiet(
    state_dir: Path,
    status_value: str,
    downloaded: int | None,
    total: int | None,
    *,
    kind: str = "opencode",
) -> None:
    with suppress(OpenCodeInstallError, OSError):
        _write_progress(state_dir, status_value, downloaded, total, kind=kind)


class _ProgressThrottle:
    def __init__(self) -> None:
        self.last_write: float | None = None

    def should_write(self) -> bool:
        now = time.monotonic()
        if (
            self.last_write is None
            or now - self.last_write + 1e-9 >= PROGRESS_WRITE_INTERVAL_SECONDS
        ):
            self.last_write = now
            return True
        return False


def _latest_progress_counts(state_dir: Path, downloaded: int, total: int) -> tuple[int, int]:
    try:
        progress = _read_progress()
    except OpenCodeInstallError:
        return downloaded, total
    if progress is None:
        return downloaded, total
    current_downloaded = progress["downloaded_bytes"]
    current_total = progress["total_bytes"]
    new_downloaded = (
        downloaded if current_downloaded is None else max(downloaded, int(current_downloaded))
    )
    new_total = total or (0 if current_total is None else int(current_total))
    return new_downloaded, new_total


def _clear_cancel_flag(state_dir: Path) -> None:
    path = state_dir / DOWNLOAD_CANCEL_FILENAME
    _reject_link_path(path, "state_error")
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise OpenCodeInstallError(
            "state_error",
            f"cannot clear the download cancel flag ({exc.strerror or type(exc).__name__}).",
        ) from None


def request_download_cancel() -> dict[str, Any]:
    state_dir = paths.state_dir()
    _ensure_safe_dir(state_dir, "state_error")
    path = state_dir / DOWNLOAD_CANCEL_FILENAME
    _reject_link_path(path, "state_error")
    if os.path.lexists(path) and (is_link_like(path) or not path.is_file()):
        raise OpenCodeInstallError("state_error", "download cancel flag is not a regular file.")
    _atomic_write_bytes(path, b"1\n", code="state_error")
    return {"cancel_requested": True}


def _cancel_requested(state_dir: Path) -> bool:
    path = state_dir / DOWNLOAD_CANCEL_FILENAME
    _reject_link_path(path, "state_error")
    if os.path.lexists(path) and (is_link_like(path) or not path.is_file()):
        raise OpenCodeInstallError("state_error", "download cancel flag is not a regular file.")
    return path.exists()


def acquire_download_lock(state_dir: Path | None = None) -> state.FileLock:
    """Acquire the shared single-download OS advisory lock."""
    return _acquire_download_lock(paths.state_dir() if state_dir is None else state_dir)


def release_download_lock(lock: state.FileLock) -> None:
    """Release the shared single-download OS advisory lock."""
    lock.release()


def clear_download_cancel(state_dir: Path | None = None) -> None:
    """Remove any stale download cancellation flag."""
    _clear_cancel_flag(paths.state_dir() if state_dir is None else state_dir)


def cancel_requested(state_dir: Path | None = None) -> bool:
    """Return True when another command requested download cancellation."""
    return _cancel_requested(paths.state_dir() if state_dir is None else state_dir)


def write_download_progress(
    kind: str,
    state: str,
    downloaded_bytes: int | None,
    total_bytes: int | None,
    *,
    quiet: bool = False,
) -> None:
    """Write generic download progress for ``download status``."""
    state_dir = paths.state_dir()
    if quiet:
        _write_progress_quiet(state_dir, state, downloaded_bytes, total_bytes, kind=kind)
    else:
        _write_progress(state_dir, state, downloaded_bytes, total_bytes, kind=kind)


def _check_cancel(state_dir: Path) -> None:
    if _cancel_requested(state_dir):
        raise _DownloadCancelled


def _acquire_download_lock(state_dir: Path) -> state.FileLock:
    _ensure_safe_dir(state_dir, "state_error")
    path = state_dir / DOWNLOAD_LOCK_FILENAME
    _reject_link_path(path, "state_error")
    if os.path.lexists(path) and (is_link_like(path) or not path.is_file()):
        raise OpenCodeInstallError("state_error", "download lock path is not a regular file.")
    try:
        return state.acquire_file_lock(path, timeout_seconds=0.0)
    except state.FileLockBusy:
        raise OpenCodeInstallError(
            "download_busy",
            "another download is already running.",
            "Wait for it to finish or run `freeproxy-ctl download cancel`.",
        ) from None
    except state.FileLockError:
        raise OpenCodeInstallError(
            "state_error",
            "cannot lock the download state.",
            "Check the state directory permissions.",
        ) from None


def _safe_archive_name(name: object) -> str:
    if not isinstance(name, str) or not name or "\x00" in name:
        raise OpenCodeInstallError("opencode_install_failed", "archive contains an invalid name.")
    cleaned = name.replace("\\", "/")
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":"):
        raise OpenCodeInstallError("opencode_install_failed", "archive contains an absolute path.")
    parts = [part for part in cleaned.split("/") if part not in {"", "."}]
    if not parts:
        if cleaned in {"", ".", "./"}:
            return ""
        raise OpenCodeInstallError("opencode_install_failed", "archive contains an invalid name.")
    if any(part == ".." for part in parts):
        raise OpenCodeInstallError("opencode_install_failed", "archive contains path traversal.")
    return "/".join(parts)


def _copy_archive_member(
    source: Any,
    version_dir: Path,
    *,
    cancel_check: Callable[[], None],
) -> Path:
    try:
        descriptor, temp_name = tempfile.mkstemp(
            prefix=".opencode-extract-", suffix=".tmp", dir=version_dir
        )
    except OSError as exc:
        raise OpenCodeInstallError(
            "opencode_install_failed",
            f"cannot create an extraction temporary file ({exc.strerror or type(exc).__name__}).",
        ) from None
    temp_path = Path(temp_name)
    try:
        fchmod_fd(descriptor, 0o600)
        handle = os.fdopen(descriptor, "wb")
        descriptor = -1
        written = 0
        with handle:
            while True:
                cancel_check()
                chunk = source.read(65536)
                if not chunk:
                    break
                cancel_check()
                written += len(chunk)
                if written > MAX_OPENCODE_ASSET_BYTES:
                    raise OpenCodeInstallError(
                        "opencode_install_failed", "extracted OpenCode binary is too large."
                    )
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        return temp_path
    except BaseException:
        if descriptor >= 0:
            with suppress(OSError):
                os.close(descriptor)
        _remove_download_file(temp_path)
        raise


def _extract_tar_binary(
    archive: Path,
    version_dir: Path,
    *,
    cancel_check: Callable[[], None],
) -> Path:
    with tarfile.open(archive, mode="r:gz") as bundle:
        candidate: tarfile.TarInfo | None = None
        total_bytes = 0
        for member_count, member in enumerate(bundle, start=1):
            if member_count > MAX_ARCHIVE_MEMBERS:
                raise OpenCodeInstallError(
                    "opencode_install_failed", "archive contains too many entries."
                )
            name = _safe_archive_name(member.name)
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise OpenCodeInstallError(
                    "opencode_install_failed", "archive contains a link or special entry."
                )
            if not (member.isreg() or member.isdir()):
                raise OpenCodeInstallError(
                    "opencode_install_failed", "archive contains an unsupported entry type."
                )
            if member.size < 0:
                raise OpenCodeInstallError(
                    "opencode_install_failed", "archive contains an invalid entry size."
                )
            total_bytes += member.size
            if total_bytes > MAX_ARCHIVE_EXTRACTED_BYTES:
                raise OpenCodeInstallError(
                    "opencode_install_failed", "archive is too large when extracted."
                )
            if member.isreg() and name in _TAR_MEMBER_NAMES:
                if candidate is not None:
                    raise OpenCodeInstallError(
                        "opencode_install_failed", "archive contains duplicate OpenCode binaries."
                    )
                candidate = member
        if candidate is None:
            raise OpenCodeInstallError(
                "opencode_install_failed", "archive does not contain the OpenCode binary."
            )
        stream = bundle.extractfile(candidate)
        if stream is None:
            raise OpenCodeInstallError(
                "opencode_install_failed", "cannot read the OpenCode binary."
            )
        with stream:
            return _copy_archive_member(stream, version_dir, cancel_check=cancel_check)


def _zip_is_symlink(info: zipfile.ZipInfo) -> bool:
    mode = info.external_attr >> 16
    return stat.S_ISLNK(mode)


def _zip_entry_count_from_eocd(archive: Path, *, limit: int) -> int:
    """Read the ZIP central-directory entry count before opening ZipFile."""
    try:
        size = archive.stat().st_size
        tail_size = min(size, 65557)
        with archive.open("rb") as handle:
            handle.seek(size - tail_size)
            tail = handle.read(tail_size)
    except OSError as exc:
        raise OpenCodeInstallError(
            "opencode_install_failed",
            f"cannot read OpenCode archive ({exc.strerror or type(exc).__name__}).",
        ) from None
    base_offset = size - len(tail)
    position = tail.rfind(b"PK\x05\x06")
    while position != -1:
        if position + 22 <= len(tail):
            try:
                fields = struct.unpack_from("<4s4H2LH", tail, position)
            except struct.error:
                fields = ()
            if len(fields) == 8:
                comment_length = int(fields[7])
                if position + 22 + comment_length == len(tail):
                    entries = int(fields[4])
                    cd_size = int(fields[5])
                    cd_offset = int(fields[6])
                    if entries == 0xFFFF or cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF:
                        entries = _zip64_entry_count(archive, base_offset + position, size)
                    if entries > limit:
                        raise OpenCodeInstallError(
                            "opencode_install_failed",
                            "archive contains too many entries.",
                        )
                    return entries
        position = tail.rfind(b"PK\x05\x06", 0, position)
    raise OpenCodeInstallError("opencode_install_failed", "archive is not a valid ZIP file.")


def _zip64_entry_count(archive: Path, eocd_offset: int, archive_size: int) -> int:
    locator_offset = eocd_offset - 20
    if locator_offset < 0:
        return 0xFFFF
    try:
        with archive.open("rb") as handle:
            handle.seek(locator_offset)
            locator = handle.read(20)
            if len(locator) < 20 or locator[:4] != b"PK\x06\x07":
                return 0xFFFF
            record_offset = struct.unpack_from("<Q", locator, 8)[0]
            if record_offset + 56 > archive_size:
                return 0xFFFF
            handle.seek(record_offset)
            record = handle.read(56)
    except OSError:
        return 0xFFFF
    if len(record) < 56 or record[:4] != b"PK\x06\x06":
        return 0xFFFF
    return int(struct.unpack_from("<Q", record, 32)[0])


def _extract_zip_binary(
    archive: Path,
    version_dir: Path,
    *,
    cancel_check: Callable[[], None],
) -> Path:
    _zip_entry_count_from_eocd(archive, limit=MAX_ARCHIVE_MEMBERS)
    with zipfile.ZipFile(archive) as bundle:
        candidate: zipfile.ZipInfo | None = None
        total_bytes = 0
        for member_count, info in enumerate(bundle.infolist(), start=1):
            if member_count > MAX_ARCHIVE_MEMBERS:
                raise OpenCodeInstallError(
                    "opencode_install_failed", "archive contains too many entries."
                )
            name = _safe_archive_name(info.filename)
            if _zip_is_symlink(info):
                raise OpenCodeInstallError(
                    "opencode_install_failed", "archive contains a symbolic link."
                )
            mode = info.external_attr >> 16
            file_type = stat.S_IFMT(mode)
            if file_type not in {0, stat.S_IFREG, stat.S_IFDIR}:
                raise OpenCodeInstallError(
                    "opencode_install_failed", "archive contains a special file."
                )
            if info.is_dir():
                continue
            if info.file_size < 0:
                raise OpenCodeInstallError(
                    "opencode_install_failed", "archive contains an invalid entry size."
                )
            total_bytes += info.file_size
            if total_bytes > MAX_ARCHIVE_EXTRACTED_BYTES:
                raise OpenCodeInstallError(
                    "opencode_install_failed", "archive is too large when extracted."
                )
            if name == _ZIP_MEMBER_NAME:
                if candidate is not None:
                    raise OpenCodeInstallError(
                        "opencode_install_failed", "archive contains duplicate OpenCode binaries."
                    )
                candidate = info
        if candidate is None:
            raise OpenCodeInstallError(
                "opencode_install_failed", "archive does not contain the OpenCode binary."
            )
        with bundle.open(candidate) as stream:
            return _copy_archive_member(stream, version_dir, cancel_check=cancel_check)


def _cleanup_install_temp(
    temp_path: Path | None,
    version_dir: Path,
    *,
    version_dir_existed: bool,
) -> Path | None:
    remaining = _remove_download_file(temp_path)
    if not version_dir_existed:
        with suppress(OSError):
            version_dir.rmdir()
    return remaining


def _install_binary(
    archive: Path,
    version: str,
    asset_name: str,
    cancel_check: Callable[[], None],
) -> Path:
    managed = managed_root()
    _ensure_safe_dir(managed, "opencode_install_failed")
    version_dir = managed / version
    version_dir_existed = version_dir.exists()
    _ensure_safe_dir(version_dir, "opencode_install_failed")
    target = version_dir / binary_name()
    _reject_link_path(target, "opencode_install_failed")
    if os.path.lexists(target) and not target.is_file():
        raise OpenCodeInstallError(
            "opencode_install_failed", "OpenCode binary target is not a regular file."
        )
    cancel_check()
    temp_path: Path | None = None
    try:
        if asset_name.endswith(".tar.gz"):
            temp_path = _extract_tar_binary(archive, version_dir, cancel_check=cancel_check)
        elif asset_name.endswith(".zip"):
            temp_path = _extract_zip_binary(archive, version_dir, cancel_check=cancel_check)
        else:
            raise OpenCodeInstallError(
                "opencode_install_failed", "unsupported OpenCode release asset format."
            )
        cancel_check()
        if os.name != "nt":
            os.chmod(temp_path, 0o755)
        _reject_link_path(target, "opencode_install_failed")
        if os.path.lexists(target) and (is_link_like(target) or not target.is_file()):
            raise OpenCodeInstallError(
                "opencode_install_failed", "OpenCode binary target is not a regular file."
            )
        os.replace(temp_path, target)
        temp_path = None
        return target
    except OpenCodeInstallError:
        _cleanup_install_temp(temp_path, version_dir, version_dir_existed=version_dir_existed)
        raise
    except _DownloadCancelled:
        _cleanup_install_temp(temp_path, version_dir, version_dir_existed=version_dir_existed)
        raise
    except Exception as exc:
        _cleanup_install_temp(temp_path, version_dir, version_dir_existed=version_dir_existed)
        if isinstance(exc, OSError):
            reason = exc.strerror or type(exc).__name__
            message = f"cannot install the OpenCode binary ({reason})."
        else:
            message = f"cannot extract the OpenCode binary ({type(exc).__name__})."
        raise OpenCodeInstallError(
            "opencode_install_failed",
            message,
            "Check the archive and data directory permissions.",
        ) from None
    except BaseException:
        _cleanup_install_temp(temp_path, version_dir, version_dir_existed=version_dir_existed)
        raise


def _download_to_temp(
    state_dir: Path,
    transport: httpx.BaseTransport | None,
    entry: Mapping[str, Any],
    expected_size: int,
) -> tuple[Path, int, str]:
    temp_path: Path | None = None
    response: httpx.Response | None = None
    client = _client_for(transport, timeout=DOWNLOAD_TIMEOUT_SECONDS)
    try:
        current_url = _validate_https_url(entry.get("url"), code="opencode_download_failed")
        try:
            for _ in range(MAX_REDIRECTS + 1):
                request = client.build_request("GET", current_url)
                response = client.send(request, stream=True)
                if response.is_redirect:
                    location = response.headers.get("location")
                    response.close()
                    response = None
                    if not location:
                        raise OpenCodeInstallError(
                            "opencode_download_failed",
                            "OpenCode download redirect has no location.",
                        )
                    current_url = _validate_https_url(
                        urljoin(current_url, location), code="opencode_download_failed"
                    )
                    continue
                break
            else:
                raise OpenCodeInstallError(
                    "opencode_download_failed", "too many OpenCode download redirects."
                )
        except OpenCodeInstallError:
            raise
        except (httpx.HTTPError, OSError, ValueError) as exc:
            raise OpenCodeInstallError(
                "opencode_download_failed",
                f"cannot download the OpenCode binary ({type(exc).__name__}).",
                "Check the network connection and retry.",
                network=True,
            ) from None
        if response is None:
            raise OpenCodeInstallError(
                "opencode_download_failed", "OpenCode download returned no response."
            )
        if not 200 <= response.status_code < 300:
            raise OpenCodeInstallError(
                "opencode_download_failed",
                f"OpenCode download -> HTTP {response.status_code}.",
                "Retry later or check network access.",
                network=True,
            )
        managed = managed_root()
        _ensure_safe_dir(managed, "opencode_install_failed")
        try:
            descriptor, temp_name = tempfile.mkstemp(
                prefix=".opencode-download-", suffix=".part", dir=managed
            )
        except OSError as exc:
            raise OpenCodeInstallError(
                "opencode_install_failed",
                f"cannot create a download temporary file ({exc.strerror or type(exc).__name__}).",
            ) from None
        temp_path = Path(temp_name)
        throttle = _ProgressThrottle()
        downloaded = 0
        try:
            fchmod_fd(descriptor, 0o600)
            handle = os.fdopen(descriptor, "wb")
            descriptor = -1
            hasher = hashlib.sha256()
            with handle:
                if hasattr(response, "_content"):
                    buffered = response.content

                    def buffered_chunks() -> Any:
                        if buffered:
                            yield buffered

                    iterator = buffered_chunks()
                else:
                    iterator = response.iter_raw()
                while True:
                    _check_cancel(state_dir)
                    try:
                        chunk = next(iterator)
                    except StopIteration:
                        break
                    except (httpx.HTTPError, OSError, ValueError) as exc:
                        raise OpenCodeInstallError(
                            "opencode_download_failed",
                            f"OpenCode download was interrupted ({type(exc).__name__}).",
                            "Check the network connection and retry.",
                            network=True,
                        ) from None
                    if not chunk:
                        continue
                    _check_cancel(state_dir)
                    downloaded += len(chunk)
                    if downloaded > expected_size:
                        raise OpenCodeInstallError(
                            "opencode_checksum_failed",
                            "OpenCode download size does not match release metadata.",
                        )
                    if downloaded > MAX_OPENCODE_ASSET_BYTES:
                        raise OpenCodeInstallError(
                            "opencode_download_failed",
                            "OpenCode release asset exceeds the size limit.",
                        )
                    hasher.update(chunk)
                    handle.write(chunk)
                    if throttle.should_write():
                        _write_progress(state_dir, "downloading", downloaded, expected_size)
                handle.flush()
                os.fsync(handle.fileno())
            return temp_path, downloaded, hasher.hexdigest()
        except BaseException:
            if downloaded > 0:
                _write_progress_quiet(state_dir, "downloading", downloaded, expected_size)
            if descriptor >= 0:
                with suppress(OSError):
                    os.close(descriptor)
            _remove_download_file(temp_path)
            raise
    finally:
        if response is not None:
            response.close()
        client.close()


def _result_from_install(
    *,
    version: str,
    asset_name: str,
    entry: Mapping[str, Any],
    target: Path,
) -> dict[str, Any]:
    return {
        "version": version,
        "asset": asset_name,
        "url": str(entry["url"]),
        "sha256": str(entry["sha256"]),
        "size": int(entry["size"]),
        "install_dir": safe_path(managed_root() / version),
        "installed": True,
        "installed_version": version,
    }


def _remove_download_file(path: Path | None) -> Path | None:
    """Remove a temporary file with retries; keep the reference unless removed."""
    if path is None:
        return None
    for attempt in range(CLEANUP_RETRY_ATTEMPTS):
        try:
            path.unlink()
            return None
        except FileNotFoundError:
            return None
        except OSError:
            if attempt + 1 < CLEANUP_RETRY_ATTEMPTS:
                time.sleep(CLEANUP_RETRY_SECONDS)
    return path


def install_opencode(
    transport: httpx.BaseTransport | None = None,
    *,
    expected: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    state_dir = paths.state_dir()
    lock = _acquire_download_lock(state_dir)
    download_path: Path | None = None
    downloaded = 0
    total = 0
    try:
        _clear_cancel_flag(state_dir)
        try:
            metadata = fetch_release_metadata(transport)
        except OpenCodeInstallError as exc:
            _write_progress_quiet(state_dir, "failed", 0, 0)
            if exc.network and exc.code == "opencode_release_failed":
                raise OpenCodeInstallError(
                    "opencode_download_failed",
                    exc.message,
                    exc.hint,
                    network=True,
                ) from None
            raise
        version = str(metadata["version"])
        try:
            asset_name, entry = _select_asset(metadata)
        except OpenCodeInstallError:
            _write_progress_quiet(state_dir, "failed", 0, 0)
            raise
        total = int(entry["size"])
        if expected is not None and dict(expected) != {
            "version": version,
            "asset": asset_name,
            "url": str(entry["url"]),
            "sha256": str(entry["sha256"]),
            "size": total,
        }:
            # Refetched metadata must match what the user confirmed, before
            # any binary bytes are requested. Never silently update a preview.
            raise OpenCodeInstallError(
                "opencode_release_changed",
                "OpenCode release metadata differs from the confirmed preview.",
                "Refresh release info and confirm the new preview.",
            )
        if total > MAX_OPENCODE_ASSET_BYTES:
            _write_progress_quiet(state_dir, "failed", 0, total)
            raise OpenCodeInstallError(
                "opencode_download_failed",
                "OpenCode release asset exceeds the size limit.",
            )
        _write_progress(state_dir, "downloading", 0, total)
        download_path, downloaded, digest = _download_to_temp(state_dir, transport, entry, total)
        _check_cancel(state_dir)
        _write_progress(state_dir, "verifying", downloaded, total)
        if downloaded != total or digest.lower() != str(entry["sha256"]).lower():
            raise OpenCodeInstallError(
                "opencode_checksum_failed",
                "OpenCode download checksum or size does not match release metadata.",
                "Retry the download; the incomplete file was removed.",
            )
        _write_progress(state_dir, "installing", downloaded, total)
        target = _install_binary(
            download_path,
            version,
            asset_name,
            lambda: _check_cancel(state_dir),
        )
        download_path = _remove_download_file(download_path)
        _write_current(version, asset_name, target, str(entry["sha256"]))
        _write_progress(state_dir, "done", downloaded, total)
        return _result_from_install(
            version=version,
            asset_name=asset_name,
            entry=entry,
            target=target,
        )
    except _DownloadCancelled:
        downloaded, total = _latest_progress_counts(state_dir, downloaded, total)
        _write_progress_quiet(state_dir, "cancelled", downloaded, total)
        raise OpenCodeInstallError(
            "download_cancelled",
            "OpenCode download was cancelled.",
            "Run `freeproxy-ctl opencode install` again when ready.",
        ) from None
    except OpenCodeInstallError as exc:
        downloaded, total = _latest_progress_counts(state_dir, downloaded, total)
        if exc.code != "download_cancelled":
            _write_progress_quiet(state_dir, "failed", downloaded, total)
        raise
    except KeyboardInterrupt:
        downloaded, total = _latest_progress_counts(state_dir, downloaded, total)
        _write_progress_quiet(state_dir, "cancelled", downloaded, total)
        raise
    except OSError as exc:
        downloaded, total = _latest_progress_counts(state_dir, downloaded, total)
        _write_progress_quiet(state_dir, "failed", downloaded, total)
        raise OpenCodeInstallError(
            "opencode_install_failed",
            f"cannot install OpenCode ({exc.strerror or type(exc).__name__}).",
            "Check the data and state directory permissions.",
        ) from None
    except (tarfile.TarError, zipfile.BadZipFile, EOFError, ValueError) as exc:
        downloaded, total = _latest_progress_counts(state_dir, downloaded, total)
        _write_progress_quiet(state_dir, "failed", downloaded, total)
        raise OpenCodeInstallError(
            "opencode_install_failed",
            f"cannot extract the OpenCode archive ({type(exc).__name__}).",
        ) from None
    except BaseException:
        downloaded, total = _latest_progress_counts(state_dir, downloaded, total)
        _write_progress_quiet(state_dir, "failed", downloaded, total)
        raise
    finally:
        try:
            if download_path is not None:
                download_path = _remove_download_file(download_path)
            with suppress(OpenCodeInstallError, OSError):
                _clear_cancel_flag(state_dir)
        finally:
            lock.release()
