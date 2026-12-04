"""Smoke-test a portable FreeProxyAPI archive without administrator rights.

The check extracts the archive into a temporary directory, points ``FP_HOME``
at another temporary directory and runs ``freeproxy-doctor --help`` through the
shipped launcher.  That exercises the whole first-run path: obtaining ``uv``,
creating the virtual environment, installing the bundled wheel and importing
the package.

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


def _extract(archive: Path, dest: Path) -> Path:
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(dest)
    elif archive.name.endswith(".tar.gz"):
        with tarfile.open(archive) as bundle:
            bundle.extractall(dest)
    else:
        raise SystemExit(f"unsupported archive type: {archive}")
    return dest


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
                raise SystemExit("pass an archive path or --extracted")
            root = _extract(archive, work / "app")
        data = work / "data"
        data.mkdir()

        env = dict(os.environ)
        for name in list(env):
            if name.startswith(("FP_", "GIGA_", "PLAYWRIGHT_BROWSERS_PATH")):
                env.pop(name)
        env["FP_HOME"] = str(data)
        if sys.platform != "win32":
            env["XDG_DATA_HOME"] = str(data / "xdg")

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
        print("Portable smoke test passed.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", nargs="?", type=Path, help="portable .zip or .tar.gz")
    parser.add_argument("--extracted", type=Path, help="use an already extracted directory")
    args = parser.parse_args()
    run(args.archive, args.extracted)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
