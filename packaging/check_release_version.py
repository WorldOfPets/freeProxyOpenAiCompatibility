"""Check that desktop, Python and release tags use the same version."""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def versions(root: Path) -> dict[str, str]:
    def toml(path: str) -> dict:
        return tomllib.loads((root / path).read_text(encoding="utf-8"))

    def json_file(path: str) -> dict:
        return json.loads((root / path).read_text(encoding="utf-8"))

    cargo_lock = toml("src-tauri/Cargo.lock")
    npm_lock = json_file("src-tauri/package-lock.json")
    return {
        "pyproject.toml": toml("pyproject.toml")["project"]["version"],
        "src-tauri/Cargo.toml": toml("src-tauri/Cargo.toml")["package"]["version"],
        "src-tauri/Cargo.lock": next(
            pkg["version"] for pkg in cargo_lock["package"] if pkg["name"] == "freeproxy-desktop"
        ),
        "src-tauri/tauri.conf.json": json_file("src-tauri/tauri.conf.json")["version"],
        "src-tauri/package.json": json_file("src-tauri/package.json")["version"],
        "src-tauri/package-lock.json": npm_lock["version"],
        "src-tauri/package-lock.json (root)": npm_lock["packages"][""]["version"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", help="Release tag to compare, e.g. v0.1.0")
    args = parser.parse_args()
    found = versions(ROOT)
    expected = found["pyproject.toml"]
    if args.tag is not None:
        found["release tag"] = args.tag.removeprefix("v")
        if not args.tag.startswith("v"):
            print("Release tag must start with v", file=sys.stderr)
            return 1
    mismatches = {name: value for name, value in found.items() if value != expected}
    if mismatches:
        print(f"Expected version {expected}; mismatches: {mismatches}", file=sys.stderr)
        return 1
    print(f"Release versions match: {expected}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
