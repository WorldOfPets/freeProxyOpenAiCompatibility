"""Opt-in egress proxy pool.

Internal HTTP clients deliberately use ``trust_env=False`` and browsers pass
``--no-proxy-server`` so ambient ``HTTP(S)_PROXY`` variables cannot capture
upstream tokens.  This module adds an explicit, operator-managed pool instead:
only providers that opt in may route their traffic through it, and when every
proxy is unavailable requests fail closed instead of falling back to a direct
connection.

Interactive auth and captcha helpers stay direct: ``freeproxy-auth``,
``freeproxy-verify``, the GigaChat OAuth token endpoint and CA installation
never use this pool.  The Qwen/Arena gateway browser
context is different: when a provider opts in, the whole Playwright browser
(page load, in-page ``fetch`` and any WAF/Cloudflare challenge it triggers)
uses the proxy, because Playwright cannot select a proxy per request.  That is
an accepted risk for a trusted proxy.  The module is intentionally independent
of the provider and API layers so that integration can be added separately.

A provider may also restrict *where* the pool may send traffic with an
``egress_allow_hosts`` allowlist.  The check happens in
:class:`ProxyPoolTransport` before a proxy is selected: a denied destination
fails with :class:`EgressDestinationDenied`, never falls back to a direct
connection and never changes proxy health.  A missing allowlist (``None``)
keeps the historical "any destination" behaviour; an empty allowlist is
rejected by the provider config because it is ambiguous.

Finally, endpoints can carry an operator-declared region tag (for example
``eu`` or ``college``) configured through ``FP_PROXY_REGIONS``.  A provider
with ``egress_region`` may only use endpoints with exactly that tag; a region
without a healthy endpoint fails closed, and sticky selection is scoped per
``(provider_id, region, browser_only)``.  Regions are labels, not GeoIP data.

The pool accepts HTTP(S) and SOCKS5 (``socks5``/``socks5h``) endpoints for HTTP
transports.  Browser egress in phase 2 intentionally uses only HTTP(S):
Playwright itself supports SOCKSv5, but the gateway does not implement SOCKS5
for browser traffic (trusted-proxy/cookies policy).  ``select`` with
``browser_only=True`` therefore never returns a SOCKS5 endpoint and
:attr:`ProxyEndpoint.playwright_proxy` rejects SOCKS5 explicitly.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
import ssl
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote, unquote, urlsplit

import httpx
import idna

from .errors import ConfigurationError, EgressDestinationDenied

if TYPE_CHECKING:
    from .config import Settings

logger = logging.getLogger("freeproxy.egress")

DEFAULT_PROXY_HEALTH_URL = "https://1.1.1.1/cdn-cgi/trace"

Clock = Callable[[], float]
HealthProbe = Callable[["ProxyEndpoint"], Awaitable[float]]
# ``verify`` mirrors ``httpx.AsyncClient(verify=...)``: ``True``, ``False`` or
# an ``ssl.SSLContext`` (not a CA bundle path, which httpx deprecates).  It must
# reach ``httpx.AsyncHTTPTransport`` directly: httpx ignores an async client's
# ``verify`` argument when a custom transport is supplied, so the proxy
# transport owns TLS policy.
TransportFactory = Callable[["ProxyEndpoint", bool | ssl.SSLContext], httpx.AsyncBaseTransport]

_PROXY_URL_SEPARATOR = ","
_PROXY_SCHEMES = {"http", "https", "socks5", "socks5h"}
_SOCKS_SCHEMES = frozenset({"socks5", "socks5h"})
_PLAYWRIGHT_SCHEMES = frozenset({"http", "https"})
_MAX_REASON_LENGTH = 200
# Passive failure reasons can embed a proxy URL with userinfo. Redact it even
# though callers are supposed to pass only safe text. The greedy match consumes
# everything up to the last ``@`` so an unescaped ``@`` inside the password
# cannot leak its tail. SOCKS5 userinfo is redacted the same way.
_URL_USERINFO_RE = re.compile(r"((?:https?|socks5h?)://)[^\s]*@", re.IGNORECASE)
# Transport failures that can surface while the response body is being read or
# closed, after headers have already arrived.
_BODY_FAILURE_EXCEPTIONS = (
    httpx.TimeoutException,
    httpx.ReadError,
    httpx.WriteError,
    httpx.RemoteProtocolError,
)


class EgressProxyMode(StrEnum):
    """How much traffic the managed egress pool may carry."""

    OFF = "off"
    EGRESS = "egress"
    ALL = "all"


class _HealthCheckFailure(Exception):
    """Internal probe failure carrying an already-safe reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _format_authority(host: str, port: int) -> str:
    # ``urlsplit`` strips the brackets from IPv6 literals; put them back so the
    # URL stays unambiguous.
    formatted = f"[{host}]" if ":" in host else host
    return f"{formatted}:{port}"


def _parse_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    candidate = value.strip().strip("[]")
    # Resolved link-local addresses may carry a scope id (``fe80::1%en0``).
    candidate = candidate.split("%", 1)[0]
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        return None


def _is_restricted_ip(value: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    # ``is_global`` also covers CGNAT (100.64.0.0/10), documentation ranges
    # and other non-routable blocks that ``is_private`` misses.
    return (
        not value.is_global
        or value.is_private
        or value.is_loopback
        or value.is_link_local
        or value.is_reserved
        or value.is_multicast
        or value.is_unspecified
    )


def _is_localhost_name(host: str) -> bool:
    normalized = host.strip().lower().rstrip(".")
    return normalized == "localhost" or normalized.endswith(".localhost")


def _is_restricted_host(host: str) -> bool:
    if _is_localhost_name(host):
        return True
    address = _parse_ip(host)
    return address is not None and _is_restricted_ip(address)


_MAX_HOST_PATTERN_LENGTH = 253
_WILDCARD_PREFIX = "*."
_DNS_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def _idna_encode(host: str) -> str | None:
    """Encode a DNS name to its ASCII form, or ``None`` when it is invalid."""
    try:
        host.encode("ascii")
    except UnicodeEncodeError:
        try:
            return idna.encode(host, uts46=True).decode("ascii")
        except idna.IDNAError:
            return None
    return host.lower()


def _normalize_dns_pattern(host: str) -> str:
    """Validate and normalise an exact or wildcard DNS host pattern."""
    candidate = host.rstrip(".")
    if not candidate:
        raise ValueError("entry has an empty host")
    encoded = _idna_encode(candidate)
    if encoded is None:
        raise ValueError("entry is not a valid internationalized domain name")
    labels = encoded.split(".")
    if any(not label or not _DNS_LABEL_RE.fullmatch(label) for label in labels):
        raise ValueError("entry is not a valid DNS host name")
    return encoded


def normalize_host_pattern(value: str) -> str:
    """Return the canonical form of one egress allowlist entry.

    Accepted forms:

    * an exact DNS host (``chat.example.com``), case-insensitive, with an
      optional trailing dot and IDNA/Unicode labels;
    * a leading wildcard (``*.example.com``) that matches subdomains only and
      never the apex ``example.com``;
    * an exact IPv4 or IPv6 literal.  IPv6 may be written with or without
      brackets; the canonical form drops the brackets and compresses the
      address (``2001:db8::1``).

    Ports, schemes, paths, queries, fragments, userinfo, embedded whitespace or
    control characters and non-leading wildcards are rejected.  Errors name
    only the entry index or reason, never the raw value: a malformed entry can
    contain userinfo that must not reach logs or diagnostics.
    """
    if not isinstance(value, str):
        raise ValueError("entry must be a string")
    text = value.strip()
    if not text:
        raise ValueError("entry must not be empty")
    if len(text) > _MAX_HOST_PATTERN_LENGTH:
        raise ValueError("entry is too long")
    if any(
        character.isspace() or ord(character) < 0x20 or ord(character) == 0x7F for character in text
    ):
        raise ValueError("entry must not contain whitespace or control characters")
    if "://" in text or any(character in text for character in "/?#@\\"):
        raise ValueError("entry must be a bare host without a scheme, credentials, path or query")

    wildcard = text.startswith(_WILDCARD_PREFIX)
    remainder = text[len(_WILDCARD_PREFIX) :] if wildcard else text
    if "*" in remainder:
        raise ValueError("wildcards are only allowed as a leading '*.' label")
    if wildcard and not remainder:
        raise ValueError("wildcard entry requires a domain after '*.'")

    bracketed = remainder.startswith("[")
    if bracketed:
        if not remainder.endswith("]"):
            raise ValueError("IPv6 literals must be bracketed like [2001:db8::1]")
        remainder = remainder[1:-1]
        if not remainder:
            raise ValueError("entry must not be empty")
    elif remainder.endswith("]"):
        raise ValueError("entry must be a bare host")
    if "%" in remainder:
        raise ValueError("entry must not contain an IPv6 scope id")

    try:
        address = ipaddress.ip_address(remainder)
    except ValueError:
        address = None
    if address is not None:
        if wildcard:
            raise ValueError("wildcards are only allowed for DNS names")
        if bracketed and address.version == 4:
            raise ValueError("brackets are only allowed for IPv6 literals")
        return address.compressed
    if bracketed:
        raise ValueError("brackets are only allowed for IPv6 literals")
    if ":" in remainder:
        raise ValueError("entry must not include a port")

    host = _normalize_dns_pattern(remainder)
    return f"{_WILDCARD_PREFIX}{host}" if wildcard else host


def _normalize_request_host(host: str) -> str | None:
    """Canonical form of a URL host for allowlist matching.

    The URL host is untrusted input (it ultimately comes from provider config
    and the URL parser), so it is validated as strictly as an allowlist entry:
    exactly one trailing dot is removed, brackets are accepted only as one
    matching IPv6 pair, IPv6 scope ids are rejected, and DNS labels must pass
    the same label validation as patterns.  Unusual hosts resolve to ``None``
    and therefore never match a wildcard.
    """
    if not isinstance(host, str):
        return None
    text = host.strip()
    if not text:
        return None
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    elif text.startswith("[") or text.endswith("]"):
        return None
    # Exactly one root-label dot, not every trailing dot: ``example.com..`` is
    # malformed and must not collapse into ``example.com``.
    if text.endswith("."):
        text = text[:-1]
    if not text or "%" in text:
        # A scope id (``fe80::1%en0``) identifies a local interface and has no
        # meaning for an egress destination.
        return None
    encoded = _idna_encode(text)
    if encoded is None:
        return None
    try:
        return ipaddress.ip_address(encoded).compressed
    except ValueError:
        pass
    labels = encoded.split(".")
    if any(not label or not _DNS_LABEL_RE.fullmatch(label) for label in labels):
        return None
    return encoded


def host_matches_allowlist(host: str, patterns: Sequence[str] | None) -> bool:
    """Return True when *host* is covered by the allowlist.

    ``None`` means "no allowlist": every destination is allowed.  An empty
    sequence allows nothing; provider config rejects ``[]`` because "allow
    everything" must be expressed with ``null``/omission.
    """
    if patterns is None:
        return True
    candidate = _normalize_request_host(host)
    if candidate is None:
        return False
    for pattern in patterns:
        try:
            normalized = normalize_host_pattern(pattern)
        except (TypeError, ValueError):
            # Invalid entries are configuration errors elsewhere; matching must
            # stay total so one bad item cannot crash a request.
            continue
        if normalized.startswith(_WILDCARD_PREFIX):
            suffix = normalized[len(_WILDCARD_PREFIX) :]
            if candidate != suffix and candidate.endswith(f".{suffix}"):
                return True
        elif candidate == normalized:
            return True
    return False


def _safe_reason(exc: BaseException) -> str:
    """Return a log-safe failure reason without exception text.

    Provider and proxy exceptions can embed full URLs (including userinfo), so
    never pass ``str(exc)`` through.  Known transport failures get a stable
    label; anything else is identified only by its type.
    """
    if isinstance(exc, _HealthCheckFailure):
        reason = exc.reason
    elif isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        reason = "timeout"
    elif isinstance(exc, httpx.ProxyError):
        reason = "proxy error"
    elif isinstance(exc, httpx.ConnectError):
        reason = "connect error"
    elif isinstance(exc, httpx.ReadError):
        reason = "read error"
    elif isinstance(exc, httpx.WriteError):
        reason = "write error"
    elif isinstance(exc, httpx.RemoteProtocolError):
        reason = "protocol error"
    else:
        reason = type(exc).__name__
    return _sanitize_reason(reason)


def _sanitize_reason(reason: str) -> str:
    cleaned = " ".join(str(reason).split())
    cleaned = _URL_USERINFO_RE.sub(r"\1[redacted]@", cleaned)
    return (cleaned or "unknown error")[:_MAX_REASON_LENGTH]


@dataclass(frozen=True, slots=True)
class ProxyEndpoint:
    """One validated HTTP(S)/SOCKS5 proxy endpoint.

    ``safe_url`` and the representation never contain credentials.  The
    credential-bearing ``httpx_proxy`` is only meant to be handed to httpx;
    ``playwright_proxy`` is prepared for the browser integration phase and
    rejects SOCKS5 explicitly because the gateway's browser egress
    intentionally supports only HTTP(S) in phase 2.
    """

    scheme: Literal["http", "https", "socks5", "socks5h"]
    host: str
    port: int
    username: str | None = None
    password: str | None = None

    def __post_init__(self) -> None:
        if self.scheme not in _PROXY_SCHEMES:
            raise ValueError("proxy scheme must be http, https, socks5 or socks5h")
        if not self.host:
            raise ValueError("proxy host is required")
        if not 1 <= self.port <= 65535:
            raise ValueError("proxy port must be between 1 and 65535")

    @property
    def is_http(self) -> bool:
        """True for HTTP(S) proxies that Playwright can use."""
        return self.scheme in _PLAYWRIGHT_SCHEMES

    @property
    def safe_url(self) -> str:
        """``scheme://host:port`` without userinfo, safe for logs and admin."""
        return f"{self.scheme}://{_format_authority(self.host, self.port)}"

    @property
    def httpx_proxy(self) -> str:
        """Proxy URL for ``httpx.AsyncHTTPTransport(proxy=...)``."""
        if self.username is None and self.password is None:
            return self.safe_url
        userinfo = quote(self.username or "", safe="")
        if self.password is not None:
            userinfo = f"{userinfo}:{quote(self.password, safe='')}"
        return f"{self.scheme}://{userinfo}@{_format_authority(self.host, self.port)}"

    @property
    def playwright_proxy(self) -> dict[str, str]:
        """Playwright ``proxy=`` mapping that always carries the server.

        ``None`` would tell Playwright to skip the proxy entirely, so even
        unauthenticated endpoints must be passed as ``{"server": ...}``.
        Browser egress intentionally supports only HTTP(S) in phase 2.
        Playwright itself supports SOCKSv5, but the gateway does not implement
        SOCKS5 for browser traffic (trusted-proxy/cookies policy).  Asking for
        a SOCKS5 mapping is a programming error and must not silently leak
        credentials into a browser configuration.
        """
        if not self.is_http:
            raise ValueError("Browser egress supports only HTTP(S) proxies")
        proxy = {"server": self.safe_url}
        if self.username is not None or self.password is not None:
            proxy["username"] = self.username or ""
            proxy["password"] = self.password or ""
        return proxy

    def __str__(self) -> str:
        return self.safe_url

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.safe_url!r})"


def _parse_proxy_entry(
    value: str,
    *,
    position: int,
    allow_private: bool,
    label: str = "proxy entry",
) -> ProxyEndpoint:
    prefix = f"{label} {position}"
    try:
        parts = urlsplit(value)
    except ValueError:
        raise ValueError(f"{prefix}: invalid URL") from None

    scheme = parts.scheme.lower()
    if scheme not in _PROXY_SCHEMES:
        raise ValueError(f"{prefix}: unsupported scheme; expected http, https, socks5 or socks5h")
    if parts.query or parts.fragment:
        raise ValueError(f"{prefix}: query and fragment are not allowed")
    if parts.path not in {"", "/"}:
        raise ValueError(f"{prefix}: path is not allowed")

    try:
        host = parts.hostname
    except ValueError:
        raise ValueError(f"{prefix}: invalid host") from None
    if not host:
        raise ValueError(f"{prefix}: host is required")
    host = host.strip().lower().rstrip(".")
    if not host or any(character.isspace() or ord(character) < 0x20 for character in host):
        raise ValueError(f"{prefix}: invalid host")

    try:
        port = parts.port
    except ValueError:
        raise ValueError(f"{prefix}: invalid port") from None
    if port is None:
        if scheme == "https":
            port = 443
        elif scheme in _SOCKS_SCHEMES:
            port = 1080
        else:
            port = 80
    if not 1 <= port <= 65535:
        raise ValueError(f"{prefix}: invalid port")

    username = unquote(parts.username) if parts.username is not None else None
    password = unquote(parts.password) if parts.password is not None else None
    for credential in (username, password):
        if credential and any(
            ord(character) < 0x20 or ord(character) == 0x7F for character in credential
        ):
            raise ValueError(f"{prefix}: credentials contain control characters")

    if not allow_private and _is_restricted_host(host):
        raise ValueError(f"{prefix}: private or local addresses are not allowed")

    return ProxyEndpoint(
        scheme=scheme,
        host=host,
        port=port,
        username=username,
        password=password,
    )


def parse_proxy_urls(raw: str, *, allow_private: bool = True) -> list[ProxyEndpoint]:
    """Parse comma/newline-separated proxy URLs.

    Empty input yields no endpoints.  Every entry must be an absolute
    ``http``, ``https``, ``socks5`` or ``socks5h`` proxy URL with an empty path
    (or ``/``) and no query or fragment.  Default ports are 80/443/1080/1080
    respectively.  SOCKS5 is used for HTTP transports only; browser egress in
    phase 2 intentionally rejects it.  With ``allow_private=False`` literal
    non-global addresses (loopback/private/CGNAT/link-local/reserved/
    multicast/unspecified) and ``localhost`` are rejected.  Hostnames are
    resolved later by :meth:`ProxyPool.start`.

    Errors name only the entry index and the reason: they never echo the URL
    or its credentials.
    """
    if not isinstance(raw, str):
        raise ValueError("proxy URLs must be a string")

    endpoints: list[ProxyEndpoint] = []
    seen: set[tuple[str, str, int, str | None, str | None]] = set()
    entries = [entry.strip() for entry in raw.replace("\r", "\n").split("\n")]
    expanded: list[str] = []
    for entry in entries:
        expanded.extend(part.strip() for part in entry.split(_PROXY_URL_SEPARATOR))

    for position, entry in enumerate((item for item in expanded if item), start=1):
        endpoint = _parse_proxy_entry(entry, position=position, allow_private=allow_private)
        key = (
            endpoint.scheme,
            endpoint.host,
            endpoint.port,
            endpoint.username,
            endpoint.password,
        )
        if key in seen:
            continue
        seen.add(key)
        endpoints.append(endpoint)
    return endpoints


_REGION_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def normalize_region_tag(value: object) -> str:
    """Validate and normalise an operator-declared region tag.

    Regions are free-form labels chosen by the operator (``eu``, ``us``,
    ``college``, ``warp``), not GeoIP data.  They are lowercased and must match
    ``^[a-z0-9][a-z0-9_-]{0,31}$``.  Error messages never echo the raw value.
    """
    if not isinstance(value, str):
        raise ValueError("region must be a string")
    region = value.strip().lower()
    if not region:
        raise ValueError("region must not be blank")
    if not _REGION_TAG_RE.fullmatch(region):
        raise ValueError("region must match ^[a-z0-9][a-z0-9_-]{0,31}$")
    return region


def _unique_region_pairs(pairs: Sequence[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            # json.loads otherwise keeps the last value silently. The message
            # is generic: the raw key may contain userinfo.
            raise ValueError("proxy regions must be a JSON object with unique keys")
        result[key] = value
    return result


def decode_proxy_regions_json(text: str) -> dict[str, object]:
    """Decode ``FP_PROXY_REGIONS`` JSON and reject exact duplicate keys.

    The raw string is never echoed: it can contain proxy URLs with userinfo.
    Canonical duplicates (``http://p`` vs ``http://p:80``) are detected later
    by :func:`parse_proxy_regions` and produce a conflict error.
    """
    try:
        decoded = json.loads(text, object_pairs_hook=_unique_region_pairs)
    except (json.JSONDecodeError, RecursionError):
        raise ValueError(
            "proxy regions must be a JSON object mapping proxy safe_url to region"
        ) from None
    if not isinstance(decoded, dict):
        raise ValueError("proxy regions must be a JSON object")
    return decoded


def parse_proxy_regions(
    raw: str | Mapping[str, str] | None,
    endpoints: Sequence[ProxyEndpoint],
) -> dict[str, str]:
    """Parse ``FP_PROXY_REGIONS`` into canonical ``safe_url -> region``.

    ``None``, an empty string, ``{}`` or a blank string mean "no regions".
    A string must be a JSON object.  Every key must be a credential-free HTTP
    proxy URL that exists in *endpoints*; it is canonicalised to
    :attr:`ProxyEndpoint.safe_url`, so default ports are normalised and two
    endpoints that share a ``safe_url`` (different credentials) receive the
    same region.  Unknown keys, credentials in keys and invalid tags are
    errors.  Messages name only the entry index or canonical ``safe_url`` and
    never echo the raw JSON or credentials.
    """
    if raw is None:
        return {}
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        source: Mapping[object, object] = decode_proxy_regions_json(text)
    elif isinstance(raw, Mapping):
        source = raw
    else:
        raise ValueError("proxy regions must be a JSON object or mapping")
    if not source:
        return {}

    known = {endpoint.safe_url for endpoint in endpoints}
    regions: dict[str, str] = {}
    for index, (key, value) in enumerate(source.items(), start=1):
        if not isinstance(key, str):
            raise ValueError(f"proxy regions entry {index}: key must be a string")
        try:
            endpoint = _parse_proxy_entry(
                key,
                position=index,
                allow_private=True,
                label="proxy regions entry",
            )
        except ValueError as exc:
            # The parser names only the entry and reason, never the raw URL.
            raise ValueError(str(exc)) from None
        if endpoint.username is not None or endpoint.password is not None:
            raise ValueError(
                f"proxy regions entry {index}: proxy keys must not contain credentials"
            )
        safe_url = endpoint.safe_url
        if safe_url not in known:
            raise ValueError(
                f"proxy regions entry {index}: unknown proxy '{safe_url}' "
                "(not present in FP_PROXY_URLS)"
            )
        try:
            region = normalize_region_tag(value)
        except ValueError as exc:
            raise ValueError(f"proxy regions entry {index}: {exc}") from None
        existing = regions.get(safe_url)
        if existing is not None and existing != region:
            raise ValueError(
                f"proxy regions entry {index}: proxy '{safe_url}' has conflicting regions"
            )
        regions[safe_url] = region
    return regions


@dataclass(slots=True)
class ProxyState:
    """Mutable health state of one endpoint inside the pool."""

    index: int
    endpoint: ProxyEndpoint
    region: str | None = None
    healthy: bool | None = None
    failures: int = 0
    latency_ms: float | None = None
    cooldown_until: float = 0.0
    last_error: str | None = None


class EgressProxyUnavailable(httpx.ProxyError):
    """No healthy egress proxy is available; direct fallback is forbidden."""

    def __init__(self, message: str = "No healthy egress proxy is available") -> None:
        super().__init__(message)


class ProxyPool:
    """Health-checked, sticky-per-provider pool of HTTP(S) proxies."""

    def __init__(
        self,
        endpoints: Sequence[ProxyEndpoint],
        *,
        mode: EgressProxyMode = EgressProxyMode.EGRESS,
        regions: Mapping[str, str] | None = None,
        health_url: str = DEFAULT_PROXY_HEALTH_URL,
        health_interval_seconds: float = 60.0,
        health_timeout_seconds: float = 5.0,
        failure_threshold: int = 2,
        cooldown_seconds: float = 60.0,
        max_attempts: int = 2,
        allow_private: bool = False,
        clock: Clock = time.monotonic,
        transport_factory: TransportFactory | None = None,
        health_probe: HealthProbe | None = None,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be at least 1")
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if health_interval_seconds <= 0:
            raise ValueError("health_interval_seconds must be positive")
        if health_timeout_seconds <= 0:
            raise ValueError("health_timeout_seconds must be positive")
        if cooldown_seconds <= 0:
            raise ValueError("cooldown_seconds must be positive")

        self._regions = parse_proxy_regions(regions, endpoints)
        self._states = [
            ProxyState(
                index=index,
                endpoint=endpoint,
                region=self._regions.get(endpoint.safe_url),
            )
            for index, endpoint in enumerate(endpoints)
        ]
        self._mode = EgressProxyMode(mode)
        self._health_url = health_url
        self._health_interval = health_interval_seconds
        self._health_timeout = health_timeout_seconds
        self._failure_threshold = failure_threshold
        self._cooldown = cooldown_seconds
        self._max_attempts = max_attempts
        self._allow_private = allow_private
        self._clock = clock
        self._transport_factory = transport_factory or self._default_transport_factory
        self._health_probe = health_probe or self._default_health_probe
        self._transports: dict[tuple[int, bool | ssl.SSLContext], httpx.AsyncBaseTransport] = {}
        # Sticky selection is scoped per (provider, region, browser_only).
        # HTTP and browser traffic normally share an endpoint, but browser
        # selection can never stick to a SOCKS5 endpoint.
        self._sticky: dict[tuple[str, str, bool], int] = {}
        self._cursor = 0
        self._health_task: asyncio.Task[None] | None = None
        self._started = False
        self._closed = False

    @classmethod
    def from_settings(cls, settings: Settings) -> ProxyPool | None:
        """Build a pool from ``Settings``, or ``None`` when disabled/empty.

        Syntax is validated here (and by ``Settings``); the private-address
        policy is applied by :meth:`start` so a disabled pool never blocks
        startup.
        """
        if settings.proxy_mode is EgressProxyMode.OFF:
            return None
        endpoints = parse_proxy_urls(settings.proxy_urls.get_secret_value(), allow_private=True)
        if not endpoints:
            return None
        return cls(
            endpoints,
            mode=settings.proxy_mode,
            regions=parse_proxy_regions(settings.proxy_regions, endpoints),
            health_url=settings.proxy_health_url,
            health_interval_seconds=settings.proxy_health_interval_seconds,
            health_timeout_seconds=settings.proxy_health_timeout_seconds,
            failure_threshold=settings.proxy_failure_threshold,
            cooldown_seconds=settings.proxy_cooldown_seconds,
            max_attempts=settings.proxy_max_attempts,
            allow_private=settings.proxy_allow_private,
        )

    @property
    def enabled(self) -> bool:
        return self._mode is not EgressProxyMode.OFF and bool(self._states)

    @property
    def mode(self) -> EgressProxyMode:
        return self._mode

    @property
    def regions(self) -> dict[str, str]:
        """Canonical ``safe_url -> region`` mapping (a copy)."""
        return dict(self._regions)

    def has_region(self, region: str) -> bool:
        """True when at least one endpoint carries this region tag."""
        try:
            tag = normalize_region_tag(region)
        except ValueError:
            return False
        return any(state.region == tag for state in self._states)

    def has_http_endpoint(self, region: str | None = None) -> bool:
        """True when an HTTP(S) endpoint can serve browser egress.

        SOCKS5 endpoints are valid for HTTP transports but cannot be used by
        Playwright.  With ``region`` set, only endpoints assigned to exactly
        that region count; an invalid tag has no HTTP endpoint.
        """
        if region is not None:
            try:
                region = normalize_region_tag(region)
            except ValueError:
                return False
        return any(
            state.endpoint.is_http and (region is None or state.region == region)
            for state in self._states
        )

    async def start(self) -> None:
        """Validate addresses, run the first probe round and start the loop."""
        if self._closed:
            raise RuntimeError("cannot start a closed egress proxy pool")
        if self._started or not self.enabled:
            return
        await self._validate_public_endpoints()
        await self.check_all()
        self._health_task = asyncio.create_task(self._health_loop(), name="egress-proxy-health")
        self._started = True

    async def aclose(self) -> None:
        """Cancel the health loop and close every owned transport once."""
        if self._closed:
            return
        self._closed = True
        task = self._health_task
        self._health_task = None
        if task is not None:
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    # Only swallow the cancellation we requested ourselves.
                    if not task.cancelled():
                        raise
            else:
                try:
                    error = task.exception()
                except asyncio.CancelledError:
                    error = None
                if error is not None:
                    logger.warning(
                        "egress proxy health task failed: %s",
                        type(error).__name__,
                    )
        transports = list(self._transports.values())
        self._transports.clear()
        if transports:
            await asyncio.gather(
                *(transport.aclose() for transport in transports),
                return_exceptions=True,
            )

    async def check_all(self) -> None:
        """Probe every endpoint concurrently and update its health state."""
        if not self.enabled:
            return
        await asyncio.gather(*(self._check_one(state) for state in self._states))

    def select(
        self,
        provider_id: str,
        exclude: set[int] | None = None,
        region: str | None = None,
        browser_only: bool = False,
    ) -> ProxyState | None:
        """Pick a healthy proxy, keeping the previous choice per provider/region.

        With ``region`` set, only endpoints carrying exactly that tag are
        considered.  With ``browser_only``, SOCKS5 endpoints are excluded
        because the gateway's browser egress intentionally supports only
        HTTP(S) in phase 2 (Playwright itself supports SOCKSv5, but browser
        SOCKS5 is not implemented).  There is no cross-region or cross-scheme
        fallback: an empty or unhealthy selection returns ``None`` so the
        caller fails closed.
        """
        if self._closed or not self.enabled:
            return None
        if region is not None:
            try:
                region = normalize_region_tag(region)
            except ValueError:
                # An invalid tag cannot match any endpoint; fail closed.
                return None
        excluded = exclude or set()
        now = self._clock()
        available = {
            state.index
            for state in self._states
            if (region is None or state.region == region)
            and (not browser_only or state.endpoint.is_http)
            and self._is_available(state, now, excluded)
        }
        if not available:
            return None

        count = len(self._states)
        sticky_key = (provider_id, region or "", browser_only)
        sticky = self._sticky.get(sticky_key)
        if sticky is not None and sticky in available and self._states[sticky].failures == 0:
            self._activate(self._states[sticky], now)
            return self._states[sticky]

        clean = {
            state.index
            for state in self._states
            if state.index in available and state.failures == 0
        }
        choices = clean or available
        if sticky is None:
            start = self._cursor % count
            self._cursor = (start + 1) % count
        else:
            start = (sticky + 1) % count

        for offset in range(count):
            state = self._states[(start + offset) % count]
            if state.index in choices:
                self._sticky[sticky_key] = state.index
                self._activate(state, now)
                return state
        return None

    def mark_failure(self, index: int, reason: str) -> None:
        """Record a failed attempt; the threshold opens a cooldown."""
        state = self._state(index)
        state.failures += 1
        state.last_error = _sanitize_reason(reason)
        if state.failures >= self._failure_threshold:
            state.healthy = False
            state.cooldown_until = self._clock() + self._cooldown

    def mark_success(self, index: int, latency_ms: float) -> None:
        """Record a fully successful exchange (health probe) and clear history."""
        state = self._state(index)
        state.healthy = True
        state.failures = 0
        state.latency_ms = round(max(0.0, float(latency_ms)), 2)
        state.cooldown_until = 0.0
        state.last_error = None

    def mark_headers_success(self, index: int, latency_ms: float) -> None:
        """Record that a request reached upstream and produced headers.

        The exchange is not over: a proxy can still stall or drop the body.
        Keep the failure history so ``failure_threshold`` consecutive body
        failures eventually open the cooldown instead of being reset by every
        successful header exchange.
        """
        state = self._state(index)
        state.healthy = True
        state.latency_ms = round(max(0.0, float(latency_ms)), 2)
        state.cooldown_until = 0.0

    def mark_body_success(self, index: int) -> None:
        """Record a fully read response body: the exchange really succeeded."""
        state = self._state(index)
        state.healthy = True
        state.failures = 0
        state.cooldown_until = 0.0
        state.last_error = None

    def snapshot(self) -> list[dict[str, Any]]:
        """Admin-facing state without usernames, passwords or credentials."""
        now = self._clock()
        return [
            {
                "index": state.index,
                "safe_url": state.endpoint.safe_url,
                "scheme": state.endpoint.scheme,
                "region": state.region,
                "healthy": state.healthy,
                "latency_ms": state.latency_ms,
                "failures": state.failures,
                "cooldown_remaining": round(max(0.0, state.cooldown_until - now), 2),
                "last_error": state.last_error,
            }
            for state in self._states
        ]

    def transport(
        self,
        provider_id: str,
        *,
        verify: bool | ssl.SSLContext = True,
        allow_hosts: Sequence[str] | None = None,
        region: str | None = None,
    ) -> ProxyPoolTransport | None:
        """Return a transport bound to this pool, or ``None`` when disabled.

        ``verify`` is forwarded to the proxy transport factory.  It is needed
        because httpx ignores a custom transport's client-level ``verify``.
        ``allow_hosts`` restricts this provider's destinations; ``None`` keeps
        the historical "any destination" behaviour.  ``region`` restricts the
        endpoints to exactly that operator tag.
        """
        if not self.enabled:
            return None
        return ProxyPoolTransport(
            self,
            provider_id,
            verify=verify,
            allow_hosts=allow_hosts,
            region=region,
        )

    def _default_transport_factory(
        self, endpoint: ProxyEndpoint, verify: bool | ssl.SSLContext
    ) -> httpx.AsyncBaseTransport:
        # Explicit proxy only: ``trust_env=False`` keeps ambient proxy and
        # ``NO_PROXY`` settings out of the decision.  ``verify`` must be set
        # here: with a custom transport an AsyncClient's ``verify`` is ignored.
        return httpx.AsyncHTTPTransport(
            proxy=endpoint.httpx_proxy,
            verify=verify,
            trust_env=False,
        )

    async def _default_health_probe(self, endpoint: ProxyEndpoint) -> float:
        started = time.perf_counter()
        async with (
            httpx.AsyncClient(
                proxy=endpoint.httpx_proxy,
                trust_env=False,
                timeout=self._health_timeout,
                follow_redirects=False,
            ) as client,
            client.stream("GET", self._health_url) as response,
        ):
            status_code = response.status_code
        if not 200 <= status_code < 400:
            raise _HealthCheckFailure(f"HTTP {status_code}")
        return (time.perf_counter() - started) * 1000.0

    async def _validate_public_endpoints(self) -> None:
        if self._allow_private:
            return
        for state in self._states:
            host = state.endpoint.host
            label = f"egress proxy {state.index + 1}"
            address = _parse_ip(host)
            if address is not None:
                if _is_restricted_ip(address):
                    raise ConfigurationError(f"{label} points to a private or local address")
                continue
            if _is_localhost_name(host):
                raise ConfigurationError(f"{label} points to a private or local address")
            try:
                info = await asyncio.wait_for(
                    asyncio.to_thread(
                        socket.getaddrinfo,
                        host,
                        state.endpoint.port,
                        type=socket.SOCK_STREAM,
                    ),
                    timeout=self._health_timeout,
                )
            except (OSError, TimeoutError):
                # ``to_thread`` cannot be cancelled; the thread may outlive the
                # timeout, but the startup probe must not hang on DNS.
                self.mark_failure(state.index, "DNS resolution failed")
                continue
            for entry in info:
                resolved = _parse_ip(str(entry[4][0]))
                if resolved is not None and _is_restricted_ip(resolved):
                    raise ConfigurationError(f"{label} resolves to a private or local address")

    async def _check_one(self, state: ProxyState) -> None:
        started = time.perf_counter()
        try:
            latency = await self._health_probe(state.endpoint)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a probe failure is data, not a crash
            self.mark_failure(state.index, _safe_reason(exc))
            return
        if not isinstance(latency, (int, float)):
            latency = (time.perf_counter() - started) * 1000.0
        self.mark_success(state.index, float(latency))

    async def _health_loop(self) -> None:
        while True:
            await asyncio.sleep(self._health_interval)
            try:
                await self.check_all()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                logger.warning(
                    "egress proxy health check failed: %s",
                    type(exc).__name__,
                )

    def _is_available(self, state: ProxyState, now: float, excluded: set[int]) -> bool:
        if state.index in excluded:
            return False
        if state.healthy is False:
            # Half-open after cooldown: allow one trial so recovery does not
            # wait for the next scheduled probe.
            return 0.0 < state.cooldown_until <= now
        return state.cooldown_until <= now

    def _activate(self, state: ProxyState, now: float) -> None:
        if state.healthy is False and state.cooldown_until <= now:
            state.healthy = None

    def _state(self, index: int) -> ProxyState:
        if not 0 <= index < len(self._states):
            raise IndexError("egress proxy index out of range")
        return self._states[index]

    def _get_transport(self, index: int, verify: bool | ssl.SSLContext) -> httpx.AsyncBaseTransport:
        key = (index, verify)
        transport = self._transports.get(key)
        if transport is None:
            transport = self._transport_factory(self._state(index).endpoint, verify)
            self._transports[key] = transport
        return transport


def _request_is_replayable(request: httpx.Request) -> bool:
    """True when the request body can be safely sent to another proxy.

    ``Request(content=...)`` is read into memory during construction.  A
    custom streaming body cannot be replayed after a partial send, so failover
    stops instead of silently truncating it.
    """
    if hasattr(request, "_content"):
        return True
    return isinstance(request.stream, httpx.ByteStream)


class _ProxyBodyStream(httpx.AsyncByteStream):
    """Watch a response body for failures that happen after the headers.

    A proxy can return ``200 OK`` and then stall or drop the connection while
    the body is streamed.  Such failures still mean the endpoint is unhealthy,
    but the request must never be replayed: upstream may already have processed
    it.  The wrapper records only the first failure and reports a clean end of
    iteration as a body success.  Iteration keeps re-raising the original
    error; ``aclose`` only records a failure, because a failure while releasing
    an already-finished exchange must not mask the caller's own result during
    cleanup, and a successful ``aclose`` after a client disconnect is not
    evidence that the body was received.
    """

    def __init__(
        self,
        stream: httpx.AsyncByteStream,
        pool: ProxyPool,
        index: int,
    ) -> None:
        self._stream = stream
        self._pool = pool
        self._index = index
        self._failed = False

    def _record_failure(self, exc: BaseException) -> None:
        if self._failed:
            return
        self._failed = True
        self._pool.mark_failure(self._index, _safe_reason(exc))

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._stream:
                yield chunk
        except _BODY_FAILURE_EXCEPTIONS as exc:
            self._record_failure(exc)
            raise
        else:
            # Only a fully iterated body proves the exchange worked; an early
            # close (client disconnect) deliberately does not clear failures.
            if not self._failed:
                self._pool.mark_body_success(self._index)

    async def aclose(self) -> None:
        try:
            await self._stream.aclose()
        except _BODY_FAILURE_EXCEPTIONS as exc:
            # Cleanup paths (native providers, client disconnects) must not
            # turn a failed close into a second 500; the proxy is already
            # marked unhealthy and the duplicate is filtered by ``_failed``.
            self._record_failure(exc)


class ProxyPoolTransport(httpx.AsyncBaseTransport):
    """httpx transport that routes requests through the pool with failover.

    When ``allow_hosts`` is set, the destination host is checked before any
    proxy is selected.  A denied destination is a configuration policy, not a
    proxy failure: the transport raises :class:`EgressDestinationDenied`
    immediately, without selecting a proxy, retrying, opening a cooldown or
    falling back to a direct connection.
    """

    def __init__(
        self,
        pool: ProxyPool,
        provider_id: str,
        *,
        verify: bool | ssl.SSLContext = True,
        allow_hosts: Sequence[str] | None = None,
        region: str | None = None,
    ) -> None:
        self._pool = pool
        self._provider_id = provider_id
        self._verify = verify
        self._region = region
        self._allow_hosts: tuple[str, ...] | None = (
            tuple(normalize_host_pattern(pattern) for pattern in allow_hosts)
            if allow_hosts is not None
            else None
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self._allow_hosts is not None:
            host = _normalize_request_host(request.url.host)
            if host is None or not host_matches_allowlist(host, self._allow_hosts):
                display_host = host or "<unknown>"
                raise EgressDestinationDenied(
                    f"Egress destination '{display_host}' is not allowed by the provider allowlist",
                    host=host,
                )

        tried: set[int] = set()
        replayable = _request_is_replayable(request)

        for _ in range(self._pool._max_attempts):
            state = self._pool.select(self._provider_id, exclude=tried, region=self._region)
            if state is None:
                break
            tried.add(state.index)
            started = time.perf_counter()
            try:
                proxy_transport = self._pool._get_transport(state.index, self._verify)
            except (httpx.InvalidURL, ImportError, ValueError) as exc:
                # A malformed proxy URL, a missing SOCKS5 dependency or a CA
                # configuration error is a proxy-side failure: mark it, move
                # on (or fail closed) instead of a 500.
                self._pool.mark_failure(state.index, _safe_reason(exc))
                continue
            try:
                response = await proxy_transport.handle_async_request(request)
            except httpx.PoolTimeout:
                # The per-endpoint connection pool is busy, not the proxy.
                # Do not punish the endpoint and do not replay the request.
                raise
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError) as exc:
                self._pool.mark_failure(state.index, _safe_reason(exc))
                if not replayable:
                    raise
                continue
            except (
                httpx.TimeoutException,
                httpx.ReadError,
                httpx.WriteError,
                httpx.RemoteProtocolError,
            ) as exc:
                # The request may already have reached upstream. Marking the
                # proxy unhealthy is safe; replaying the request is not.
                self._pool.mark_failure(state.index, _safe_reason(exc))
                raise
            if response.status_code == 407 and state.endpoint.is_http:
                # An HTTP(S) proxy rejected its credentials. This is a proxy
                # failure, not an upstream response: close it and fail over
                # when the body can be sent again. A 407 that arrives through a
                # SOCKS5 tunnel is the upstream's own response: return it and
                # do not punish the SOCKS endpoint.
                await response.aclose()
                self._pool.mark_failure(state.index, "HTTP 407")
                if not replayable:
                    raise EgressProxyUnavailable("Egress proxy returned HTTP 407")
                continue
            latency_ms = (time.perf_counter() - started) * 1000.0
            # Headers are not the whole exchange. The request did reach
            # upstream, but keep failure history untouched until the body is
            # fully read, so repeated body stalls still trip the threshold.
            self._pool.mark_headers_success(state.index, latency_ms)
            response.stream = _ProxyBodyStream(response.stream, self._pool, state.index)
            return response

        # Deliberately no direct fallback: an unhealthy pool fails closed.
        raise EgressProxyUnavailable()

    async def aclose(self) -> None:
        """No-op: transports are owned by the pool and shared across clients."""
        return None
