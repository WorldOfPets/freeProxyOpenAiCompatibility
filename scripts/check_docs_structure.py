#!/usr/bin/env python3
"""Check the organizational structure of first-party documentation.

The checker scans ``docs/**/*.md`` and validates that every document has
exactly one H1 heading, a non-empty introduction before the first H2, no
overlong non-table prose lines and is reachable from ``README.md`` through
relative Markdown links. Fenced code blocks are ignored for Markdown checks.

Usage:
    uv run python scripts/check_docs_structure.py [ROOT]

``ROOT`` defaults to the repository root. Exits 2 when ``ROOT`` does not exist
or is not a directory, 1 when violations are found and 0 otherwise.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import deque
from collections.abc import Iterator, Sequence
from pathlib import Path
from urllib.parse import unquote

DEFAULT_ROOT = Path(__file__).resolve().parent.parent

SKIP_DIRS = {
    ".git",
    ".venv",
    ".pytest_cache",
    "build",
    "dist",
    "node_modules",
    "secrets",
}
LINK_START_RE = re.compile(r"\[[^\]]*\]\(")
HEADING_RE = re.compile(r"^#{1,6}\s+")
H1_RE = re.compile(r"^#\s+")
H2_RE = re.compile(r"^##\s+")
ESCAPE_RE = re.compile(r"\\([\\`*{}\[\]()#+\-.!_> ])")
FENCE_RE = re.compile(r"(`{3,}|~{3,})")
RULE_RE = re.compile(r"[-*_]{3,}")
SKIP_LINK_PREFIXES = ("http://", "https://", "mailto:", "tel:", "data:", "//")
MAX_PROSE_LINE = 300


def docs_files(root: Path) -> list[Path]:
    """Return ``docs/**/*.md`` sorted, skipping generated and secret trees."""
    docs_root = root / "docs"
    if not docs_root.is_dir():
        return []
    files: list[Path] = []
    for path in docs_root.rglob("*.md"):
        relative = path.relative_to(root)
        if any(part in SKIP_DIRS for part in relative.parts):
            continue
        files.append(path)
    return sorted(files)


def iter_lines(path: Path) -> Iterator[tuple[int, str, bool]]:
    """Yield (line number, line, in_fence) honouring ``` and ~~~ blocks."""
    fence_char: str | None = None
    fence_length = 0
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.lstrip()
        if fence_char is None:
            match = FENCE_RE.match(stripped)
            if match is not None:
                fence_char = match.group(1)[0]
                fence_length = len(match.group(1))
                yield number, line, True
                continue
            yield number, line, False
            continue
        if re.match(rf"{re.escape(fence_char)}{{{fence_length},}}\s*$", stripped):
            fence_char = None
            fence_length = 0
        yield number, line, True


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
            return ESCAPE_RE.sub(r"\1", inner[1:close])
    destination = inner.split(None, 1)[0]
    return ESCAPE_RE.sub(r"\1", destination)


def iter_link_destinations(path: Path) -> Iterator[tuple[int, str]]:
    """Yield (line number, destination) for Markdown links outside code."""
    for number, line, in_fence in iter_lines(path):
        if in_fence:
            continue
        masked = _mask_inline(line)
        position = 0
        while True:
            match = LINK_START_RE.search(masked, position)
            if match is None:
                break
            end = _find_link_end(masked, match.end())
            if end is None:
                position = match.end()
                continue
            yield number, _parse_destination(line[match.end() : end])
            position = end + 1


def local_markdown_target(root: Path, source: Path, destination: str) -> Path | None:
    """Resolve a relative link to an existing Markdown file inside root."""
    if not destination or destination.startswith(SKIP_LINK_PREFIXES):
        return None
    target, _, _ = destination.partition("#")
    target = unquote(target)
    if not target or target.startswith("/"):
        return None
    resolved = (source.parent / target).resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        return None
    if resolved.suffix.lower() != ".md" or not resolved.is_file():
        return None
    return resolved


def reachable_markdown(root: Path) -> set[Path]:
    """Return Markdown files reachable from README.md via relative links."""
    readme = root / "README.md"
    if not readme.is_file():
        return set()
    start = readme.resolve()
    reachable: set[Path] = set()
    seen = {start}
    queue: deque[Path] = deque([start])
    while queue:
        current = queue.popleft()
        reachable.add(current)
        for _line, destination in iter_link_destinations(current):
            target = local_markdown_target(root, current, destination)
            if target is None or target in seen:
                continue
            seen.add(target)
            queue.append(target)
    return reachable


def _is_html_line(stripped: str) -> bool:
    return (stripped.startswith("<") and stripped.endswith(">")) or stripped.startswith("<!--")


def has_intro(lines: list[tuple[int, str, bool]], h1_line: int) -> bool:
    """Return True when text appears after the H1 and before the first H2."""
    for number, line, in_fence in lines:
        if number <= h1_line or in_fence:
            continue
        stripped = line.strip()
        if not stripped:
            continue
        if H2_RE.match(line):
            return False
        if HEADING_RE.match(line) or _is_html_line(stripped):
            continue
        if RULE_RE.fullmatch(stripped):
            continue
        return True
    return False


def check_structure(path: Path) -> list[tuple[int, str]]:
    """Return (line number, message) structural errors for one document."""
    lines = list(iter_lines(path))
    errors: list[tuple[int, str]] = []
    h1_lines: list[int] = []
    for number, line, in_fence in lines:
        if in_fence:
            continue
        if H1_RE.match(line):
            h1_lines.append(number)
        if len(line) > MAX_PROSE_LINE and not line.lstrip().startswith("|"):
            errors.append((number, f"line is {len(line)} characters (max {MAX_PROSE_LINE})"))
    if not h1_lines:
        errors.append((1, "expected exactly one H1 heading, found none"))
    elif len(h1_lines) > 1:
        for number in h1_lines[1:]:
            errors.append((number, f"expected exactly one H1 heading, found {len(h1_lines)}"))
    else:
        h1_line = h1_lines[0]
        if not has_intro(lines, h1_line):
            errors.append((h1_line, "missing intro paragraph after H1 before the first H2"))
    return errors


def check_root(root: Path) -> list[tuple[Path, int, str]]:
    """Return all (path, line, message) violations under root."""
    docs = docs_files(root)
    reachable = reachable_markdown(root)
    findings: list[tuple[Path, int, str]] = []
    for path in docs:
        for line, message in sorted(check_structure(path)):
            findings.append((path, line, message))
        if path.resolve() not in reachable:
            findings.append((path, 1, "orphan document: not reachable from README.md"))
    return findings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check organizational structure of docs/**/*.md.",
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
    findings = check_root(root)
    for path, line, message in findings:
        print(f"{path.relative_to(root).as_posix()}:{line}: {message}")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
