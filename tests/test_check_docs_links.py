from __future__ import annotations

from pathlib import Path

from scripts.check_docs_links import check_link, heading_slugs, iter_links, slugify


def test_slugify_preserves_trailing_and_double_hyphens() -> None:
    cases = {
        "Configuration error: FP_API_KEYS is empty ...": (
            "configuration-error-fp_api_keys-is-empty-"
        ),
        "Invalid JSON in ...": "invalid-json-in-",
        "`provider_busy` / `gateway_busy`": "provider_busy--gateway_busy",
        "Стадия 1 — нативный DeepSeek": "стадия-1--нативный-deepseek",
    }
    for heading, expected in cases.items():
        assert slugify(heading) == expected


def test_heading_slugs_number_duplicate_headings(tmp_path: Path) -> None:
    document = tmp_path / "doc.md"
    document.write_text("# Foo\n\n# Foo\n\n# Foo\n", encoding="utf-8")

    assert heading_slugs(document) == {"foo", "foo-1", "foo-2"}


def test_link_after_inline_code_is_found_without_line_drift(tmp_path: Path) -> None:
    document = tmp_path / "doc.md"
    document.write_text("`src/x.py` and [real](real.md)\n", encoding="utf-8")

    assert iter_links(document) == [(1, "real.md")]


def test_links_inside_inline_and_fenced_code_are_ignored(tmp_path: Path) -> None:
    document = tmp_path / "doc.md"
    document.write_text(
        "`[inline](missing.md)`\n\n```md\n[fenced](missing.md)\n```\n\n[real](real.md)\n",
        encoding="utf-8",
    )

    assert iter_links(document) == [(7, "real.md")]


def test_nested_parentheses_and_titles_resolve(tmp_path: Path) -> None:
    (tmp_path / "Foo_(bar).md").write_text("# Foo\n", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("# A\n", encoding="utf-8")
    document = tmp_path / "index.md"
    document.write_text(
        "[w](Foo_(bar).md)\n[x](docs/a.md \"title\")\n[y](docs/a.md 'title')\n",
        encoding="utf-8",
    )

    assert iter_links(document) == [
        (1, "Foo_(bar).md"),
        (2, "docs/a.md"),
        (3, "docs/a.md"),
    ]
    for line, destination in iter_links(document):
        assert check_link(tmp_path, document, line, destination, {}) is None


def test_escaped_link_is_ignored(tmp_path: Path) -> None:
    document = tmp_path / "doc.md"
    document.write_text(
        "\\[escaped](missing.md)\n[real](real.md)\n",
        encoding="utf-8",
    )

    assert iter_links(document) == [(2, "real.md")]


def test_self_anchor_resolves_and_missing_anchor_is_reported(tmp_path: Path) -> None:
    document = tmp_path / "doc.md"
    document.write_text(
        "# Foo\n\n[self](#foo)\n[bad](#bar)\n",
        encoding="utf-8",
    )

    assert iter_links(document) == [(3, "#foo"), (4, "#bar")]
    assert check_link(tmp_path, document, 3, "#foo", {}) is None
    assert check_link(tmp_path, document, 4, "#bar", {}) == "missing anchor #bar in doc.md"
