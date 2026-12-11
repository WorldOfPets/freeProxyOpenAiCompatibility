#!/usr/bin/env python3
"""Check that ``.env.example`` and ``docs/configuration.md`` list the same names.

The checker compares variable names only: defaults and values are not compared.
It reads names from assignment lines in ``.env.example``, including commented
examples such as ``# FP_DEMO_PROVIDER=false``, and from the first cell of every
Markdown table row in ``docs/configuration.md`` that starts with a backticked
name. Scanning the whole document is deliberate: the configuration file also
contains other tables, and any row starting with ``| `NAME` `` counts as
documentation.

It prints names that are not listed in the other file and exits 1 when the sets
differ. An empty name set is an error: exits 2 instead of accepting a truncated
or broken file.

Usage:
    uv run python scripts/check_env_docs.py [ROOT]

``ROOT`` defaults to the repository root. Exits 2 when ``ROOT`` does not exist,
is not a directory, an input file is missing, an input file cannot be read as
UTF-8, or either file yields no names.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
ENV_ASSIGNMENT_RE = re.compile(r"^\s*(?:#\s*)?(?:export\s+)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*=")
TABLE_ROW_RE = re.compile(r"^\|(?P<cell>[^|]*)\|")
CELL_NAME_RE = re.compile(r"`(?P<name>[A-Z][A-Z0-9_]*)`")


def _read_error(exc: BaseException) -> str:
    """Return one short line for an input read failure."""
    if isinstance(exc, UnicodeError):
        return "not valid UTF-8"
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    return type(exc).__name__


def _read_text(path: Path) -> str | None:
    """Read UTF-8 text (BOM allowed) or print a one-line error and return None."""
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        print(f"error: {path}: {_read_error(exc)}", file=sys.stderr)
        return None


def env_names(path: Path) -> set[str] | None:
    """Return names mentioned on assignment lines in an env template."""
    text = _read_text(path)
    if text is None:
        return None
    names: set[str] = set()
    for line in text.splitlines():
        match = ENV_ASSIGNMENT_RE.match(line)
        if match is not None:
            names.add(match.group("name"))
    return names


def documented_names(path: Path) -> set[str] | None:
    """Return every backticked name from the first cell of table rows."""
    text = _read_text(path)
    if text is None:
        return None
    names: set[str] = set()
    for line in text.splitlines():
        row = TABLE_ROW_RE.match(line)
        if row is None:
            continue
        names.update(match.group("name") for match in CELL_NAME_RE.finditer(row.group("cell")))
    return names


def _print_drift(label: str, names: set[str]) -> None:
    if names:
        print(f"not listed in {label}: {', '.join(sorted(names))}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check that .env.example and docs/configuration.md list the same variables.",
    )
    parser.add_argument(
        "root",
        nargs="?",
        type=Path,
        default=DEFAULT_ROOT,
        help="repository root to scan (default: repository root)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = args.root.resolve()
    if not root.exists():
        print(f"error: root does not exist: {root}", file=sys.stderr)
        return 2
    if not root.is_dir():
        print(f"error: root is not a directory: {root}", file=sys.stderr)
        return 2

    env_path = root / ".env.example"
    docs_path = root / "docs" / "configuration.md"
    for path in (env_path, docs_path):
        if not path.is_file():
            print(f"error: missing {path}", file=sys.stderr)
            return 2

    env = env_names(env_path)
    docs = documented_names(docs_path)
    if env is None or docs is None:
        return 2
    if not env:
        print(f"error: no variable names found in {env_path}", file=sys.stderr)
        return 2
    if not docs:
        print(f"error: no documented variable names found in {docs_path}", file=sys.stderr)
        return 2
    missing_in_docs = env - docs
    missing_in_env = docs - env
    _print_drift("docs/configuration.md", missing_in_docs)
    _print_drift(".env.example", missing_in_env)
    if missing_in_docs or missing_in_env:
        return 1
    print(f"{len(env)} variables documented in both files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
