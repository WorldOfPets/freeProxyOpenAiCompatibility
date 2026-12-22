"""Unit tests for the shared on-disk gateway state helpers."""

from __future__ import annotations

import ctypes
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from freeproxy import state

from ._platform import requires_posix


def test_read_pid_accepts_a_positive_integer(tmp_path: Path) -> None:
    path = tmp_path / "gateway.pid"
    path.write_text(" 4321 \n", encoding="utf-8")
    assert state.read_pid(path) == 4321


@pytest.mark.parametrize(
    "text",
    ["", "   \n", "abc", "0", "-5", "12x", str(2**31), str(2**40), str(2**100)],
)
def test_read_pid_rejects_invalid_contents(tmp_path: Path, text: str) -> None:
    path = tmp_path / "gateway.pid"
    path.write_text(text, encoding="utf-8")
    assert state.read_pid(path) is None


def test_read_pid_accepts_the_platform_maximum(tmp_path: Path) -> None:
    path = tmp_path / "gateway.pid"
    path.write_text(f"{state.MAX_PID}\n", encoding="utf-8")
    assert state.read_pid(path) == state.MAX_PID


def test_read_pid_returns_none_for_missing_or_undecodable_files(tmp_path: Path) -> None:
    assert state.read_pid(tmp_path / "missing.pid") is None
    path = tmp_path / "gateway.pid"
    path.write_bytes(b"\xff\xfe")
    assert state.read_pid(path) is None


class _FakePidPath:
    def __init__(self, text: str, error: Exception) -> None:
        self.text = text
        self.error = error

    def read_text(self, encoding: str = "utf-8") -> str:
        return self.text

    def unlink(self) -> None:
        raise self.error


@pytest.mark.parametrize(
    ("error_type", "expected"),
    [(FileNotFoundError, True), (PermissionError, False), (OSError, False)],
)
def test_remove_pid_file_handles_unlink_race(error_type: type[Exception], expected: bool) -> None:
    path = _FakePidPath("123\n", error_type("unlink failed"))
    assert state.remove_pid_file(path, 123) is expected


def test_remove_pid_file_keeps_a_mismatched_file(tmp_path: Path) -> None:
    path = tmp_path / "gateway.pid"
    path.write_text("123\n", encoding="utf-8")
    assert state.remove_pid_file(path, 456) is False
    assert path.read_text(encoding="utf-8") == "123\n"


def test_remove_pid_file_removes_a_matching_file(tmp_path: Path) -> None:
    path = tmp_path / "gateway.pid"
    path.write_text("123\n", encoding="utf-8")

    assert state.remove_pid_file(path, 123) is True
    assert not path.exists()


def test_pid_alive_rejects_non_positive_pids() -> None:
    assert state.pid_alive(0) is False
    assert state.pid_alive(-1) is False


def test_pid_alive_rejects_pids_above_max_without_os_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_kill(pid: int, sig: int) -> None:
        raise AssertionError("os.kill must not receive an out-of-range PID")

    def fail_windows(pid: int) -> bool:
        raise AssertionError("_pid_alive_windows must not receive an out-of-range PID")

    monkeypatch.setattr(state, "os", SimpleNamespace(kill=fail_kill))
    monkeypatch.setattr(state, "_pid_alive_windows", fail_windows)
    assert state.pid_alive(state.MAX_PID + 1) is False
    assert state.pid_alive(2**40) is False
    assert state.pid_alive(2**100) is False


def test_pid_alive_posix_overflow_returns_false(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_kill(pid: int, sig: int) -> None:
        raise OverflowError("Python int too large to convert to C int")

    monkeypatch.setattr(state, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(state, "os", SimpleNamespace(kill=fake_kill))

    assert state.pid_alive(123) is False


@pytest.mark.parametrize(
    ("error_type", "expected"),
    [(ProcessLookupError, False), (PermissionError, True), (OSError, False)],
)
def test_pid_alive_posix_error_branches(
    monkeypatch: pytest.MonkeyPatch, error_type: type[Exception], expected: bool
) -> None:
    def fake_kill(pid: int, sig: int) -> None:
        raise error_type("kill failed")

    monkeypatch.setattr(state, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(state, "os", SimpleNamespace(kill=fake_kill))

    assert state.pid_alive(123) is expected


def test_pid_alive_posix_success(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        calls.append((pid, sig))

    monkeypatch.setattr(state, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(state, "os", SimpleNamespace(kill=fake_kill))

    assert state.pid_alive(123) is True
    assert calls == [(123, 0)]


def test_pid_alive_dispatches_to_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(state, "_pid_alive_windows", lambda pid: pid == 77)

    assert state.pid_alive(77) is True
    assert state.pid_alive(78) is False


@requires_posix
def test_gateway_lock_creates_private_state_dir(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"

    with state.gateway_lock(timeout_seconds=0.1, directory=state_dir):
        assert (state_dir / "gateway.lock").is_file()

    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700


def _fake_kernel32(
    *,
    handle: int = 1,
    exit_code_ok: bool = True,
    exit_code: int = state._STILL_ACTIVE,
) -> tuple[SimpleNamespace, list[tuple[str, int]]]:
    calls: list[tuple[str, int]] = []
    kernel32 = SimpleNamespace()

    def open_process(access: int, inherit: bool, pid: int) -> int:
        calls.append(("open", pid))
        return handle

    def get_exit_code(handle_value: int, code_ref: object) -> int:
        calls.append(("exit", handle_value))
        if not exit_code_ok:
            return 0
        # ctypes.byref() yields a CPython CArgObject; _obj is its private target handle.
        code_ref._obj.value = exit_code
        return 1

    def close_handle(handle_value: int) -> int:
        calls.append(("close", handle_value))
        return 1

    kernel32.OpenProcess = open_process
    kernel32.GetExitCodeProcess = get_exit_code
    kernel32.CloseHandle = close_handle
    return kernel32, calls


def _install_windows_ctypes(
    monkeypatch: pytest.MonkeyPatch, kernel32: SimpleNamespace, last_error: int
) -> None:
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: kernel32, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: last_error, raising=False)


def test_pid_alive_windows_reports_a_running_process(monkeypatch: pytest.MonkeyPatch) -> None:
    kernel32, calls = _fake_kernel32(exit_code=state._STILL_ACTIVE)
    _install_windows_ctypes(monkeypatch, kernel32, last_error=0)

    assert state._pid_alive_windows(4242) is True
    assert ("close", 1) in calls


def test_pid_alive_windows_reports_an_exited_process(monkeypatch: pytest.MonkeyPatch) -> None:
    kernel32, _ = _fake_kernel32(exit_code=0)
    _install_windows_ctypes(monkeypatch, kernel32, last_error=0)

    assert state._pid_alive_windows(4242) is False


def test_pid_alive_windows_reports_exit_code_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kernel32, calls = _fake_kernel32(exit_code_ok=False)
    _install_windows_ctypes(monkeypatch, kernel32, last_error=0)

    assert state._pid_alive_windows(4242) is False
    assert ("close", 1) in calls


@pytest.mark.parametrize(
    ("last_error", "expected"),
    [(state._ERROR_ACCESS_DENIED, True), (0, False)],
)
def test_pid_alive_windows_handles_open_process_failure(
    monkeypatch: pytest.MonkeyPatch, last_error: int, expected: bool
) -> None:
    kernel32, calls = _fake_kernel32(handle=0)
    _install_windows_ctypes(monkeypatch, kernel32, last_error=last_error)

    assert state._pid_alive_windows(4242) is expected
    assert not any(call[0] == "close" for call in calls)
