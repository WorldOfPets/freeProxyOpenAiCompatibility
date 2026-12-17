"""Smoke-test a portable FreeProxyAPI archive without administrator rights.

The check extracts the archive into a temporary directory, points ``FP_HOME``
at another temporary directory and runs ``freeproxy-doctor --help`` through the
shipped launcher. That exercises the first-run path: bundled ``uv``, creating
the virtual environment, verifying and installing the locked dependencies,
and importing the package.

Usage::

    uv run python packaging/smoke_portable.py dist/portable/*-core.zip
    uv run python packaging/smoke_portable.py --extracted /tmp/freeproxy
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path


class SmokeError(SystemExit):
    """A user-facing portable smoke-test failure."""


class _UnsafeArchiveError(ValueError):
    """An archive member would escape the extraction directory."""


def _check_archive(archive: Path) -> None:
    """Fail fast with a clean message before opening the archive."""
    if not archive.exists():
        raise SmokeError(f"archive not found: {archive}")
    if not archive.is_file():
        raise SmokeError(f"archive is not a file: {archive}")


def _check_extracted(directory: Path) -> None:
    """Fail fast with a clean message before using an extracted directory."""
    if not directory.exists():
        raise SmokeError(f"extracted directory not found: {directory}")
    if not directory.is_dir():
        raise SmokeError(f"extracted path is not a directory: {directory}")


def _extract(archive: Path, dest: Path) -> Path:
    _check_archive(archive)
    if archive.suffix == ".zip":
        try:
            with zipfile.ZipFile(archive) as bundle:
                _safe_extract_zip(bundle, dest)
        except _UnsafeArchiveError as exc:
            # Unsafe member paths are a security refusal, reported cleanly.
            raise SmokeError(f"unsafe archive: {archive}: {exc}") from None
        except (ValueError, zipfile.BadZipFile, EOFError, OSError) as exc:
            raise SmokeError(f"invalid archive: {archive}: {exc}") from None
    elif archive.name.endswith(".tar.gz"):
        try:
            dest.mkdir(parents=True, exist_ok=True)
            with tarfile.open(archive) as bundle:
                bundle.extractall(dest, filter="data")
        except tarfile.FilterError as exc:
            # Unsafe member paths are a security refusal, reported cleanly.
            raise SmokeError(f"unsafe archive: {archive}: {exc}") from None
        except (tarfile.TarError, EOFError, OSError) as exc:
            raise SmokeError(f"invalid archive: {archive}: {exc}") from None
    else:
        raise SystemExit(f"unsupported archive type: {archive}")
    return dest


def _safe_extract_zip(bundle: zipfile.ZipFile, dest: Path) -> None:
    """Extract ZIP members only when their resolved path remains below *dest*."""
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    for member in bundle.infolist():
        target = (dest / member.filename).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            raise _UnsafeArchiveError(
                f"ZIP member escapes extraction directory: {member.filename!r}"
            ) from None
    bundle.extractall(dest)


def _launcher(root: Path) -> list[str]:
    if sys.platform == "win32":
        target = root / "freeproxy-doctor.cmd"
        return ["cmd", "/c", str(target), "--help"]
    target = root / "freeproxy-doctor"
    if not target.is_file():
        raise SystemExit(f"launcher not found: {target}")
    target.chmod(0o755)
    return [str(target), "--help"]


def run(archive: Path | None, extracted: Path | None) -> None:
    with tempfile.TemporaryDirectory(prefix="freeproxy-smoke-") as temporary:
        work = Path(temporary)
        root = extracted
        if root is None:
            if archive is None:
                raise SmokeError("pass an archive path or --extracted")
            root = _extract(archive, work / "app")
        else:
            _check_extracted(root)
        uv_name = "uv.exe" if sys.platform == "win32" else "uv"
        if not (root / uv_name).is_file():
            raise SystemExit(f"pinned uv executable is missing from the archive: {uv_name}")
        if not (root / "requirements.txt").is_file():
            raise SystemExit("hash-locked requirements.txt is missing from the archive")
        if sys.platform == "win32" and not (root / "restrict-acl.ps1").is_file():
            raise SystemExit("Windows ACL protection script is missing from the archive")
        # Exercise exclamation marks as well as spaces in batch-file paths.
        data = work / "data!portable"
        data.mkdir()

        env = dict(os.environ)
        for name in list(env):
            if name.startswith(("FP_", "GIGA_", "UV_")) or name == "PLAYWRIGHT_BROWSERS_PATH":
                env.pop(name)
        env["FP_HOME"] = str(data)
        if sys.platform != "win32":
            env["XDG_DATA_HOME"] = str(data / "xdg")

        # The docs advertise freeproxy-verify for human-in-the-loop provider
        # approval. Only check that the launcher shipped: running it would need
        # a live browser session and network access.
        verify_name = "freeproxy-verify.cmd" if sys.platform == "win32" else "freeproxy-verify"
        if not (root / verify_name).is_file():
            raise SystemExit(f"verification launcher is missing from the archive: {verify_name}")

        print(f"Smoke-testing {root} with FP_HOME={data}", flush=True)
        completed = subprocess.run(
            _launcher(root),
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=900,
        )
        output = completed.stdout + completed.stderr
        print(output)
        if completed.returncode != 0:
            raise SystemExit(f"launcher exited with {completed.returncode}")
        if "usage" not in output.lower():
            raise SystemExit("doctor --help did not print usage")
        if not (data / "venv").exists():
            raise SystemExit("the bootstrap did not create a virtual environment")
        if not (data / "secrets").is_dir():
            raise SystemExit("the bootstrap did not create the private secrets directory")
        if not (data / "examples" / "opencode.demo.jsonc").is_file():
            raise SystemExit("the bootstrap did not seed examples/opencode.demo.jsonc")

        # Re-run against the same directory through a relative FP_HOME. This
        # checks that launchers normalize it before changing their working dir.
        relative_env = dict(env)
        relative_env["FP_HOME"] = os.path.relpath(data, root)
        relative_env["UV_OFFLINE"] = "1"
        relative = subprocess.run(
            _launcher(root),
            cwd=str(root),
            env=relative_env,
            capture_output=True,
            text=True,
            timeout=900,
        )
        relative_output = relative.stdout + relative.stderr
        print(relative_output)
        if relative.returncode != 0:
            raise SystemExit(f"relative-FP_HOME launcher exited with {relative.returncode}")
        if "usage" not in relative_output.lower():
            raise SystemExit("doctor --help failed with a relative FP_HOME")
        print("Portable smoke test passed.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", nargs="?", type=Path, help="portable .zip or .tar.gz")
    parser.add_argument("--extracted", type=Path, help="use an already extracted directory")
    args = parser.parse_args()
    if args.archive is None and args.extracted is None:
        parser.error("pass an archive path or --extracted")
    try:
        run(args.archive, args.extracted)
    except SmokeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
