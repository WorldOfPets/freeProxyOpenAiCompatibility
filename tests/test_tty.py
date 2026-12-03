from __future__ import annotations

from types import SimpleNamespace

import pytest

from freeproxy import tty


class _Stream:
    def __init__(self, result: bool) -> None:
        self._result = result

    def isatty(self) -> bool:
        return self._result


class _RaisingStream:
    def __init__(self, error: Exception) -> None:
        self._error = error

    def isatty(self) -> bool:
        raise self._error


class _BrokenPropertyStream:
    @property
    def isatty(self) -> bool:
        raise RuntimeError("isatty getter failed")


def _patch_streams(monkeypatch: pytest.MonkeyPatch, stdin: object, stdout: object) -> None:
    monkeypatch.setattr(tty.sys, "stdin", stdin)
    monkeypatch.setattr(tty.sys, "stdout", stdout)


@pytest.mark.parametrize(
    ("stdin_tty", "stdout_tty", "expected"),
    [(True, True, True), (True, False, False), (False, True, False), (False, False, False)],
)
def test_can_launch_tui_requires_both_streams(
    monkeypatch: pytest.MonkeyPatch, stdin_tty: bool, stdout_tty: bool, expected: bool
) -> None:
    _patch_streams(monkeypatch, _Stream(stdin_tty), _Stream(stdout_tty))

    assert tty.can_launch_tui() is expected


def test_can_launch_tui_tolerates_missing_isatty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_streams(monkeypatch, object(), object())

    assert tty.can_launch_tui() is False


def test_can_launch_tui_tolerates_none_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_streams(monkeypatch, None, None)

    assert tty.can_launch_tui() is False


@pytest.mark.parametrize("stream_name", ["stdin", "stdout"])
def test_can_launch_tui_tolerates_raising_isatty_property(
    monkeypatch: pytest.MonkeyPatch, stream_name: str
) -> None:
    _patch_streams(monkeypatch, _Stream(True), _Stream(True))
    monkeypatch.setattr(tty.sys, stream_name, _BrokenPropertyStream())

    assert tty.can_launch_tui() is False


@pytest.mark.parametrize("isatty", [None, "yes", 0], ids=["none", "str", "int"])
def test_can_launch_tui_tolerates_non_callable_isatty(
    monkeypatch: pytest.MonkeyPatch, isatty: object
) -> None:
    _patch_streams(monkeypatch, SimpleNamespace(isatty=isatty), _Stream(True))

    assert tty.can_launch_tui() is False


@pytest.mark.parametrize("stream_name", ["stdin", "stdout"])
@pytest.mark.parametrize(
    "error",
    [
        ValueError("I/O operation on closed file"),
        OSError("bad file descriptor"),
        TypeError("bad argument type"),
    ],
    ids=["value-error", "os-error", "type-error"],
)
def test_can_launch_tui_tolerates_isatty_errors(
    monkeypatch: pytest.MonkeyPatch, stream_name: str, error: Exception
) -> None:
    _patch_streams(monkeypatch, _Stream(True), _Stream(True))
    monkeypatch.setattr(tty.sys, stream_name, _RaisingStream(error))

    assert tty.can_launch_tui() is False
