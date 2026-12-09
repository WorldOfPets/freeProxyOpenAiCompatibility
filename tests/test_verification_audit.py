from __future__ import annotations

import json
import logging

import pytest

from freeproxy.logging import _EXTRA_FIELDS, JsonFormatter, TextFormatter, configure_logging
from freeproxy.verification.broker import VerificationBroker
from freeproxy.verification.detector import VerificationSignal
from freeproxy.verification.models import VerificationAction, VerificationReason

SIGNAL = VerificationSignal(
    reason=VerificationReason.AUTH,
    action=VerificationAction.BROWSER_LOGIN,
    code="upstream_auth_error",
)


def _record() -> logging.LogRecord:
    record = logging.LogRecord(
        "freeproxy.audit",
        logging.INFO,
        __file__,
        1,
        "verification.requested",
        (),
        None,
    )
    record.event = "verification.requested"
    record.verification_id = "ver_1"
    record.provider = "glm"
    record.reason = "auth"
    record.action = "browser_login"
    record.status = "pending"
    record.request_id = "req-1"
    record.model = "glm-4.7"
    record.route = "glm/glm-4.7"
    record.actor = "cli"
    record.attempt = 1
    record.duration_ms = 12.5
    return record


def test_json_formatter_keeps_audit_fields():
    payload = json.loads(JsonFormatter().format(_record()))
    assert payload["logger"] == "freeproxy.audit"
    assert payload["message"] == "verification.requested"
    assert payload["event"] == "verification.requested"
    assert payload["verification_id"] == "ver_1"
    assert payload["provider"] == "glm"
    assert payload["reason"] == "auth"
    assert payload["action"] == "browser_login"
    assert payload["status"] == "pending"
    assert payload["request_id"] == "req-1"
    assert payload["model"] == "glm-4.7"
    assert payload["route"] == "glm/glm-4.7"
    assert payload["actor"] == "cli"
    assert payload["attempt"] == 1
    assert payload["duration_ms"] == 12.5


def test_text_formatter_keeps_audit_fields():
    text = TextFormatter().format(_record())
    assert "event=verification.requested" in text
    assert "verification_id=ver_1" in text
    assert "provider=glm" in text
    assert "reason=auth" in text
    assert "action=browser_login" in text


def test_text_formatter_escapes_control_characters_in_extras():
    record = _record()
    record.provider = "glm\nINFO forged-line event=ui.provider_reset status=failure actor=ui"
    text = TextFormatter().format(record)
    assert "\n" not in text
    assert "provider=glm\\nINFO forged-line event=ui.provider_reset" in text

    record.provider = "glm\r\tforged\x00"
    text = TextFormatter().format(record)
    assert "\r" not in text
    assert "\t" not in text
    assert "\x00" not in text
    assert "provider=glm\\r\\tforged\\x00" in text


def test_all_audit_fields_are_registered():
    required = {
        "event",
        "verification_id",
        "reason",
        "action",
        "status",
        "actor",
        "attempt",
    }
    assert required <= set(_EXTRA_FIELDS)


def test_audit_logger_survives_warning_level():
    root = logging.getLogger()
    old_handlers = list(root.handlers)
    old_level = root.level
    audit = logging.getLogger("freeproxy.audit")
    old_audit = audit.level
    try:
        configure_logging("WARNING", "json")
        assert audit.level == logging.INFO
        assert audit.isEnabledFor(logging.INFO)
    finally:
        root.handlers.clear()
        root.handlers.extend(old_handlers)
        root.setLevel(old_level)
        audit.setLevel(old_audit)


@pytest.mark.asyncio
async def test_audit_events_carry_fields_without_secrets(caplog):
    caplog.set_level(logging.INFO, logger="freeproxy.audit")
    broker = VerificationBroker(mode="hybrid", ttl_seconds=30)
    session = await broker.request(
        provider="qwen",
        signal=SIGNAL,
        request_id="req-42",
        model="qwen3.7-max",
        route="qwen/qwen3.7-max",
    )
    await broker.prepare(session.id)
    await broker.complete(session.id)

    records = [record for record in caplog.records if record.name == "freeproxy.audit"]
    assert {record.event for record in records} >= {
        "verification.requested",
        "verification.opened",
        "verification.completed",
    }
    for record in records:
        assert record.verification_id == session.id
        assert record.provider == "qwen"
        assert record.reason == "auth"
        assert record.action == "browser_login"
        assert record.status in {
            "pending",
            "awaiting_human",
            "completed",
        }
        assert record.request_id == "req-42"
        assert record.model == "qwen3.7-max"
        assert record.route == "qwen/qwen3.7-max"
        assert record.attempt == 1
        fields = {
            "token": getattr(record, "token", None),
            "cookie": getattr(record, "cookie", None),
            "prompt": getattr(record, "prompt", None),
            "body": getattr(record, "body", None),
            "profile_dir": getattr(record, "profile_dir", None),
        }
        assert all(value is None for value in fields.values())
        blob = json.dumps(
            {
                key: str(value)
                for key, value in record.__dict__.items()
                if isinstance(value, (str, int, float, bool))
            }
        ).lower()
        assert "secret" not in blob
        assert "cookie" not in blob
