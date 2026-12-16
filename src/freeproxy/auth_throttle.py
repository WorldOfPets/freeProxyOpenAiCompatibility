from __future__ import annotations

import ipaddress
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from ipaddress import IPv4Network, IPv6Network

from starlette.requests import Request

LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 60.0

ProxyNetwork = IPv4Network | IPv6Network


def parse_trusted_proxies(value: str) -> tuple[ProxyNetwork, ...]:
    """Parse a CSV of trusted proxy IP addresses or CIDR networks.

    An empty value trusts no proxy. Any malformed entry raises ``ValueError``
    so a typo is a startup configuration error instead of a silent fallback.
    """
    networks: list[ProxyNetwork] = []
    for entry in value.split(","):
        text = entry.strip()
        if not text:
            continue
        try:
            networks.append(ipaddress.ip_network(text, strict=False))
        except ValueError:
            raise ValueError(
                "FP_TRUSTED_PROXIES entries must be IP addresses or CIDR networks"
            ) from None
    return tuple(networks)


def _parse_ip(value: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse an IP literal and normalise IPv4-mapped IPv6 to IPv4."""
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def is_trusted_proxy(
    peer: str | None,
    networks: Iterable[ProxyNetwork],
) -> bool:
    """True only when *peer* is a valid IP inside one of *networks*."""
    address = _parse_ip(peer)
    if address is None:
        return False
    return any(address in network for network in networks)


def direct_peer(request: Request) -> str:
    """Return the direct transport peer, failing closed to ``"unknown"``."""
    client = request.client
    host = (client.host or "").strip() if client is not None else ""
    return host or "unknown"


def _normalize_ip(value: str | None) -> str | None:
    address = _parse_ip(value)
    return str(address) if address is not None else None


def forwarded_hops(request: Request, header_name: str) -> list[str]:
    """Return every non-empty comma-separated hop across duplicate fields.

    Starlette's ``Headers.get`` only returns the first field, which lets a
    client-supplied field shadow the hop a trusted proxy appended as a second
    field with the same name. Flattening ``getlist`` in wire order preserves
    the proxy's value as the rightmost hop.
    """
    hops: list[str] = []
    for raw in request.headers.getlist(header_name):
        for part in raw.split(","):
            hop = part.strip()
            if hop:
                hops.append(hop)
    return hops


class AuthThrottle:
    """Atomic per-peer attempt window shared by UI and admin authentication.

    ``consume`` performs the prune/check/record step under one lock so
    concurrent attempts cannot exceed the configured budget. The key is the
    direct peer IP, or a validated rightmost forwarded address from a trusted
    proxy when FP_TRUST_PROXY_HEADERS is enabled.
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
    trusted_proxies: Iterable[ProxyNetwork] = (),
) -> str:
    """Return the throttle key for a login/admin attempt.

    Forwarding headers are trusted only when an admin key is set, the operator
    opted into ``FP_TRUST_PROXY_HEADERS`` and the direct peer is in
    ``trusted_proxies``. For ``X-Forwarded-For`` the rightmost non-empty hop
    (added by the nearest trusted proxy) is used; an invalid value falls back
    to the direct peer. ``X-Real-IP`` is a fallback only when XFF is absent or
    empty. Without a trusted proxy the direct peer is the only key a client
    can influence.
    """
    peer = direct_peer(request)
    if not (trust_proxy_headers and admin_key):
        return peer
    if not is_trusted_proxy(peer, trusted_proxies):
        return peer

    forwarded = forwarded_hops(request, "x-forwarded-for")
    if forwarded:
        candidate = _normalize_ip(forwarded[-1])
        # A present but malformed XFF must not fall through to X-Real-IP:
        # both headers are client-controlled and would reopen the bypass.
        return candidate if candidate is not None else peer

    real_ip_fields = [
        value.strip() for value in request.headers.getlist("x-real-ip") if value.strip()
    ]
    if real_ip_fields:
        real_ip = _normalize_ip(real_ip_fields[-1])
        return real_ip if real_ip is not None else peer
    return peer


__all__ = [
    "AuthThrottle",
    "ProxyNetwork",
    "direct_peer",
    "forwarded_hops",
    "is_trusted_proxy",
    "parse_trusted_proxies",
    "throttle_peer",
]
