"""Focused tests for the check_upstreams script command line (#163)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from scripts import check_upstreams


def _run(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
) -> None:
    monkeypatch.setattr(sys, "argv", argv)
    check_upstreams.main()


def _clear_fp_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop ambient FP_* settings so the test does not inherit a dev shell."""
    for name in list(os.environ):
        if name.startswith("FP_"):
            monkeypatch.delenv(name, raising=False)


def test_help_exits_zero(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        _run(monkeypatch, ["check_upstreams.py", "--help"])

    assert exc_info.value.code == 0
    out = capsys.readouterr().out
    assert out.startswith("usage:")
    assert "--timeout" in out


@pytest.mark.parametrize("value", ["0", "-1", "-0.5", "nan", "inf", "1e400"])
def test_non_positive_timeout_is_rejected(
    value: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        _run(monkeypatch, ["check_upstreams.py", "--timeout", value])

    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "timeout must be a finite number greater than zero" in err


def test_non_utf8_config_prints_error_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = tmp_path / "providers.json"
    config_path.write_bytes(b"\xff")
    _clear_fp_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", "test-key-0123456789abcdef")

    with pytest.raises(SystemExit) as exc_info:
        _run(monkeypatch, ["check_upstreams.py", "--config", str(config_path)])

    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "error: config: not valid UTF-8\n"
    assert "Traceback" not in captured.err


def test_invalid_config_prints_error_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "providers.json"
    _clear_fp_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", "test-key-0123456789abcdef")

    with pytest.raises(SystemExit) as exc_info:
        _run(monkeypatch, ["check_upstreams.py", "--config", str(missing)])

    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("error: ")
    assert "Providers config not found" in captured.err
    assert "Traceback" not in captured.err


def test_settings_error_prints_one_line_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_fp_env(monkeypatch)
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit) as exc_info:
        _run(
            monkeypatch,
            ["check_upstreams.py", "--config", str(tmp_path / "providers.json")],
        )

    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("error: ")
    assert "Client authentication is not configured" in captured.err
    assert "Traceback" not in captured.err
    assert len(captured.err.splitlines()) == 1
