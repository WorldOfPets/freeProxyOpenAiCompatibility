from __future__ import annotations

import os
from pathlib import Path

import pytest

from freeproxy import paths, state


@pytest.fixture(autouse=True)
def clean_path_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("FP_HOME", "FP_STATE_DIR", "XDG_STATE_HOME", "XDG_DATA_HOME", "LOCALAPPDATA"):
        monkeypatch.delenv(name, raising=False)


def test_portable_home_drives_every_mutable_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("FP_HOME", str(home))

    assert paths.is_portable()
    assert paths.app_home() == home
    assert paths.working_dir() == home
    assert paths.env_file() == home / ".env"
    assert paths.state_dir() == home / "state"
    assert paths.auth_store_path() == home / "secrets" / "tokens.json"
    assert paths.auth_browser_dir() == home / "secrets" / "browser"
    assert state.state_dir() == home / "state"
    assert state.pid_path() == home / "state" / "gateway.pid"
    assert state.log_path() == home / "state" / "gateway.log"


def test_fp_state_dir_overrides_portable_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("FP_STATE_DIR", str(tmp_path / "state-elsewhere"))

    assert paths.state_dir() == tmp_path / "state-elsewhere"
    assert state.state_dir() == tmp_path / "state-elsewhere"


def test_xdg_state_home_is_honoured_without_portable_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))

    assert not paths.is_portable()
    assert paths.state_dir() == tmp_path / "xdg" / "freeproxy"


def test_working_dir_is_current_directory_without_portable_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    assert paths.working_dir() == tmp_path
    assert paths.env_file() == tmp_path / ".env"


def test_pid_alive_accepts_the_current_process() -> None:
    assert state.pid_alive(os.getpid())


def test_pid_alive_rejects_invalid_pid() -> None:
    assert not state.pid_alive(0)
    assert not state.pid_alive(-1)
