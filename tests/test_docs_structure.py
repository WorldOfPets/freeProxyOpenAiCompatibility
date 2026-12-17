from __future__ import annotations

from pathlib import Path

import pytest

from scripts.check_docs_structure import (
    DEFAULT_ROOT,
    build_parser,
    check_root,
    check_structure,
    main,
)

VALID_DOC = "# Title\n\nIntro paragraph.\n\n## Section\n\nBody.\n"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _repo(tmp_path: Path, docs: dict[str, str], readme: str | None = None) -> Path:
    if readme is None:
        links = " ".join(f"[{name}](docs/{name})" for name in sorted(docs))
        readme = f"# Root\n\n{links}\n"
    _write(tmp_path / "README.md", readme)
    for name, text in docs.items():
        _write(tmp_path / "docs" / name, text)
    return tmp_path


def test_valid_docs_pass(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _repo(
        tmp_path,
        {
            "a.md": VALID_DOC,
            "nested/b.md": "# Nested\n\nIntro [a](../a.md#section).\n\n## Next\n",
        },
        readme="# Root\n\nSee [A](docs/a.md) and [B](docs/nested/b.md#next).\n",
    )

    assert main([str(root)]) == 0
    assert capsys.readouterr().out == ""


def test_missing_h1_is_reported(tmp_path: Path) -> None:
    path = _write(tmp_path / "doc.md", "Intro only.\n")

    assert check_structure(path) == [(1, "expected exactly one H1 heading, found none")]


def test_multiple_h1_headings_are_reported(tmp_path: Path) -> None:
    path = _write(tmp_path / "doc.md", "# One\n\nIntro.\n\n# Two\n")

    assert check_structure(path) == [
        (5, "expected exactly one H1 heading, found 2"),
    ]


def test_h1_and_long_line_inside_fence_are_ignored(tmp_path: Path) -> None:
    long_line = "x" * 400
    path = _write(
        tmp_path / "doc.md",
        "# Title\n\nIntro.\n\n```md\n# Fake H1\n" + long_line + "\n```\n",
    )

    assert check_structure(path) == []


def test_missing_intro_is_reported(tmp_path: Path) -> None:
    path = _write(tmp_path / "doc.md", "# Title\n\n## Section\n\nBody.\n")

    assert check_structure(path) == [
        (1, "missing intro paragraph after H1 before the first H2"),
    ]


def test_html_tag_does_not_count_as_intro(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "doc.md",
        '<h1 align="center">Title</h1>\n\n# Title\n\n<p align="center">\n</p>\n\n## Section\n',
    )

    assert check_structure(path) == [
        (3, "missing intro paragraph after H1 before the first H2"),
    ]


def test_long_prose_line_is_reported(tmp_path: Path) -> None:
    long_line = "word " * 80
    path = _write(tmp_path / "doc.md", f"# Title\n\n{long_line}\n")

    errors = check_structure(path)
    assert len(errors) == 1
    assert errors[0][0] == 3
    assert "characters (max 300)" in errors[0][1]


def test_long_table_and_code_lines_are_allowed(tmp_path: Path) -> None:
    table_row = "| " + "cell " * 80 + "|"
    fence_content = "f" * 400
    path = _write(
        tmp_path / "doc.md",
        f"# Title\n\nIntro.\n\n{table_row}\n\n```text\n{fence_content}\n```\n",
    )

    assert check_structure(path) == []


def test_orphan_document_is_reported(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {
            "a.md": VALID_DOC,
            "orphan.md": VALID_DOC,
        },
        readme="# Root\n\nSee [A](docs/a.md).\n",
    )

    findings = check_root(root)
    assert [(p.name, line, message) for p, line, message in findings] == [
        ("orphan.md", 1, "orphan document: not reachable from README.md")
    ]


def test_links_in_fences_and_external_links_do_not_reach_docs(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {"orphan.md": VALID_DOC},
        readme=(
            "# Root\n\n"
            "```md\n[hidden](docs/orphan.md)\n```\n\n"
            "[external](https://example.com/docs/orphan.md)\n"
        ),
    )

    assert main([str(root)]) == 1


def test_anchor_suffix_resolves_link(tmp_path: Path) -> None:
    _write(tmp_path / "docs" / "a.md", "# Title\n\nIntro.\n\n## Section\n")
    _write(tmp_path / "README.md", "# Root\n\n[A](docs/a.md#section)\n")

    assert check_root(tmp_path) == []


def test_main_rejects_missing_and_non_directory_root(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "missing"
    file_path = _write(tmp_path / "file.md", "# Doc\n")

    assert main([str(missing)]) == 2
    assert capsys.readouterr().err.startswith("error: root does not exist:")

    assert main([str(file_path)]) == 2
    assert capsys.readouterr().err.startswith("error: root is not a directory:")


def test_main_returns_one_and_prints_findings(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = _repo(
        tmp_path,
        {"bad.md": "# Title\n\n## Section\n\n" + "x" * 301 + "\n"},
        readme="# Root\n\n[Bad](docs/bad.md)\n",
    )

    assert main([str(root)]) == 1
    out = capsys.readouterr().out
    assert "docs/bad.md:" in out
    assert "missing intro" in out
    assert "line is 301 characters" in out


def test_default_root_is_repository_root() -> None:
    assert build_parser().parse_args([]).root == DEFAULT_ROOT


def test_missing_docs_directory_is_reported(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write(tmp_path / "README.md", "# Root\n\nIntro.\n")

    assert main([str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert out == "docs:1: missing docs directory\n"


def test_missing_readme_reports_error_without_orphans(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write(tmp_path / "docs" / "a.md", VALID_DOC)

    assert main([str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "README.md:1: missing README.md" in out
    assert "orphan document" not in out


def test_non_utf8_document_is_reported_without_traceback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write(tmp_path / "README.md", "# Root\n\n[Bad](docs/bad.md)\n")
    bad = tmp_path / "docs" / "bad.md"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(b"# Title\n\n\xff\xfe invalid bytes\n")

    assert main([str(tmp_path)]) == 1
    captured = capsys.readouterr()
    assert "docs/bad.md:1: file is not valid UTF-8" in captured.out
    assert captured.err == ""


def test_image_link_nested_in_link_label_reaches_target(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {"target.md": VALID_DOC},
        readme="# Root\n\n[![alt](img/banner.png)](docs/target.md)\n",
    )

    assert check_root(root) == []
    assert main([str(root)]) == 0


def test_bom_document_is_valid(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tmp_path / "README.md", "# Root\n\n[A](docs/a.md)\n")
    doc = tmp_path / "docs" / "a.md"
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_bytes(b"\xef\xbb\xbf" + VALID_DOC.encode("utf-8"))

    assert check_structure(doc) == []
    assert main([str(tmp_path)]) == 0
    assert capsys.readouterr().out == ""


def test_bom_readme_is_valid(tmp_path: Path) -> None:
    _write(tmp_path / "docs" / "a.md", VALID_DOC)
    readme = tmp_path / "README.md"
    readme.write_bytes(b"\xef\xbb\xbf# Root\n\n[A](docs/a.md)\n")

    assert check_root(tmp_path) == []
    assert main([str(tmp_path)]) == 0


def test_unreadable_document_is_reported_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = _repo(
        tmp_path,
        {"bad.md": VALID_DOC},
        readme="# Root\n\n[Bad](docs/bad.md)\n",
    )
    bad = root / "docs" / "bad.md"
    bad_resolved = bad.resolve()
    original_read_text = Path.read_text

    def fake_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self.resolve() == bad_resolved:
            raise PermissionError(13, "Permission denied", str(self))
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)

    assert check_structure(bad) == [(1, "cannot read file: Permission denied")]
    assert main([str(root)]) == 1
    captured = capsys.readouterr()
    assert "docs/bad.md:1: cannot read file: Permission denied" in captured.out
    assert captured.err == ""


def test_unreadable_readme_is_reported_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = _repo(
        tmp_path,
        {"a.md": VALID_DOC},
        readme="# Root\n\n[A](docs/a.md)\n",
    )
    readme = root / "README.md"
    readme_resolved = readme.resolve()
    original_read_text = Path.read_text

    def fake_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self.resolve() == readme_resolved:
            raise PermissionError(13, "Permission denied", str(self))
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)

    assert main([str(root)]) == 1
    captured = capsys.readouterr()
    assert "README.md:1: cannot read file: Permission denied" in captured.out
    assert "orphan document" not in captured.out
    assert captured.err == ""


def test_root_symlink_does_not_create_orphans(tmp_path: Path) -> None:
    real_root = _repo(
        tmp_path / "real",
        {"a.md": VALID_DOC},
        readme="# Root\n\n[A](docs/a.md)\n",
    )
    link = tmp_path / "link"
    try:
        link.symlink_to(real_root, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not supported on this platform")

    assert check_root(link) == []
    assert main([str(link)]) == 0
