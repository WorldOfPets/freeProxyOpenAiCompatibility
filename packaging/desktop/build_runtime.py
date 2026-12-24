"""Build an offline desktop runtime archive for the host platform.

The runtime contains a pinned python-build-standalone interpreter, locked
production dependencies, the FreeProxyAPI wheel, config/examples and licence
files.  uv is used only at build time; the extracted runtime needs no uv,
virtual environment or pip.

Usage::

    uv run python packaging/desktop/build_runtime.py
    uv run python packaging/desktop/build_runtime.py --cache-dir cache --output out/runtime.zip
    uv run python packaging/desktop/build_runtime.py --archive /path/to/pbs.tar.gz
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
PACKAGING_DIR = Path(__file__).resolve().parent
PINS_PATH = PACKAGING_DIR / "runtime_pins.json"
DEFAULT_CACHE_DIR = PACKAGING_DIR / "cache"
DEFAULT_DIST_DIR = PACKAGING_DIR / "dist"
RUNTIME_ENTRYPOINTS: dict[str, str] = {
    "windows-x64": "python/python.exe",
    "linux-x64": "python/bin/python3",
}
DOWNLOAD_CHUNK = 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 120
ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
MAX_ARCHIVE_MEMBERS = 10_000
MAX_ARCHIVE_TOTAL_BYTES = 1024 * 1024 * 1024
PINNED_RELEASE_HOST = "github.com"
PINNED_RELEASE_PREFIX = "/astral-sh/python-build-standalone/releases/download/"
ALLOWED_DOWNLOAD_HOSTS = frozenset(
    {
        PINNED_RELEASE_HOST,
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
_WINDOWS_RESERVED_RE = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.IGNORECASE)
RUNTIME_ASSET_FILES = (
    Path("config") / "providers.json",
    Path(".env.example"),
    Path("LICENSE"),
    Path("THIRD_PARTY_NOTICES.md"),
    Path("examples") / "opencode.jsonc",
    Path("examples") / "opencode-multi-agent.jsonc",
    Path("examples") / "opencode.demo.jsonc",
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class BuildError(RuntimeError):
    """A clear, user-facing runtime build failure."""


def _validate_url(url: object, *, allow_redirect_hosts: bool) -> str:
    if not isinstance(url, str) or not url or any(ch.isspace() for ch in url):
        raise BuildError("archive URL is invalid")
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        raise BuildError("archive URL is invalid") from None
    if parts.scheme.lower() != "https":
        raise BuildError("archive URL must use https")
    if (
        parts.username is not None
        or parts.password is not None
        or "@" in parts.netloc
        or "\\" in parts.netloc
        or not parts.hostname
    ):
        raise BuildError("archive URL must not contain credentials or malformed hosts")
    try:
        port = parts.port
    except ValueError:
        raise BuildError("archive URL has an invalid port") from None
    if port not in {None, 443}:
        raise BuildError("archive URL port is not allowed")
    host = parts.hostname.lower().rstrip(".")
    allowed = ALLOWED_DOWNLOAD_HOSTS if allow_redirect_hosts else {PINNED_RELEASE_HOST}
    if host not in allowed:
        raise BuildError("archive URL host is not allowed")
    if host == PINNED_RELEASE_HOST:
        if not parts.path.startswith(PINNED_RELEASE_PREFIX) or len(parts.path) <= len(
            PINNED_RELEASE_PREFIX
        ):
            raise BuildError("archive URL is not a python-build-standalone release")
        if parts.query:
            raise BuildError("archive URL must not contain a query")
    elif not parts.path or parts.path == "/":
        raise BuildError("redirect archive URL has no path")
    if parts.fragment:
        raise BuildError("archive URL must not contain a fragment")
    return url


def validate_pinned_url(url: object) -> str:
    """Validate a pinned python-build-standalone GitHub release URL."""
    return _validate_url(url, allow_redirect_hosts=False)


def validate_download_url(url: object) -> str:
    """Validate a download or redirect URL against allowed GitHub hosts."""
    return _validate_url(url, allow_redirect_hosts=True)


class _ValidatingRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject redirect hops that leave the allowed GitHub download hosts."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        validate_download_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _default_open(request: urllib.request.Request, timeout: float) -> Any:
    if urllib.request.urlopen is not _ORIGINAL_URLOPEN:
        return urllib.request.urlopen(request, timeout=timeout)
    opener = urllib.request.build_opener(_ValidatingRedirectHandler())
    return opener.open(request, timeout=timeout)


_ORIGINAL_URLOPEN = urllib.request.urlopen


def host_platform() -> str:
    """Return the pinned platform key for the current host."""
    system = platform.system().lower()
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64", "x64"}:
        if system == "windows":
            return "windows-x64"
        if system == "linux":
            return "linux-x64"
    raise BuildError(
        f"unsupported host platform: {platform.system()} {platform.machine()}; "
        "supported: windows-x64, linux-x64"
    )


def _platform_aliases(value: str) -> str | None:
    aliases = {
        "windows": "windows-x64",
        "windows-x64": "windows-x64",
        "win32": "windows-x64",
        "linux": "linux-x64",
        "linux-x64": "linux-x64",
    }
    return aliases.get(value.strip().lower())


def resolve_platform(value: str | None = None) -> str:
    """Validate ``--platform`` against the host; cross-builds are refused."""
    host = host_platform()
    if value is None:
        return host
    selected = _platform_aliases(value)
    if selected is None:
        raise BuildError(f"unsupported --platform {value!r}; supported: windows-x64, linux-x64")
    if selected != host:
        raise BuildError(
            f"--platform {value!r} does not match host platform {host!r}; "
            "cross-builds are not supported"
        )
    return selected


def runtime_entrypoint(platform_key: str) -> str:
    try:
        return RUNTIME_ENTRYPOINTS[platform_key]
    except KeyError:
        raise BuildError(f"unsupported runtime platform: {platform_key!r}") from None


def load_pins(path: Path | None = None) -> dict[str, Any]:
    """Load and validate ``runtime_pins.json``."""
    pins_path = PINS_PATH if path is None else path
    try:
        data = json.loads(pins_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise BuildError(
            f"cannot read pins file {pins_path}: {exc.strerror or type(exc).__name__}"
        ) from None
    except (UnicodeError, ValueError) as exc:
        raise BuildError(f"invalid pins file {pins_path}: {type(exc).__name__}") from None
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise BuildError("runtime_pins.json must be an object with schema_version 1")
    for key in ("release", "python_version", "variant"):
        if not isinstance(data.get(key), str) or not data[key]:
            raise BuildError(f"runtime_pins.json has an invalid {key}")
    if data["variant"] != "install_only_stripped":
        raise BuildError("runtime_pins.json must pin install_only_stripped")
    assets = data.get("assets")
    if not isinstance(assets, dict):
        raise BuildError("runtime_pins.json must contain assets")
    for platform_key in ("linux-x64", "windows-x64"):
        asset = assets.get(platform_key)
        if not isinstance(asset, dict):
            raise BuildError(f"runtime_pins.json is missing asset {platform_key}")
        for key in ("platform", "arch", "triple", "filename", "url"):
            if not isinstance(asset.get(key), str) or not asset[key]:
                raise BuildError(f"asset {platform_key} has an invalid {key}")
        validate_pinned_url(asset["url"])
        pinned_path = urllib.parse.unquote(urllib.parse.urlsplit(asset["url"]).path)
        if not pinned_path.endswith("/" + asset["filename"]):
            raise BuildError(f"asset {platform_key} URL does not match its filename")
        size = asset.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise BuildError(f"asset {platform_key} has an invalid size")
        sha = asset.get("sha256")
        if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha):
            raise BuildError(f"asset {platform_key} has an invalid sha256")
        if "/" in asset["filename"] or "\\" in asset["filename"]:
            raise BuildError(f"asset {platform_key} filename must not contain a path")
    return data


def asset_for(platform_key: str, pins: Mapping[str, Any]) -> dict[str, Any]:
    assets = pins.get("assets")
    if not isinstance(assets, Mapping) or platform_key not in assets:
        raise BuildError(f"no pinned runtime asset for {platform_key}")
    asset = assets[platform_key]
    if not isinstance(asset, Mapping):
        raise BuildError(f"invalid pinned runtime asset for {platform_key}")
    return dict(asset)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(DOWNLOAD_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_archive(path: Path, asset: Mapping[str, Any]) -> None:
    """Verify size and SHA-256 of a PBS archive without mutating it."""
    if not path.is_file():
        raise BuildError(f"archive not found: {path}")
    expected_size = int(asset["size"])
    try:
        actual_size = path.stat().st_size
    except OSError as exc:
        raise BuildError(
            f"cannot read archive {path}: {exc.strerror or type(exc).__name__}"
        ) from None
    if actual_size != expected_size:
        raise BuildError(
            f"archive size mismatch for {path.name}: expected {expected_size}, got {actual_size}"
        )
    expected_sha = str(asset["sha256"]).lower()
    try:
        actual_sha = _sha256_file(path)
    except OSError as exc:
        raise BuildError(
            f"cannot read archive {path}: {exc.strerror or type(exc).__name__}"
        ) from None
    if actual_sha != expected_sha:
        raise BuildError(
            f"archive sha256 mismatch for {path.name}: expected {expected_sha}, got {actual_sha}"
        )


def download_archive(
    asset: Mapping[str, Any],
    destination: Path,
    *,
    opener: Callable[..., Any] | None = None,
) -> Path:
    """Download and verify the pinned PBS archive atomically."""
    url = validate_pinned_url(asset.get("url"))
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BuildError(
            f"cannot create download directory {destination.parent}: "
            f"{exc.strerror or type(exc).__name__}"
        ) from None
    expected_size = int(asset["size"])
    expected_sha = str(asset["sha256"]).lower()
    open_url = _default_open if opener is None else opener
    try:
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{destination.name}.", suffix=".part", dir=destination.parent
        )
    except OSError as exc:
        raise BuildError(
            f"cannot create cache temporary file: {exc.strerror or type(exc).__name__}"
        ) from None
    temp_path = Path(temp_name)
    digest = hashlib.sha256()
    downloaded = 0
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "freeproxyapi-desktop-runtime-build"},
    )
    try:
        try:
            handle = os.fdopen(descriptor, "wb")
        except OSError as exc:
            with suppress(OSError):
                os.close(descriptor)
            raise BuildError(
                f"cannot open temporary archive file: {exc.strerror or type(exc).__name__}"
            ) from None
        with handle:
            try:
                response_context = open_url(request, timeout=DOWNLOAD_TIMEOUT_SECONDS)
            except (OSError, ValueError, urllib.error.URLError) as exc:
                raise BuildError(f"cannot download {url}: {exc}") from None
            try:
                with response_context as response:
                    final_url: Any = None
                    geturl = getattr(response, "geturl", None)
                    if callable(geturl):
                        final_url = geturl()
                    elif isinstance(getattr(response, "url", None), str):
                        final_url = response.url
                    if isinstance(final_url, str) and final_url:
                        validate_download_url(final_url)
                    while True:
                        try:
                            chunk = response.read(DOWNLOAD_CHUNK)
                        except (OSError, ValueError, urllib.error.URLError) as exc:
                            raise BuildError(f"cannot download {url}: {exc}") from None
                        if not chunk:
                            break
                        downloaded += len(chunk)
                        if downloaded > expected_size:
                            raise BuildError(
                                f"download exceeds expected size for {asset['filename']}"
                            )
                        digest.update(chunk)
                        try:
                            handle.write(chunk)
                        except OSError as exc:
                            raise BuildError(
                                "cannot write archive temporary file: "
                                f"{exc.strerror or type(exc).__name__}"
                            ) from None
            except BuildError:
                raise
            except (OSError, ValueError, urllib.error.URLError) as exc:
                raise BuildError(f"cannot download {url}: {exc}") from None
        if downloaded != expected_size:
            raise BuildError(
                f"download size mismatch for {asset['filename']}: "
                f"expected {expected_size}, got {downloaded}"
            )
        actual_sha = digest.hexdigest()
        if actual_sha != expected_sha:
            raise BuildError(
                f"download sha256 mismatch for {asset['filename']}: "
                f"expected {expected_sha}, got {actual_sha}"
            )
        try:
            os.replace(temp_path, destination)
        except OSError as exc:
            raise BuildError(
                f"cannot write pinned archive {destination}: {exc.strerror or type(exc).__name__}"
            ) from None
        return destination
    except OSError as exc:
        with suppress(OSError):
            temp_path.unlink()
        raise BuildError(
            f"cannot write pinned archive {destination}: {exc.strerror or type(exc).__name__}"
        ) from None
    except BaseException:
        with suppress(OSError):
            temp_path.unlink()
        raise


def ensure_archive(
    asset: Mapping[str, Any],
    *,
    cache_dir: Path,
    archive_override: Path | None = None,
    force: bool = False,
    opener: Callable[..., Any] | None = None,
) -> Path:
    if archive_override is not None:
        verify_archive(archive_override, asset)
        return archive_override
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BuildError(
            f"cannot prepare cache directory {cache_dir}: {exc.strerror or type(exc).__name__}"
        ) from None
    cached = cache_dir / str(asset["filename"])
    if cached.exists():
        try:
            verify_archive(cached, asset)
        except BuildError as exc:
            if not force:
                raise BuildError(f"{exc}; pass --force to re-download") from None
            with suppress(OSError):
                cached.unlink()
        else:
            print(f"Using cached PBS archive: {cached}", flush=True)
            return cached
    print(f"Downloading PBS archive: {asset['url']}", flush=True)
    return download_archive(asset, cached, opener=opener)


def _validate_archive_component(component: str, original: str) -> None:
    if (
        component in {"", ".", ".."}
        or ":" in component
        or component.endswith((".", " "))
        or _WINDOWS_RESERVED_RE.match(component)
    ):
        raise BuildError(f"unsafe archive member name: {original!r}")


def safe_archive_name(name: str) -> str:
    if not isinstance(name, str) or not name or "\x00" in name:
        raise BuildError(f"unsafe archive member name: {name!r}")
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise BuildError(f"unsafe absolute archive member: {name!r}")
    if normalized.endswith("/"):
        normalized = normalized[:-1]
    if not normalized:
        raise BuildError(f"unsafe archive member path: {name!r}")
    parts = normalized.split("/")
    for part in parts:
        _validate_archive_component(part, name)
    return "/".join(parts)


_safe_archive_name = safe_archive_name


def _resolve_symlink_target(link_relative: str, target: str) -> str:
    """Resolve a relative symlink target and require it to stay below root."""
    if not isinstance(target, str) or not target or "\x00" in target or "\\" in target:
        raise BuildError(f"unsafe symlink target for {link_relative!r}: {target!r}")
    if target.startswith("/") or re.match(r"^[A-Za-z]:", target):
        raise BuildError(f"absolute symlink target for {link_relative!r}: {target!r}")
    parent = PurePosixPath(link_relative).parent
    stack = [] if parent == PurePosixPath(".") else list(parent.parts)
    for part in target.split("/"):
        if part in {"", "."}:
            raise BuildError(f"unsafe symlink target for {link_relative!r}: {target!r}")
        if part == "..":
            if not stack:
                raise BuildError(
                    f"symlink target escapes extraction root for {link_relative!r}: {target!r}"
                )
            stack.pop()
            continue
        _validate_archive_component(part, target)
        stack.append(part)
    if not stack:
        raise BuildError(f"invalid symlink target for {link_relative!r}: {target!r}")
    return "/".join(stack)


def _materialize_links(
    destination: Path,
    regular_files: set[str],
    directories: set[str],
    pending_links: Mapping[str, tuple[str, str]],
    extracted_bytes: list[int] | None = None,
) -> None:
    """Materialize safe internal symlinks/hardlinks as regular files.

    Link chains are resolved only after every regular file is extracted, so a
    link may target a later archive member; every hop must stay inside the
    extraction root and end at a regular file.
    """
    resolved: dict[str, str] = {}

    def resolve(relative: str, chain: frozenset[str]) -> str:
        if relative in regular_files:
            return relative
        if relative in resolved:
            return resolved[relative]
        if relative in directories:
            raise BuildError(f"archive link target is not a regular file: {relative!r}")
        if relative not in pending_links:
            raise BuildError(f"archive link target does not exist: {relative!r}")
        if relative in chain:
            raise BuildError(f"archive link cycle: {relative!r}")
        _kind, target = pending_links[relative]
        final = resolve(target, chain | {relative})
        resolved[relative] = final
        return final

    for relative in sorted(pending_links):
        final_relative = resolve(relative, frozenset())
        source = destination / final_relative
        target_path = destination / relative
        try:
            source_size = source.stat().st_size
            if (
                extracted_bytes is not None
                and extracted_bytes[0] + source_size > MAX_ARCHIVE_TOTAL_BYTES
            ):
                raise BuildError("archive exceeds total extracted size limit")
            target_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target_path)
            if extracted_bytes is not None:
                extracted_bytes[0] += source_size
        except OSError as exc:
            raise BuildError(
                f"cannot materialize archive link {relative!r}: "
                f"{exc.strerror or type(exc).__name__}"
            ) from None


def safe_extract_tar(archive: Path, destination: Path) -> None:
    """Extract a PBS ``.tar.gz`` safely.

    Path traversal, absolute paths, escaping/absolute links and special files
    are rejected.  Safe relative symlinks and hardlinks staying inside the
    extraction root are validated after full extraction and materialized as
    regular files (no symlinks are created).
    """
    if not archive.is_file():
        raise BuildError(f"archive not found: {archive}")
    try:
        destination.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BuildError(
            f"cannot create extraction directory {destination}: "
            f"{exc.strerror or type(exc).__name__}"
        ) from None
    root = destination.resolve()
    seen: set[str] = set()
    regular_files: set[str] = set()
    directories: set[str] = set()
    pending_links: dict[str, tuple[str, str]] = {}
    declared_bytes = 0
    extracted_bytes = [0]
    try:
        with tarfile.open(archive, "r:gz") as bundle:
            for member_count, member in enumerate(bundle, start=1):
                if member_count > MAX_ARCHIVE_MEMBERS:
                    raise BuildError(
                        f"archive contains too many members (limit {MAX_ARCHIVE_MEMBERS})"
                    )
                relative = safe_archive_name(member.name)
                if relative in seen:
                    raise BuildError(f"duplicate archive member: {relative}")
                seen.add(relative)
                if not isinstance(member.size, int) or member.size < 0:
                    raise BuildError(f"invalid archive member size: {member.name!r}")
                if member.isreg():
                    if member.size > MAX_ARCHIVE_TOTAL_BYTES:
                        raise BuildError(f"archive member exceeds size limit: {member.name!r}")
                    declared_bytes += member.size
                    if declared_bytes > MAX_ARCHIVE_TOTAL_BYTES:
                        raise BuildError("archive exceeds total extracted size limit")
                if member.isdir():
                    target = (destination / relative).resolve(strict=False)
                    if target != root and root not in target.parents:
                        raise BuildError(f"archive member escapes destination: {member.name!r}")
                    try:
                        target.mkdir(parents=True, exist_ok=True)
                        mode = stat.S_IMODE(member.mode) & 0o777
                        if mode:
                            with suppress(OSError):
                                os.chmod(target, mode | 0o700)
                    except OSError as exc:
                        raise BuildError(
                            f"cannot extract {member.name!r}: {exc.strerror or type(exc).__name__}"
                        ) from None
                    directories.add(relative)
                    continue
                if member.issym() or member.islnk():
                    if member.issym():
                        link_target = _resolve_symlink_target(relative, member.linkname)
                        pending_links[relative] = ("symlink", link_target)
                    else:
                        pending_links[relative] = (
                            "hardlink",
                            safe_archive_name(member.linkname),
                        )
                    continue
                if member.isdev() or member.isfifo() or not member.isreg():
                    raise BuildError(f"unsupported archive member type: {member.name!r}")
                target = (destination / relative).resolve(strict=False)
                if target != root and root not in target.parents:
                    raise BuildError(f"archive member escapes destination: {member.name!r}")
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source = bundle.extractfile(member)
                    if source is None:
                        raise BuildError(f"cannot read archive member: {member.name!r}")
                    copied = 0
                    with source, target.open("wb") as output:
                        while True:
                            chunk = source.read(DOWNLOAD_CHUNK)
                            if not chunk:
                                break
                            copied += len(chunk)
                            if copied > member.size:
                                raise BuildError(
                                    f"archive member exceeds declared size: {member.name!r}"
                                )
                            extracted_bytes[0] += len(chunk)
                            if extracted_bytes[0] > MAX_ARCHIVE_TOTAL_BYTES:
                                raise BuildError("archive exceeds total extracted size limit")
                            output.write(chunk)
                    mode = stat.S_IMODE(member.mode) & 0o777
                    if mode:
                        with suppress(OSError):
                            os.chmod(target, mode)
                except OSError as exc:
                    raise BuildError(
                        f"cannot extract {member.name!r}: {exc.strerror or type(exc).__name__}"
                    ) from None
                regular_files.add(relative)
        _materialize_links(
            destination,
            regular_files,
            directories,
            pending_links,
            extracted_bytes,
        )
    except BuildError:
        raise
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise BuildError(f"invalid PBS archive {archive}: {type(exc).__name__}") from None


def copy_pbs_licenses(stage: Path) -> list[Path]:
    """Copy PBS licence files from ``python/`` to the runtime root."""
    copied: list[Path] = []
    python_dir = stage / "python"
    if not python_dir.is_dir():
        return copied
    for source in sorted(python_dir.iterdir()):
        if not source.is_file():
            continue
        lowered = source.name.lower()
        if not lowered.startswith(("license", "copying", "notice")):
            continue
        target = stage / f"PYTHON_{source.name}"
        shutil.copy2(source, target)
        copied.append(target)
    return copied


def strip_runtime_tree(root: Path) -> int:
    """Remove Python bytecode caches from the staged runtime tree."""
    removed = 0
    for current, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        directory = Path(current)
        for filename in filenames:
            if filename.endswith((".pyc", ".pyo")):
                with suppress(OSError):
                    (directory / filename).unlink()
                    removed += 1
        for dirname in list(dirnames):
            if dirname in {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}:
                target = directory / dirname
                if target.is_symlink():
                    raise BuildError(f"runtime tree contains symlink: {target}")
                shutil.rmtree(target, ignore_errors=True)
                removed += 1
    return removed


def read_project_version() -> str:
    try:
        data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise BuildError(f"cannot read project version: {type(exc).__name__}") from None
    version = data.get("project", {}).get("version")
    if not isinstance(version, str) or not version:
        raise BuildError("pyproject.toml has no project version")
    return version


def _collect_runtime_files(root: Path) -> list[tuple[str, Path]]:
    files: list[tuple[str, Path]] = []
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        if path.is_symlink():
            raise BuildError(f"runtime tree contains symlink: {path.relative_to(root).as_posix()}")
        if path.is_file():
            files.append((path.relative_to(root).as_posix(), path))
    return files


def write_runtime_zip(
    runtime_dir: Path,
    output: Path,
    *,
    timestamp: tuple[int, int, int, int, int, int] = ZIP_TIMESTAMP,
) -> int:
    """Write runtime files with stable order, timestamps and permissions."""
    try:
        files = _collect_runtime_files(runtime_dir)
        output.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BuildError(
            f"cannot read runtime tree or prepare {output.parent}: "
            f"{exc.strerror or type(exc).__name__}"
        ) from None
    try:
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for relative, path in files:
                info = zipfile.ZipInfo(relative, date_time=timestamp)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.create_system = 3
                mode = stat.S_IMODE(path.stat().st_mode)
                executable = bool(mode & 0o111) or path.suffix.lower() in {".exe", ".dll"}
                permissions = 0o755 if executable else 0o644
                info.external_attr = (stat.S_IFREG | permissions) << 16
                if any(ord(char) > 127 for char in relative):
                    info.flag_bits |= 0x800
                data = path.read_bytes()
                info.file_size = len(data)
                archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
    except OSError as exc:
        raise BuildError(
            f"cannot write runtime zip {output}: {exc.strerror or type(exc).__name__}"
        ) from None
    return len(files)


def _run(command: list[str], *, cwd: Path = REPO_ROOT, timeout: float = 900.0) -> None:
    try:
        result = subprocess.run(
            command,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise BuildError(f"command timed out: {' '.join(command)}") from None
    except OSError as exc:
        raise BuildError(f"cannot run {command[0]}: {exc.strerror or type(exc).__name__}") from None
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        if len(detail) > 2000:
            detail = detail[-2000:]
        suffix = f"\n{detail}" if detail else ""
        raise BuildError(f"command failed (exit {result.returncode}): {' '.join(command)}{suffix}")


def _uv_executable() -> str:
    uv = shutil.which("uv")
    if uv is None:
        raise BuildError("uv is required at build time")
    return uv


def _is_link_like(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    if os.name == "nt":
        attributes = getattr(info, "st_file_attributes", 0)
        reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if isinstance(attributes, int) and attributes & reparse:
            return True
    return False


def _copy_asset_file(source: Path, target: Path) -> None:
    if not os.path.lexists(source):
        raise BuildError(f"missing runtime asset: {source}")
    current = source
    while True:
        if _is_link_like(current):
            raise BuildError(f"runtime asset must not be a link or junction: {current}")
        if current == REPO_ROOT or current.parent == current:
            break
        current = current.parent
    try:
        info = source.lstat()
    except OSError as exc:
        raise BuildError(
            f"cannot inspect runtime asset {source}: {exc.strerror or type(exc).__name__}"
        ) from None
    if not stat.S_ISREG(info.st_mode):
        raise BuildError(f"runtime asset is not a regular file: {source}")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    except OSError as exc:
        raise BuildError(
            f"cannot copy runtime asset {source}: {exc.strerror or type(exc).__name__}"
        ) from None


def _copy_runtime_assets(stage: Path) -> None:
    for relative in RUNTIME_ASSET_FILES:
        _copy_asset_file(REPO_ROOT / relative, stage / relative)


def _install_runtime_packages(stage: Path, platform_key: str, uv: str) -> None:
    entrypoint = stage / runtime_entrypoint(platform_key)
    if not entrypoint.is_file():
        raise BuildError(
            f"PBS archive does not contain the expected runtime entrypoint: {runtime_entrypoint(platform_key)}"
        )
    if platform_key == "linux-x64":
        mode = stat.S_IMODE(entrypoint.stat().st_mode)
        if not mode & 0o111:
            os.chmod(entrypoint, mode | 0o755)
    with tempfile.TemporaryDirectory(prefix="freeproxy-runtime-build-") as work:
        work_dir = Path(work)
        requirements = work_dir / "requirements.txt"
        print("Exporting locked production requirements ...", flush=True)
        _run(
            [
                uv,
                "export",
                "--locked",
                "--no-dev",
                "--no-emit-project",
                "--output-file",
                str(requirements),
            ]
        )
        print("Installing locked production dependencies into staged Python ...", flush=True)
        _run(
            [
                uv,
                "pip",
                "install",
                "--python",
                str(entrypoint),
                "--require-hashes",
                "--requirements",
                str(requirements),
            ]
        )
        wheel_dir = work_dir / "wheel"
        wheel_dir.mkdir()
        print("Building FreeProxyAPI wheel ...", flush=True)
        _run([uv, "build", "--wheel", "--out-dir", str(wheel_dir)])
        wheels = sorted(wheel_dir.glob("freeproxyapi-*.whl"))
        if len(wheels) != 1:
            raise BuildError(f"expected one project wheel, found {len(wheels)}")
        print("Installing FreeProxyAPI wheel ...", flush=True)
        _run(
            [
                uv,
                "pip",
                "install",
                "--python",
                str(entrypoint),
                "--no-deps",
                str(wheels[0]),
            ]
        )


def _manifest_payload(
    *,
    platform_key: str,
    pins: Mapping[str, Any],
    asset: Mapping[str, Any],
    freeproxy_version: str,
    file_count: int,
    built_at: str,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "platform": platform_key,
        "entrypoint": runtime_entrypoint(platform_key),
        "python_version": pins["python_version"],
        "freeproxy_version": freeproxy_version,
        "pins": {
            "release": pins["release"],
            "python_version": pins["python_version"],
            "variant": pins["variant"],
            "filename": asset["filename"],
            "url": asset["url"],
            "size": asset["size"],
            "sha256": asset["sha256"],
        },
        "file_count": file_count,
        "built_at": built_at,
    }


def build_runtime(
    *,
    platform_key: str | None = None,
    archive: Path | None = None,
    cache_dir: Path | None = None,
    output: Path | None = None,
    force: bool = False,
    opener: Callable[..., Any] | None = None,
) -> Path:
    """Build ``runtime.zip`` for the host platform and return its path."""
    selected = resolve_platform(platform_key)
    pins = load_pins()
    asset = asset_for(selected, pins)
    target = output or (DEFAULT_DIST_DIR / selected / "runtime.zip")
    if target.exists() and not force:
        raise BuildError(f"output already exists: {target}; pass --force to replace it")
    archive_path = ensure_archive(
        asset,
        cache_dir=DEFAULT_CACHE_DIR if cache_dir is None else cache_dir,
        archive_override=archive,
        force=force,
        opener=opener,
    )
    uv = _uv_executable()
    try:
        stage_parent = tempfile.mkdtemp(prefix="freeproxy-runtime-stage-")
    except OSError as exc:
        raise BuildError(
            f"cannot create staging directory: {exc.strerror or type(exc).__name__}"
        ) from None
    stage = Path(stage_parent)
    temp_output: Path | None = None
    try:
        print(f"Extracting {archive_path.name} ...", flush=True)
        safe_extract_tar(archive_path, stage)
        copy_pbs_licenses(stage)
        _copy_runtime_assets(stage)
        _install_runtime_packages(stage, selected, uv)
        removed = strip_runtime_tree(stage)
        print(f"Stripped {removed} cache entries.", flush=True)
        freeproxy_version = read_project_version()
        payload_files = _collect_runtime_files(stage)
        file_count = len(payload_files) + 1
        built_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        manifest = _manifest_payload(
            platform_key=selected,
            pins=pins,
            asset=asset,
            freeproxy_version=freeproxy_version,
            file_count=file_count,
            built_at=built_at,
        )
        manifest_path = stage / "runtime_manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, indent=2, ensure_ascii=True) + "\n",
            encoding="utf-8",
        )
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise BuildError(
                f"cannot create output directory {target.parent}: "
                f"{exc.strerror or type(exc).__name__}"
            ) from None
        try:
            descriptor, temp_name = tempfile.mkstemp(
                prefix=f".{target.name}.", suffix=".partial", dir=target.parent
            )
        except OSError as exc:
            raise BuildError(
                f"cannot create output temporary file: {exc.strerror or type(exc).__name__}"
            ) from None
        os.close(descriptor)
        temp_output = Path(temp_name)
        print(f"Writing {target} ...", flush=True)
        written = write_runtime_zip(stage, temp_output)
        if written != file_count:
            raise BuildError(
                f"runtime zip file count mismatch: manifest {file_count}, written {written}"
            )
        if target.exists() and not force:
            raise BuildError(f"output already exists: {target}; pass --force to replace it")
        os.replace(temp_output, target)
        temp_output = None
        print(f"Built {target} ({written} files, {target.stat().st_size} bytes)", flush=True)
        return target
    except OSError as exc:
        raise BuildError(f"runtime build failed: {exc.strerror or type(exc).__name__}") from None
    finally:
        if temp_output is not None:
            with suppress(OSError):
                temp_output.unlink()
        shutil.rmtree(stage_parent, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--platform",
        help="target platform key (must match host: windows-x64 or linux-x64)",
    )
    parser.add_argument(
        "--archive",
        type=Path,
        help="use an existing pinned PBS archive instead of downloading",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=DEFAULT_CACHE_DIR,
        help=f"PBS download cache directory (default: {DEFAULT_CACHE_DIR})",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="runtime.zip output path (default: packaging/desktop/dist/<platform>/runtime.zip)",
    )
    parser.add_argument("--force", action="store_true", help="replace existing output/cache")
    args = parser.parse_args(argv)
    try:
        build_runtime(
            platform_key=args.platform,
            archive=args.archive,
            cache_dir=args.cache_dir,
            output=args.output,
            force=bool(args.force),
        )
    except BuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
