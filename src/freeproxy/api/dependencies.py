from __future__ import annotations

import hashlib
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated
from urllib.parse import urlsplit, urlunsplit

from fastapi import Depends, Request

from ..auth_throttle import AuthThrottle, throttle_peer
from ..errors import AdminAuthorizationError, AuthenticationError, RateLimitExceeded
from ..rate_limit import ClientLimiter, ClientLimitResult


@dataclass(frozen=True)
class ClientIdentity:
    id: str
    label: str
    anonymous: bool


def _tokens_from_headers(request: Request) -> list[str]:
    tokens: list[str] = []
    authorization = request.headers.get("authorization", "").strip()
    if authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer" and value.strip():
            tokens.append(value.strip())
    api_key = request.headers.get("x-api-key", "").strip()
    if api_key and api_key not in tokens:
        tokens.append(api_key)
    return tokens


def _identity_from_token(token: str, *, anonymous: bool) -> ClientIdentity:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    label = "anonymous" if anonymous else f"key:{digest[:8]}"
    return ClientIdentity(id=digest[:16], label=label, anonymous=anonymous)


async def authenticate(request: Request) -> ClientIdentity:
    settings = request.app.state.settings
    configured = settings.api_key_list
    tokens = _tokens_from_headers(request)
    if any(len(token) > 4096 for token in tokens):
        raise AuthenticationError()

    if configured:
        for token in tokens:
            for expected in configured:
                if secrets.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
                    return _identity_from_token(token, anonymous=False)
        raise AuthenticationError()

    if not settings.allow_anonymous:
        raise AuthenticationError("API key required")

    # Anonymous identity is based on the peer address, never on a client-chosen
    # token: otherwise rotating Authorization headers would bypass per-client
    # limits. The global limit still applies behind a reverse proxy.
    client_host = request.client.host if request.client else "unknown"
    return _identity_from_token(f"anonymous:{client_host}", anonymous=True)


async def enforce_client_limits(
    request: Request,
    identity: Annotated[ClientIdentity, Depends(authenticate)],
) -> ClientLimitResult:
    limiter = request.app.state.client_limiter
    request.state.rate_limit_profile = request.app.state.client_policy.profile.value
    try:
        result = limiter.check(identity.id, anonymous=identity.anonymous)
    except RateLimitExceeded:
        request.app.state.metrics.record_client_rate_limit()
        raise
    request.state.rate_limit_headers = result.headers()
    return result


@dataclass
class ClientConcurrencyLease:
    """Mutable lease for one request's client-concurrency slot.

    The HTTP dependency normally holds the slot for the whole request. A HITL
    hold is different: the request is parked, so the slot is released and then
    reacquired before the upstream retry. The lease makes both the dependency
    cleanup and the proxy release idempotent, and never allows two concurrent
    requests of the same client to hold more slots than the limit.
    """

    limiter: ClientLimiter
    client_id: str
    held: bool = False

    def acquire(self) -> None:
        if self.held:
            return
        self.limiter.acquire_concurrency(self.client_id)
        self.held = True

    def release(self) -> None:
        if not self.held:
            return
        self.held = False
        self.limiter.release_concurrency(self.client_id)


async def enforce_client_concurrency(
    request: Request,
    identity: Annotated[ClientIdentity, Depends(authenticate)],
) -> AsyncIterator[None]:
    limiter = request.app.state.client_limiter
    lease = ClientConcurrencyLease(limiter=limiter, client_id=identity.id)
    lease.acquire()
    request.state.client_concurrency_lease = lease
    try:
        yield
    finally:
        lease.release()


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})
_PROXY_MARKER_HEADERS = (
    "forwarded",
    "x-forwarded-for",
    "x-real-ip",
    "cf-connecting-ip",
    "true-client-ip",
    "x-client-ip",
)


def _loopback_expected_origin(request: Request) -> str:
    """Expected Origin for keyless loopback safe requests.

    The scheme comes from the request scope (``base_url``), never from
    ``X-Forwarded-Proto``: keyless loopback mode ignores proxy headers.
    """
    base = urlsplit(str(request.base_url))
    return urlunsplit((base.scheme, base.netloc, "", "", "")).rstrip("/")


def loopback_admin_violation(request: Request) -> str | None:
    """Return why this request is not a trusted loopback admin request.

    The check is shared by ``/admin`` and the local UI.  Any forwarding/proxy
    marker header is rejected because a reverse proxy without an admin key
    must not turn the loopback-only mode into a network-exposed one.  Safe
    methods must also come from the loopback origin itself: a foreign
    ``Origin`` (including ``null``) is a cross-site browser request.
    """
    forwarded = any(request.headers.get(name) for name in _PROXY_MARKER_HEADERS)
    peer = request.client.host if request.client else ""
    host_header = request.headers.get("host", "")
    host_name = urlsplit(f"//{host_header}").hostname or ""
    if forwarded or peer not in _LOOPBACK_HOSTS or host_name not in _LOOPBACK_HOSTS:
        return (
            "Admin endpoints are loopback-only when FP_ADMIN_API_KEY is not set; "
            "set FP_ADMIN_API_KEY when using a reverse proxy or custom hostname"
        )
    if request.method.upper() in {"GET", "HEAD", "OPTIONS"}:
        origin = (request.headers.get("origin") or "").strip()
        if origin and (
            origin.lower() == "null" or origin.rstrip("/") != _loopback_expected_origin(request)
        ):
            return (
                "Loopback admin requests must not come from a cross-site Origin; "
                "open the UI directly on the loopback address"
            )
    return None


def _admin_throttle(request: Request) -> AuthThrottle:
    throttle = getattr(request.app.state, "admin_auth_throttle", None)
    if throttle is None:
        throttle = AuthThrottle()
        request.app.state.admin_auth_throttle = throttle
    return throttle


async def require_admin(request: Request) -> None:
    settings = request.app.state.settings
    if settings.admin_key:
        peer = throttle_peer(
            request,
            trust_proxy_headers=settings.trust_proxy_headers,
            admin_key=settings.admin_key,
            trusted_proxies=settings.trusted_proxy_networks,
        )
        throttle = _admin_throttle(request)
        if not throttle.consume(peer):
            raise RateLimitExceeded(
                "Too many failed admin authentication attempts",
                retry_after=60,
                scope="admin",
            )
        candidates = _tokens_from_headers(request)
        admin_header = request.headers.get("x-admin-key", "").strip()
        if admin_header:
            candidates.append(admin_header)
        valid = any(
            secrets.compare_digest(candidate.encode("utf-8"), settings.admin_key.encode("utf-8"))
            for candidate in candidates
        )
        if not valid:
            raise AdminAuthorizationError()
        throttle.clear(peer)
        return

    if not settings.local_ui:
        raise AdminAuthorizationError(
            "Admin endpoints are disabled without FP_ADMIN_API_KEY; set it, or set "
            "FP_LOCAL_UI=1 for loopback-only access"
        )

    violation = loopback_admin_violation(request)
    if violation is not None:
        raise AdminAuthorizationError(violation)
    # A browser cannot send this header on a simple cross-site request without
    # a CORS preflight, which blocks loopback CSRF.
    if request.method not in {"GET", "HEAD", "OPTIONS"} and request.headers.get(
        "x-freeproxy-admin", ""
    ).strip().lower() not in {"1", "true", "yes"}:
        raise AdminAuthorizationError(
            "State-changing admin requests require FP_ADMIN_API_KEY or X-FreeProxy-Admin: true"
        )
