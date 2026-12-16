from __future__ import annotations

import pytest

from freeproxy.verification.detector import classify_error
from freeproxy.verification.models import VerificationAction, VerificationReason


def signal(**kwargs):
    defaults = {"status_code": 503, "code": "captcha_failed"}
    defaults.update(kwargs)
    return classify_error(defaults.pop("provider", "glm"), **defaults)


@pytest.mark.parametrize(
    ("provider", "code", "body", "reason", "action"),
    [
        (
            "glm",
            "captcha_failed",
            "",
            VerificationReason.CAPTCHA,
            VerificationAction.NONE,
        ),
        (
            "glm",
            "upstream_auth_error",
            "",
            VerificationReason.AUTH,
            VerificationAction.NONE,
        ),
        (
            "glm",
            "provider_not_configured",
            "",
            VerificationReason.AUTH,
            VerificationAction.NONE,
        ),
        (
            "glm",
            "upstream_waf_blocked",
            "Just a moment",
            VerificationReason.WAF,
            VerificationAction.NONE,
        ),
        (
            "qwen",
            "upstream_waf_blocked",
            "",
            VerificationReason.WAF,
            VerificationAction.BROWSER_CAPTCHA,
        ),
        (
            "qwen",
            "upstream_auth_error",
            "",
            VerificationReason.AUTH,
            VerificationAction.BROWSER_LOGIN,
        ),
        (
            "deepseek",
            "upstream_session_error",
            "Token has expired",
            VerificationReason.AUTH,
            VerificationAction.BROWSER_LOGIN,
        ),
        (
            "arena",
            "captcha_failed",
            "Just a moment",
            VerificationReason.WAF,
            VerificationAction.BROWSER_CAPTCHA,
        ),
        ("giga", "upstream_auth_error", "", VerificationReason.AUTH, VerificationAction.ENV_CONFIG),
        (
            "giga",
            "provider_not_configured",
            "",
            VerificationReason.AUTH,
            VerificationAction.ENV_CONFIG,
        ),
    ],
)
def test_provider_code_mapping(provider, code, body, reason, action):
    result = classify_error(provider, status_code=503, code=code, body=body)
    assert result is not None
    assert result.reason is reason
    assert result.action is action


def test_glm_challenge_defaults_to_no_manual_action():
    result = classify_error(
        "glm",
        status_code=503,
        code="captcha_failed",
        body="GLM automatic captcha solving is not supported",
    )
    assert result is not None
    assert result.reason is VerificationReason.CAPTCHA
    assert result.action is VerificationAction.NONE


def test_glm_ip_waf_is_not_solvable_in_a_browser():
    result = classify_error(
        "glm",
        status_code=503,
        code="upstream_waf_blocked",
        body="chat.z.ai WAF blocked this IP; wait and retry later.",
    )
    assert result is not None
    assert result.reason is VerificationReason.WAF_IP
    assert result.action is VerificationAction.WAIT


def test_qwen_aliyun_punish_marker_is_waf():
    result = classify_error(
        "qwen",
        status_code=502,
        code="upstream_error",
        body="<html>_____tmd_____/punish</html>",
    )
    assert result is not None
    assert result.reason is VerificationReason.WAF
    assert result.action is VerificationAction.BROWSER_CAPTCHA


def test_explicit_native_fields_win_over_text():
    result = classify_error(
        "arena",
        status_code=403,
        code="captcha_failed",
        verification_reason="waf",
        verification_action="browser_captcha",
        body="plain error",
    )
    assert result is not None
    assert result.reason is VerificationReason.WAF
    assert result.action is VerificationAction.BROWSER_CAPTCHA


def test_unknown_reason_and_action_are_ignored():
    result = classify_error(
        "glm",
        status_code=503,
        code="captcha_failed",
        verification_reason="something-new",
        verification_action="auto-bypass",
    )
    assert result is not None
    assert result.reason is VerificationReason.CAPTCHA
    assert result.action is VerificationAction.NONE


def test_waf_ip_explicit_action_is_forced_to_wait():
    result = classify_error(
        "glm",
        status_code=405,
        code="upstream_waf_blocked",
        verification_reason="waf_ip",
        verification_action="browser_captcha",
    )
    assert result is not None
    assert result.action is VerificationAction.WAIT


def test_retryable_flag_is_preserved():
    result = classify_error(
        "glm",
        status_code=503,
        code="captcha_failed",
        verification_retryable=True,
    )
    assert result is not None
    assert result.retryable is True


@pytest.mark.parametrize(
    ("status", "code", "body"),
    [
        (200, "captcha_failed", "_____tmd_____"),
        (500, "upstream_error", "plain upstream failure"),
        (400, "invalid_model", "model name contains challenge"),
        (404, "model_not_found", "no such model"),
        (400, "invalid_request_error", "just a moment"),
        (503, "upstream_unavailable", "network timeout"),
        (429, "upstream_rate_limited", "slow down"),
    ],
)
def test_ordinary_errors_are_not_verification(status, code, body):
    assert classify_error("glm", status_code=status, code=code, body=body) is None


def test_empty_body_and_unknown_code_returns_none():
    assert classify_error("deepseek", status_code=500, code=None, body="") is None


def test_browser_unavailable_is_not_a_verification_signal():
    result = classify_error(
        "qwen",
        status_code=503,
        code="browser_unavailable",
        body=(
            '{"error":{"message":"Qwen browser could not start. '
            'Run `uv run playwright install chromium`."}}'
        ),
    )
    assert result is None


def test_provider_not_configured_preserves_code_and_explicit_browser_login():
    result = classify_error(
        "qwen",
        status_code=503,
        code="provider_not_configured",
        verification_reason="auth",
        verification_action="browser_login",
    )
    assert result is not None
    assert result.code == "provider_not_configured"
    assert result.reason is VerificationReason.AUTH
    assert result.action is VerificationAction.BROWSER_LOGIN
