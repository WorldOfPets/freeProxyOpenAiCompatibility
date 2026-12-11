#!/usr/bin/env python3
"""Check relative links and heading anchors in first-party Markdown files.

The checker validates relative file links, including image links, and
``#fragment`` anchors on links that point to a Markdown file. It resolves
links relative to the file that contains them and reports ``file:line`` for
every failure.

Out of scope: ``http(s)``, ``mailto:``, ``tel:``, ``data:`` and absolute
``/`` links are skipped; reference-style links (``[text][ref]``) and raw HTML
anchors are not checked. Inline code, fenced code blocks and backslash-escaped
brackets are ignored so they cannot produce false positives.

Usage:
    uv run python scripts/check_docs_links.py [ROOT]

``ROOT`` defaults to the repository root. Exits 2 when ``ROOT`` does not exist
or is not a directory.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import unquote

DEFAULT_ROOT = Path(__file__).resolve().parent.parent

LINK_START_RE = re.compile(r"\[[^\]]*\]\(")
HEADING_RE = re.compile(r"^#{1,6}\s+(.*)$")
ESCAPE_RE = re.compile(r"\\([\\`*{}\[\]()#+\-.!_> ])")
SKIP_DIRS = {
    ".git",
    ".venv",
    ".pytest_cache",
    ".ruff_cache",
    "build",
    "dist",
    "node_modules",
    "secrets",
}
SKIP_PREFIXES = ("http://", "https://", "mailto:", "tel:", "data:", "//")
FENCE_PREFIXES = ("```", "~~~")


def markdown_files(root: Path) -> list[Path]:
    """Return first-party Markdown files, skipping vendored and generated trees."""
    files: list[Path] = []
    for path in root.rglob("*.md"):
        relative = path.relative_to(root)
        if any(part in SKIP_DIRS for part in relative.parts):
            continue
        if relative.parts[:2] == (".opencode", "skills"):
            continue
        files.append(path)
    return sorted(files)


def slugify(heading: str) -> str:
    """Approximate GitHub's heading slug rules, keeping Cyrillic letters."""
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = text.replace("`", "").strip().lower()
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE)
    return re.sub(r"\s", "-", text)


def heading_slugs(path: Path) -> set[str]:
    """Collect heading anchors, including GitHub's duplicate suffixes."""
    slugs: set[str] = set()
    counts: dict[str, int] = {}
    in_fence = False
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.lstrip()
        if stripped.startswith(FENCE_PREFIXES):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = HEADING_RE.match(line)
        if not match:
            continue
        text = re.sub(r"\s+#+\s*$", "", match.group(1))
        base = slugify(text)
        if not base:
            continue
        count = counts.get(base, 0)
        slugs.add(base if count == 0 else f"{base}-{count}")
        counts[base] = count + 1
    return slugs


def _find_code_close(text: str, start: int, run_length: int) -> int | None:
    """Return the index after a matching backtick run, or None."""
    index = start
    while index < len(text):
        if text[index] != "`":
            index += 1
            continue
        end = index
        while end < len(text) and text[end] == "`":
            end += 1
        if end - index == run_length:
            return end
        index = end
    return None


def _mask_inline(text: str) -> str:
    """Blank out inline code and backslash escapes while keeping length."""
    chars = list(text)
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            chars[index] = chars[index + 1] = " "
            index += 2
            continue
        if char == "`":
            run_end = index
            while run_end < len(text) and text[run_end] == "`":
                run_end += 1
            close = _find_code_close(text, run_end, run_end - index)
            if close is not None:
                for position in range(index, close):
                    chars[position] = " "
                index = close
                continue
            index = run_end
            continue
        index += 1
    return "".join(chars)


def _find_link_end(masked: str, start: int) -> int | None:
    """Return the closing parenthesis index, honouring nested parentheses."""
    depth = 1
    index = start
    while index < len(masked):
        char = masked[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return None


def _parse_destination(inner: str) -> str:
    """Extract a destination, dropping angle brackets or a Markdown title."""
    inner = inner.strip()
    if not inner:
        return ""
    if inner.startswith("<"):
        close = inner.find(">")
        if close != -1:
            destination = inner[1:close]
            return ESCAPE_RE.sub(r"\1", destination)
    destination = inner.split(None, 1)[0]
    return ESCAPE_RE.sub(r"\1", destination)


def _link_destination(original: str, masked: str, start: int) -> tuple[str, int] | None:
    """Return (destination, closing index) for a link, or None when unclosed."""
    end = _find_link_end(masked, start)
    if end is None:
        return None
    return _parse_destination(original[start:end]), end


def iter_links(path: Path) -> list[tuple[int, str]]:
    """Return (line number, destination) for links outside code and escapes."""
    links: list[tuple[int, str]] = []
    in_fence = False
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.lstrip()
        if stripped.startswith(FENCE_PREFIXES):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        masked = _mask_inline(line)
        position = 0
        while True:
            match = LINK_START_RE.search(masked, position)
            if match is None:
                break
            found = _link_destination(line, masked, match.end())
            if found is None:
                position = match.end()
                continue
            destination, end = found
            links.append((number, destination))
            position = end + 1
    return links


def check_link(
    root: Path,
    source: Path,
    line: int,
    destination: str,
    slugs: dict[Path, set[str]],
) -> str | None:
    """Return an error message for a broken link, or None when it resolves."""
    if destination.startswith(SKIP_PREFIXES):
        return None

    target, separator, anchor = destination.partition("#")
    target = unquote(target)
    anchor = unquote(anchor)
    if not target and not separator:
        return "empty link destination"
    if target.startswith("/"):
        return None

    resolved = (source.parent / target).resolve() if target else source.resolve()
    try:
        relative = resolved.relative_to(root)
    except ValueError:
        return f"link escapes the repository: {destination}"
    if not resolved.exists():
        return f"missing target: {destination}"

    if separator and anchor and resolved.suffix.lower() == ".md" and resolved.is_file():
        if resolved not in slugs:
            slugs[resolved] = heading_slugs(resolved)
        if anchor not in slugs[resolved]:
            return f"missing anchor #{anchor} in {relative.as_posix()}"
    return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check relative links and heading anchors in Markdown files.",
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
    slugs: dict[Path, set[str]] = {}
    failures = 0
    for path in markdown_files(root):
        for line, destination in iter_links(path):
            error = check_link(root, path, line, destination, slugs)
            if error is None:
                continue
            print(f"{path.relative_to(root).as_posix()}:{line}: {error}")
            failures += 1
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
