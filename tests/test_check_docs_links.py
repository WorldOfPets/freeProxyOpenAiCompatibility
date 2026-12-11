from __future__ import annotations

from pathlib import Path

import pytest

from scripts.check_docs_links import (
    DEFAULT_ROOT,
    build_parser,
    check_link,
    heading_slugs,
    iter_links,
    main,
    slugify,
)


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


def test_main_help_exits_zero(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["--help"])

    assert exc_info.value.code == 0
    out = capsys.readouterr().out
    assert out.startswith("usage:")
    assert "--help" in out


def test_default_root_is_repository_root() -> None:
    assert build_parser().parse_args([]).root == DEFAULT_ROOT


def test_main_rejects_missing_root(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "missing"

    assert main([str(missing)]) == 2

    err = capsys.readouterr().err
    assert err.startswith("error: root does not exist:")
    assert "missing" in err


def test_main_rejects_file_root(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    file_path = tmp_path / "doc.md"
    file_path.write_text("# Doc\n", encoding="utf-8")

    assert main([str(file_path)]) == 2

    err = capsys.readouterr().err
    assert err.startswith("error: root is not a directory:")
    assert "doc.md" in err


def test_main_reports_broken_links(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "good.md").write_text("# Good\n\n[self](#good)\n", encoding="utf-8")
    (tmp_path / "bad.md").write_text("[missing](missing.md)\n", encoding="utf-8")

    assert main([str(tmp_path)]) == 1

    assert capsys.readouterr().out == "bad.md:1: missing target: missing.md\n"


def test_main_returns_zero_for_clean_root(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "doc.md").write_text("# Doc\n", encoding="utf-8")

    assert main([str(tmp_path)]) == 0

    assert capsys.readouterr().out == ""
