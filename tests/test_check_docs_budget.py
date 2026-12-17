from __future__ import annotations

from pathlib import Path

import pytest

from scripts import check_docs_budget as budget
from scripts.check_docs_budget import (
    BUDGETS,
    DEFAULT_ROOT,
    collect_metrics,
    main,
)

ROOT = Path(__file__).resolve().parents[1]


def _repo(root: Path, docs: dict[str, str], extra: dict[str, str] | None = None) -> Path:
    (root / "README.md").write_text("# Root\n\none two\n", encoding="utf-8")
    (root / "CONTRIBUTING.md").write_text("# Contrib\n\nthree four five\n", encoding="utf-8")
    for name, text in docs.items():
        path = root / "docs" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for name, text in (extra or {}).items():
        (root / name).write_text(text, encoding="utf-8")
    return root


def test_repository_docs_are_within_budget(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(ROOT)]) == 0
    out = capsys.readouterr().out
    assert "docs_md_words:" in out
    assert "combined_words:" in out
    assert "first_party_words:" in out
    assert "over budget" not in out


def test_collect_metrics_counts_only_markdown(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {
            "a.md": "one two three four\n",
            "nested/b.md": "five six\n",
            "image.png": "not counted",
            "notes.txt": "not counted",
        },
        {"AGENTS.md": "seven eight nine\n"},
    )

    metrics = {metric.name: metric for metric in collect_metrics(root)}

    # README 4 + CONTRIBUTING 5 + docs 6 = 15; first-party adds AGENTS 3.
    assert (metrics["docs_md_words"].files, metrics["docs_md_words"].words) == (2, 6)
    assert (metrics["combined_words"].files, metrics["combined_words"].words) == (4, 15)
    assert (metrics["first_party_words"].files, metrics["first_party_words"].words) == (5, 18)
    assert metrics["docs_md_words"].budget == BUDGETS["docs_md_words"]


def test_over_budget_returns_one(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _repo(tmp_path, {"a.md": "one two three four\n"})
    monkeypatch.setitem(budget.BUDGETS, "docs_md_words", 3)

    assert main([str(root)]) == 1
    out = capsys.readouterr().out
    assert "over budget by 1" in out
    assert " - over budget by 1" in out
    assert "\u2014" not in out


def test_missing_docs_directory_returns_two(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "README.md").write_text("# Root\n", encoding="utf-8")
    (tmp_path / "CONTRIBUTING.md").write_text("# Contrib\n", encoding="utf-8")

    assert main([str(tmp_path)]) == 2
    assert "missing docs directory" in capsys.readouterr().err


def test_missing_readme_returns_two(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.md").write_text("# A\n", encoding="utf-8")
    (tmp_path / "CONTRIBUTING.md").write_text("# Contrib\n", encoding="utf-8")

    assert main([str(tmp_path)]) == 2
    assert "missing README.md" in capsys.readouterr().err


def test_unreadable_document_returns_two_without_traceback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = _repo(tmp_path, {"a.md": ""})
    (root / "docs" / "a.md").write_bytes(b"\xff\xfe\x00")

    assert main([str(root)]) == 2
    err = capsys.readouterr().err
    assert "not valid UTF-8" in err
    assert "a.md" in err


def test_bom_file_is_readable(tmp_path: Path) -> None:
    root = _repo(tmp_path, {"a.md": ""})
    (root / "docs" / "a.md").write_bytes(b"\xef\xbb\xbfone two\n")

    metrics = {metric.name: metric for metric in collect_metrics(root)}
    assert metrics["docs_md_words"].words == 2


def test_main_rejects_missing_root(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main([str(tmp_path / "missing")]) == 2
    assert "root does not exist" in capsys.readouterr().err

    file_root = tmp_path / "file.md"
    file_root.write_text("# File\n", encoding="utf-8")
    assert main([str(file_root)]) == 2
    assert "root is not a directory" in capsys.readouterr().err


def test_empty_docs_directory_returns_two(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "README.md").write_text("# Root\n", encoding="utf-8")
    (tmp_path / "CONTRIBUTING.md").write_text("# Contrib\n", encoding="utf-8")
    (tmp_path / "docs").mkdir()

    assert main([str(tmp_path)]) == 2
    assert "no Markdown files found" in capsys.readouterr().err


def test_missing_contributing_returns_two(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.md").write_text("# A\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# Root\n", encoding="utf-8")

    assert main([str(tmp_path)]) == 2
    assert "missing CONTRIBUTING.md" in capsys.readouterr().err


def test_exact_budget_returns_zero(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _repo(tmp_path, {"a.md": "one two three\n"})
    monkeypatch.setitem(budget.BUDGETS, "docs_md_words", 3)

    assert main([str(root)]) == 0
    out = capsys.readouterr().out
    assert "3 / 3 words" in out
    assert "over budget" not in out


def test_all_metrics_over_budget_returns_one(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _repo(tmp_path, {"a.md": "one two three\n"})
    for name in ("docs_md_words", "combined_words", "first_party_words"):
        monkeypatch.setitem(budget.BUDGETS, name, 2)

    assert main([str(root)]) == 1
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if "over budget by" in line]
    assert len(lines) == 3
    for line in lines:
        assert " - over budget by " in line
        assert "\u2014" not in line


def test_default_root_is_repository_root() -> None:
    assert budget.build_parser().parse_args([]).root == DEFAULT_ROOT
