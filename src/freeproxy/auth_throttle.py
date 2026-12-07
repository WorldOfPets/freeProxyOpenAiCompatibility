from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable

from starlette.requests import Request

LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 60.0


class AuthThrottle:
    """Atomic per-peer attempt window shared by UI and admin authentication.

    ``consume`` performs the prune/check/record step under one lock so
    concurrent attempts cannot exceed the configured budget. The key is a
    client IP (or a forwarded address when FP_TRUST_PROXY_HEADERS is enabled).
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
        """Atomically check and record one authentication attempt for *peer*."""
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


def throttle_peer(
    request: Request,
    *,
    trust_proxy_headers: bool,
    admin_key: str,
) -> str:
    """Return the throttle key for a login/admin attempt.

    ``X-Forwarded-For``/``X-Real-IP`` are used only when an admin key is set
    and the operator explicitly trusts a proxy. Without that opt-in the direct
    peer address is the only key an unauthenticated client can influence.
    """
    if trust_proxy_headers and admin_key:
        forwarded = request.headers.get("x-forwarded-for") or ""
        candidate = forwarded.split(",", 1)[0].strip()
        if not candidate:
            candidate = (request.headers.get("x-real-ip") or "").strip()
        if candidate:
            return candidate[:128]
    return request.client.host if request.client else "unknown"


__all__ = ["AuthThrottle", "throttle_peer"]
