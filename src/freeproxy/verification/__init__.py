"""Human-in-the-loop verification of captcha/WAF/auth challenges.

By default, the gateway does not solve a challenge automatically; the legacy
GLM captcha solver is an explicit, default-off exception. It pauses the request,
records an in-memory session and points the operator to the existing browser
login flow (``freeproxy-auth`` / ``freeproxy-verify``). See
``docs/verification.md``.
"""

from __future__ import annotations

from .broker import VerificationBroker, VerificationWaitResult, WaitOutcome
from .detector import VerificationSignal, classify_error
from .models import (
    VerificationAction,
    VerificationReason,
    VerificationSession,
    VerificationStatus,
)

__all__ = [
    "VerificationAction",
    "VerificationBroker",
    "VerificationReason",
    "VerificationSession",
    "VerificationSignal",
    "VerificationStatus",
    "VerificationWaitResult",
    "WaitOutcome",
    "classify_error",
]
