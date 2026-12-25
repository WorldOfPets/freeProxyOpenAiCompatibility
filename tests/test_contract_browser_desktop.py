from __future__ import annotations

import contextlib
import ctypes
import io
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from freeproxy import browser_install, opencode_install
from freeproxy.contract import cli as contract_cli

_REAL_POPEN = subprocess.Popen


@pytest.fixture(autouse=True)
def clean_browser_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in list(os.environ):
        if name.upper().startswith(("FP_", "GIGA_", "YANDEX_")) or name.upper() in {
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "PLAYWRIGHT_BROWSERS_PATH",
        }:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("FP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        browser_install.doctor,
        "browser_readiness",
        lambda env=None: {"available": False, "channel": None},
    )
    monkeypatch.setattr(
        browser_install.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("must not spawn a process"),
    )
    monkeypatch.setattr(
        browser_install.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("must not spawn a process"),
    )


def _run_ctl(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any], str]:
    code = contract_cli.main(list(argv))
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.endswith("\n")
    assert captured.out.count("\n") == 1
    payload = json.loads(captured.out)
    return code, payload, captured.out


class _FakeProcess:
    def __init__(
        self,
        *,
        returncode: int = 0,
        lines: list[str] | None = None,
        stdout: Any = None,
        wait_timeout_once: bool = False,
    ) -> None:
        self.returncode = returncode
        self.stdout = stdout if stdout is not None else io.StringIO("".join(lines or []))
        self.terminated = 0
        self.killed = 0
        self.wait_timeouts: list[float | None] = []
        self._wait_timeout_once = wait_timeout_once
        self._killed_flag = False

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated += 1
        if self.returncode is None:
            self.returncode = -15

    def kill(self) -> None:
        self.killed += 1
        self._killed_flag = True
        if self.returncode is None:
            self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        self.wait_timeouts.append(timeout)
        if self._wait_timeout_once and not self._killed_flag:
            raise subprocess.TimeoutExpired("opencode", timeout or 0)
        if self.returncode is not None:
            return self.returncode
        raise subprocess.TimeoutExpired("opencode", timeout or 0)


class _RunningProcess:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.stdout = _CancelStream()
        self.terminated = 0
        self.killed = 0
        self.wait_timeouts: list[float | None] = []

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated += 1
        self.returncode = -15

    def kill(self) -> None:
        self.killed += 1
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        self.wait_timeouts.append(timeout)
        if self.returncode is not None:
            return self.returncode
        raise subprocess.TimeoutExpired("playwright", timeout or 0)


class _CancelStream:
    def __iter__(self) -> Any:
        yield "Downloading Chromium 159.0.8154.6 ...\n"
        opencode_install.request_download_cancel()
        return


def _mock_available(monkeypatch: pytest.MonkeyPatch, available: bool = True) -> None:
    monkeypatch.setattr(
        browser_install.doctor,
        "browser_readiness",
        lambda env=None: {
            "available": available,
            "channel": "bundled" if available else None,
        },
    )


# ---------------------------------------------------------------------------
# Browser status


def test_browser_status_reports_safe_fields_without_spawning(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _mock_available(monkeypatch, True)
    monkeypatch.setattr(browser_install, "playwright_chromium_version", lambda: "159.0.8154.6")

    code, payload, out = _run_ctl(capsys, "browser", "status")

    assert code == 0
    assert payload["command"] == "browser status"
    assert payload["data"] == {
        "available": True,
        "channel": "bundled",
        "version": "159.0.8154.6",
    }
    assert str(Path.cwd()) not in out


def test_browser_status_unavailable_has_null_version(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(browser_install, "playwright_chromium_version", lambda: "159.0.8154.6")

    code, payload, _out = _run_ctl(capsys, "browser", "status")

    assert code == 0
    assert payload["data"] == {"available": False, "channel": None, "version": None}


def test_playwright_chromium_version_reads_browsers_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "playwright"
    driver = root / "driver" / "package"
    driver.mkdir(parents=True)
    (driver / "browsers.json").write_text(
        json.dumps(
            {
                "browsers": [
                    {"name": "chromium", "browserVersion": "159.0.8154.6"},
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        browser_install.importlib.util,
        "find_spec",
        lambda name: SimpleNamespace(origin=str(root / "__init__.py")),
    )

    assert browser_install.playwright_chromium_version() == "159.0.8154.6"


# ---------------------------------------------------------------------------
# Progress parsing / browser download


def test_progress_parser_playwright_lines() -> None:
    parser = browser_install._ProgressParser()  # noqa: SLF001

    assert parser.feed("|■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■|   50% of 150.2 MiB")
    total = round(150.2 * 1024 * 1024)
    assert parser.total_bytes == total
    assert parser.downloaded_bytes == round(total * 0.5)

    explicit = browser_install._ProgressParser()  # noqa: SLF001
    assert explicit.feed("10.0 MiB / 100.0 MiB")
    assert explicit.downloaded_bytes == 10 * 1024 * 1024
    assert explicit.total_bytes == 100 * 1024 * 1024

    animated = browser_install._ProgressParser()  # noqa: SLF001
    assert animated.feed("150.0 MiB [====                ] 25% 10s")
    assert animated.total_bytes == 150 * 1024 * 1024
    assert animated.downloaded_bytes == round(150 * 1024 * 1024 * 0.25)

    unknown = browser_install._ProgressParser()  # noqa: SLF001
    assert unknown.feed("Downloading Chromium ...") is False
    assert unknown.downloaded_bytes is None
    assert unknown.total_bytes is None


def _assert_download_lock_free(state_dir: Path) -> None:
    lock = opencode_install.acquire_download_lock(state_dir)
    lock.release()


def test_browser_download_success_parses_progress(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _mock_available(monkeypatch, True)
    browsers_path = str(Path.cwd() / "pw-browsers")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", browsers_path)
    monkeypatch.setenv("FP_API_KEYS", "gateway-secret-0123456789")
    monkeypatch.setenv("GIGA_AUTH_KEY", "giga-secret-0123456789")
    monkeypatch.setenv("YANDEX_API_KEY", "yandex-secret-0123456789")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy-user:proxy-secret@proxy.example:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy-user:proxy-secret@proxy.example:8080")
    monkeypatch.setenv("ALL_PROXY", "http://proxy-user:proxy-secret@proxy.example:8080")
    monkeypatch.setenv("NO_PROXY", "localhost")
    calls: list[tuple[list[str], dict[str, Any]]] = []
    process = _FakeProcess(
        returncode=0,
        lines=[
            "Downloading Chromium 159.0.8154.6 (playwright chromium v1255)\n",
            "|■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■■|   50% of 100.0 MiB\n",
        ],
    )

    def fake_popen(command: list[str], **kwargs: Any) -> _FakeProcess:
        calls.append((list(command), dict(kwargs)))
        return process

    monkeypatch.setattr(browser_install.subprocess, "Popen", fake_popen)

    code, payload, _out = _run_ctl(capsys, "browser", "download")

    assert code == 0
    assert payload["command"] == "browser download"
    assert payload["data"] == {
        "installed": True,
        "available": True,
        "channel": "bundled",
    }
    assert calls and calls[0][0] == [
        sys.executable,
        "-I",
        "-m",
        "playwright",
        "install",
        "chromium",
    ]
    assert calls[0][1]["stdin"] == subprocess.DEVNULL
    assert calls[0][1]["stderr"] == subprocess.STDOUT
    child_env = calls[0][1]["env"]
    assert child_env["PLAYWRIGHT_BROWSERS_PATH"] == browsers_path
    assert "PATH" in child_env
    for forbidden in (
        "FP_API_KEYS",
        "GIGA_AUTH_KEY",
        "YANDEX_API_KEY",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
    ):
        assert forbidden not in child_env
    assert "proxy-secret" not in str(child_env)
    if os.name == "nt":
        assert calls[0][1]["creationflags"] == getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        assert calls[0][1]["start_new_session"] is True
    assert (Path.cwd() / "state" / "download.lock").is_file()
    _assert_download_lock_free(Path.cwd() / "state")
    assert not (Path.cwd() / "state" / "download.cancel").exists()

    code, progress_payload, _out = _run_ctl(capsys, "download", "status")
    assert code == 0
    progress = progress_payload["data"]
    assert progress["kind"] == "browser"
    assert progress["state"] == "done"
    total = round(100.0 * 1024 * 1024)
    assert progress["total_bytes"] == total
    assert progress["downloaded_bytes"] == round(total * 0.5)


def test_browser_download_unknown_progress_stays_null(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _mock_available(monkeypatch, True)
    process = _FakeProcess(returncode=0, lines=["Installing Chromium...\n", "Done.\n"])
    monkeypatch.setattr(browser_install.subprocess, "Popen", lambda *args, **kwargs: process)

    code, _payload, _out = _run_ctl(capsys, "browser", "download")

    assert code == 0
    code, progress_payload, _out = _run_ctl(capsys, "download", "status")
    assert code == 0
    assert progress_payload["data"] == {
        "kind": "browser",
        "state": "done",
        "downloaded_bytes": None,
        "total_bytes": None,
    }


def test_browser_download_success_but_unavailable_warns(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _mock_available(monkeypatch, False)
    process = _FakeProcess(returncode=0, lines=["Done.\n"])
    monkeypatch.setattr(browser_install.subprocess, "Popen", lambda *args, **kwargs: process)

    code, payload, _out = _run_ctl(capsys, "browser", "download")

    assert code == 0
    assert payload["data"] == {"installed": True, "available": False, "channel": None}
    assert payload["warnings"]
    assert "readiness" in payload["warnings"][0]


def test_browser_download_failure_is_typed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    process = _FakeProcess(returncode=1, lines=["Failed to download Chromium\n"])
    monkeypatch.setattr(browser_install.subprocess, "Popen", lambda *args, **kwargs: process)

    code, payload, _out = _run_ctl(capsys, "browser", "download")

    assert code == 1
    assert payload["error"]["code"] == "browser_download_failed"
    code, progress_payload, _out = _run_ctl(capsys, "download", "status")
    assert progress_payload["data"]["kind"] == "browser"
    assert progress_payload["data"]["state"] == "failed"
    _assert_download_lock_free(Path.cwd() / "state")


def test_browser_download_spawn_failure_is_typed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail_popen(*args: Any, **kwargs: Any) -> Any:
        raise OSError("cannot spawn")

    monkeypatch.setattr(browser_install.subprocess, "Popen", fail_popen)

    code, payload, _out = _run_ctl(capsys, "browser", "download")

    assert code == 1
    assert payload["error"]["code"] == "browser_download_failed"


def test_browser_download_cancel_terminates_child_and_cleans_state(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    process = _RunningProcess()
    monkeypatch.setattr(browser_install.subprocess, "Popen", lambda *args, **kwargs: process)

    code, payload, _out = _run_ctl(capsys, "browser", "download")

    assert code == 1
    assert payload["error"]["code"] == "download_cancelled"
    assert process.terminated == 1
    assert process.wait_timeouts == [browser_install.CANCEL_WAIT_SECONDS]
    assert process.killed == 0
    _assert_download_lock_free(Path.cwd() / "state")
    assert not (Path.cwd() / "state" / "download.cancel").exists()
    code, progress_payload, _out = _run_ctl(capsys, "download", "status")
    assert code == 0
    assert progress_payload["data"]["state"] == "cancelled"
    assert progress_payload["data"]["kind"] == "browser"


def test_terminate_process_kills_after_wait_timeout() -> None:
    process = _FakeProcess(returncode=None, wait_timeout_once=True)

    browser_install._terminate_process(process)  # noqa: SLF001

    assert process.terminated == 1
    assert process.killed == 1
    assert process.wait_timeouts == [
        browser_install.CANCEL_WAIT_SECONDS,
        browser_install.CANCEL_WAIT_SECONDS,
    ]


def test_browser_download_busy_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = Path.cwd() / "state"
    state_dir.mkdir(exist_ok=True)
    lock = opencode_install.acquire_download_lock(state_dir)
    try:
        code, payload, _out = _run_ctl(capsys, "browser", "download")
    finally:
        lock.release()

    assert code == 1
    assert payload["error"]["code"] == "download_busy"
    assert payload["error"]["message"] == "another download is already running."


# ---------------------------------------------------------------------------
# Linux dependencies


def _linux(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    os_release: str | None = "ID=ubuntu\nID_LIKE=debian\n",
    tools: set[str] | None = None,
) -> Path:
    source = tmp_path / "os-release"
    if os_release is not None:
        source.write_text(os_release, encoding="utf-8")
    monkeypatch.setattr(browser_install, "OS_RELEASE_PATH", source)
    monkeypatch.setattr(browser_install.sys, "platform", "linux")
    tool_set = {"apt-get", "pkexec"} if tools is None else tools

    def fake_which(name: str) -> str | None:
        return f"/usr/bin/{name}" if name in tool_set else None

    monkeypatch.setattr(shutil, "which", fake_which)

    def fake_root_tool(path_text: str) -> Path | None:
        name = Path(path_text).name
        return Path(path_text) if name in tool_set else None

    monkeypatch.setattr(browser_install, "_root_owned_tool", fake_root_tool)
    return source


def test_deps_check_parses_missing_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _linux(tmp_path, monkeypatch)
    calls: list[list[str]] = []

    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        return subprocess.CompletedProcess(
            command,
            1,
            stdout=("Missing system dependencies (3):\n  libnss3\n  libatk1.0-0\n  libgbm1\n"),
            stderr="",
        )

    monkeypatch.setattr(browser_install.subprocess, "run", runner)

    code, payload, _out = _run_ctl(capsys, "browser", "deps-check")

    assert code == 0
    assert payload["command"] == "browser deps-check"
    data = payload["data"]
    assert data["supported"] is True
    assert data["packages"] == ["libatk1.0-0", "libgbm1", "libnss3"]
    assert "apt-get install -y" in data["manual_command"]
    assert "libnss3" in data["manual_command"]
    assert calls == [
        [sys.executable, "-I", "-m", "playwright", "install-deps", "--dry-run", "chromium"]
    ]


def test_deps_check_all_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _linux(tmp_path, monkeypatch)

    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            command, 0, stdout="All system dependencies are installed.\n", stderr=""
        )

    monkeypatch.setattr(browser_install.subprocess, "run", runner)

    code, payload, _out = _run_ctl(capsys, "browser", "deps-check")

    assert code == 0
    assert payload["data"] == {
        "supported": True,
        "packages": [],
        "manual_command": None,
    }


def test_deps_check_unsupported_distro_and_non_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _linux(tmp_path, monkeypatch, os_release="ID=fedora\n")

    code, payload, _out = _run_ctl(capsys, "browser", "deps-check")

    assert code == 0
    assert payload["data"]["supported"] is False
    assert payload["data"]["packages"] == []
    assert "playwright install-deps" in payload["data"]["manual_command"]

    monkeypatch.setattr(browser_install.sys, "platform", "darwin")
    code, payload, _out = _run_ctl(capsys, "browser", "deps-check")
    assert code == 0
    assert payload["data"] == {
        "supported": False,
        "packages": [],
        "manual_command": None,
    }


def test_deps_check_missing_apt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _linux(tmp_path, monkeypatch, tools=set())

    code, payload, _out = _run_ctl(capsys, "browser", "deps-check")

    assert code == 0
    assert payload["data"]["supported"] is False
    assert payload["data"]["packages"] == []
    assert "playwright install-deps" in payload["data"]["manual_command"]


def test_deps_check_parses_inst_lines() -> None:
    output = "Inst libnss3 (2:3.98-1 amd64)\nInst libgbm1 (1.21 amd64)\n"
    assert browser_install.parse_dependency_packages(output) == ["libgbm1", "libnss3"]


def test_deps_check_runner_error_is_typed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _linux(tmp_path, monkeypatch)

    def failing(command: list[str], **kwargs: Any) -> Any:
        raise OSError("no runner")

    monkeypatch.setattr(browser_install.subprocess, "run", failing)

    code, payload, _out = _run_ctl(capsys, "browser", "deps-check")

    assert code == 1
    assert payload["error"]["code"] == "browser_deps_failed"


def test_deps_install_success_uses_pkexec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _linux(tmp_path, monkeypatch)
    monkeypatch.setenv("FP_API_KEYS", "gateway-secret-0123456789")
    monkeypatch.setenv("GIGA_AUTH_KEY", "giga-secret-0123456789")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy-user:proxy-secret@proxy.example:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy-user:proxy-secret@proxy.example:8080")
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(command), dict(kwargs)))
        if "--dry-run" in command:
            return subprocess.CompletedProcess(
                command,
                1,
                stdout=("Missing system dependencies (3):\n  libnss3\n  libatk1.0-0\n  libgbm1\n"),
                stderr="",
            )
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(browser_install.subprocess, "run", runner)

    code, payload, _out = _run_ctl(capsys, "browser", "deps-install")

    assert code == 0
    assert payload["command"] == "browser deps-install"
    assert payload["data"] == {"installed": True, "supported": True}
    assert len(calls) == 2
    dry_command, dry_kwargs = calls[0]
    assert dry_command == [
        sys.executable,
        "-I",
        "-m",
        "playwright",
        "install-deps",
        "--dry-run",
        "chromium",
    ]
    assert "FP_API_KEYS" not in dry_kwargs["env"]
    command, kwargs = calls[1]
    assert command == [
        "/usr/bin/pkexec",
        "--",
        "/usr/bin/apt-get",
        "install",
        "-y",
        "--no-install-recommends",
        "libatk1.0-0",
        "libgbm1",
        "libnss3",
    ]
    assert sys.executable not in command
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert "shell" not in kwargs
    assert kwargs["timeout"] == browser_install.DEPS_INSTALL_TIMEOUT_SECONDS
    env = kwargs["env"]
    assert env["PATH"] == "/usr/sbin:/usr/bin:/sbin:/bin"
    assert env["DEBIAN_FRONTEND"] == "noninteractive"
    assert "FP_API_KEYS" not in env
    assert "GIGA_AUTH_KEY" not in env
    assert "HTTP_PROXY" not in env
    assert "HTTPS_PROXY" not in env
    assert "HOME" not in env


def test_deps_install_no_missing_packages_is_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _linux(tmp_path, monkeypatch)
    calls: list[list[str]] = []

    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        return subprocess.CompletedProcess(
            command, 0, stdout="All system dependencies are installed.\n", stderr=""
        )

    monkeypatch.setattr(browser_install.subprocess, "run", runner)

    code, payload, _out = _run_ctl(capsys, "browser", "deps-install")

    assert code == 0
    assert payload["data"] == {"installed": False, "supported": True}
    assert len(calls) == 1
    assert "--dry-run" in calls[0]


def test_deps_install_rejects_invalid_package_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _linux(tmp_path, monkeypatch)
    calls: list[list[str]] = []

    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        return subprocess.CompletedProcess(command, 1, stdout="", stderr="")

    monkeypatch.setattr(browser_install, "parse_dependency_packages", lambda output: ["bad;rm"])
    monkeypatch.setattr(browser_install.subprocess, "run", runner)

    code, payload, _out = _run_ctl(capsys, "browser", "deps-install")

    assert code == 1
    assert payload["error"]["code"] == "browser_deps_failed"
    assert len(calls) == 1


def test_deps_install_missing_os_release_is_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _linux(tmp_path, monkeypatch, os_release=None)
    monkeypatch.setattr(
        browser_install.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("missing os-release must not spawn"),
    )

    code, payload, _out = _run_ctl(capsys, "browser", "deps-install")
    assert code == 0
    assert payload["data"]["supported"] is False
    assert "playwright" in payload["data"]["manual_command"]

    code, payload, _out = _run_ctl(capsys, "browser", "deps-check")
    assert code == 0
    assert payload["data"]["supported"] is False
    assert payload["data"]["packages"] == []


def test_deps_install_permission_denied_is_typed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _linux(tmp_path, monkeypatch)

    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--dry-run" in command:
            return subprocess.CompletedProcess(
                command,
                1,
                stdout="Missing system dependencies (1):\n  libnss3\n",
                stderr="",
            )
        return subprocess.CompletedProcess(command, 126, stdout="", stderr="dismissed")

    monkeypatch.setattr(browser_install.subprocess, "run", runner)

    code, payload, _out = _run_ctl(capsys, "browser", "deps-install")

    assert code == 1
    assert payload["error"]["code"] == "browser_deps_failed"


def test_deps_install_missing_pkexec_returns_manual_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _linux(tmp_path, monkeypatch, tools={"apt-get"})
    calls: list[Any] = []
    monkeypatch.setattr(
        browser_install.subprocess, "run", lambda *args, **kwargs: calls.append(args)
    )

    code, payload, _out = _run_ctl(capsys, "browser", "deps-install")

    assert code == 0
    assert payload["data"]["supported"] is False
    assert "playwright install-deps" in payload["data"]["manual_command"]
    assert calls == []


def test_deps_install_other_distro_returns_manual_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _linux(tmp_path, monkeypatch, os_release="ID=fedora\n")

    code, payload, _out = _run_ctl(capsys, "browser", "deps-install")

    assert code == 0
    assert payload["data"]["supported"] is False
    assert "playwright install-deps" in payload["data"]["manual_command"]


def test_deps_install_non_linux_returns_manual_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(browser_install.sys, "platform", "win32")

    code, payload, _out = _run_ctl(capsys, "browser", "deps-install")

    assert code == 0
    assert payload["data"]["supported"] is False
    assert re.search(r"playwright", payload["data"]["manual_command"])


def test_parse_dependency_packages_rejects_unsafe_names() -> None:
    output = "Missing system dependencies (3):\n  libnss3\n  bad;rm -rf /\n  LibUpper\n"
    assert browser_install.parse_dependency_packages(output) == ["libnss3"]


class _StuckProcess:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.stdout = None
        self.terminated = 0
        self.killed = 0

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated += 1
        if self.returncode is None:
            self.returncode = -15

    def kill(self) -> None:
        self.killed += 1
        if self.returncode is None:
            self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is not None:
            return self.returncode
        raise subprocess.TimeoutExpired("playwright", timeout or 0)


def test_browser_download_timeout_terminates_and_reports_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(browser_install, "DOWNLOAD_TIMEOUT_SECONDS", 0.01)
    process = _StuckProcess()
    monkeypatch.setattr(browser_install.subprocess, "Popen", lambda *a, **k: process)

    code, payload, _out = _run_ctl(capsys, "browser", "download")

    assert code == 1
    assert payload["error"]["code"] == "browser_download_failed"
    assert "timed out" in payload["error"]["message"]
    assert process.terminated == 1
    _assert_download_lock_free(Path.cwd() / "state")
    code, progress_payload, _out = _run_ctl(capsys, "download", "status")
    assert progress_payload["data"]["state"] == "failed"


def test_browser_download_keyboard_interrupt_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = _StuckProcess()
    monkeypatch.setattr(browser_install.subprocess, "Popen", lambda *a, **k: process)
    monkeypatch.setattr(
        browser_install,
        "_poll_process",
        lambda proc: (_ for _ in ()).throw(KeyboardInterrupt()),
    )

    with pytest.raises(KeyboardInterrupt):
        browser_install.download_browser()

    assert process.killed == 1
    _assert_download_lock_free(Path.cwd() / "state")
    progress = json.loads((Path.cwd() / "state" / "download.json").read_text(encoding="utf-8"))
    assert progress["state"] == "cancelled"
    assert not (Path.cwd() / "state" / "download.cancel").exists()


def test_browser_download_uses_env_file_and_process_env_precedence(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _mock_available(monkeypatch, True)
    home = Path(os.environ["FP_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    (home / ".env").write_text("PLAYWRIGHT_BROWSERS_PATH=/from/envfile\n", encoding="utf-8")
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    calls: list[dict[str, Any]] = []

    def fake_popen(command: list[str], **kwargs: Any) -> _FakeProcess:
        calls.append(dict(kwargs))
        return _FakeProcess(returncode=0, lines=["Done.\n"])

    monkeypatch.setattr(browser_install.subprocess, "Popen", fake_popen)

    code, _payload, _out = _run_ctl(capsys, "browser", "download")
    assert code == 0
    assert calls[0]["env"]["PLAYWRIGHT_BROWSERS_PATH"] == "/from/envfile"

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "/from/process")
    code, _payload, _out = _run_ctl(capsys, "browser", "download")
    assert code == 0
    assert calls[1]["env"]["PLAYWRIGHT_BROWSERS_PATH"] == "/from/process"

    seen: list[dict[str, str]] = []

    def readiness(env: Any = None) -> dict[str, Any]:
        seen.append(dict(env or {}))
        return {"available": True, "channel": "chrome"}

    monkeypatch.setattr(browser_install.doctor, "browser_readiness", readiness)
    code, _payload, _out = _run_ctl(capsys, "browser", "status")
    assert code == 0
    assert seen[0]["PLAYWRIGHT_BROWSERS_PATH"] == "/from/process"


def test_browser_status_omits_playwright_path_when_unset(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[dict[str, str]] = []

    def readiness(env: Any = None) -> dict[str, Any]:
        seen.append(dict(env or {}))
        return {"available": False, "channel": None}

    monkeypatch.setattr(browser_install.doctor, "browser_readiness", readiness)
    code, _payload, _out = _run_ctl(capsys, "browser", "status")
    assert code == 0
    assert "PLAYWRIGHT_BROWSERS_PATH" not in seen[0]


def test_progress_throttle_limits_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter([10.0, 10.05, 10.19, 10.20])
    monkeypatch.setattr(browser_install.time, "monotonic", lambda: next(clock))
    throttle = browser_install._ProgressThrottle()  # noqa: SLF001

    assert [throttle.should_write() for _ in range(4)] == [True, False, False, True]


def test_terminate_process_tree_posix_and_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeTreeProcess:
        pid = 43210
        returncode: int | None = None

        def terminate(self) -> None:
            self.returncode = -15

        def kill(self) -> None:
            self.returncode = -9

        def wait(self, timeout: float | None = None) -> int:
            if self.returncode is not None:
                return self.returncode
            raise subprocess.TimeoutExpired("child", timeout or 0)

    posix_calls: list[tuple[int, bool]] = []
    monkeypatch.setattr(
        browser_install,
        "_signal_posix_group",
        lambda pid, *, force: posix_calls.append((pid, force)),
    )
    posix_process = FakeTreeProcess()
    browser_install._terminate_process(posix_process, windows=False)  # noqa: SLF001
    assert posix_calls[0] == (43210, False)

    taskkill_pids: list[int] = []
    monkeypatch.setattr(
        browser_install,
        "_taskkill_tree",
        lambda pid: taskkill_pids.append(pid) or True,
    )
    win_process = FakeTreeProcess()
    browser_install._terminate_process(win_process, windows=True)  # noqa: SLF001
    assert taskkill_pids == [43210]


def test_taskkill_uses_absolute_system_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "fake-windows"
    system32 = root / "System32"
    system32.mkdir(parents=True)
    executable = system32 / "taskkill.exe"
    executable.write_text("fake", encoding="utf-8")
    malicious = tmp_path / "malicious"
    malicious.mkdir()
    (malicious / "taskkill.exe").write_text("evil", encoding="utf-8")
    monkeypatch.setenv("SystemRoot", str(root))
    monkeypatch.setenv("PATH", str(malicious) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.chdir(malicious)
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append((list(command), dict(kwargs)))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(browser_install.subprocess, "run", fake_run)

    assert browser_install._taskkill_tree(4321) is True  # noqa: SLF001
    assert len(calls) == 1
    command, kwargs = calls[0]
    assert command == [str(executable), "/T", "/F", "/PID", "4321"]
    assert command[0] != str(malicious / "taskkill.exe")
    assert kwargs["cwd"] == str(executable.parent)
    assert kwargs["env"] == {"SystemRoot": str(root)}
    assert kwargs["creationflags"] == int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert kwargs["stdin"] == subprocess.DEVNULL


def test_taskkill_missing_binary_falls_back_to_process_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "missing-windows"
    root.mkdir()
    monkeypatch.setenv("SystemRoot", str(root))
    monkeypatch.setattr(
        browser_install.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("missing taskkill must not spawn"),
    )

    class FakeProcess:
        pid = 4321

        def __init__(self) -> None:
            self.returncode: int | None = None
            self.killed = 0
            self.terminated = 0

        def kill(self) -> None:
            self.killed += 1
            self.returncode = -9

        def terminate(self) -> None:
            self.terminated += 1
            self.returncode = -15

        def wait(self, timeout: float | None = None) -> int:
            if self.returncode is None:
                raise subprocess.TimeoutExpired("child", timeout or 0)
            return self.returncode

    process = FakeProcess()
    browser_install._terminate_process(process, windows=True)  # noqa: SLF001

    assert process.killed == 1
    assert process.terminated == 0


def test_pump_output_bounds_line_length_and_queue() -> None:
    lines: queue.Queue[str] = queue.Queue(maxsize=1)
    done = threading.Event()
    browser_install._pump_output(  # noqa: SLF001
        io.StringIO("x" * (browser_install.MAX_OUTPUT_LINE_CHARS + 500)),
        lines,
        done,
    )
    assert done.is_set()
    assert lines.qsize() == 1
    item = lines.get_nowait()
    assert len(item) <= browser_install.MAX_OUTPUT_LINE_CHARS


def test_pump_output_decodes_incremental_utf8_chunks() -> None:
    text = "a" * 4095 + "■\n" + "x" * (browser_install.MAX_OUTPUT_LINE_CHARS + 25)
    lines: queue.Queue[str] = queue.Queue()
    done = threading.Event()

    browser_install._pump_output(  # noqa: SLF001
        io.BytesIO(text.encode("utf-8")),
        lines,
        done,
    )

    assert done.is_set()
    first = lines.get_nowait()
    assert first == "a" * 4095 + "■"
    second = lines.get_nowait()
    assert len(second) == browser_install.MAX_OUTPUT_LINE_CHARS
    third = lines.get_nowait()
    assert len(third) == 25


def _process_alive(pid: int) -> bool:
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ulong),
        ]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(0x1000, 0, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if not Path("/proc").is_dir():
        return True
    try:
        stat_line = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return False
    except OSError:
        return True
    closing = stat_line.rfind(")")
    return not (
        closing >= 0 and len(stat_line) > closing + 2 and stat_line[closing + 2] in {"Z", "X"}
    )


def _wait_process_dead(pid: int, *, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while _process_alive(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)
    return True


def test_browser_download_reports_progress_before_child_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = "import time\nprint('50% of 100.0 MiB', flush=True)\ntime.sleep(1.5)\n"
    monkeypatch.setattr(
        browser_install,
        "_playwright_install_command",
        lambda: [sys.executable, "-I", "-c", script],
    )
    monkeypatch.setattr(browser_install.subprocess, "Popen", _REAL_POPEN)
    results: list[tuple[dict[str, Any], list[str]]] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            results.append(
                browser_install.download_browser(
                    status_func=lambda: {"available": True, "channel": "bundled"}
                )
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    progress_path = Path(os.environ["FP_STATE_DIR"]) / "download.json"
    expected = round(round(100.0 * 1024 * 1024) * 0.5)
    observed_while_running = False
    deadline = time.monotonic() + 8.0
    try:
        while time.monotonic() < deadline:
            try:
                data = json.loads(progress_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            if data.get("state") == "downloading" and data.get("downloaded_bytes") == expected:
                observed_while_running = thread.is_alive()
                break
            if not thread.is_alive():
                break
            time.sleep(0.02)
    finally:
        thread.join(timeout=10.0)

    assert not thread.is_alive()
    assert not errors
    assert observed_while_running
    assert results and results[0][0]["installed"] is True


def test_browser_download_nonzero_wrapper_cleans_child_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "spawn_child.py"
    child_pid_file = tmp_path / "child.pid"
    parent.write_text(
        "import pathlib, subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-I', '-c', "
        "'import time; time.sleep(30)'])\n"
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid), encoding='utf-8')\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        browser_install,
        "_playwright_install_command",
        lambda: [sys.executable, "-I", str(parent), str(child_pid_file)],
    )
    monkeypatch.setattr(browser_install.subprocess, "Popen", _REAL_POPEN)

    with pytest.raises(opencode_install.OpenCodeInstallError) as excinfo:
        browser_install.download_browser()

    assert excinfo.value.code == "browser_download_failed"
    child_pid = int(child_pid_file.read_text(encoding="utf-8"))
    assert _wait_process_dead(child_pid)


@pytest.mark.skipif(os.name != "posix", reason="POSIX SIGTERM session cleanup")
def test_browser_download_sigterm_kills_detached_session(tmp_path: Path) -> None:
    grandchild_pid_file = tmp_path / "grandchild.pid"
    harness = tmp_path / "harness.py"
    harness.write_text(
        """
import pathlib
import signal
import subprocess
import sys

from freeproxy import browser_install
from freeproxy.contract import cli

pid_file = pathlib.Path(sys.argv[1])
real_popen = subprocess.Popen


def fake_popen(command, **kwargs):
    script = (
        "import pathlib, signal, subprocess, sys\\n"
        "import time\\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n"
        "child = subprocess.Popen([sys.executable, '-I', '-c', "
        "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\\n"
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid), encoding='utf-8')\\n"
        "time.sleep(60)\\n"
    )
    return real_popen([sys.executable, '-I', '-c', script, str(pid_file)], **kwargs)


browser_install.subprocess.Popen = fake_popen
raise SystemExit(cli.main(['browser', 'download']))
""",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["FP_HOME"] = str(tmp_path / "home")
    env["FP_STATE_DIR"] = str(tmp_path / "state")
    child = _REAL_POPEN(
        [sys.executable, str(harness), str(grandchild_pid_file)],
        cwd=str(tmp_path),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    grandchild_pid: int | None = None
    try:
        deadline = time.monotonic() + 10.0
        while not grandchild_pid_file.is_file():
            if child.poll() is not None:
                out, err = child.communicate()
                pytest.fail(f"harness exited early ({child.returncode}): {out!r} {err!r}")
            if time.monotonic() >= deadline:
                pytest.fail("harness did not start the detached grandchild")
            time.sleep(0.05)
        grandchild_pid = int(grandchild_pid_file.read_text(encoding="utf-8"))
        time.sleep(0.2)
        started = time.monotonic()
        child.send_signal(signal.SIGTERM)
        out, err = child.communicate(timeout=10.0)
        elapsed = time.monotonic() - started
        assert child.returncode == 130, (out, err)
        payload = json.loads(out.decode("utf-8"))
        assert payload["error"]["code"] == "interrupted"
        assert elapsed < 1.5, f"SIGTERM cleanup took {elapsed:.2f}s"
        assert _wait_process_dead(grandchild_pid, timeout=2.0)
        progress = json.loads((tmp_path / "state" / "download.json").read_text(encoding="utf-8"))
        assert progress["state"] == "cancelled"
        assert not (tmp_path / "state" / "download.cancel").exists()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5.0)
        if grandchild_pid is not None and _process_alive(grandchild_pid):
            with contextlib.suppress(OSError):
                os.kill(grandchild_pid, signal.SIGKILL)
