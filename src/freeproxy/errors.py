from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx
from fastapi.responses import JSONResponse

from .verification.instructions import error_code_for, hint_for, reason_label
from .verification.models import VerificationAction, VerificationReason

AUTHENTICATION_HINT = (
    "Send a client key from FP_API_KEYS as `Authorization: Bearer <key>`. "
    "Run `freeproxy-doctor` if the gateway rejects it."
)
ADMIN_HINT = "Use X-Admin-Key with FP_ADMIN_API_KEY."
MODEL_NOT_FOUND_HINT = "Call `GET /v1/models`; model IDs are case-sensitive."
PROVIDER_NOT_FOUND_HINT = "Call `GET /v1/models`; provider IDs are case-sensitive."
PAYLOAD_TOO_LARGE_HINT = "Reduce the request body or split the conversation."
PROVIDER_UNAVAILABLE_HINT = (
    "Check provider auth with `uv run freeproxy-auth status` and `freeproxy-doctor`; "
    "the provider may be in cooldown."
)
RATE_LIMIT_HINT = "Retry shortly; reduce concurrency."
EGRESS_ALLOWLIST_HINT = (
    "Add the destination host to the provider's egress_allow_hosts in "
    "config/providers.json, or set egress_allow_hosts to null to allow every host."
)


class ProxyError(Exception):
    """Base error with an OpenAI-compatible representation."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 500,
        code: str = "internal_error",
        error_type: str = "api_error",
        retry_after: int | None = None,
        headers: Mapping[str, str] | None = None,
        provider: str | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.error_type = error_type
        self.retry_after = retry_after
        self.headers = dict(headers or {})
        self.provider = provider
        self.hint = hint.strip() if hint and hint.strip() else None
        if retry_after is not None:
            self.headers.setdefault("Retry-After", str(max(1, retry_after)))

    def payload(self) -> dict[str, Any]:
        error: dict[str, Any] = {
            "message": self.message,
            "type": self.error_type,
            "code": self.code,
            "param": None,
        }
        if self.provider:
            error["provider"] = self.provider
        if self.hint:
            error["hint"] = self.hint
        return {"error": error}

    def response(self) -> JSONResponse:
        return JSONResponse(
            status_code=self.status_code,
            content=self.payload(),
            headers=self.headers,
        )


class AuthenticationError(ProxyError):
    def __init__(self, message: str = "Invalid or missing API key") -> None:
        super().__init__(
            message,
            status_code=401,
            code="invalid_api_key",
            error_type="authentication_error",
            headers={"WWW-Authenticate": "Bearer"},
            hint=AUTHENTICATION_HINT,
        )


class AdminAuthorizationError(ProxyError):
    def __init__(self, message: str = "Admin access denied") -> None:
        super().__init__(
            message,
            status_code=403,
            code="admin_forbidden",
            error_type="permission_error",
            hint=ADMIN_HINT,
        )


class InvalidRequest(ProxyError):
    def __init__(self, message: str, *, code: str = "invalid_request_error") -> None:
        super().__init__(
            message,
            status_code=400,
            code=code,
            error_type="invalid_request_error",
        )


class RequestTimeout(ProxyError):
    def __init__(self, message: str = "Timed out while reading the request body") -> None:
        super().__init__(
            message,
            status_code=408,
            code="request_timeout",
            error_type="invalid_request_error",
        )


class PayloadTooLarge(ProxyError):
    def __init__(self, limit: int) -> None:
        super().__init__(
            f"Request body exceeds the {limit} byte limit",
            status_code=413,
            code="payload_too_large",
            error_type="invalid_request_error",
            hint=PAYLOAD_TOO_LARGE_HINT,
        )


class TooManyChunks(ProxyError):
    """Body-limit failure for chunked requests with too many fragments."""

    def __init__(self, limit: int = 10_000) -> None:
        super().__init__(
            f"Request body uses more than {limit} chunks",
            status_code=413,
            code="request_too_many_chunks",
            error_type="invalid_request_error",
            hint=PAYLOAD_TOO_LARGE_HINT,
        )


class ModelNotFound(ProxyError):
    def __init__(self, model: str) -> None:
        super().__init__(
            f"Model '{model}' is not available through this gateway",
            status_code=404,
            code="model_not_found",
            error_type="invalid_request_error",
            hint=MODEL_NOT_FOUND_HINT,
        )


class ProviderNotFound(ProxyError):
    def __init__(self, provider: str) -> None:
        super().__init__(
            f"Provider '{provider}' is not configured",
            status_code=404,
            code="provider_not_found",
            error_type="invalid_request_error",
            hint=PROVIDER_NOT_FOUND_HINT,
        )


class RateLimitExceeded(ProxyError):
    def __init__(
        self,
        message: str,
        *,
        retry_after: int | None = None,
        scope: str,
        headers: Mapping[str, str] | None = None,
        provider: str | None = None,
    ) -> None:
        merged = dict(headers or {})
        merged.setdefault("X-RateLimit-Scope", scope)
        hint = (
            f"Retry after {max(1, retry_after)}s; reduce concurrency or use a lower request rate."
            if retry_after is not None
            else RATE_LIMIT_HINT
        )
        super().__init__(
            message,
            status_code=429,
            code="rate_limit_exceeded",
            error_type="rate_limit_error",
            retry_after=retry_after,
            headers=merged,
            provider=provider,
            hint=hint,
        )
        self.scope = scope


class ProviderUnavailable(ProxyError):
    def __init__(
        self,
        message: str,
        *,
        provider: str,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=503,
            code="provider_unavailable",
            error_type="service_unavailable_error",
            retry_after=retry_after,
            provider=provider,
            hint=PROVIDER_UNAVAILABLE_HINT,
        )


class ProviderBusy(ProxyError):
    def __init__(self, provider: str, retry_after: int = 2, *, message: str | None = None) -> None:
        super().__init__(
            message or f"Provider '{provider}' is at its concurrency limit; retry shortly",
            status_code=503,
            code="provider_busy",
            error_type="service_unavailable_error",
            retry_after=retry_after,
            provider=provider,
            hint=PROVIDER_UNAVAILABLE_HINT,
        )


class VerificationParkedLimit(ProviderBusy):
    """The client already holds its maximum number of parked verification requests."""

    def __init__(self, provider: str, *, limit: int, retry_after: int = 2) -> None:
        super().__init__(
            provider,
            retry_after,
            message=(
                f"Client already has {limit} parked verification requests "
                "(FP_VERIFICATION_MAX_PARKED_PER_CLIENT); retry after they complete"
            ),
        )


class GatewayBusy(ProxyError):
    def __init__(self, retry_after: int = 2) -> None:
        super().__init__(
            "The gateway is at its concurrency limit; retry shortly",
            status_code=503,
            code="gateway_busy",
            error_type="service_unavailable_error",
            retry_after=retry_after,
        )


class ChatBusy(ProxyError):
    """Another request still holds the sticky upstream chat for this conversation."""

    def __init__(self, provider: str, retry_after: int = 2) -> None:
        super().__init__(
            f"Conversation for provider '{provider}' is busy with another request; retry shortly",
            status_code=429,
            code="chat_busy",
            error_type="rate_limit_error",
            retry_after=retry_after,
            provider=provider,
            hint=RATE_LIMIT_HINT,
        )


class GatewayPaused(ProxyError):
    """The operator paused the gateway for new client API requests."""

    def __init__(self) -> None:
        super().__init__(
            "Gateway is paused by the operator",
            status_code=503,
            code="gateway_paused",
            error_type="service_unavailable_error",
            retry_after=30,
            headers={"Cache-Control": "no-store"},
        )


class UpstreamError(ProxyError):
    def __init__(
        self,
        message: str,
        *,
        provider: str,
        status_code: int = 502,
        code: str = "upstream_error",
        retry_after: int | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            code=code,
            error_type="upstream_error",
            retry_after=retry_after,
            provider=provider,
        )


class VerificationRequired(ProxyError):
    """The upstream needs a human before this request can continue."""

    def __init__(
        self,
        *,
        provider: str,
        reason: VerificationReason | str,
        action: VerificationAction | str,
        instruction: str,
        session_id: str | None = None,
        status: str = "pending",
        expires_at: str | None = None,
        command: str | None = None,
        retry_after: int = 5,
        hint: str | None = None,
        message: str | None = None,
    ) -> None:
        reason_value = VerificationReason(reason)
        action_value = VerificationAction(action)
        headers: dict[str, str] = {
            "X-FreeProxy-Verification-Reason": reason_value.value,
        }
        if session_id:
            headers["X-FreeProxy-Verification"] = session_id
        verification: dict[str, Any] = {
            "id": session_id,
            "reason": reason_value.value,
            "action": action_value.value,
            "status": status,
            "expires_at": expires_at,
            "command": command,
            "instruction": instruction,
        }
        super().__init__(
            message
            or f"Provider '{provider}' requires manual verification: {reason_label(reason_value)}",
            status_code=503,
            code=error_code_for(reason_value),
            error_type="verification_required",
            retry_after=retry_after,
            headers=headers,
            provider=provider,
            hint=hint or hint_for(provider, reason_value, action_value),
        )
        self.verification = verification

    def payload(self) -> dict[str, Any]:
        payload = super().payload()
        payload["error"]["verification"] = self.verification
        return payload


class VerificationNotFound(ProxyError):
    def __init__(self, session_id: str) -> None:
        super().__init__(
            f"Verification session '{session_id}' was not found",
            status_code=404,
            code="verification_not_found",
            error_type="invalid_request_error",
        )


class VerificationConflict(ProxyError):
    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            status_code=409,
            code="verification_conflict",
            error_type="invalid_request_error",
            hint="Check GET /admin/verifications/{id} and retry the action.",
        )


class EgressDestinationDenied(ProxyError, httpx.ProxyError):
    """The provider allowlist forbids routing this destination through egress.

    It doubles as an ``httpx.ProxyError`` (and therefore an
    ``httpx.HTTPError``) so it propagates through httpx clients unchanged and
    native providers can map it to their own error envelope.
    """

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        host: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=403,
            code="egress_destination_denied",
            error_type="permission_error",
            provider=provider,
            hint=EGRESS_ALLOWLIST_HINT,
        )
        self.host = host


class ConfigurationError(RuntimeError):
    """Raised when configuration cannot be loaded safely."""
