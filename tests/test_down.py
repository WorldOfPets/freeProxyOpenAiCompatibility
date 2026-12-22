from __future__ import annotations

import json
import os
import signal
from pathlib import Path
from types import SimpleNamespace

import pytest

from freeproxy import down, state

from ._platform import requires_posix

PID = 900001
OTHER_PID = 900002
GATEWAY_CMDLINE = b"/usr/bin/python3\0-m\0freeproxy\0"
UVICORN_CMDLINE = b"/usr/bin/python3\0-m\0uvicorn\0freeproxy.main:app\0"
FOREIGN_CMDLINE = b"/usr/bin/python3\0-m\0http.server\0"
MISLEADING_CMDLINE = b"/usr/bin/python3\0-m\0http.server\0--directory\0/tmp/freeproxy\0"


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "state"
    monkeypatch.setattr(down, "pid_path", lambda: directory / "gateway.pid")
    return directory


def _write_pid(directory: Path, value: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "gateway.pid"
    path.write_text(value, encoding="utf-8")
    return path


def _fake_proc(tmp_path: Path, pid: int, cmdline: bytes) -> Path:
    root = tmp_path / "proc"
    entry = root / str(pid)
    entry.mkdir(parents=True)
    (entry / "cmdline").write_bytes(cmdline)
    return root


def _live_gateway(
    monkeypatch: pytest.MonkeyPatch,
    proc_root: Path,
    *,
    pid: int = PID,
    die_on: tuple[int, ...] = (signal.SIGTERM,),
) -> list[tuple[int, int]]:
    """Patch liveness/signal helpers: no real process is ever signalled."""
    alive = {pid}
    recorded: list[tuple[int, int]] = []

    def fake_alive(value: int) -> bool:
        return value in alive

    def fake_signal(value: int, sig: int) -> None:
        recorded.append((value, sig))
        if sig in die_on:
            alive.discard(value)

    monkeypatch.setattr(state, "pid_alive", fake_alive)
    monkeypatch.setattr(down, "_send_signal", fake_signal)
    monkeypatch.setattr(down, "PROC_ROOT", proc_root)
    return recorded


def _no_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(pid: int, sig: int) -> None:
        raise AssertionError(f"unexpected signal {sig} to PID {pid}")

    monkeypatch.setattr(down, "_send_signal", fail)


# ---------------------------------------------------------------------------
# Shared state


def test_state_paths_respect_xdg_state_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    base = tmp_path / "xdg" / "freeproxy"
    assert state.state_dir() == base
    assert state.log_path() == base / "gateway.log"
    assert state.pid_path() == base / "gateway.pid"


def test_remove_pid_file_requires_matching_pid(tmp_path: Path) -> None:
    path = tmp_path / "gateway.pid"
    path.write_text("123\n", encoding="utf-8")

    assert state.remove_pid_file(path, 456) is False
    assert path.read_text(encoding="utf-8") == "123\n"
    assert state.remove_pid_file(path, 123) is True
    assert not path.exists()


def test_remove_pid_file_missing_file_returns_false(tmp_path: Path) -> None:
    assert state.remove_pid_file(tmp_path / "gone.pid", 123) is False


# ---------------------------------------------------------------------------
# Not running / stale


def test_missing_pid_reports_not_running(
    isolated_state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = down.main([])

    assert code == 0
    output = capsys.readouterr().out.lower()
    assert "not running" in output
    assert not isolated_state.exists()


def test_stale_pid_file_is_removed(
    isolated_state: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pid_file = _write_pid(isolated_state, "999999\n")
    monkeypatch.setattr(state, "pid_alive", lambda pid: False)
    _no_signal(monkeypatch)

    code = down.main([])

    assert code == 0
    assert not pid_file.exists()
    output = capsys.readouterr().out.lower()
    assert "stale" in output
    assert "not running" in output


def test_invalid_pid_file_is_treated_as_stale(
    isolated_state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = _write_pid(isolated_state, "not-a-pid\n")
    _no_signal(monkeypatch)

    assert down.main([]) == 0
    assert not pid_file.exists()


@pytest.mark.parametrize("value", [str(2**40), str(2**100)])
def test_huge_pid_file_is_treated_as_stale_without_traceback(
    isolated_state: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str,
) -> None:
    pid_file = _write_pid(isolated_state, value + "\n")
    _no_signal(monkeypatch)

    assert down.main([]) == 0
    assert not pid_file.exists()
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "Traceback" not in captured.out


def test_dry_run_keeps_stale_pid_file(
    isolated_state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pid_file = _write_pid(isolated_state, "999999\n")
    monkeypatch.setattr(state, "pid_alive", lambda pid: False)

    code = down.main(["--dry-run"])

    assert code == 0
    assert pid_file.exists()
    assert "Would remove stale" in capsys.readouterr().out


def test_dry_run_does_not_create_or_open_gateway_lock(
    isolated_state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    isolated_state.mkdir()

    def fail_lock(**kwargs: object) -> None:
        raise AssertionError("dry-run must not acquire the gateway lock")

    monkeypatch.setattr(state, "gateway_lock", fail_lock)

    code = down.main(["--dry-run"])

    assert code == 0
    assert not (isolated_state / "gateway.lock").exists()


# ---------------------------------------------------------------------------
# Live gateway


@pytest.mark.parametrize("cmdline", [GATEWAY_CMDLINE, UVICORN_CMDLINE])
def test_live_gateway_is_terminated_and_pid_file_removed(
    tmp_path: Path,
    isolated_state: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cmdline: bytes,
) -> None:
    pid_file = _write_pid(isolated_state, f"{PID}\n")
    proc_root = _fake_proc(tmp_path, PID, cmdline)
    recorded = _live_gateway(monkeypatch, proc_root)

    code = down.main([])

    assert code == 0
    assert recorded == [(PID, signal.SIGTERM)]
    assert not pid_file.exists()
    assert f"Stopped gateway PID {PID} ({down._TERM_LABEL})" in capsys.readouterr().out


def test_foreign_process_is_refused_without_signal(
    tmp_path: Path,
    isolated_state: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pid_file = _write_pid(isolated_state, f"{PID}\n")
    proc_root = _fake_proc(tmp_path, PID, FOREIGN_CMDLINE)
    monkeypatch.setattr(state, "pid_alive", lambda pid: True)
    monkeypatch.setattr(down, "PROC_ROOT", proc_root)
    _no_signal(monkeypatch)

    code = down.main([])

    assert code == 1
    assert pid_file.exists()
    assert pid_file.read_text(encoding="utf-8") == f"{PID}\n"
    error = capsys.readouterr().err
    assert "refusing" in error
    assert "console-script" in error


def test_process_with_freeproxy_in_an_unrelated_argument_is_not_a_gateway(
    tmp_path: Path,
    isolated_state: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_pid(isolated_state, f"{PID}\n")
    proc_root = _fake_proc(tmp_path, PID, MISLEADING_CMDLINE)
    monkeypatch.setattr(state, "pid_alive", lambda pid: True)
    monkeypatch.setattr(down, "PROC_ROOT", proc_root)
    _no_signal(monkeypatch)

    assert down.main([]) == 1


def test_module_name_after_python_code_is_not_a_gateway() -> None:
    assert not down._looks_like_gateway(
        ["/usr/bin/python3", "-c", "print('not a gateway')", "-m", "freeproxy"]
    )


@pytest.mark.parametrize(
    "argv",
    [
        ["/venv/bin/python", "/venv/bin/freeproxy"],
        [r"C:\venv\Scripts\freeproxy.exe"],
        [r"C:\venv\Scripts\python.exe", r"C:\venv\Scripts\freeproxy.exe"],
    ],
)
def test_console_script_command_lines_are_gateways(argv: list[str]) -> None:
    assert down._looks_like_gateway(argv)


def test_unrelated_console_script_is_not_a_gateway() -> None:
    assert not down._looks_like_gateway(["/venv/bin/python", "/tmp/freeproxy-helper"])


def test_windows_listener_parser_ignores_localized_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    completed = type(
        "Completed",
        (),
        {
            "stdout": (
                "  TCP 127.0.0.1:8080 192.0.2.1:443 ESTABLISHED 111\n"
                "  TCP 0.0.0.0:8080 0.0.0.0:0 ABHÖREN 222\n"
                "  TCP [::]:8080 [::]:0 ÉCOUTE 333\n"
            )
        },
    )()
    monkeypatch.setattr(down.subprocess, "run", lambda *_args, **_kwargs: completed)

    assert down._listener_pid_windows(8080) == 222


def test_windows_stop_uses_distinct_graceful_and_force_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    returncodes = iter((1, 0))

    def run(command: list[str], **_kwargs: object):
        calls.append(command)
        return type("Completed", (), {"returncode": next(returncodes)})()

    waits = iter((False, True))
    monkeypatch.setattr(down.sys, "platform", "win32")
    monkeypatch.setattr(down, "_exited", lambda _pid: False)
    monkeypatch.setattr(down, "_is_gateway_process", lambda _pid: True)
    monkeypatch.setattr(down, "_wait_for_exit", lambda _pid, _timeout: next(waits))
    monkeypatch.setattr(down.subprocess, "run", run)

    assert down._stop(PID) == (True, down._KILL_LABEL)
    assert calls == [
        ["taskkill", "/PID", str(PID)],
        ["taskkill", "/PID", str(PID), "/F"],
    ]


def test_windows_force_stop_failure_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(down.sys, "platform", "win32")
    monkeypatch.setattr(down, "_exited", lambda _pid: False)
    monkeypatch.setattr(
        down.subprocess,
        "run",
        lambda *_args, **_kwargs: type("Completed", (), {"returncode": 1})(),
    )

    with pytest.raises(down.DownError, match="cannot force-stop"):
        down._send_signal(PID, down._KILL_SIGNAL)


def test_windows_stop_ignores_a_process_that_already_exited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(down.sys, "platform", "win32")
    monkeypatch.setattr(down, "_exited", lambda _pid: True)
    monkeypatch.setattr(
        down.subprocess,
        "run",
        lambda *_args, **_kwargs: type("Completed", (), {"returncode": 1})(),
    )

    down._send_signal(PID, down._TERM_SIGNAL)


def test_unverifiable_process_is_refused(
    tmp_path: Path,
    isolated_state: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pid_file = _write_pid(isolated_state, f"{PID}\n")
    monkeypatch.setattr(state, "pid_alive", lambda pid: True)
    monkeypatch.setattr(down, "PROC_ROOT", tmp_path / "empty-proc")
    monkeypatch.setattr(
        down.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(stdout="", stderr="", returncode=1),
    )
    _no_signal(monkeypatch)

    code = down.main([])

    assert code == 1
    assert pid_file.exists()
    assert "refusing" in capsys.readouterr().err


@requires_posix
def test_sigkill_is_used_when_sigterm_is_ignored(
    tmp_path: Path,
    isolated_state: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pid_file = _write_pid(isolated_state, f"{PID}\n")
    proc_root = _fake_proc(tmp_path, PID, GATEWAY_CMDLINE)
    recorded = _live_gateway(monkeypatch, proc_root, die_on=(signal.SIGKILL,))
    monkeypatch.setattr(down, "TERM_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(down, "KILL_TIMEOUT_SECONDS", 0.0)

    code = down.main([])

    assert code == 0
    assert recorded == [(PID, signal.SIGTERM), (PID, signal.SIGKILL)]
    assert not pid_file.exists()
    assert "SIGKILL" in capsys.readouterr().out


@requires_posix
def test_reused_pid_is_not_sigkilled_and_pid_file_is_kept(
    tmp_path: Path,
    isolated_state: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pid_file = _write_pid(isolated_state, f"{PID}\n")
    proc_root = _fake_proc(tmp_path, PID, GATEWAY_CMDLINE)
    recorded = _live_gateway(monkeypatch, proc_root, die_on=())
    checks = iter((True, False))
    monkeypatch.setattr(down, "_is_gateway_process", lambda _pid: next(checks))
    monkeypatch.setattr(down, "TERM_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(down, "KILL_TIMEOUT_SECONDS", 0.0)

    code = down.main([])

    assert code == 1
    assert recorded == [(PID, signal.SIGTERM)]
    assert pid_file.exists()
    assert "refusing to force-stop" in capsys.readouterr().err


def test_pid_file_is_kept_when_content_changed(
    tmp_path: Path, isolated_state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = _write_pid(isolated_state, f"{PID}\n")
    proc_root = _fake_proc(tmp_path, PID, GATEWAY_CMDLINE)
    monkeypatch.setattr(state, "pid_alive", lambda pid: True)
    monkeypatch.setattr(down, "PROC_ROOT", proc_root)
    _no_signal(monkeypatch)

    def stop(pid: int) -> tuple[bool, str]:
        # Another run rewrites the PID file while we are stopping the old PID.
        pid_file.write_text(f"{OTHER_PID}\n", encoding="utf-8")
        return True, "SIGTERM"

    monkeypatch.setattr(down, "_stop", stop)

    code = down.main([])

    assert code == 0
    assert pid_file.read_text(encoding="utf-8") == f"{OTHER_PID}\n"


def test_dry_run_sends_no_signal(
    tmp_path: Path,
    isolated_state: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pid_file = _write_pid(isolated_state, f"{PID}\n")
    proc_root = _fake_proc(tmp_path, PID, GATEWAY_CMDLINE)
    monkeypatch.setattr(state, "pid_alive", lambda pid: True)
    monkeypatch.setattr(down, "PROC_ROOT", proc_root)
    _no_signal(monkeypatch)

    code = down.main(["--dry-run"])

    assert code == 0
    assert pid_file.exists()
    output = capsys.readouterr().out
    assert f"Would stop gateway PID {PID}" in output


# ---------------------------------------------------------------------------
# --force port fallback


def _health_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        down,
        "_health_payload",
        lambda origin: {"status": "ok", "service": "FreeProxyAPI", "providers": 0},
    )


def test_force_uses_listener_pid_when_pid_file_is_missing(
    tmp_path: Path, isolated_state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc_root = _fake_proc(tmp_path, PID, GATEWAY_CMDLINE)
    recorded = _live_gateway(monkeypatch, proc_root)
    _health_ok(monkeypatch)
    monkeypatch.setattr(down, "_listener_pid", lambda port: PID)

    code = down.main(["--force"])

    assert code == 0
    assert recorded == [(PID, signal.SIGTERM)]
    assert not (isolated_state / "gateway.pid").exists()


def test_force_does_not_signal_foreign_listener(
    tmp_path: Path, isolated_state: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    proc_root = _fake_proc(tmp_path, PID, FOREIGN_CMDLINE)
    monkeypatch.setattr(state, "pid_alive", lambda pid: True)
    monkeypatch.setattr(down, "PROC_ROOT", proc_root)
    _health_ok(monkeypatch)
    monkeypatch.setattr(down, "_listener_pid", lambda port: PID)
    _no_signal(monkeypatch)

    code = down.main(["--force"])

    assert code == 1
    assert "refusing" in capsys.readouterr().err


def test_force_without_listener_pid_prints_manual_hint(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _health_ok(monkeypatch)
    monkeypatch.setattr(down, "_listener_pid", lambda port: None)

    code = down.main(["--force"])

    assert code == 1
    error = capsys.readouterr().err
    assert "could not be determined" in error
    if os.name == "nt":
        assert "netstat" in error
        assert "taskkill" in error
    else:
        assert "lsof" in error


def test_force_without_health_reports_not_running(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(down, "_health_payload", lambda origin: None)
    monkeypatch.setattr(down, "_listener_pid", lambda port: pytest.fail("must not scan"))

    code = down.main(["--force"])

    assert code == 0
    assert "not running" in capsys.readouterr().out.lower()


def test_force_ignores_non_freeproxy_health_payload(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        down,
        "_health_payload",
        lambda origin: {"status": "ok", "service": "something-else"},
    )
    monkeypatch.setattr(down, "_listener_pid", lambda port: pytest.fail("must not scan"))

    assert down.main(["--force"]) == 0
    assert "not running" in capsys.readouterr().out.lower()


def test_configured_target_reads_lowercase_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text("fp_host=localhost\nfp_port=19090\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert down._configured_target() == ("localhost", 19090)


def test_configured_target_process_env_overrides_lowercase_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text("fp_host=localhost\nfp_port=19090\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FP_PORT", "19091")

    assert down._configured_target() == ("localhost", 19091)


def test_configured_target_lowercase_invalid_port_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text("fp_port=not-a-port\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert down._configured_target() == (down.DEFAULT_HOST, down.DEFAULT_PORT)


# ---------------------------------------------------------------------------
# /proc listener discovery and signal errors


def _proc_net_line(port: int, inode: str, *, state: str = "0A", local: str = "0100007F") -> str:
    return (
        f"   0: {local}:{port:04X} 00000000:0000 {state} "
        "00000000:00000000 00:00000000 00000000  1000        0 "
        f"{inode} 1 0 100 0 0\n"
    )


def _fake_proc_net(root: Path, lines: list[str]) -> None:
    net = root / "net"
    net.mkdir(parents=True, exist_ok=True)
    header = (
        "  sl  local_address rem_address   st tx_queue rx_queue "
        "tr tm->when retrnsmt   uid  timeout inode\n"
    )
    (net / "tcp").write_text(header + "".join(lines), encoding="utf-8")


def _fake_fd(root: Path, pid: int, name: str, target: str) -> None:
    fd_dir = root / str(pid) / "fd"
    fd_dir.mkdir(parents=True, exist_ok=True)
    os.symlink(target, fd_dir / name)


def test_listener_inodes_keeps_only_listening_entries_for_port(tmp_path: Path) -> None:
    root = tmp_path / "proc"
    _fake_proc_net(
        root,
        [
            _proc_net_line(8080, "111"),
            _proc_net_line(8080, "222", state="01"),
            _proc_net_line(8081, "333"),
            _proc_net_line(8080, "444", local="00000000"),
        ],
    )

    assert down._listener_inodes(8080, root) == {"111", "444"}


@requires_posix
def test_listener_pid_finds_socket_owner(tmp_path: Path) -> None:
    root = tmp_path / "proc"
    _fake_proc_net(
        root,
        [_proc_net_line(8080, "555"), _proc_net_line(8080, "666", state="01")],
    )
    _fake_fd(root, PID, "4", "socket:[555]")
    _fake_fd(root, OTHER_PID, "5", "socket:[666]")

    assert down._listener_pid(8080, root) == PID


@requires_posix
def test_listener_pid_returns_none_without_match(tmp_path: Path) -> None:
    root = tmp_path / "proc"

    assert down._listener_pid(8080, root) is None

    _fake_proc_net(root, [_proc_net_line(8080, "777")])
    _fake_fd(root, PID, "4", "socket:[888]")

    assert down._listener_pid(8080, root) is None


@requires_posix
def test_send_signal_reports_permission_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def deny(_pid: int, _sig: int) -> None:
        raise PermissionError

    monkeypatch.setattr(down.os, "kill", deny)

    with pytest.raises(down.DownError) as info:
        down._send_signal(PID, signal.SIGTERM)

    assert "not permitted" in info.value.message
    assert "owns" in (info.value.hint or "")


@requires_posix
def test_send_signal_ignores_vanished_process(monkeypatch: pytest.MonkeyPatch) -> None:
    def gone(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(down.os, "kill", gone)

    down._send_signal(PID, signal.SIGTERM)


# ---------------------------------------------------------------------------
# macOS / non-/proc fallback


def _darwin_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(down.sys, "platform", "darwin")
    monkeypatch.setattr(down, "PROC_ROOT", tmp_path / "missing-proc")


def _ps_fake_run(command_text: str, executable: str):
    def fake_run(command: list[str], **kwargs: object) -> SimpleNamespace:
        assert command[0] == "ps"
        assert "-ww" in command and str(PID) in command
        field = command[command.index("-o") + 1]
        if field == "comm=":
            return SimpleNamespace(stdout=executable + "\n", stderr="", returncode=0)
        if field == "command=":
            return SimpleNamespace(stdout=command_text + "\n", stderr="", returncode=0)
        raise AssertionError(f"unexpected ps field {field}")

    return fake_run


@pytest.mark.parametrize(
    ("ps_output", "ps_comm"),
    [
        ("/usr/bin/python3 -m freeproxy", "/usr/bin/python3"),
        (
            "/path/My Project/.venv/bin/python -m freeproxy",
            "/path/My Project/.venv/bin/python",
        ),
        (
            "/path/My Project/.venv/bin/python3.12 -m freeproxy.__main__",
            "/path/My Project/.venv/bin/python3.12",
        ),
        (
            "My Project/.venv/bin/python -m freeproxy",
            "My Project/.venv/bin/python",
        ),
        ("/path/My Project/bin/freeproxy", "/path/My Project/bin/freeproxy"),
        (
            "My Project/bin/freeproxy --port 8080",
            "My Project/bin/freeproxy",
        ),
    ],
)
def test_darwin_ps_cmdline_stops_gateway(
    tmp_path: Path,
    isolated_state: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    ps_output: str,
    ps_comm: str,
) -> None:
    pid_file = _write_pid(isolated_state, f"{PID}\n")
    alive = {PID}
    recorded: list[tuple[int, int]] = []

    def fake_alive(value: int) -> bool:
        return value in alive

    def fake_signal(value: int, sig: int) -> None:
        recorded.append((value, sig))
        alive.discard(value)

    commands: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> SimpleNamespace:
        commands.append(command)
        assert command[0] == "ps"
        assert "-ww" in command and str(PID) in command
        field = command[command.index("-o") + 1]
        stdout = ps_comm if field == "comm=" else ps_output
        return SimpleNamespace(stdout=stdout + "\n", stderr="", returncode=0)

    _darwin_fallback(monkeypatch, tmp_path)
    monkeypatch.setattr(state, "pid_alive", fake_alive)
    monkeypatch.setattr(down, "_send_signal", fake_signal)
    monkeypatch.setattr(down.subprocess, "run", fake_run)

    code = down.main([])

    assert code == 0
    assert recorded == [(PID, signal.SIGTERM)]
    assert commands
    assert {command[command.index("-o") + 1] for command in commands} == {
        "comm=",
        "command=",
    }
    assert not pid_file.exists()
    assert f"Stopped gateway PID {PID}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("command_text", "executable"),
    [
        ("python /tmp/evil.py -m freeproxy", "/usr/bin/python3"),
        ("/usr/bin/python3 /tmp/evil.py -m freeproxy", "/usr/bin/python3"),
        ("/path/My Project/bin/freeproxy-helper", "/path/My Project/bin/freeproxy-helper"),
        ("cat freeproxy", "/bin/cat"),
        ("/bin/cat freeproxy", "/bin/cat"),
        ("/bin/cat /path/freeproxy", "/bin/cat"),
        ("cat /path/My Project/bin/freeproxy", "/bin/cat"),
        ("cat src/freeproxy", "/bin/cat"),
        ("git status -- src/freeproxy", "/usr/bin/git"),
        ("tail -f logs/freeproxy", "/usr/bin/tail"),
        ("python script.py logs/freeproxy", "/usr/bin/python3"),
        ("/usr/bin/python3 -m freeproxy-helper", "/usr/bin/python3"),
        ("/usr/bin/python3 -m http.server --directory /tmp/freeproxy", "/usr/bin/python3"),
        ("python -c print('not a gateway') -m freeproxy", "/usr/bin/python3"),
    ],
)
def test_darwin_ps_misleading_commands_are_refused(
    tmp_path: Path,
    isolated_state: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command_text: str,
    executable: str,
) -> None:
    pid_file = _write_pid(isolated_state, f"{PID}\n")
    _darwin_fallback(monkeypatch, tmp_path)
    monkeypatch.setattr(state, "pid_alive", lambda value: True)
    monkeypatch.setattr(down.subprocess, "run", _ps_fake_run(command_text, executable))
    _no_signal(monkeypatch)

    code = down.main([])

    assert code == 1
    assert pid_file.exists()
    assert "refusing" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("command_text", "executable"),
    [
        (
            "/path/My Project/.venv/bin/python -m freeproxy",
            "/path/My Project/.venv/bin/python",
        ),
        (
            "/path/My Project/.venv/bin/python3.12 -m freeproxy.__main__",
            "/path/My Project/.venv/bin/python3.12",
        ),
        ("My Project/.venv/bin/python -m freeproxy", "My Project/.venv/bin/python"),
        (
            "My Project/.venv/bin/python3.12 -m freeproxy.__main__",
            "My Project/.venv/bin/python3.12",
        ),
        ("/path/My Project/bin/freeproxy", "/path/My Project/bin/freeproxy"),
        (
            "/path/My Project/bin/freeproxy --port 8080",
            "/path/My Project/bin/freeproxy",
        ),
        ("My Project/bin/freeproxy", "My Project/bin/freeproxy"),
        ("My Project/bin/freeproxy --port 8080", "My Project/bin/freeproxy"),
        ("freeproxy", "freeproxy"),
        ("/venv/bin/freeproxy", "/venv/bin/freeproxy.exe"),
        ("/usr/bin/python3 -m freeproxy", "/usr/bin/python3"),
        ("python3.12 -m freeproxy.__main__", "/usr/bin/python3.12"),
        (
            "/path/My Project/.venv/bin/python /path/My Project/bin/freeproxy",
            "/path/My Project/.venv/bin/python",
        ),
        ("python ./My Project/bin/freeproxy", "/usr/bin/python3"),
        ("python venv/bin/freeproxy", "/usr/bin/python3"),
        ("/usr/bin/python3 -m uvicorn freeproxy.main:app", "/usr/bin/python3"),
        (
            "/path/My Project/.venv/bin/python -m uvicorn freeproxy.main:app",
            "/path/My Project/.venv/bin/python",
        ),
    ],
)
def test_gateway_command_text_accepts_spaces_and_markers(
    command_text: str, executable: str
) -> None:
    assert down._looks_like_gateway_command(command_text, executable)


@pytest.mark.parametrize(
    ("command_text", "executable"),
    [
        ("python /tmp/evil.py -m freeproxy", "/usr/bin/python3"),
        ("/usr/bin/python3 /tmp/evil.py -m freeproxy", "/usr/bin/python3"),
        ("/path/My Project/bin/freeproxy-helper", "/path/My Project/bin/freeproxy-helper"),
        ("/path/freeproxy-helper", "/path/freeproxy-helper"),
        ("cat freeproxy", "/bin/cat"),
        ("/bin/cat freeproxy", "/bin/cat"),
        ("/bin/cat /path/freeproxy", "/bin/cat"),
        ("cat /path/My Project/bin/freeproxy", "/bin/cat"),
        ("cat ./My Project/bin/freeproxy", "/bin/cat"),
        ("cat ../My Project/bin/freeproxy", "/bin/cat"),
        ("cat src/freeproxy", "/bin/cat"),
        ("git status -- src/freeproxy", "/usr/bin/git"),
        ("tail -f logs/freeproxy", "/usr/bin/tail"),
        ("/usr/bin/python3 -m freeproxy-helper", "/usr/bin/python3"),
        ("/usr/bin/python3 -m http.server --directory /tmp/freeproxy", "/usr/bin/python3"),
        ("python -c print('not a gateway') -m freeproxy", "/usr/bin/python3"),
        ("python script.py logs/freeproxy", "/usr/bin/python3"),
        ("python My Project/bin/freeproxy", "/usr/bin/python3"),
        ("My Project/.venv/bin/python -m freeproxy", "/bin/cat"),
        ("tail -f logs/freeproxy", "/usr/bin/python3"),
        ("git status -- src/freeproxy", "/usr/bin/python3"),
        ("cat src/freeproxy", "/usr/bin/python3"),
    ],
)
def test_gateway_command_text_rejects_foreign_processes(command_text: str, executable: str) -> None:
    assert not down._looks_like_gateway_command(command_text, executable)


def test_gateway_command_without_executable_is_refused() -> None:
    assert not down._looks_like_gateway_command("/usr/bin/python3 -m freeproxy")
    assert not down._looks_like_gateway_command("My Project/bin/freeproxy")
    assert not down._looks_like_gateway_command("/usr/bin/python3 -m freeproxy", "")
    assert not down._looks_like_gateway_command(
        "/usr/bin/python3 -m freeproxy", "/usr/bin/python3\n"
    )


def test_darwin_ps_foreign_process_is_refused(
    tmp_path: Path,
    isolated_state: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pid_file = _write_pid(isolated_state, f"{PID}\n")
    _darwin_fallback(monkeypatch, tmp_path)
    monkeypatch.setattr(state, "pid_alive", lambda value: True)
    monkeypatch.setattr(
        down.subprocess,
        "run",
        _ps_fake_run("/usr/bin/python3 -m http.server", "/usr/bin/python3"),
    )
    _no_signal(monkeypatch)

    code = down.main([])

    assert code == 1
    assert pid_file.exists()
    assert "refusing" in capsys.readouterr().err


@pytest.mark.parametrize("failure", ["empty", "error"])
def test_darwin_ps_missing_executable_is_refused(
    tmp_path: Path,
    isolated_state: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    pid_file = _write_pid(isolated_state, f"{PID}\n")
    _darwin_fallback(monkeypatch, tmp_path)
    monkeypatch.setattr(state, "pid_alive", lambda value: True)

    def fake_run(command: list[str], **kwargs: object) -> SimpleNamespace:
        assert command[0] == "ps"
        field = command[command.index("-o") + 1]
        if field == "comm=":
            if failure == "error":
                return SimpleNamespace(stdout="", stderr="", returncode=1)
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        return SimpleNamespace(stdout="/usr/bin/python3 -m freeproxy\n", stderr="", returncode=0)

    monkeypatch.setattr(down.subprocess, "run", fake_run)
    _no_signal(monkeypatch)

    code = down.main([])

    assert code == 1
    assert pid_file.exists()
    assert "refusing" in capsys.readouterr().err


@pytest.mark.parametrize("failure", ["empty", "error"])
def test_darwin_ps_unavailable_is_refused(
    tmp_path: Path,
    isolated_state: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    pid_file = _write_pid(isolated_state, f"{PID}\n")
    _darwin_fallback(monkeypatch, tmp_path)
    monkeypatch.setattr(state, "pid_alive", lambda value: True)

    def fake_run(command: list[str], **kwargs: object) -> SimpleNamespace:
        if failure == "error":
            raise OSError("ps missing")
        return SimpleNamespace(stdout="", stderr="", returncode=1)

    monkeypatch.setattr(down.subprocess, "run", fake_run)
    _no_signal(monkeypatch)

    code = down.main([])

    assert code == 1
    assert pid_file.exists()
    assert "refusing" in capsys.readouterr().err


def test_darwin_lsof_listener_pid_is_used_by_force(
    tmp_path: Path,
    isolated_state: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    alive = {PID}
    recorded: list[tuple[int, int]] = []
    seen: list[list[str]] = []

    def fake_alive(value: int) -> bool:
        return value in alive

    def fake_signal(value: int, sig: int) -> None:
        recorded.append((value, sig))
        alive.discard(value)

    def fake_run(command: list[str], **kwargs: object) -> SimpleNamespace:
        seen.append(command)
        if command[0] == "ps":
            field = command[command.index("-o") + 1]
            stdout = (
                "/path/My Project/.venv/bin/python"
                if field == "comm="
                else "/path/My Project/.venv/bin/python -m freeproxy"
            )
            return SimpleNamespace(stdout=stdout + "\n", stderr="", returncode=0)
        assert command[0].endswith("lsof")
        assert "-nP" in command and "-Fp" in command and "-sTCP:LISTEN" in command
        return SimpleNamespace(stdout="pnot-a-pid\np900001\n", stderr="", returncode=0)

    _darwin_fallback(monkeypatch, tmp_path)
    monkeypatch.setattr(state, "pid_alive", fake_alive)
    monkeypatch.setattr(down, "_send_signal", fake_signal)
    monkeypatch.setattr(down.shutil, "which", lambda name: "/usr/sbin/lsof")
    monkeypatch.setattr(down.subprocess, "run", fake_run)
    monkeypatch.setattr(
        down,
        "_health_payload",
        lambda origin: {"status": "ok", "service": "FreeProxyAPI", "providers": 0},
    )

    code = down.main(["--force"])

    assert code == 0
    assert recorded == [(PID, signal.SIGTERM)]
    assert any(command[0].endswith("lsof") for command in seen)
    assert not (isolated_state / "gateway.pid").exists()
    assert f"Stopped gateway PID {PID}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (None, None),
        (SimpleNamespace(stdout="", stderr="", returncode=1), None),
        (SimpleNamespace(stdout="pnot-a-pid\nnfoo\n", stderr="", returncode=0), None),
        (SimpleNamespace(stdout="p111\np222\n", stderr="", returncode=0), 111),
    ],
)
def test_darwin_lsof_executable_parser(
    monkeypatch: pytest.MonkeyPatch,
    result: SimpleNamespace | None,
    expected: int | None,
) -> None:
    monkeypatch.setattr(down.shutil, "which", lambda name: "/usr/sbin/lsof")

    def fake_run(command: list[str], **kwargs: object) -> SimpleNamespace:
        if result is None:
            raise OSError("lsof failed")
        return result

    monkeypatch.setattr(down.subprocess, "run", fake_run)

    assert down._listener_pid_lsof(8080) == expected


def test_darwin_lsof_missing_is_none_without_spawning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(down.shutil, "which", lambda name: None)
    monkeypatch.setattr(down, "_LSOF_FALLBACKS", ())
    monkeypatch.setattr(
        down.subprocess, "run", lambda *args, **kwargs: pytest.fail("must not spawn")
    )

    assert down._listener_pid_lsof(8080) is None


def test_darwin_force_without_lsof_reports_manual_hint(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _darwin_fallback(monkeypatch, tmp_path)
    monkeypatch.setattr(down.shutil, "which", lambda name: None)
    monkeypatch.setattr(down, "_LSOF_FALLBACKS", ())
    monkeypatch.setattr(
        down,
        "_health_payload",
        lambda origin: {"status": "ok", "service": "FreeProxyAPI", "providers": 0},
    )
    _no_signal(monkeypatch)

    code = down.main(["--force"])

    assert code == 1
    error = capsys.readouterr().err
    assert "could not be determined" in error
    assert "lsof" in error


def test_darwin_exited_detects_zombie_via_ps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _darwin_fallback(monkeypatch, tmp_path)
    monkeypatch.setattr(state, "pid_alive", lambda value: True)
    monkeypatch.setattr(
        down.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(stdout="Z+\n", stderr="", returncode=0),
    )

    assert down._exited(PID) is True

    monkeypatch.setattr(
        down.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(stdout="S\n", stderr="", returncode=0),
    )
    assert down._exited(PID) is False


# ---------------------------------------------------------------------------
# JSON


def test_json_not_running(capsys: pytest.CaptureFixture[str]) -> None:
    code = down.main(["--json"])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"running": False, "pid": None, "action": "none", "stopped": False}


def test_json_stopped(
    tmp_path: Path, isolated_state: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _write_pid(isolated_state, f"{PID}\n")
    proc_root = _fake_proc(tmp_path, PID, GATEWAY_CMDLINE)
    _live_gateway(monkeypatch, proc_root)

    code = down.main(["--json"])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"running": True, "pid": PID, "action": "stop", "stopped": True}


def test_json_refused_is_an_error_object(
    tmp_path: Path, isolated_state: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _write_pid(isolated_state, f"{PID}\n")
    proc_root = _fake_proc(tmp_path, PID, FOREIGN_CMDLINE)
    monkeypatch.setattr(state, "pid_alive", lambda pid: True)
    monkeypatch.setattr(down, "PROC_ROOT", proc_root)
    _no_signal(monkeypatch)

    code = down.main(["--json"])

    assert code == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "refusing" in payload["error"]


def test_down_error_is_json(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    def fail(args: object) -> None:
        raise down.DownError("cannot stop the gateway", "check the PID file")

    monkeypatch.setattr(down, "_run", fail)
    assert down.main(["--json"]) == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["error"] == "cannot stop the gateway"


def test_nonzero_result_without_error_still_emits_envelope(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = down.DownResult(False, None, "stop", False, None)
    monkeypatch.setattr(down, "_run", lambda args: (result, 1))

    assert down.main(["--json"]) == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "action: stop" in payload["error"]


def test_bad_flag_with_json_prints_json(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        down.main(["--json", "--nope"])
    assert info.value.code == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "unrecognized arguments" in payload["error"]
