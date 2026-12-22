"""Single-flight broker for human verification sessions."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..metrics import Metrics
from .detector import VerificationSignal
from .models import (
    ACTIVE_STATUSES,
    VerificationReason,
    VerificationSession,
    VerificationStatus,
)

audit_logger = logging.getLogger("freeproxy.audit")

_POLL_SECONDS = 0.2
_MAX_WAITERS = 1000


class WaitOutcome(StrEnum):
    COMPLETED = "completed"
    TIMEOUT = "timeout"
    DISCONNECTED = "disconnected"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    FAILED = "failed"
    OVERLOADED = "overloaded"


class VerificationNotFound(KeyError):
    def __init__(self, session_id: str) -> None:
        super().__init__(session_id)
        self.session_id = session_id


class VerificationStateError(RuntimeError):
    """The session exists but cannot transition from its current state."""


@dataclass
class VerificationWaitResult:
    outcome: WaitOutcome
    session: VerificationSession


CompletionValidator = Callable[[VerificationSession], Awaitable[tuple[bool, str]]]
ResumeCallback = Callable[[str], Awaitable[None]]


class VerificationBroker:
    """In-memory, single-flight verification coordinator.

    There is at most one active session per provider. Concurrent failing
    requests attach to it and wait on the same ``asyncio.Event`` instead of
    opening several browser profiles at once.
    """

    def __init__(
        self,
        *,
        mode: str = "hybrid",
        hold_seconds: float = 90.0,
        ttl_seconds: int = 600,
        max_attempts: int = 3,
        retry_after_seconds: int = 5,
        metrics: Metrics | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.mode = mode
        self.hold_seconds = hold_seconds
        self.ttl_seconds = ttl_seconds
        self.max_attempts = max_attempts
        self.retry_after_seconds = retry_after_seconds
        self.metrics = metrics
        self._clock = clock
        self._sessions: dict[str, VerificationSession] = {}
        self._events: dict[str, asyncio.Event] = {}
        self._lock = asyncio.Lock()
        self._cleanup_task: asyncio.Task[None] | None = None
        self._validator: CompletionValidator | None = None
        self._resume_callback: ResumeCallback | None = None

    # --- wiring -----------------------------------------------------------

    def set_completion_validator(self, validator: CompletionValidator | None) -> None:
        self._validator = validator

    def set_resume_callback(self, callback: ResumeCallback | None) -> None:
        self._resume_callback = callback

    def start(self) -> None:
        if self._cleanup_task is not None and not self._cleanup_task.done():
            return
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())

    async def aclose(self) -> None:
        task, self._cleanup_task = self._cleanup_task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        async with self._lock:
            for session in self._sessions.values():
                if session.is_active:
                    session.touch(status=VerificationStatus.CANCELLED)
                    session.last_error = "gateway_shutdown"
                    self._audit("verification.cancelled", session, actor="gateway")
                self._events.setdefault(session.id, asyncio.Event()).set()

    # --- lifecycle --------------------------------------------------------

    async def request(
        self,
        *,
        provider: str,
        signal: VerificationSignal,
        request_id: str | None = None,
        model: str | None = None,
        route: str | None = None,
    ) -> VerificationSession:
        """Create or attach to the provider's active verification session."""
        async with self._lock:
            self._cleanup_locked()
            session = self._find_provider_session_locked(provider)
            if session is not None and not session.is_expired(self._clock()):
                if session.status in ACTIVE_STATUSES:
                    # ``verification_paused`` is a generic signal from a
                    # browser profile that is already parked for a human. Do
                    # not replace the concrete captcha/WAF/auth reason that
                    # created the session.
                    if signal.code != "verification_paused":
                        session.reason = signal.reason
                        session.action = signal.action
                        session.last_error = signal.code
                    session.add_request(request_id)
                    session.model = model or session.model
                    session.route = route or session.route
                    session.touch()
                    self._audit(
                        "verification.waiter_added",
                        session,
                        request_id=request_id,
                        attempt=session.attempts,
                    )
                    return session
                if signal.code == "verification_paused" and session.is_terminal:
                    # A late paused signal after complete/cancel/failure is not
                    # a new verification round. Keep the terminal state (and
                    # attempts) untouched; the next real challenge will start a
                    # fresh session after TTL.
                    return session
                if session.status is VerificationStatus.COMPLETED:
                    if session.attempts >= self.max_attempts:
                        session.touch(status=VerificationStatus.FAILED)
                        session.last_error = "max_attempts_exceeded"
                        self._audit(
                            "verification.failed",
                            session,
                            request_id=request_id,
                            attempt=session.attempts,
                        )
                        self._record_metric("failed")
                        return session
                    # The human completed the previous round, but the upstream
                    # challenged again: count a new attempt and wait again.
                    session.attempts += 1
                    session.status = VerificationStatus.PENDING
                    session.reason = signal.reason
                    session.action = signal.action
                    session.add_request(request_id)
                    session.model = model or session.model
                    session.route = route or session.route
                    session.last_error = signal.code
                    session.expires_at = self._clock() + self.ttl_seconds
                    session.touch()
                    self._events[session.id] = asyncio.Event()
                    self._audit(
                        "verification.requested",
                        session,
                        request_id=request_id,
                        attempt=session.attempts,
                    )
                    return session
                if session.status is VerificationStatus.FAILED:
                    # Keep the exhausted session until TTL so a retry storm
                    # cannot silently open a new browser round.
                    return session
                if session.status is VerificationStatus.CANCELLED:
                    # A cancelled session is an explicit operator decision; the
                    # next request starts a fresh round.
                    pass

            return self._create_locked(
                provider=provider,
                signal=signal,
                request_id=request_id,
                model=model,
                route=route,
            )

    async def wait(
        self,
        session_id: str,
        wait_seconds: float,
        *,
        request: Any = None,
    ) -> VerificationWaitResult:
        """Wait for a human decision, checking client disconnect periodically."""
        async with self._lock:
            session = self._get_locked(session_id)
            if session.status is VerificationStatus.COMPLETED:
                return VerificationWaitResult(WaitOutcome.COMPLETED, session)
            if session.status is VerificationStatus.CANCELLED:
                return VerificationWaitResult(WaitOutcome.CANCELLED, session)
            if session.status is VerificationStatus.FAILED:
                return VerificationWaitResult(WaitOutcome.FAILED, session)
            if session.status is VerificationStatus.EXPIRED or session.is_expired(self._clock()):
                self._expire_locked(session)
                return VerificationWaitResult(WaitOutcome.EXPIRED, session)
            if session.waiters >= _MAX_WAITERS:
                return VerificationWaitResult(WaitOutcome.OVERLOADED, session)
            self._events.setdefault(session.id, asyncio.Event())
            observed_attempts = session.attempts
            session.waiters += 1

        started = time.monotonic()
        outcome = WaitOutcome.TIMEOUT
        try:
            deadline = started + max(0.0, wait_seconds)
            while True:
                while True:
                    # A new attempt replaces the session's Event. Read the
                    # current event and attempt count under the lock every
                    # iteration; never keep waiting on (or reconcile against)
                    # the previous object.
                    async with self._lock:
                        self._refresh_expired_locked(session)
                        attempts = session.attempts
                        event = self._events.get(session.id)
                        event_set = event is not None and event.is_set()
                    if attempts != observed_attempts:
                        # ``request`` started a new attempt: the previous hold
                        # no longer applies, so grant the fresh attempt a full
                        # window.
                        observed_attempts = attempts
                        deadline = time.monotonic() + max(0.0, wait_seconds)
                        continue
                    if event_set:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    if event is not None:
                        with suppress(TimeoutError):
                            await asyncio.wait_for(
                                event.wait(), timeout=min(_POLL_SECONDS, remaining)
                            )
                    else:
                        await asyncio.sleep(min(_POLL_SECONDS, remaining))
                    if await _is_disconnected(request):
                        outcome = WaitOutcome.DISCONNECTED
                        break

                # Final reconciliation against the *current* event and attempt
                # count. A new attempt may have replaced the hold while this
                # waiter was waking up; in that case keep waiting instead of
                # reporting a spurious timeout for the previous round.
                renewed = False
                async with self._lock:
                    self._refresh_expired_locked(session)
                    attempts = session.attempts
                    event = self._events.get(session.id)
                    event_set = event is not None and event.is_set()
                    status = session.status
                    if attempts != observed_attempts and outcome is not WaitOutcome.DISCONNECTED:
                        observed_attempts = attempts
                        deadline = time.monotonic() + max(0.0, wait_seconds)
                        renewed = True
                    elif event_set or status is VerificationStatus.COMPLETED:
                        outcome = (
                            WaitOutcome.COMPLETED
                            if status is VerificationStatus.COMPLETED
                            else _outcome_for(session)
                        )
                    elif status is VerificationStatus.CANCELLED:
                        outcome = WaitOutcome.CANCELLED
                    elif status in {
                        VerificationStatus.EXPIRED,
                        VerificationStatus.FAILED,
                    }:
                        outcome = _outcome_for(session)
                    elif outcome is not WaitOutcome.DISCONNECTED:
                        outcome = WaitOutcome.TIMEOUT
                if renewed:
                    continue
                break
        finally:
            async with self._lock:
                session.waiters = max(0, session.waiters - 1)
            elapsed_ms = round((time.monotonic() - started) * 1000, 2)
            if self.metrics is not None:
                self.metrics.record_verification_wait(elapsed_ms)
            if outcome is WaitOutcome.TIMEOUT:
                self._audit(
                    "verification.hold_timeout",
                    session,
                    duration_ms=elapsed_ms,
                    attempt=session.attempts,
                )
                self._record_metric("hold_timeout")
            elif outcome is WaitOutcome.DISCONNECTED:
                self._audit(
                    "verification.detached",
                    session,
                    duration_ms=elapsed_ms,
                    attempt=session.attempts,
                )
        return VerificationWaitResult(outcome, session)

    async def prepare(self, session_id: str, *, actor: str = "cli") -> VerificationSession:
        async with self._lock:
            self._cleanup_locked()
            session = self._get_locked(session_id)
            self._refresh_expired_locked(session)
            if session.status in {
                VerificationStatus.AWAITING_HUMAN,
                VerificationStatus.VERIFYING,
                VerificationStatus.COMPLETED,
            }:
                return session
            if session.status is not VerificationStatus.PENDING:
                raise VerificationStateError(
                    f"Verification session {session.id} is {session.status.value}"
                )
            session.touch(status=VerificationStatus.AWAITING_HUMAN)
            self._audit("verification.opened", session, actor=actor)
            return session

    async def complete(
        self,
        session_id: str,
        *,
        actor: str = "cli",
    ) -> VerificationSession:
        async with self._lock:
            self._cleanup_locked()
            session = self._get_locked(session_id)
            self._refresh_expired_locked(session)
            if session.status is VerificationStatus.COMPLETED:
                return session
            if session.status not in {
                VerificationStatus.PENDING,
                VerificationStatus.AWAITING_HUMAN,
                VerificationStatus.VERIFYING,
            }:
                raise VerificationStateError(
                    f"Verification session {session.id} is {session.status.value}"
                )
            if session.reason is VerificationReason.AUTH and self._validator is not None:
                validator = self._validator
            else:
                validator = None

        if validator is not None:
            valid, detail = await validator(session)
            if not valid:
                raise VerificationStateError(detail)

        async with self._lock:
            session = self._get_locked(session_id)
            self._refresh_expired_locked(session)
            if session.status is VerificationStatus.COMPLETED:
                return session
            if session.status not in {
                VerificationStatus.PENDING,
                VerificationStatus.AWAITING_HUMAN,
                VerificationStatus.VERIFYING,
            }:
                raise VerificationStateError(
                    f"Verification session {session.id} is {session.status.value}"
                )
            session.touch(status=VerificationStatus.COMPLETED)
            session.last_error = ""
            self._events.setdefault(session.id, asyncio.Event()).set()
            self._audit(
                "verification.completed",
                session,
                actor=actor,
                attempt=session.attempts,
            )
            self._record_metric("completed")
        await self._resume(session.provider)
        return session

    async def cancel(self, session_id: str, *, actor: str = "cli") -> VerificationSession:
        async with self._lock:
            self._cleanup_locked()
            session = self._get_locked(session_id)
            self._refresh_expired_locked(session)
            if session.status is VerificationStatus.CANCELLED:
                return session
            if session.status is VerificationStatus.COMPLETED:
                raise VerificationStateError(
                    f"Verification session {session.id} is already completed"
                )
            if session.status not in {
                VerificationStatus.PENDING,
                VerificationStatus.AWAITING_HUMAN,
                VerificationStatus.VERIFYING,
            }:
                raise VerificationStateError(
                    f"Verification session {session.id} is {session.status.value}"
                )
            session.touch(status=VerificationStatus.CANCELLED)
            self._events.setdefault(session.id, asyncio.Event()).set()
            self._audit("verification.cancelled", session, actor=actor)
        await self._resume(session.provider)
        return session

    async def expire(self, session_id: str, *, actor: str = "system") -> VerificationSession:
        async with self._lock:
            session = self._get_locked(session_id)
            if session.is_active:
                self._expire_locked(session, actor=actor)
            return session

    def note_fallback(self, session: VerificationSession, *, request_id: str | None = None) -> None:
        self._audit("verification.fallback", session, request_id=request_id)

    def note_retried(self, session: VerificationSession, *, request_id: str | None = None) -> None:
        self._audit("verification.retried", session, request_id=request_id)

    async def expire_stale(self) -> list[VerificationSession]:
        expired: list[VerificationSession] = []
        async with self._lock:
            for session in self._sessions.values():
                if session.is_active and session.is_expired(self._clock()):
                    self._expire_locked(session, schedule_resume=False)
                    expired.append(session)
        for provider in dict.fromkeys(session.provider for session in expired):
            await self._resume(provider)
        return expired

    # --- queries ----------------------------------------------------------

    async def get(self, session_id: str) -> VerificationSession:
        async with self._lock:
            self._cleanup_locked()
            return self._get_locked(session_id)

    async def list_sessions(
        self,
        *,
        status: str | None = None,
        provider: str | None = None,
        limit: int = 100,
    ) -> list[VerificationSession]:
        async with self._lock:
            self._cleanup_locked()
            sessions = list(self._sessions.values())
        if status is not None:
            sessions = [session for session in sessions if session.status.value == status]
        if provider is not None:
            sessions = [session for session in sessions if session.provider == provider]
        sessions.sort(key=lambda session: session.created_at, reverse=True)
        return sessions[: max(1, min(limit, 500))]

    async def list_active_sessions(
        self,
        *,
        provider: str | None = None,
        limit: int = 100,
    ) -> list[VerificationSession]:
        """Return only active sessions, independent of recent terminal history."""
        async with self._lock:
            self._cleanup_locked()
            sessions = [session for session in self._sessions.values() if session.is_active]
        if provider is not None:
            sessions = [session for session in sessions if session.provider == provider]
        sessions.sort(key=lambda session: session.created_at, reverse=True)
        return sessions[: max(1, min(limit, 500))]

    async def stats(self) -> dict[str, Any]:
        async with self._lock:
            self._cleanup_locked()
            active = [session for session in self._sessions.values() if session.is_active]
            pending = sum(1 for session in active if session.status is VerificationStatus.PENDING)
            awaiting = sum(
                1 for session in active if session.status is VerificationStatus.AWAITING_HUMAN
            )
            oldest = min((session.created_at for session in active), default=None)
        now = self._clock()
        return {
            "pending": pending,
            "awaiting_human": awaiting,
            "active": len(active),
            "total": len(self._sessions),
            "oldest_pending_seconds": (
                round(max(0.0, now - oldest), 1) if oldest is not None else 0.0
            ),
            "mode": self.mode,
        }

    # --- internals --------------------------------------------------------

    def _create_locked(
        self,
        *,
        provider: str,
        signal: VerificationSignal,
        request_id: str | None,
        model: str | None,
        route: str | None,
    ) -> VerificationSession:
        now = self._clock()
        session = VerificationSession(
            provider=provider,
            reason=signal.reason,
            action=signal.action,
            request_ids=[],
            model=model,
            route=route,
            created_at=now,
            updated_at=now,
            expires_at=now + self.ttl_seconds,
            attempts=1,
            last_error=signal.code,
        )
        session.add_request(request_id)
        self._sessions[session.id] = session
        self._events[session.id] = asyncio.Event()
        self._audit(
            "verification.requested",
            session,
            request_id=request_id,
            attempt=session.attempts,
        )
        self._record_metric("session")
        return session

    def _find_provider_session_locked(self, provider: str) -> VerificationSession | None:
        for session in reversed(list(self._sessions.values())):
            if session.provider == provider and not session.is_expired(self._clock()):
                return session
        return None

    def _get_locked(self, session_id: str) -> VerificationSession:
        session = self._sessions.get(session_id)
        if session is None:
            raise VerificationNotFound(session_id)
        return session

    def _refresh_expired_locked(self, session: VerificationSession) -> None:
        if session.is_active and session.is_expired(self._clock()):
            self._expire_locked(session)

    def _expire_locked(
        self,
        session: VerificationSession,
        *,
        actor: str = "system",
        schedule_resume: bool = True,
    ) -> None:
        session.touch(status=VerificationStatus.EXPIRED)
        session.last_error = "expired"
        self._events.setdefault(session.id, asyncio.Event()).set()
        self._audit("verification.expired", session, actor=actor, attempt=session.attempts)
        self._record_metric("expired")
        if schedule_resume and self._resume_callback is not None:
            task = asyncio.create_task(self._resume(session.provider))
            task.add_done_callback(
                lambda finished: finished.exception() if not finished.cancelled() else None
            )

    def _cleanup_locked(self) -> None:
        now = self._clock()
        prune_before = now - (self.ttl_seconds * 2)
        for session_id, session in list(self._sessions.items()):
            if session.is_active and session.is_expired(now):
                self._expire_locked(session)
            elif session.is_terminal and session.updated_at < prune_before:
                del self._sessions[session_id]
                self._events.pop(session_id, None)

    async def _cleanup_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(max(1.0, min(self.ttl_seconds / 4, 30.0)))
                await self.expire_stale()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - cleanup must never kill the gateway
                audit_logger.exception("verification cleanup failed")

    async def _resume(self, provider: str) -> None:
        callback = self._resume_callback
        if callback is None:
            return
        try:
            await callback(provider)
        except Exception:  # noqa: BLE001 - resume is best effort
            audit_logger.warning(
                "verification profile resume failed",
                extra={"event": "verification.resume_failed", "provider": provider},
            )

    def _record_metric(self, kind: str) -> None:
        if self.metrics is None:
            return
        if kind == "session":
            self.metrics.record_verification_session()
        elif kind == "completed":
            self.metrics.record_verification_completed()
        elif kind == "failed":
            self.metrics.record_verification_failed()
        elif kind == "expired":
            self.metrics.record_verification_expired()
        elif kind == "hold_timeout":
            self.metrics.record_verification_hold_timeout()

    def _audit(
        self,
        event: str,
        session: VerificationSession,
        *,
        actor: str | None = None,
        request_id: str | None = None,
        duration_ms: float | None = None,
        attempt: int | None = None,
    ) -> None:
        extra: dict[str, Any] = {
            "event": event,
            "verification_id": session.id,
            "provider": session.provider,
            "reason": session.reason.value,
            "action": session.action.value,
            "status": session.status.value,
            "model": session.model,
            "route": session.route,
            "request_id": request_id or (session.request_ids[-1] if session.request_ids else None),
            "duration_ms": duration_ms,
            "actor": actor,
            "attempt": attempt if attempt is not None else session.attempts,
        }
        audit_logger.info(
            event,
            extra={key: value for key, value in extra.items() if value is not None},
        )


def _outcome_for(session: VerificationSession) -> WaitOutcome:
    return {
        VerificationStatus.COMPLETED: WaitOutcome.COMPLETED,
        VerificationStatus.CANCELLED: WaitOutcome.CANCELLED,
        VerificationStatus.EXPIRED: WaitOutcome.EXPIRED,
        VerificationStatus.FAILED: WaitOutcome.FAILED,
    }.get(session.status, WaitOutcome.TIMEOUT)


async def _is_disconnected(request: Any) -> bool:
    if request is None:
        return False
    is_disconnected = getattr(request, "is_disconnected", None)
    if not callable(is_disconnected):
        return False
    try:
        return bool(await is_disconnected())
    except Exception:  # noqa: BLE001 - a closed receive channel means detached
        return True


__all__ = [
    "VerificationBroker",
    "VerificationNotFound",
    "VerificationStateError",
    "VerificationWaitResult",
    "WaitOutcome",
]
