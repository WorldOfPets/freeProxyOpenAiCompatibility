from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from freeproxy import logs

from ._platform import requires_posix


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.chdir(tmp_path)


def _write_log(path: Path, count: int, *, prefix: str = "line") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(f"{prefix} {index}\n" for index in range(1, count + 1)),
        encoding="utf-8",
    )
    return path


def test_default_tail_is_last_100_lines(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write_log(tmp_path / "gateway.log", 150)

    code = logs.main(["--path", str(path)])

    assert code == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 100
    assert lines[0] == "line 51"
    assert lines[-1] == "line 150"


@pytest.mark.parametrize("count", [1, 5, 200])
def test_lines_option(tmp_path: Path, capsys: pytest.CaptureFixture[str], count: int) -> None:
    path = _write_log(tmp_path / "gateway.log", 300)

    code = logs.main(["--path", str(path), "-n", str(count)])

    assert code == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == count
    assert lines[-1] == "line 300"


def test_fewer_lines_than_requested(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write_log(tmp_path / "gateway.log", 3)

    assert logs.main(["--path", str(path), "--lines", "100"]) == 0
    assert capsys.readouterr().out.splitlines() == ["line 1", "line 2", "line 3"]


def test_last_line_without_newline_is_preserved(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "gateway.log"
    path.write_text("first\nsecond\nthird", encoding="utf-8")

    assert logs.main(["--path", str(path)]) == 0
    assert capsys.readouterr().out == "first\nsecond\nthird"


def test_missing_file_is_an_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "missing.log"

    code = logs.main(["--path", str(missing)])

    assert code == 1
    captured = capsys.readouterr()
    assert "does not exist" in captured.err
    assert "freeproxy-up" in captured.err
    assert str(missing) in captured.err
    assert "Traceback" not in captured.err


def test_default_path_uses_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_STATE_HOME", str(xdg))
    _write_log(xdg / "freeproxy" / "gateway.log", 2, prefix="gateway")

    assert logs.main([]) == 0
    assert capsys.readouterr().out.splitlines() == ["gateway 1", "gateway 2"]


def test_default_path_missing_state_dir_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "empty"))

    code = logs.main([])

    assert code == 1
    assert "does not exist" in capsys.readouterr().err


def test_follow_handles_keyboard_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_log(tmp_path / "gateway.log", 2)

    def interrupt(target: Path) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(logs, "_follow", interrupt)

    code = logs.main(["--path", str(path), "--follow"])

    assert code == 0
    assert capsys.readouterr().out.splitlines() == ["line 1", "line 2"]


# ---------------------------------------------------------------------------
# --follow rotation and truncation
#
# The real follow loop runs here; each patched sleep performs one file-system
# change, and the next sleep raises KeyboardInterrupt to stop it deterministically.


def _patch_follow_sleep(monkeypatch: pytest.MonkeyPatch, actions: list[Callable[[], None]]) -> None:
    remaining = list(actions)

    def fake_sleep(_seconds: float) -> None:
        if not remaining:
            raise KeyboardInterrupt
        remaining.pop(0)()

    monkeypatch.setattr(logs.time, "sleep", fake_sleep)


def test_follow_reports_lines_appended_after_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_log(tmp_path / "gateway.log", 3)

    def truncate() -> None:
        path.write_text("", encoding="utf-8")

    def append() -> None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write("after truncate\n")

    _patch_follow_sleep(monkeypatch, [truncate, append])

    code = logs.main(["--path", str(path), "--follow"])

    assert code == 0
    output = capsys.readouterr().out
    assert output.splitlines() == ["line 1", "line 2", "line 3", "after truncate"]


def test_follow_reads_rewritten_shorter_file_from_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_log(tmp_path / "gateway.log", 3)

    def truncate_and_rewrite() -> None:
        path.write_text("short\n", encoding="utf-8")

    _patch_follow_sleep(monkeypatch, [truncate_and_rewrite])

    code = logs.main(["--path", str(path), "--follow"])

    assert code == 0
    assert capsys.readouterr().out == "line 1\nline 2\nline 3\nshort\n"


@requires_posix
def test_follow_reopens_rotated_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_log(tmp_path / "gateway.log", 2)
    rotated = tmp_path / "gateway.log.1"

    def rotate() -> None:
        path.rename(rotated)
        path.write_text("rotated 1\nrotated 2\n", encoding="utf-8")

    _patch_follow_sleep(monkeypatch, [rotate])

    code = logs.main(["--path", str(path), "--follow"])

    assert code == 0
    output = capsys.readouterr().out
    assert output == "line 1\nline 2\nrotated 1\nrotated 2\n"
    assert rotated.read_text(encoding="utf-8") == "line 1\nline 2\n"


def test_follow_holds_partial_line_until_newline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_log(tmp_path / "gateway.log", 2)

    def write_partial() -> None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write("partial")

    def finish_line() -> None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(" line\n")

    _patch_follow_sleep(monkeypatch, [write_partial, finish_line])

    code = logs.main(["--path", str(path), "--follow"])

    assert code == 0
    assert capsys.readouterr().out == "line 1\nline 2\npartial line\n"


def test_usage_error_for_zero_lines(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as info:
        logs.main(["--path", str(tmp_path / "gateway.log"), "-n", "0"])
    assert info.value.code == 2
