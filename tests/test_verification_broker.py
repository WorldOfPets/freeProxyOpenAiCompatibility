from __future__ import annotations

import asyncio
import logging

import pytest

from freeproxy.verification.broker import (
    VerificationBroker,
    VerificationNotFound,
    VerificationStateError,
    WaitOutcome,
)
from freeproxy.verification.detector import VerificationSignal
from freeproxy.verification.models import (
    VerificationAction,
    VerificationReason,
    VerificationStatus,
)

CAPTCHA = VerificationSignal(
    reason=VerificationReason.CAPTCHA,
    action=VerificationAction.BROWSER_CAPTCHA,
    code="captcha_failed",
)
AUTH = VerificationSignal(
    reason=VerificationReason.AUTH,
    action=VerificationAction.BROWSER_LOGIN,
    code="upstream_auth_error",
)


class FakeRequest:
    def __init__(self, disconnected: bool = False) -> None:
        self.disconnected = disconnected
        self.calls = 0

    async def is_disconnected(self) -> bool:
        self.calls += 1
        return self.disconnected


def make_broker(**overrides) -> VerificationBroker:
    values = {
        "mode": "hybrid",
        "hold_seconds": 1.0,
        "ttl_seconds": 60,
        "max_attempts": 3,
    }
    values.update(overrides)
    return VerificationBroker(**values)


async def test_single_flight_attaches_to_one_provider_session():
    broker = make_broker()
    first = await broker.request(
        provider="glm", signal=CAPTCHA, request_id="req-1", model="glm-4.7", route="glm/glm-4.7"
    )
    second = await broker.request(provider="glm", signal=CAPTCHA, request_id="req-2")
    assert first.id == second.id
    assert second.attempts == 1
    assert second.request_ids == ["req-1", "req-2"]
    assert (await broker.stats())["pending"] == 1


async def test_different_providers_get_different_sessions():
    broker = make_broker()
    glm = await broker.request(provider="glm", signal=CAPTCHA)
    qwen = await broker.request(provider="qwen", signal=CAPTCHA)
    assert glm.id != qwen.id


async def test_complete_wakes_all_waiters():
    broker = make_broker()
    session = await broker.request(provider="glm", signal=CAPTCHA)

    async def waiter():
        return await broker.wait(session.id, 2.0)

    tasks = [asyncio.create_task(waiter()) for _ in range(3)]
    await asyncio.sleep(0)
    live = await broker.get(session.id)
    assert live.waiters == 3
    await asyncio.sleep(0)
    completed = await broker.complete(session.id, actor="cli")
    assert completed.status is VerificationStatus.COMPLETED
    results = await asyncio.gather(*tasks)
    assert all(result.outcome is WaitOutcome.COMPLETED for result in results)
    assert (await broker.get(session.id)).waiters == 0


async def test_wait_timeout_keeps_session_pending():
    broker = make_broker()
    session = await broker.request(provider="glm", signal=CAPTCHA)
    result = await broker.wait(session.id, 0.05)
    assert result.outcome is WaitOutcome.TIMEOUT
    assert (await broker.get(session.id)).status is VerificationStatus.PENDING


async def test_wait_reports_client_disconnect():
    broker = make_broker()
    session = await broker.request(provider="glm", signal=CAPTCHA)
    request = FakeRequest(disconnected=True)
    result = await broker.wait(session.id, 5.0, request=request)
    assert result.outcome is WaitOutcome.DISCONNECTED
    assert request.calls >= 1
    assert (await broker.get(session.id)).status is VerificationStatus.PENDING


async def test_prepare_is_idempotent_and_terminal_states_are_safe():
    broker = make_broker()
    session = await broker.request(provider="glm", signal=CAPTCHA)
    first = await broker.prepare(session.id)
    second = await broker.prepare(session.id)
    assert first.status is VerificationStatus.AWAITING_HUMAN
    assert second.status is VerificationStatus.AWAITING_HUMAN
    completed = await broker.complete(session.id)
    assert (await broker.prepare(session.id)).status is completed.status
    assert (await broker.complete(session.id)).status is VerificationStatus.COMPLETED


async def test_cancel_is_idempotent_and_wakes_waiter():
    broker = make_broker()
    session = await broker.request(provider="glm", signal=CAPTCHA)
    waiter = asyncio.create_task(broker.wait(session.id, 2.0))
    await asyncio.sleep(0)
    await broker.cancel(session.id, actor="cli")
    result = await waiter
    assert result.outcome is WaitOutcome.CANCELLED
    assert (await broker.cancel(session.id)).status is VerificationStatus.CANCELLED
    with pytest.raises(VerificationStateError):
        await broker.complete(session.id)


async def test_expiry_is_lazy_and_creates_a_fresh_session():
    now = [1000.0]
    broker = make_broker(ttl_seconds=10, clock=lambda: now[0])
    session = await broker.request(provider="glm", signal=CAPTCHA)
    now[0] += 11
    expired = await broker.expire_stale()
    assert [item.id for item in expired] == [session.id]
    assert (await broker.get(session.id)).status is VerificationStatus.EXPIRED
    with pytest.raises(VerificationStateError):
        await broker.complete(session.id)
    fresh = await broker.request(provider="glm", signal=CAPTCHA)
    assert fresh.id != session.id


async def test_wait_on_expired_session_returns_expired_without_waiting():
    now = [1000.0]
    broker = make_broker(ttl_seconds=10, clock=lambda: now[0])
    session = await broker.request(provider="glm", signal=CAPTCHA)
    now[0] += 11
    result = await broker.wait(session.id, 10.0)
    assert result.outcome is WaitOutcome.EXPIRED


async def test_repeated_failure_after_complete_increments_attempts_then_fails():
    broker = make_broker(max_attempts=2)
    session = await broker.request(provider="glm", signal=CAPTCHA)
    await broker.complete(session.id)
    second = await broker.request(provider="glm", signal=CAPTCHA)
    assert second.id == session.id
    assert second.attempts == 2
    assert second.status is VerificationStatus.PENDING
    await broker.complete(session.id)
    third = await broker.request(provider="glm", signal=CAPTCHA)
    assert third.status is VerificationStatus.FAILED
    assert third.attempts == 2
    assert third.last_error == "max_attempts_exceeded"


async def test_auth_completion_runs_validator_without_network():
    seen: list[str] = []

    async def validator(session) -> tuple[bool, str]:
        seen.append(session.provider)
        return False, "token is still missing"

    broker = make_broker()
    broker.set_completion_validator(validator)
    session = await broker.request(provider="qwen", signal=AUTH)
    with pytest.raises(VerificationStateError, match="still missing"):
        await broker.complete(session.id)
    assert seen == ["qwen"]
    assert (await broker.get(session.id)).status is VerificationStatus.PENDING
    assert (await broker.get(session.id)).status is not VerificationStatus.COMPLETED


async def test_validator_is_skipped_for_captcha_sessions():
    async def validator(session) -> tuple[bool, str]:
        raise AssertionError("validator must not run for captcha")

    broker = make_broker()
    broker.set_completion_validator(validator)
    session = await broker.request(provider="glm", signal=CAPTCHA)
    assert (await broker.complete(session.id)).status is VerificationStatus.COMPLETED


async def test_cancel_calls_resume_callback_and_audit_is_secret_free(caplog):
    resumed: list[str] = []

    async def resume(provider: str) -> None:
        resumed.append(provider)

    broker = make_broker()
    broker.set_resume_callback(resume)
    caplog.set_level(logging.INFO, logger="freeproxy.audit")
    session = await broker.request(
        provider="glm", signal=CAPTCHA, request_id="req-1", model="glm-4.7"
    )
    await broker.prepare(session.id)
    await broker.cancel(session.id, actor="cli")

    assert resumed == ["glm"]
    events = [record.event for record in caplog.records if hasattr(record, "event")]
    assert "verification.requested" in events
    assert "verification.opened" in events
    assert "verification.cancelled" in events
    for record in caplog.records:
        blob = record.getMessage() + " ".join(str(value) for value in record.__dict__.values())
        assert "secret-token" not in blob
        assert "cookie" not in blob.lower()


async def test_unknown_session_raises_not_found():
    broker = make_broker()
    with pytest.raises(VerificationNotFound):
        await broker.get("ver_missing")
    with pytest.raises(VerificationNotFound):
        await broker.complete("ver_missing")


def test_session_serialization_has_no_filesystem_paths_or_secrets():
    from freeproxy.verification.models import VerificationSession

    session = VerificationSession(
        provider="glm",
        reason=VerificationReason.CAPTCHA,
        action=VerificationAction.BROWSER_CAPTCHA,
        request_ids=["req-1"],
        model="glm-4.7",
        route="glm/glm-4.7",
        expires_at=2000.0,
    )
    payload = session.to_dict()
    assert set(payload) == {
        "id",
        "provider",
        "reason",
        "action",
        "status",
        "request_ids",
        "model",
        "route",
        "created_at",
        "updated_at",
        "expires_at",
        "attempts",
        "last_error",
        "waiters",
    }
    blob = str(payload).lower()
    assert "secret" not in blob
    assert "cookie" not in blob
    assert "profile" not in blob
    assert "/" not in str(payload["request_ids"])


async def test_stats_reports_oldest_pending():
    now = [1000.0]
    broker = make_broker(clock=lambda: now[0])
    await broker.request(provider="glm", signal=CAPTCHA)
    now[0] += 5
    stats = await broker.stats()
    assert stats["pending"] == 1
    assert stats["active"] == 1
    assert stats["oldest_pending_seconds"] == 5.0


async def test_expiry_resumes_profile():
    now = [1000.0]
    resumed: list[str] = []

    async def resume(provider: str) -> None:
        resumed.append(provider)

    broker = make_broker(ttl_seconds=10, clock=lambda: now[0])
    broker.set_resume_callback(resume)
    session = await broker.request(provider="qwen", signal=CAPTCHA)
    await broker.prepare(session.id)
    now[0] += 11
    expired = await broker.expire_stale()
    assert [item.id for item in expired] == [session.id]
    assert resumed == ["qwen"]


async def test_paused_signal_after_complete_does_not_start_new_round():
    broker = make_broker()
    session = await broker.request(provider="qwen", signal=CAPTCHA)
    await broker.complete(session.id)
    before = await broker.get(session.id)
    paused = VerificationSignal(
        reason=VerificationReason.WAF,
        action=VerificationAction.BROWSER_CAPTCHA,
        code="verification_paused",
    )

    result = await broker.request(provider="qwen", signal=paused, request_id="paused-late")

    assert result.id == before.id
    assert result.status is VerificationStatus.COMPLETED
    assert result.attempts == before.attempts == 1
    assert result.reason is VerificationReason.CAPTCHA
    assert result.action is VerificationAction.BROWSER_CAPTCHA


async def test_waiter_rereads_replaced_event_after_new_attempt():
    broker = make_broker()
    session = await broker.request(provider="glm", signal=CAPTCHA)
    waiter = asyncio.create_task(broker.wait(session.id, 0.4))
    deadline = asyncio.get_running_loop().time() + 2
    while asyncio.get_running_loop().time() < deadline:
        if (await broker.get(session.id)).waiters == 1:
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("waiter was not registered")

    async with broker._lock:
        old_event = broker._events[session.id]
        broker._events[session.id] = asyncio.Event()
        session.status = VerificationStatus.PENDING
        session.attempts = 2
        old_event.set()

    await broker.complete(session.id)
    result = await asyncio.wait_for(waiter, timeout=2)
    assert result.outcome is WaitOutcome.COMPLETED


async def test_waiter_renews_hold_after_new_attempt():
    broker = make_broker()
    session = await broker.request(provider="glm", signal=CAPTCHA)
    waiter = asyncio.create_task(broker.wait(session.id, 0.5))
    deadline = asyncio.get_running_loop().time() + 2
    while asyncio.get_running_loop().time() < deadline:
        if (await broker.get(session.id)).waiters == 1:
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("waiter was not registered")

    # Let most of the original hold elapse, then start a new attempt. The
    # waiter must renew its deadline instead of timing out at the old one.
    await asyncio.sleep(0.4)
    async with broker._lock:
        broker._events[session.id] = asyncio.Event()
        session.status = VerificationStatus.PENDING
        session.attempts += 1

    # Past the original 0.5s deadline but well inside the renewed window.
    await asyncio.sleep(0.2)
    await broker.complete(session.id)
    result = await asyncio.wait_for(waiter, timeout=2)
    assert result.outcome is WaitOutcome.COMPLETED


async def test_waiters_are_bounded(monkeypatch):
    import freeproxy.verification.broker as broker_module

    monkeypatch.setattr(broker_module, "_MAX_WAITERS", 1)
    broker = make_broker()
    session = await broker.request(provider="glm", signal=CAPTCHA)
    first = asyncio.create_task(broker.wait(session.id, 1.0))
    deadline = asyncio.get_running_loop().time() + 2
    while asyncio.get_running_loop().time() < deadline:
        if (await broker.get(session.id)).waiters == 1:
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("first waiter was not registered")

    second = await broker.wait(session.id, 0.1)
    assert second.outcome is WaitOutcome.OVERLOADED
    assert (await broker.get(session.id)).waiters == 1

    await broker.complete(session.id)
    assert (await asyncio.wait_for(first, timeout=2)).outcome is WaitOutcome.COMPLETED
