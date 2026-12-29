"""Write a SHA256SUMS file for release artefacts.

Covers the ``release`` directory (portable archives, desktop AppImage/NSIS
installers and SBOMs) as well as the portable archive directory.

Usage::

    uv run python packaging/make_checksums.py release
    uv run python packaging/make_checksums.py dist/portable

The output uses the standard ``<sha256>  <filename>`` format understood by
``sha256sum -c SHA256SUMS`` and is also easy to verify on Windows with
``Get-FileHash``.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path


class ChecksumError(SystemExit):
    """A user-facing checksum generation failure."""


def _check_directory(directory: Path) -> None:
    """Fail fast with a clean message before listing the directory."""
    if not directory.exists():
        raise ChecksumError(f"directory not found: {directory}")
    if not directory.is_dir():
        raise ChecksumError(f"not a directory: {directory}")


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def make_checksums(directory: Path, output: Path | None = None) -> Path:
    _check_directory(directory)
    files = sorted(
        path
        for path in directory.iterdir()
        if path.is_file() and path.name not in {"SHA256SUMS", "SHA256SUMS.txt"}
    )
    if not files:
        raise SystemExit(f"no release files found in {directory}")
    target = output or directory / "SHA256SUMS"
    lines = [f"{_digest(path)}  {path.name}" for path in files]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {target} ({len(files)} files)")
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="directory with archives and SBOMs")
    parser.add_argument("--output", type=Path, help="checksum file path")
    args = parser.parse_args()
    try:
        make_checksums(args.directory, args.output)
    except ChecksumError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
