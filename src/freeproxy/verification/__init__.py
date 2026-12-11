"""Human-in-the-loop verification of captcha/WAF/auth challenges.

The gateway never solves a challenge automatically, including GLM: it does not
mint ``captcha_verify_param``. For a manual challenge it pauses the request,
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
