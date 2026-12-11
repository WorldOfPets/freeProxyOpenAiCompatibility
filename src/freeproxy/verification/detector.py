"""Classify an upstream error as a human-verification signal.

The detector is intentionally conservative: it only inspects the structured
error code/reason/action emitted by the native providers plus a short list of
challenge markers. It never parses prompts, messages or request bodies.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .models import (
    ACTION_VALUES,
    REASON_VALUES,
    VerificationAction,
    VerificationReason,
)

# Challenge markers are matched case-insensitively in the *error* body only.
_WAF_IP_MARKERS = (
    "blocked as it may cause potential",
    "waf blocked this ip",
    "ip has been blocked",
    "ip is blocked",
    "access denied by policy",
)
_WAF_MARKERS = (
    "_____tmd_____",
    "punish",
    "just a moment",
    "cf-chl",
    "cf_chl",
    "cloudflare",
    "recaptcha",
    "access verification",
    "verify you are human",
)
_CAPTCHA_MARKERS = (
    "captcha",
    "verifycaptcha",
    "slider verification",
    "verification code",
)
_AUTH_MARKERS = (
    "not authenticated",
    "token has expired",
    "session expired",
    "session is invalid",
    "unauthorized",
    "login required",
    "invalid token",
    "auth store is unreadable",
)
# Bodies of errors that are definitively about the request, not the session.
_REQUEST_ERROR_CODES = frozenset(
    {
        "invalid_request_error",
        "invalid_model",
        "model_not_found",
        "malformed_tool_call",
        "max_tokens_too_large",
        "payload_too_large",
    }
)


@dataclass(frozen=True)
class VerificationSignal:
    reason: VerificationReason
    action: VerificationAction
    code: str
    retryable: bool = False


def _text(body: Any) -> str:
    if isinstance(body, bytes):
        return body.decode("utf-8", "replace").lower()
    if isinstance(body, str):
        return body.lower()
    return ""


def _first_marker(text: str, markers: tuple[str, ...]) -> str | None:
    for marker in markers:
        if marker in text:
            return marker
    return None


def _action_for(reason: VerificationReason) -> VerificationAction:
    if reason in {VerificationReason.CAPTCHA, VerificationReason.WAF}:
        return VerificationAction.BROWSER_CAPTCHA
    if reason is VerificationReason.AUTH:
        return VerificationAction.BROWSER_LOGIN
    return VerificationAction.WAIT


def classify_error(
    provider: str,
    *,
    status_code: int,
    code: str | None = None,
    verification_reason: str | None = None,
    verification_action: str | None = None,
    verification_retryable: bool | None = None,
    body: Any = "",
) -> VerificationSignal | None:
    """Return a :class:`VerificationSignal` or ``None`` for ordinary errors.

    ``verification_reason``/``verification_action`` come from the native
    provider's JSON error and win over text heuristics.
    """
    if status_code < 300:
        return None

    reason: VerificationReason | None = None
    action: VerificationAction | None = None
    if verification_reason in REASON_VALUES:
        reason = VerificationReason(verification_reason)
    if verification_action in ACTION_VALUES:
        action = VerificationAction(verification_action)
    if provider == "giga" and reason is VerificationReason.AUTH:
        # GigaChat uses OAuth, not a browser profile: the only fix is env config.
        action = VerificationAction.ENV_CONFIG

    text = _text(body)
    normalized_code = (code or "").strip()

    if reason is None:
        if _first_marker(text, _WAF_IP_MARKERS) or (
            normalized_code == "upstream_waf_blocked" and status_code == 405
        ):
            reason = VerificationReason.WAF_IP
        elif _first_marker(text, _WAF_MARKERS):
            reason = VerificationReason.WAF
        elif normalized_code == "upstream_waf_blocked":
            # Browser-driven providers use this code when the page itself is
            # challenged; without IP-block wording a browser may still fix it.
            reason = VerificationReason.WAF
        elif _first_marker(text, _CAPTCHA_MARKERS) or normalized_code == "captcha_failed":
            reason = VerificationReason.CAPTCHA
        elif normalized_code in {"upstream_auth_error", "provider_not_configured"} or (
            _first_marker(text, _AUTH_MARKERS)
        ):
            reason = VerificationReason.AUTH
        elif normalized_code in {"captcha_required", "waf_challenge", "auth_required"}:
            reason = {
                "captcha_required": VerificationReason.CAPTCHA,
                "waf_challenge": VerificationReason.WAF,
                "auth_required": VerificationReason.AUTH,
            }[normalized_code]
        else:
            return None

    if normalized_code in _REQUEST_ERROR_CODES and not (verification_reason or verification_action):
        # A request/model error that happens to mention "challenge" is not a
        # verification problem for the whole provider session.
        return None

    if action is None:
        if provider == "glm" and reason in {
            VerificationReason.CAPTCHA,
            VerificationReason.AUTH,
            VerificationReason.WAF,
        }:
            # FreeProxyAPI does not solve or mint GLM captchas, and neither a
            # browser login nor a browser WAF challenge can make native GLM
            # chat-capable. No manual step helps, so the signal is non-parkable
            # and goes straight to alias fallback. WAF_IP stays a separate
            # network-level WAIT below.
            action = VerificationAction.NONE
        else:
            action = _action_for(reason)
    if provider == "giga" and reason is VerificationReason.AUTH:
        action = VerificationAction.ENV_CONFIG
    if reason is VerificationReason.WAF_IP and action is VerificationAction.BROWSER_CAPTCHA:
        # An IP-level WAF block cannot be solved in a browser profile.
        action = VerificationAction.WAIT

    return VerificationSignal(
        reason=reason,
        action=action,
        code=normalized_code or reason.value,
        retryable=bool(verification_retryable),
    )
