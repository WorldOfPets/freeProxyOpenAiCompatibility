from __future__ import annotations

from pathlib import Path

import pytest

from scripts.check_env_docs import (
    DEFAULT_ROOT,
    build_parser,
    documented_names,
    env_names,
    main,
)

ROOT = Path(__file__).resolve().parents[1]


def _write_docs(root: Path, text: str) -> Path:
    document = root / "docs" / "configuration.md"
    document.parent.mkdir()
    document.write_text(text, encoding="utf-8")
    return document


def test_repository_env_docs_are_in_sync(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(ROOT)]) == 0

    out = capsys.readouterr().out
    assert out.endswith("variables documented in both files.\n")


def test_env_names_include_commented_examples(tmp_path: Path) -> None:
    template = tmp_path / ".env.example"
    template.write_text("FP_A=1\n# FP_B=2\n# a prose comment\n", encoding="utf-8")

    assert env_names(template) == {"FP_A", "FP_B"}


def test_documented_names_read_the_first_table_column(tmp_path: Path) -> None:
    document = _write_docs(
        tmp_path,
        "| Переменная | По умолчанию | Описание |\n"
        "|---|---|---|\n"
        "| `FP_A` | `1` | example |\n"
        "| `FP_B` | пусто | example |\n",
    )

    assert documented_names(document) == {"FP_A", "FP_B"}


def test_documented_names_accept_multiple_names_in_the_first_cell(tmp_path: Path) -> None:
    document = _write_docs(
        tmp_path,
        "| `FP_HOST`/`FP_PORT` | `127.0.0.1`/`8080` | example |\n",
    )

    assert documented_names(document) == {"FP_HOST", "FP_PORT"}


def test_main_reports_drift_in_both_directions(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".env.example").write_text("FP_A=1\n# FP_B=2\n", encoding="utf-8")
    _write_docs(
        tmp_path,
        "| `FP_A` | `1` | example |\n| `FP_C` | `3` | example |\n",
    )

    assert main([str(tmp_path)]) == 1

    out = capsys.readouterr().out
    assert "not listed in docs/configuration.md: FP_B" in out
    assert "not listed in .env.example: FP_C" in out


def test_main_returns_zero_when_both_files_match(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".env.example").write_text("FP_A=1\n", encoding="utf-8")
    _write_docs(tmp_path, "| `FP_A` | `1` | example |\n")

    assert main([str(tmp_path)]) == 0

    assert capsys.readouterr().out == "1 variables documented in both files.\n"


def test_main_help_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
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


def test_main_rejects_root_without_input_files(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main([str(tmp_path)]) == 2

    err = capsys.readouterr().err
    assert err.startswith("error: missing")
    assert ".env.example" in err


def test_main_rejects_missing_docs_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".env.example").write_text("FP_A=1\n", encoding="utf-8")

    assert main([str(tmp_path)]) == 2

    err = capsys.readouterr().err
    assert err.startswith("error: missing")
    assert "configuration.md" in err


def test_main_rejects_env_file_without_assignments(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".env.example").write_text("# only a comment\n", encoding="utf-8")
    _write_docs(tmp_path, "| `FP_A` | `1` | example |\n")

    assert main([str(tmp_path)]) == 2

    err = capsys.readouterr().err
    assert "no variable names found" in err
    assert ".env.example" in err


def test_main_rejects_docs_file_without_table(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".env.example").write_text("FP_A=1\n", encoding="utf-8")
    _write_docs(tmp_path, "# Configuration\n\nNo table here.\n")

    assert main([str(tmp_path)]) == 2

    err = capsys.readouterr().err
    assert "no documented variable names found" in err
    assert "configuration.md" in err


def test_main_reports_unreadable_input_without_traceback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".env.example").write_text("FP_A=1\n", encoding="utf-16")
    _write_docs(tmp_path, "| `FP_A` | `1` | example |\n")

    assert main([str(tmp_path)]) == 2

    err = capsys.readouterr().err
    assert err.startswith("error:")
    assert ".env.example" in err
    assert "not valid UTF-8" in err


def test_main_rejects_unknown_argument(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["--bogus"])

    assert exc_info.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err
