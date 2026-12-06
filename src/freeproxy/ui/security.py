from __future__ import annotations

import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated
from urllib.parse import urlsplit, urlunsplit

from fastapi import Depends, Request
from starlette.datastructures import MutableHeaders
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..api.dependencies import loopback_admin_violation
from .errors import UIError

SESSION_COOKIE = "fp_ui_session"
SESSION_TTL_SECONDS = 8 * 60 * 60
SESSION_IDLE_TTL_SECONDS = 30 * 60
MAX_SESSIONS = 256
LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 60.0

CSP_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; "
    "frame-ancestors 'none'"
)
UI_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("content-security-policy", CSP_POLICY),
    ("x-content-type-options", "nosniff"),
    ("referrer-policy", "no-referrer"),
    ("x-frame-options", "DENY"),
    ("permissions-policy", "camera=(), microphone=(), geolocation=()"),
    ("cross-origin-opener-policy", "same-origin"),
    ("cross-origin-resource-policy", "same-origin"),
    ("cache-control", "no-store"),
)
_SAFE_FETCH_SITES = frozenset({"same-origin", "none"})
_TRUSTED_PROXY_PEERS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})


class UISessionCapacityError(RuntimeError):
    """Raised when every session slot is occupied by an authenticated session.

    Authenticated sessions are never evicted to make room for anonymous
    pre-auth sessions: otherwise a flood of ``GET /ui`` would silently log the
    operator out.
    """


@dataclass
class UISession:
    id: str
    csrf_token: str
    created_at: float
    expires_at: float
    last_seen_at: float = 0.0
    authenticated: bool = False

    def is_expired(self, now: float, idle_ttl_seconds: float) -> bool:
        return self.expires_at <= now or now - self.last_seen_at > idle_ttl_seconds


class UISessionStore:
    """In-memory server-side sessions with TTL and a hard size cap.

    The cookie only carries an opaque random ID; the CSRF token and the
    authentication flag stay on the server.  ``rotate`` deletes the previous
    entry so a pre-auth/login session fixation cannot survive a successful
    login.
    """

    def __init__(
        self,
        *,
        ttl_seconds: int = SESSION_TTL_SECONDS,
        idle_ttl_seconds: int = SESSION_IDLE_TTL_SECONDS,
        max_sessions: int = MAX_SESSIONS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.idle_ttl_seconds = max(1, idle_ttl_seconds)
        self.max_sessions = max(1, max_sessions)
        self._clock = clock
        self._sessions: dict[str, UISession] = {}
        self._lock = threading.Lock()

    def _prune_locked(self, now: float) -> None:
        expired = [
            session_id
            for session_id, item in self._sessions.items()
            if item.is_expired(now, self.idle_ttl_seconds)
        ]
        for session_id in expired:
            self._sessions.pop(session_id, None)

    def _evict_locked(self) -> None:
        while len(self._sessions) >= self.max_sessions:
            unauthenticated = [
                session_id for session_id, item in self._sessions.items() if not item.authenticated
            ]
            if not unauthenticated:
                raise UISessionCapacityError(
                    "session capacity is reserved for authenticated sessions"
                )
            oldest = min(
                unauthenticated,
                key=lambda session_id: self._sessions[session_id].expires_at,
            )
            self._sessions.pop(oldest, None)

    def create(self, *, authenticated: bool = False) -> UISession:
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            self._evict_locked()
            session = UISession(
                id=secrets.token_urlsafe(32),
                csrf_token=secrets.token_urlsafe(32),
                created_at=now,
                expires_at=now + self.ttl_seconds,
                last_seen_at=now,
                authenticated=authenticated,
            )
            self._sessions[session.id] = session
            return session

    def get(self, session_id: str | None) -> UISession | None:
        if not session_id:
            return None
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            session = self._sessions.get(session_id)
            if session is not None:
                session.last_seen_at = now
            return session

    def rotate(self, session_id: str | None, *, authenticated: bool) -> UISession:
        if session_id:
            with self._lock:
                self._sessions.pop(session_id, None)
        return self.create(authenticated=authenticated)

    def delete(self, session_id: str | None) -> None:
        if not session_id:
            return
        with self._lock:
            self._sessions.pop(session_id, None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)


class LoginThrottle:
    """Per-peer-IP failure window for the login form.

    ``X-Forwarded-For`` and ``Forwarded`` are intentionally ignored: they are
    client-controlled unless a reverse proxy is trusted, and trusting them
    would let an attacker rotate the throttle key. ``consume`` performs the
    prune/check/record step under one lock so concurrent logins cannot exceed
    the configured budget.
    """

    def __init__(
        self,
        *,
        max_failures: int = LOGIN_MAX_FAILURES,
        window_seconds: float = LOGIN_WINDOW_SECONDS,
        max_peers: int = 1024,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_failures = max(1, max_failures)
        self.window_seconds = window_seconds
        self.max_peers = max(1, max_peers)
        self._clock = clock
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _prune_locked(self, key: str, now: float) -> deque[float]:
        failures = self._failures.get(key)
        if failures is None:
            return deque()
        cutoff = now - self.window_seconds
        while failures and failures[0] <= cutoff:
            failures.popleft()
        if not failures:
            self._failures.pop(key, None)
        return failures

    def _prune_all_locked(self, now: float) -> None:
        for key in list(self._failures):
            self._prune_locked(key, now)

    def _evict_oldest_locked(self) -> None:
        if not self._failures:
            return
        oldest = min(self._failures, key=lambda key: self._failures[key][-1])
        self._failures.pop(oldest, None)

    def consume(self, peer: str) -> bool:
        """Atomically check and record one login attempt for *peer*."""
        now = self._clock()
        with self._lock:
            failures = self._prune_locked(peer, now)
            if len(failures) >= self.max_failures:
                return False
            if peer not in self._failures:
                self._prune_all_locked(now)
                if len(self._failures) >= self.max_peers:
                    self._evict_oldest_locked()
            failures.append(now)
            self._failures[peer] = failures
            return True

    def clear(self, peer: str) -> None:
        with self._lock:
            self._failures.pop(peer, None)


def peer_address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def session_from_request(request: Request) -> UISession | None:
    store: UISessionStore | None = getattr(request.app.state, "ui_sessions", None)
    if store is None:
        return None
    return store.get(request.cookies.get(SESSION_COOKIE))


def request_is_https(request: Request) -> bool:
    """True for direct TLS or a trusted loopback TLS proxy in admin-key mode."""
    if request.url.scheme == "https":
        return True
    return _forwarded_proto(request) == "https"


def _forwarded_proto(request: Request) -> str | None:
    """Return a trusted ``X-Forwarded-Proto`` value, or ``None``.

    The header is only trusted when an admin key is configured and the direct
    peer is loopback (a local reverse proxy). A remote client cannot influence
    Origin validation or cookie security by sending the header itself.
    """
    if not request.app.state.settings.admin_key:
        return None
    if peer_address(request) not in _TRUSTED_PROXY_PEERS:
        return None
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    return forwarded if forwarded in {"http", "https"} else None


def set_session_cookie(response: Response, request: Request, session: UISession) -> None:
    secure = request_is_https(request)
    response.set_cookie(
        SESSION_COOKIE,
        session.id,
        max_age=SESSION_TTL_SECONDS,
        path="/ui",
        httponly=True,
        samesite="lax",
        secure=secure,
    )


def clear_session_cookie(response: Response, *, secure: bool = False) -> None:
    response.delete_cookie(
        SESSION_COOKIE,
        path="/ui",
        httponly=True,
        samesite="lax",
        secure=secure,
    )


async def require_ui_access(request: Request) -> None:
    """Reject non-loopback access when no admin key is configured."""
    settings = request.app.state.settings
    if settings.admin_key:
        return
    if loopback_admin_violation(request) is not None:
        raise UIError(
            "UI доступен только с loopback-адреса, пока не задан FP_ADMIN_API_KEY.",
            status_code=403,
            code="ui_forbidden",
        )


async def require_session(request: Request) -> UISession:
    session = session_from_request(request)
    if session is None:
        raise UIError(
            "Сессия истекла или отсутствует. Обновите страницу.",
            status_code=401,
            code="session_required",
        )
    return session


async def require_authenticated(request: Request) -> UISession:
    session = await require_session(request)
    if request.app.state.settings.admin_key and not session.authenticated:
        raise UIError(
            "Требуется вход в UI.",
            status_code=401,
            code="not_authenticated",
        )
    return session


def _expected_origin(request: Request) -> str:
    """Expected browser Origin, honouring a trusted TLS proxy's scheme.

    ``uvicorn`` is started with ``proxy_headers=False``, so a TLS reverse proxy
    that terminates HTTPS before the gateway is seen as ``http``. The
    ``X-Forwarded-Proto`` header is only consulted for a loopback proxy peer in
    admin-key mode: in loopback mode such forwarding headers are rejected
    outright and a cross-site form cannot set a custom header anyway.
    """
    base = urlsplit(str(request.base_url))
    scheme = _forwarded_proto(request) or base.scheme
    return urlunsplit((scheme, base.netloc, "", "", "")).rstrip("/")


def _check_origin(request: Request) -> None:
    origin = (request.headers.get("origin") or "").strip()
    # ``Origin: null`` is not a verifiable origin: Chromium sends it for
    # native form POSTs under ``Referrer-Policy: no-referrer`` and for
    # opaque/sandboxed contexts. It is not a bypass because ``validate_csrf``
    # still requires the per-session token; a cross-site form instead sends
    # ``Origin: https://attacker`` (or a distinct scheme/host) and is rejected
    # below. Arbitrary Origin values remain forbidden.
    if origin and origin.lower() != "null" and origin.rstrip("/") != _expected_origin(request):
        raise UIError(
            "Запрос отклонён: несовпадение Origin.",
            status_code=403,
            code="origin_rejected",
        )
    fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if fetch_site and fetch_site not in _SAFE_FETCH_SITES:
        raise UIError(
            "Запрос отклонён: cross-site запрос.",
            status_code=403,
            code="origin_rejected",
        )


def validate_csrf(request: Request, session: UISession, token: str | None) -> None:
    _check_origin(request)
    if not token or not secrets.compare_digest(
        token.encode("utf-8", "ignore"), session.csrf_token.encode("utf-8")
    ):
        raise UIError(
            "Неверный или отсутствующий CSRF-токен.",
            status_code=403,
            code="csrf_failed",
        )


async def require_csrf(
    request: Request,
    session: Annotated[UISession, Depends(require_authenticated)],
) -> UISession:
    validate_csrf(request, session, request.headers.get("x-csrf-token"))
    return session


class UISecurityHeadersMiddleware:
    """Attach the strict UI security headers without buffering the body.

    This is a pure ASGI middleware so SSE responses keep streaming.  Only
    ``/ui`` and ``/ui/*`` are affected; ``/docs``, ``/v1`` and ``/admin`` keep
    their existing headers.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if path != "/ui" and not path.startswith("/ui/"):
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in UI_SECURITY_HEADERS:
                    headers[name] = value
            await send(message)

        await self.app(scope, receive, send_wrapper)


__all__ = [
    "CSP_POLICY",
    "LOGIN_MAX_FAILURES",
    "LOGIN_WINDOW_SECONDS",
    "MAX_SESSIONS",
    "SESSION_COOKIE",
    "SESSION_IDLE_TTL_SECONDS",
    "SESSION_TTL_SECONDS",
    "UISecurityHeadersMiddleware",
    "UISession",
    "UISessionCapacityError",
    "UISessionStore",
    "LoginThrottle",
    "clear_session_cookie",
    "peer_address",
    "require_authenticated",
    "require_csrf",
    "require_session",
    "require_ui_access",
    "request_is_https",
    "session_from_request",
    "set_session_cookie",
    "validate_csrf",
]
