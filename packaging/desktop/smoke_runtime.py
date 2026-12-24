"""Smoke-test a built desktop runtime archive without network or repo access.

Extracts ``runtime.zip`` to a temporary directory, points ``FP_HOME`` at a
temporary home, runs the runtime Python's contract CLI and checks the JSON
envelope plus package import/metadata.  With ``--relocate`` the extracted tree
is moved to another temporary path and checked again.

Usage::

    uv run python packaging/desktop/smoke_runtime.py packaging/desktop/dist/windows-x64/runtime.zip
    uv run python packaging/desktop/smoke_runtime.py --relocate
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
PACKAGING_DIR = Path(__file__).resolve().parent
DIST_DIR = PACKAGING_DIR / "dist"
STATUS_TIMEOUT_SECONDS = 120.0
IMPORT_TIMEOUT_SECONDS = 60.0
MAX_ARCHIVE_MEMBERS = 10_000
MAX_ARCHIVE_TOTAL_BYTES = 1024 * 1024 * 1024
RUNTIME_ENTRYPOINTS = {
    "windows-x64": "python/python.exe",
    "linux-x64": "python/bin/python3",
}
_WINDOWS_RESERVED_RE = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.IGNORECASE)
_RUNTIME_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMDATA",
        "TEMP",
        "TMP",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
    }
)


class SmokeError(RuntimeError):
    """A user-facing runtime smoke-test failure."""


def _host_platform() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64", "x64"}:
        if system == "windows":
            return "windows-x64"
        if system == "linux":
            return "linux-x64"
    raise SmokeError(f"unsupported host platform: {platform.system()} {platform.machine()}")


def _validate_archive_component(component: str, original: str) -> None:
    if (
        component in {"", ".", ".."}
        or ":" in component
        or component.endswith((".", " "))
        or _WINDOWS_RESERVED_RE.match(component)
    ):
        raise SmokeError(f"unsafe archive member name: {original!r}")


def safe_archive_name(name: str) -> str:
    if not isinstance(name, str) or not name or "\x00" in name:
        raise SmokeError(f"unsafe archive member name: {name!r}")
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise SmokeError(f"unsafe absolute archive member: {name!r}")
    if normalized.endswith("/"):
        normalized = normalized[:-1]
    if not normalized:
        raise SmokeError(f"unsafe archive member path: {name!r}")
    parts = normalized.split("/")
    for part in parts:
        _validate_archive_component(part, name)
    return "/".join(parts)


_safe_zip_name = safe_archive_name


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


def _zip_entry_count_from_eocd(archive: Path, *, limit: int) -> int:
    """Read the ZIP central-directory entry count before opening ZipFile."""
    try:
        size = archive.stat().st_size
        tail_size = min(size, 65557)
        with archive.open("rb") as handle:
            handle.seek(size - tail_size)
            tail = handle.read(tail_size)
    except OSError as exc:
        raise SmokeError(f"cannot read archive: {exc.strerror or type(exc).__name__}") from None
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
                        raise SmokeError(f"archive contains too many members (limit {limit})")
                    return entries
        position = tail.rfind(b"PK\x05\x06", 0, position)
    raise SmokeError("archive is not a valid ZIP file")


def extract_runtime(archive: Path, destination: Path) -> Path:
    """Safely extract a runtime zip, rejecting traversal and links."""
    if not archive.is_file():
        raise SmokeError(f"archive not found: {archive}")
    _zip_entry_count_from_eocd(archive, limit=MAX_ARCHIVE_MEMBERS)
    try:
        destination.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SmokeError(
            f"cannot create extraction directory: {exc.strerror or type(exc).__name__}"
        ) from None
    root = destination.resolve()
    seen: set[str] = set()
    declared_bytes = 0
    extracted_bytes = 0
    try:
        with zipfile.ZipFile(archive) as bundle:
            for member_count, info in enumerate(bundle.infolist(), start=1):
                if member_count > MAX_ARCHIVE_MEMBERS:
                    raise SmokeError(
                        f"archive contains too many members (limit {MAX_ARCHIVE_MEMBERS})"
                    )
                relative = safe_archive_name(info.filename)
                if relative in seen:
                    raise SmokeError(f"duplicate archive member: {relative}")
                seen.add(relative)
                mode = info.external_attr >> 16
                file_type = stat.S_IFMT(mode)
                if stat.S_ISLNK(mode):
                    raise SmokeError(f"unsafe archive member (symlink): {info.filename!r}")
                if file_type not in {0, stat.S_IFREG, stat.S_IFDIR}:
                    raise SmokeError(f"unsafe archive member (special): {info.filename!r}")
                if not isinstance(info.file_size, int) or info.file_size < 0:
                    raise SmokeError(f"invalid archive member size: {info.filename!r}")
                if not info.is_dir():
                    if info.file_size > MAX_ARCHIVE_TOTAL_BYTES:
                        raise SmokeError(f"archive member exceeds size limit: {info.filename!r}")
                    declared_bytes += info.file_size
                    if declared_bytes > MAX_ARCHIVE_TOTAL_BYTES:
                        raise SmokeError("archive exceeds total extracted size limit")
                target = (destination / relative).resolve(strict=False)
                if target != root and root not in target.parents:
                    raise SmokeError(f"archive member escapes destination: {info.filename!r}")
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                with bundle.open(info) as source, target.open("wb") as output:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > info.file_size:
                            raise SmokeError(
                                f"archive member exceeds declared size: {info.filename!r}"
                            )
                        extracted_bytes += len(chunk)
                        if extracted_bytes > MAX_ARCHIVE_TOTAL_BYTES:
                            raise SmokeError("archive exceeds total extracted size limit")
                        output.write(chunk)
                permissions = mode & 0o777
                if permissions:
                    os.chmod(target, permissions)
    except SmokeError:
        raise
    except (zipfile.BadZipFile, EOFError, OSError, ValueError) as exc:
        raise SmokeError(f"cannot extract {archive}: {type(exc).__name__}") from None
    return destination


def find_runtime_python(runtime_root: Path) -> Path:
    """Locate the runtime interpreter entrypoint inside an extracted runtime."""
    manifest = runtime_root / "runtime_manifest.json"
    candidates: list[Path] = []
    if manifest.is_file():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            data = None
        if isinstance(data, dict) and isinstance(data.get("entrypoint"), str):
            entry = data["entrypoint"]
            relative = _safe_zip_name(entry)
            candidates.append(runtime_root / relative)
    candidates.extend(runtime_root / relative for relative in RUNTIME_ENTRYPOINTS.values())
    for candidate in candidates:
        if candidate.is_file():
            if os.name != "nt":
                mode = stat.S_IMODE(candidate.stat().st_mode)
                if not mode & 0o111:
                    os.chmod(candidate, mode | 0o755)
            return candidate
    raise SmokeError(
        "runtime Python entrypoint not found (expected python/python.exe or python/bin/python3)"
    )


def _runtime_env(home: Path) -> dict[str, str]:
    """Minimal allowlisted child env: no secrets, proxy or network variables."""
    env = {key: value for key, value in os.environ.items() if key.upper() in _RUNTIME_ENV_NAMES}
    env["FP_HOME"] = str(home)
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_runtime(
    python: Path,
    arguments: list[str],
    *,
    runtime_root: Path,
    home: Path,
    timeout: float,
    label: str,
) -> subprocess.CompletedProcess[str]:
    command = [str(python), *arguments]
    try:
        completed = subprocess.run(
            command,
            cwd=str(runtime_root),
            env=_runtime_env(home),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise SmokeError(f"{label} timed out after {timeout:g}s") from None
    except OSError as exc:
        raise SmokeError(f"cannot run {label}: {exc.strerror or type(exc).__name__}") from None
    if completed.returncode != 0:
        output = (completed.stdout + completed.stderr).strip()
        if len(output) > 2000:
            output = output[-2000:]
        suffix = f"\n{output}" if output else ""
        raise SmokeError(f"{label} exited with {completed.returncode}{suffix}")
    return completed


def run_status_check(
    runtime_root: Path,
    *,
    python: Path | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Run ``freeproxy.contract.cli status --no-network`` and assert envelope."""
    interpreter = find_runtime_python(runtime_root) if python is None else python
    runtime_home = home if home is not None else runtime_root.parent / "home"
    completed = _run_runtime(
        interpreter,
        ["-m", "freeproxy.contract.cli", "status", "--no-network"],
        runtime_root=runtime_root,
        home=runtime_home,
        timeout=STATUS_TIMEOUT_SECONDS,
        label="runtime status",
    )
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    if len(lines) != 1:
        raise SmokeError(f"runtime status must print one JSON line, got {len(lines)} line(s)")
    try:
        payload = json.loads(lines[0])
    except ValueError as exc:
        raise SmokeError(f"runtime status printed invalid JSON: {exc}") from None
    if not isinstance(payload, dict):
        raise SmokeError("runtime status JSON is not an object")
    if payload.get("schema_version") != 1 or payload.get("ok") is not True:
        raise SmokeError(
            "runtime status envelope mismatch: "
            f"schema_version={payload.get('schema_version')!r}, ok={payload.get('ok')!r}"
        )
    return payload


def run_import_check(
    runtime_root: Path,
    *,
    python: Path | None = None,
    home: Path | None = None,
) -> dict[str, str]:
    """Verify ``freeproxy`` imports from the runtime and has versions."""
    interpreter = find_runtime_python(runtime_root) if python is None else python
    runtime_home = home if home is not None else runtime_root.parent / "home"
    script = (
        "import json, freeproxy\n"
        "from importlib.metadata import version\n"
        "print(json.dumps({'version': freeproxy.__version__, "
        "'dist_version': version('freeproxyapi'), 'file': freeproxy.__file__}))"
    )
    completed = _run_runtime(
        interpreter,
        ["-c", script],
        runtime_root=runtime_root,
        home=runtime_home,
        timeout=IMPORT_TIMEOUT_SECONDS,
        label="runtime import",
    )
    try:
        payload = json.loads(completed.stdout.strip())
    except ValueError as exc:
        raise SmokeError(f"runtime import check printed invalid JSON: {exc}") from None
    if not isinstance(payload, dict):
        raise SmokeError("runtime import check JSON is not an object")
    version = payload.get("version")
    dist_version = payload.get("dist_version")
    module_file = payload.get("file")
    if not isinstance(version, str) or not version:
        raise SmokeError("freeproxy version is missing in the runtime")
    if not isinstance(dist_version, str) or not dist_version:
        raise SmokeError("freeproxy distribution metadata version is missing")
    if not isinstance(module_file, str) or not module_file:
        raise SmokeError("freeproxy module path is missing")
    try:
        resolved_file = Path(module_file).resolve()
        resolved_root = runtime_root.resolve()
    except OSError as exc:
        raise SmokeError(f"cannot resolve imported freeproxy path: {type(exc).__name__}") from None
    if resolved_file != resolved_root and resolved_root not in resolved_file.parents:
        raise SmokeError("freeproxy was imported from outside the extracted runtime")
    return {"version": version, "dist_version": dist_version, "file": str(resolved_file)}


def check_runtime(runtime_root: Path, *, home: Path | None = None) -> dict[str, Any]:
    """Run the offline status and import checks against an extracted runtime."""
    for forbidden in ("uv", "uv.exe", "venv"):
        if (runtime_root / forbidden).exists():
            raise SmokeError(f"runtime unexpectedly contains {forbidden}")
    python = find_runtime_python(runtime_root)
    runtime_home = home if home is not None else runtime_root.parent / "home"
    status = run_status_check(runtime_root, python=python, home=runtime_home)
    imported = run_import_check(runtime_root, python=python, home=runtime_home)
    return {"status": status, "import": imported, "python": str(python)}


def smoke_runtime(archive: Path, *, relocate: bool = False) -> dict[str, Any]:
    """Extract and smoke-test *archive*; optionally relocate and retest."""
    if not archive.is_file():
        raise SmokeError(f"archive not found: {archive}")
    with tempfile.TemporaryDirectory(prefix="freeproxy-runtime-smoke-") as work:
        work_dir = Path(work)
        extracted = extract_runtime(archive, work_dir / "runtime")
        first = check_runtime(extracted, home=work_dir / "home-a")
        if relocate:
            with tempfile.TemporaryDirectory(prefix="freeproxy-runtime-smoke-moved-") as moved:
                relocated = Path(moved) / "moved-runtime"
                shutil.move(str(extracted), str(relocated))
                check_runtime(relocated, home=Path(moved) / "home-b")
        return first


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "archive",
        nargs="?",
        type=Path,
        help="runtime.zip to test (default: packaging/desktop/dist/<host>/runtime.zip)",
    )
    parser.add_argument(
        "--relocate",
        action="store_true",
        help="move the extracted runtime to another temp path and test again",
    )
    args = parser.parse_args(argv)
    try:
        archive = args.archive
        if archive is None:
            archive = DIST_DIR / _host_platform() / "runtime.zip"
        result = smoke_runtime(archive, relocate=bool(args.relocate))
    except SmokeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        f"runtime smoke test passed: freeproxy {result['import']['version']} ({result['python']})"
    )
    if args.relocate:
        print("relocation smoke test passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
