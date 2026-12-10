"""Warn when CLI auth/verification stays outside the managed egress pool.

``freeproxy-auth`` and ``freeproxy-verify`` are separate processes. When they
launch a browser themselves, they pass ``--no-proxy-server``; ``--cdp-url`` is
the manual exception that attaches to an external Chrome. ``egress_browser``
controls only the gateway Playwright context for Qwen/Arena, so enabling the
pool can make the login IP and the proxied chat IP differ. This helper produces
a short, secret-free notice; it never changes CLI behavior and silently skips
the warning when the provider config cannot be read.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from ..config import ConfigurationError, env_value, load_proxy_config
from ..egress import EgressProxyMode, parse_proxy_regions, parse_proxy_urls

_BROWSER_NATIVE = frozenset({"qwen", "arena"})
_HTTP_NATIVE = frozenset({"glm", "deepseek"})

NOTICE = (
    "auth/verification browser stays direct even though the egress proxy is enabled "
    "for this provider; login and proxied traffic may use different IPs, which can "
    "trigger WAF/Cloudflare. If direct login works, disable egress for this provider; "
    "if login must use the proxy, start Chrome with --proxy-server and connect via "
    "`freeproxy-auth login <provider> --cdp-url` (freeproxy-verify has no such flag). "
    "Automatic auth egress is not implemented."
)


def _mode(env: Mapping[str, str]) -> EgressProxyMode:
    text = (env_value(env, "FP_PROXY_MODE") or "").strip()
    if not text:
        return EgressProxyMode.OFF
    try:
        return EgressProxyMode(text)
    except ValueError:
        return EgressProxyMode.OFF


def auth_direct_notice(provider: str, env: Mapping[str, str]) -> str | None:
    """Return a safe notice when *provider* chat is proxied but auth stays direct."""
    if provider not in _BROWSER_NATIVE and provider not in _HTTP_NATIVE:
        return None
    if _mode(env) is EgressProxyMode.OFF:
        return None

    urls = env_value(env, "FP_PROXY_URLS") or ""
    if not urls.strip():
        return None
    try:
        endpoints = parse_proxy_urls(urls, allow_private=True)
    except ValueError:
        # The pool would not start, so there is no active egress to warn about.
        return None
    if not endpoints:
        return None
    try:
        regions = parse_proxy_regions(env_value(env, "FP_PROXY_REGIONS") or "", endpoints)
    except ValueError:
        # Invalid regions also prevent the pool from starting.
        return None

    providers_file = Path(env_value(env, "FP_PROVIDERS_FILE") or "config/providers.json")
    try:
        config = load_proxy_config(providers_file, env=env)
    except (ConfigurationError, OSError, UnicodeError):
        # A broken/missing registry must never block auth or verification.
        return None

    for item in config.providers:
        if not item.enabled or item.native != provider:
            continue
        candidates = endpoints
        if item.egress_region is not None:
            candidates = [
                endpoint
                for endpoint in endpoints
                if regions.get(endpoint.safe_url) == item.egress_region
            ]
        if not candidates:
            continue
        if provider in _BROWSER_NATIVE and item.egress_browser:
            if any(endpoint.is_http for endpoint in candidates):
                return NOTICE
        elif provider in _HTTP_NATIVE and item.egress_proxy:
            return NOTICE
    return None


__all__ = ["NOTICE", "auth_direct_notice"]
