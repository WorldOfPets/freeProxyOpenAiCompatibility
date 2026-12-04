from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any


class VerificationReason(StrEnum):
    """Why the upstream stopped serving the request."""

    CAPTCHA = "captcha"
    WAF = "waf"
    AUTH = "auth"
    WAF_IP = "waf_ip"


class VerificationAction(StrEnum):
    """What a human can do about it."""

    BROWSER_CAPTCHA = "browser_captcha"
    BROWSER_LOGIN = "browser_login"
    ENV_CONFIG = "env_config"
    WAIT = "wait"
    NONE = "none"


class VerificationStatus(StrEnum):
    PENDING = "pending"
    AWAITING_HUMAN = "awaiting_human"
    VERIFYING = "verifying"
    COMPLETED = "completed"
    FAILED = "failed"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


ACTIVE_STATUSES = frozenset(
    {
        VerificationStatus.PENDING,
        VerificationStatus.AWAITING_HUMAN,
        VerificationStatus.VERIFYING,
    }
)
TERMINAL_STATUSES = frozenset(
    {
        VerificationStatus.COMPLETED,
        VerificationStatus.FAILED,
        VerificationStatus.EXPIRED,
        VerificationStatus.CANCELLED,
    }
)

# Only these reasons/actions may cross the process boundary. Unknown values
# from a native provider are ignored by the detector instead of being trusted.
REASON_VALUES = frozenset(reason.value for reason in VerificationReason)
ACTION_VALUES = frozenset(action.value for action in VerificationAction)


def _iso(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return (
        datetime.fromtimestamp(timestamp, tz=UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def new_session_id() -> str:
    return "ver_" + secrets.token_hex(12)


@dataclass
class VerificationSession:
    """One in-memory verification request.

    Deliberately contains no tokens, cookies, prompts or filesystem paths: the
    object is returned by admin endpoints and rendered by the CLI.
    """

    provider: str
    reason: VerificationReason
    action: VerificationAction
    id: str = field(default_factory=new_session_id)
    status: VerificationStatus = VerificationStatus.PENDING
    request_ids: list[str] = field(default_factory=list)
    model: str | None = None
    route: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    attempts: int = 1
    last_error: str = ""
    waiters: int = 0

    def touch(self, *, status: VerificationStatus | None = None) -> None:
        if status is not None:
            self.status = status
        self.updated_at = time.time()

    def add_request(self, request_id: str | None) -> None:
        if not request_id:
            return
        if request_id not in self.request_ids:
            self.request_ids.append(request_id)
            # Bound the audit trail; a noisy alias must not grow the session.
            del self.request_ids[:-20]

    @property
    def is_active(self) -> bool:
        return self.status in ACTIVE_STATUSES

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    def is_expired(self, now: float | None = None) -> bool:
        return (now if now is not None else time.time()) >= self.expires_at

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "provider": self.provider,
            "reason": self.reason.value,
            "action": self.action.value,
            "status": self.status.value,
            "request_ids": list(self.request_ids),
            "model": self.model,
            "route": self.route,
            "created_at": _iso(self.created_at),
            "updated_at": _iso(self.updated_at),
            "expires_at": _iso(self.expires_at),
            "attempts": self.attempts,
            "last_error": self.last_error or None,
            "waiters": self.waiters,
        }

    def command(self) -> str | None:
        if not self.is_active:
            return None
        if self.action in {VerificationAction.BROWSER_CAPTCHA, VerificationAction.BROWSER_LOGIN}:
            return f"uv run freeproxy-verify --session {self.id}"
        return None
