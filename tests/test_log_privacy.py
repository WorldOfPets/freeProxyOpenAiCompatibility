"""Privacy regressions for issue #219: logs, browser profile paths, state modes."""

from __future__ import annotations

import json
import logging
import os
import sys
from typing import Any

import pytest

from freeproxy import up
from freeproxy.auth.store import TokenStore
from freeproxy.logging import JsonFormatter, LogBuffer, TextFormatter
from freeproxy.native.arena import ArenaBrowserTransport
from freeproxy.native.qwen import QwenBrowserTransport

from ._platform import (
    assert_mode,
    assert_symlink_target,
    requires_posix,
)
from .test_native_qwen_cleanup import FakeChromium, install_playwright


def _record(message: str = "event", **extra: Any) -> logging.LogRecord:
    record = logging.LogRecord("freeproxy.test", logging.WARNING, __file__, 1, message, (), None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def _exception_record(message: str = "failed") -> logging.LogRecord:
    record = _record(message)
    try:
        raise RuntimeError("boom at /home/alice/private token=hidden-secret")
    except RuntimeError:
        record.exc_info = sys.exc_info()
    return record


# ---------------------------------------------------------------------------
# Browser providers do not log the persistent profile path


@pytest.mark.asyncio
async def test_qwen_profile_warning_omits_profile_path(tmp_path, monkeypatch, caplog):
    profile = tmp_path / "profiles" / "qwen-secret-dir"
    profile.mkdir(parents=True)
    chromium = FakeChromium()
    chromium.persistent_error = RuntimeError(f"cannot use {profile} with token=profile-secret")
    install_playwright(monkeypatch, chromium)
    transport = QwenBrowserTransport(tmp_path / "tokens.json", profile_dir=profile)

    with caplog.at_level(logging.WARNING, logger="freeproxy.native.qwen"):
        await transport._ensure_started()

    records = [r for r in caplog.records if r.name == "freeproxy.native.qwen"]
    assert records
    warning = records[0]
    assert warning.getMessage() == (
        "Qwen: persistent profile is unusable (RuntimeError); using an isolated context"
    )
    assert warning.args == ("RuntimeError",)
    assert warning.exc_info is None
    assert str(profile) not in caplog.text
    assert "qwen-secret-dir" not in caplog.text
    assert "profile-secret" not in caplog.text
    assert "Traceback" not in caplog.text
    await transport.aclose()


@pytest.mark.asyncio
async def test_arena_profile_warning_omits_profile_path(tmp_path, monkeypatch, caplog):
    profile = tmp_path / "profiles" / "arena-secret-dir"
    profile.mkdir(parents=True)
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert(
        "arena",
        {
            "token": "",
            "cookies": [
                {
                    "name": "arena-auth-prod-v1.0",
                    "value": "session",
                    "domain": ".arena.ai",
                    "path": "/",
                },
                {
                    "name": "arena-auth-prod-v1.1",
                    "value": "session-2",
                    "domain": ".arena.ai",
                    "path": "/",
                },
            ],
        },
    )
    chromium = FakeChromium()
    chromium.persistent_error = RuntimeError(f"cannot use {profile} with token=profile-secret")
    install_playwright(monkeypatch, chromium)
    transport = ArenaBrowserTransport(store.path, profile_dir=profile)

    with caplog.at_level(logging.WARNING, logger="freeproxy.native.arena"):
        await transport._ensure_started()

    records = [r for r in caplog.records if r.name == "freeproxy.native.arena"]
    assert records
    warning = records[0]
    assert warning.getMessage() == (
        "Arena: persistent profile is unusable (RuntimeError); using an isolated context"
    )
    assert warning.args == ("RuntimeError",)
    assert warning.exc_info is None
    assert str(profile) not in caplog.text
    assert "arena-secret-dir" not in caplog.text
    assert "profile-secret" not in caplog.text
    assert "Traceback" not in caplog.text
    await transport.aclose()


# ---------------------------------------------------------------------------
# stdout formatters redact like LogBuffer without breaking audit fields


def test_json_formatter_redacts_message_extras_and_exception() -> None:
    request_id = "a" * 32
    verification_id = "c" * 32
    record = _exception_record("failed at /home/user/project token=supersecret sk-abcdefghijkl")
    record.request_id = request_id
    record.verification_id = verification_id
    record.provider = "glm /home/user/provider"
    record.status_code = 502
    record.event = "upstream.error"
    record.actor = "system"

    payload = json.loads(JsonFormatter().format(record))

    assert "/home/user/project" not in payload["message"]
    assert "supersecret" not in payload["message"]
    assert "sk-abcdefghijkl" not in payload["message"]
    assert "[path]" in payload["message"]
    assert "[redacted]" in payload["message"]
    assert payload["request_id"] == request_id
    assert payload["verification_id"] == verification_id
    assert "/home/user/provider" not in payload["provider"]
    assert payload["status_code"] == 502
    assert payload["event"] == "upstream.error"
    assert payload["actor"] == "system"
    assert "/home/alice/private" not in payload["exception"]
    assert "hidden-secret" not in payload["exception"]
    assert "[path]" in payload["exception"]
    assert "[redacted]" in payload["exception"]
    assert "test_log_privacy.py" not in payload["exception"]


def test_text_formatter_redacts_message_extras_and_exception() -> None:
    request_id = "a" * 32
    record = _record(
        "failed at /home/user/project token=supersecret sk-abcdefghijkl",
        request_id=request_id,
        provider="glm /home/user/provider",
    )
    text = TextFormatter().format(record)

    assert "/home/user/project" not in text
    assert "supersecret" not in text
    assert "sk-abcdefghijkl" not in text
    assert "[path]" in text
    assert "[redacted]" in text
    assert f"request_id={request_id}" in text
    assert "/home/user/provider" not in text

    exception_text = TextFormatter().format(_exception_record())
    assert "/home/alice/private" not in exception_text
    assert "hidden-secret" not in exception_text
    assert "[path]" in exception_text
    assert "[redacted]" in exception_text
    assert "test_log_privacy.py" not in exception_text


def test_text_formatter_keeps_control_escaping_after_redaction() -> None:
    record = _record("normal /home/user/message")
    record.provider = "glm\nINFO forged /home/user/extra"

    text = TextFormatter().format(record)

    assert "\n" not in text
    assert "provider=glm\\nINFO forged [path]" in text
    assert "/home/user/extra" not in text


def test_log_buffer_still_records_only_exception_type() -> None:
    buffer = LogBuffer()
    entry = buffer.add(_exception_record())

    assert entry["exception_type"] == "RuntimeError"
    rendered = json.dumps(entry)
    assert "Traceback" not in rendered
    assert "boom" not in rendered
    assert "hidden-secret" not in rendered


# ---------------------------------------------------------------------------
# start_gateway: private state directory and log file on POSIX


class _FakeProcess:
    pid = 4242


def _fake_popen(
    monkeypatch: pytest.MonkeyPatch,
    calls: list[dict[str, Any]] | None = None,
) -> None:
    def fake(args: list[str], **kwargs: Any) -> _FakeProcess:
        if calls is not None:
            calls.append({"args": args, "kwargs": kwargs})
        return _FakeProcess()

    monkeypatch.setattr(up.subprocess, "Popen", fake)


def test_start_gateway_creates_private_state_and_log(tmp_path, monkeypatch) -> None:
    calls: list[dict[str, Any]] = []
    _fake_popen(monkeypatch, calls)
    state_dir = tmp_path / "state"
    log_file = state_dir / "gateway.log"
    pid_file = state_dir / "gateway.pid"

    process = up.start_gateway(cwd=tmp_path, env={}, log_file=log_file, pid_file=pid_file)

    assert process.pid == 4242
    assert log_file.is_file()
    assert pid_file.read_text(encoding="utf-8") == "4242\n"
    assert_mode(state_dir, 0o700)
    assert_mode(log_file, 0o600)
    assert len(calls) == 1


@requires_posix
def test_start_gateway_tightens_existing_state_and_log(tmp_path, monkeypatch) -> None:
    calls: list[dict[str, Any]] = []
    _fake_popen(monkeypatch, calls)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    os.chmod(state_dir, 0o755)
    log_file = state_dir / "gateway.log"
    log_file.write_text("existing log\n", encoding="utf-8")
    os.chmod(log_file, 0o644)

    up.start_gateway(
        cwd=tmp_path,
        env={},
        log_file=log_file,
        pid_file=state_dir / "gateway.pid",
    )

    assert_mode(state_dir, 0o700)
    assert_mode(log_file, 0o600)
    assert log_file.read_text(encoding="utf-8") == "existing log\n"
    assert len(calls) == 1


@requires_posix
def test_start_gateway_refuses_symlinked_log_without_chmod_target(tmp_path, monkeypatch) -> None:
    calls: list[dict[str, Any]] = []
    _fake_popen(monkeypatch, calls)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    os.chmod(state_dir, 0o700)
    outside = tmp_path / "outside.log"
    outside.write_text("outside\n", encoding="utf-8")
    os.chmod(outside, 0o640)
    log_file = state_dir / "gateway.log"
    log_file.symlink_to(outside)

    with pytest.raises(up.UpError) as info:
        up.start_gateway(
            cwd=tmp_path,
            env={},
            log_file=log_file,
            pid_file=state_dir / "gateway.pid",
        )

    assert "symlink" in info.value.message.lower()
    assert info.value.hint
    assert calls == []
    assert log_file.is_symlink()
    assert_symlink_target(log_file, outside)
    assert_mode(outside, 0o640)
    assert outside.read_text(encoding="utf-8") == "outside\n"
    assert not (state_dir / "gateway.pid").exists()


@requires_posix
def test_start_gateway_refuses_symlinked_state_dir_without_chmod_target(
    tmp_path, monkeypatch
) -> None:
    calls: list[dict[str, Any]] = []
    _fake_popen(monkeypatch, calls)
    real_state = tmp_path / "real-state"
    real_state.mkdir()
    os.chmod(real_state, 0o755)
    linked_state = tmp_path / "state"
    linked_state.symlink_to(real_state, target_is_directory=True)

    with pytest.raises(up.UpError) as info:
        up.start_gateway(
            cwd=tmp_path,
            env={},
            log_file=linked_state / "gateway.log",
            pid_file=linked_state / "gateway.pid",
        )

    assert "symlink" in info.value.message.lower()
    assert info.value.hint
    assert calls == []
    assert linked_state.is_symlink()
    assert_symlink_target(linked_state, real_state)
    assert_mode(real_state, 0o755)
    assert not (real_state / "gateway.log").exists()
    assert not (real_state / "gateway.pid").exists()


@requires_posix
def test_start_gateway_refuses_non_directory_state_path(tmp_path, monkeypatch) -> None:
    calls: list[dict[str, Any]] = []
    _fake_popen(monkeypatch, calls)
    state_file = tmp_path / "state"
    state_file.write_text("not a directory", encoding="utf-8")

    with pytest.raises(up.UpError) as info:
        up.start_gateway(
            cwd=tmp_path,
            env={},
            log_file=state_file / "gateway.log",
            pid_file=state_file / "gateway.pid",
        )

    assert "not a directory" in info.value.message.lower()
    assert calls == []
    assert state_file.is_file()
    assert state_file.read_text(encoding="utf-8") == "not a directory"


@requires_posix
def test_start_gateway_refuses_non_regular_log(tmp_path, monkeypatch) -> None:
    calls: list[dict[str, Any]] = []
    _fake_popen(monkeypatch, calls)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    os.chmod(state_dir, 0o700)
    log_file = state_dir / "gateway.log"
    log_file.mkdir()

    with pytest.raises(up.UpError) as info:
        up.start_gateway(
            cwd=tmp_path,
            env={},
            log_file=log_file,
            pid_file=state_dir / "gateway.pid",
        )

    assert "not a regular file" in info.value.message.lower()
    assert info.value.hint
    assert calls == []
    assert log_file.is_dir()
    assert not (state_dir / "gateway.pid").exists()
