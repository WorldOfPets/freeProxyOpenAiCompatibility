#!/usr/bin/env python3
"""Check documentation word budgets.

The budgets keep first-party documentation compact and force an explicit trim
before adding more prose:

- ``docs_md_words``: all Markdown pages under ``docs/`` (budget 33 000 words);
- ``combined_words``: ``README.md`` + ``CONTRIBUTING.md`` + ``docs/**/*.md``
  (budget 35 000 words);
- ``first_party_words``: combined set plus ``AGENTS.md``, ``CHANGELOG.md``,
  ``SECURITY.md``, ``CODE_OF_CONDUCT.md`` and ``THIRD_PARTY_NOTICES.md``
  (budget 39 000 words).

Words are whitespace-separated tokens, matching ``wc -w``. Non-Markdown files
under ``docs/`` (images, assets) are ignored.

Usage:
    uv run python scripts/check_docs_budget.py [ROOT]

``ROOT`` defaults to the repository root. Exits 2 when ``ROOT`` does not exist,
is not a directory, required inputs are missing or unreadable, or no Markdown
pages are found. Exits 1 when any metric exceeds its budget and 0 otherwise.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
BUDGETS: dict[str, int] = {
    "docs_md_words": 33_000,
    "combined_words": 35_000,
    "first_party_words": 39_000,
}
OPTIONAL_FIRST_PARTY = (
    "AGENTS.md",
    "CHANGELOG.md",
    "SECURITY.md",
    "CODE_OF_CONDUCT.md",
    "THIRD_PARTY_NOTICES.md",
)


class BudgetError(RuntimeError):
    """A configuration/input error that prevents measuring docs."""


@dataclass(frozen=True)
class Metric:
    """One measured word count against its budget."""

    name: str
    words: int
    files: int
    budget: int

    @property
    def over_by(self) -> int:
        return max(0, self.words - self.budget)


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except UnicodeError as exc:
        raise BudgetError(f"{path}: not valid UTF-8") from exc
    except OSError as exc:
        raise BudgetError(f"{path}: {exc.strerror or type(exc).__name__}") from exc


def _count_words(paths: Iterable[Path]) -> tuple[int, int]:
    unique = sorted(set(paths))
    words = 0
    files = 0
    for path in unique:
        words += len(_read_text(path).split())
        files += 1
    return files, words


def _docs_markdown_files(root: Path) -> list[Path]:
    docs_root = root / "docs"
    if not docs_root.is_dir():
        raise BudgetError(f"missing docs directory: {docs_root}")
    files = sorted(path for path in docs_root.rglob("*.md") if path.is_file())
    if not files:
        raise BudgetError(f"no Markdown files found in {docs_root}")
    return files


def collect_metrics(root: Path) -> list[Metric]:
    """Measure docs word counts and attach budgets."""
    docs_files = _docs_markdown_files(root)
    for name in ("README.md", "CONTRIBUTING.md"):
        if not (root / name).is_file():
            raise BudgetError(f"missing {name}")

    combined = [root / "README.md", root / "CONTRIBUTING.md", *docs_files]
    first_party = [
        *combined,
        *(root / name for name in OPTIONAL_FIRST_PARTY if (root / name).is_file()),
    ]
    measured = {
        "docs_md_words": _count_words(docs_files),
        "combined_words": _count_words(combined),
        "first_party_words": _count_words(first_party),
    }
    return [
        Metric(name=name, words=measured[name][1], files=measured[name][0], budget=BUDGETS[name])
        for name in BUDGETS
    ]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check documentation word budgets.",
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

    try:
        metrics = collect_metrics(root)
    except BudgetError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    exceeded = False
    for metric in metrics:
        line = f"{metric.name}: {metric.words} / {metric.budget} words ({metric.files} files)"
        if metric.over_by:
            exceeded = True
            line += f" — over budget by {metric.over_by}"
        print(line)
    return 1 if exceeded else 0


if __name__ == "__main__":
    raise SystemExit(main())
