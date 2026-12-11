"""Create a CycloneDX SBOM for one built portable archive.

The dependency graph is exported from the lockfile on the archive's build
platform. The archive itself is then inspected without extraction: every
regular file (including uv and bundled Chromium files) is recorded with its
SHA-256, and the bundled application wheel hash is attached to the project
component.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Iterator, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent


class SbomError(SystemExit):
    """A user-facing SBOM generation failure."""


def _check_archive(archive: Path) -> None:
    """Fail fast with a clean message before invoking uv or opening the file."""
    if not archive.exists():
        raise SbomError(f"archive not found: {archive}")
    if not archive.is_file():
        raise SbomError(f"archive is not a file: {archive}")


def _sha256_stream(stream: Any) -> str:
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def _safe_member_name(name: str) -> str:
    """Normalize a ZIP/tar member name and reject absolute or parent paths."""
    normalized = name.replace("\\", "/")
    path = PurePosixPath(normalized)
    if (
        not normalized
        or path.is_absolute()
        or re.match(r"^[A-Za-z]:", normalized)
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise SystemExit(f"unsafe archive member path: {name!r}")
    return path.as_posix()


def _archive_files(archive: Path) -> Iterator[tuple[str, str | None, str | None]]:
    """Yield (name, sha256, link target) for every payload member."""
    seen: set[str] = set()
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as bundle:
            for item in bundle.infolist():
                if item.is_dir():
                    continue
                name = _safe_member_name(item.filename)
                if name in seen:
                    raise SystemExit(f"duplicate archive member: {name}")
                seen.add(name)
                with bundle.open(item) as handle:
                    yield name, _sha256_stream(handle), None
        return

    if archive.name.endswith(".tar.gz"):
        with tarfile.open(archive, "r:gz") as bundle:
            for item in bundle:
                if item.isdir():
                    continue
                name = _safe_member_name(item.name)
                if name in seen:
                    raise SystemExit(f"duplicate archive member: {name}")
                seen.add(name)
                if item.isfile():
                    handle = bundle.extractfile(item)
                    if handle is None:
                        raise SystemExit(f"cannot read archive member: {name}")
                    with handle:
                        yield name, _sha256_stream(handle), None
                elif item.issym() or item.islnk():
                    # Preserve links in the inventory without following them.
                    yield name, None, item.linkname
                else:
                    raise SystemExit(f"unsupported archive member type: {name}")
        return

    raise SystemExit(f"unsupported archive type: {archive}")


def _base_bom() -> dict[str, Any]:
    uv = shutil.which("uv")
    if uv is None:
        raise SystemExit("uv is required to export the locked runtime SBOM")
    with tempfile.TemporaryDirectory(prefix="freeproxy-sbom-") as directory:
        output = Path(directory) / "runtime.cdx.json"
        subprocess.run(
            [
                uv,
                "export",
                "--preview-features",
                "sbom-export",
                "--locked",
                "--format",
                "cyclonedx1.5",
                "--no-dev",
                "--output-file",
                str(output),
            ],
            cwd=REPO_ROOT,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        return json.loads(output.read_text(encoding="utf-8"))


def _append_property(properties: list[dict[str, str]], name: str, value: str) -> None:
    properties.append({"name": name, "value": value})


def make_sbom(
    archive: Path,
    output: Path | None = None,
    *,
    base_bom: Mapping[str, Any] | None = None,
) -> Path:
    """Generate an SBOM from locked dependencies plus files in *archive*."""
    _check_archive(archive)
    try:
        members = list(_archive_files(archive))
    except (zipfile.BadZipFile, tarfile.TarError, EOFError) as exc:
        raise SbomError(f"invalid archive: {archive}: {exc}") from None
    except OSError as exc:
        raise SbomError(f"cannot read archive: {archive}: {exc}") from None

    bom = dict(base_bom) if base_bom is not None else _base_bom()
    if bom.get("bomFormat") != "CycloneDX" or bom.get("specVersion") != "1.5":
        raise SystemExit("uv did not produce a CycloneDX 1.5 document")

    by_name = {name: (digest, link_target) for name, digest, link_target in members}
    requirements = by_name.get("requirements.txt")
    version_file = by_name.get("uv-version.txt")
    if (
        requirements is None
        or requirements[0] is None
        or version_file is None
        or version_file[0] is None
    ):
        raise SystemExit("archive must contain requirements.txt and uv-version.txt")

    uv_name = "uv.exe" if "windows-" in archive.name else "uv"
    uv_entry = by_name.get(uv_name)
    if uv_entry is None or uv_entry[0] is None:
        raise SystemExit(f"archive is missing bundled {uv_name}")
    # Read the tiny version file directly, avoiding archive extraction.
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as bundle:
            uv_version = bundle.read("uv-version.txt").decode("utf-8").strip()
            requirement_text = bundle.read("requirements.txt").decode("utf-8")
            wheel_names = [
                name
                for name in by_name
                if "/" not in name and name.startswith("freeproxyapi-") and name.endswith(".whl")
            ]
    else:
        with tarfile.open(archive, "r:gz") as bundle:
            uv_version = bundle.extractfile("uv-version.txt").read().decode("utf-8").strip()
            requirement_text = bundle.extractfile("requirements.txt").read().decode("utf-8")
            wheel_names = [
                name
                for name in by_name
                if "/" not in name and name.startswith("freeproxyapi-") and name.endswith(".whl")
            ]
    if not uv_version or uv_version not in {"0.13.6"}:
        raise SystemExit(f"unexpected bundled uv version: {uv_version!r}")
    if len(wheel_names) != 1:
        raise SystemExit(f"expected exactly one application wheel, found {wheel_names}")
    wheel_name = wheel_names[0]
    wheel_hash = by_name[wheel_name][0]
    if wheel_hash is None:
        raise SystemExit("application wheel must be a regular archive file")
    local_requirement = f"./{wheel_name}"
    if (
        local_requirement not in requirement_text
        or f"--hash=sha256:{wheel_hash}" not in requirement_text
    ):
        raise SystemExit("requirements.txt does not pin the bundled wheel by SHA-256")

    metadata = bom.setdefault("metadata", {})
    project = metadata.get("component")
    if not isinstance(project, dict) or project.get("name") != "freeproxyapi":
        raise SystemExit("CycloneDX document is missing the FreeProxyAPI root component")
    project_hashes = project.setdefault("hashes", [])
    project_hashes.append({"alg": "SHA-256", "content": wheel_hash})
    metadata_properties = metadata.setdefault("properties", [])
    with archive.open("rb") as handle:
        archive_hash = _sha256_stream(handle)
    _append_property(metadata_properties, "freeproxy:archive:name", archive.name)
    _append_property(metadata_properties, "freeproxy:archive:sha256", archive_hash)

    components = bom.setdefault("components", [])
    archive_id = hashlib.sha256(archive.name.encode("utf-8")).hexdigest()[:16]
    components.append(
        {
            "type": "application",
            "bom-ref": f"bundled-uv-{archive_id}",
            "name": "uv",
            "version": uv_version,
            "hashes": [{"alg": "SHA-256", "content": uv_entry[0]}],
            "properties": [
                {"name": "freeproxy:included-in", "value": archive.name},
                {"name": "freeproxy:role", "value": "portable-bootstrap"},
            ],
        }
    )
    for index, (name, digest, link_target) in enumerate(members):
        if name == "uv-version.txt":
            continue
        role = "browser-runtime" if name.startswith("ms-playwright/") else "archive-file"
        if name == uv_name:
            role = "portable-bootstrap"
        elif name == wheel_name:
            role = "application-wheel"
        component: dict[str, Any] = {
            "type": "file",
            "bom-ref": f"archive-file-{archive_id}-{index}",
            "name": name,
            "properties": [
                {"name": "freeproxy:included-in", "value": archive.name},
                {"name": "freeproxy:role", "value": role},
            ],
        }
        if digest is not None:
            component["hashes"] = [{"alg": "SHA-256", "content": digest}]
        if link_target is not None:
            component["properties"].append({"name": "freeproxy:link-target", "value": link_target})
        components.append(component)

    target = output or archive.with_name(
        archive.name.removesuffix(".tar.gz").removesuffix(".zip") + ".cdx.json"
    )
    target.write_text(
        json.dumps(bom, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    print(f"wrote {target} ({len(components)} components)")
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="portable .zip or .tar.gz")
    parser.add_argument("--output", type=Path, help="CycloneDX output path")
    args = parser.parse_args()
    try:
        make_sbom(args.archive, args.output)
    except SbomError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except (zipfile.BadZipFile, tarfile.TarError, EOFError) as exc:
        print(f"error: invalid archive: {args.archive}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
