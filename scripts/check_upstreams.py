"""Check native provider auth stores and external HTTP provider health.

Web-chat native providers are checked through the auth store (tokens, or
Arena session cookies); GigaChat is checked through its OAuth environment
credentials; external providers are probed over HTTP.

Usage:
    uv run python scripts/check_upstreams.py
    uv run python scripts/check_upstreams.py --config config/providers.json
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from freeproxy.auth.store import AuthStoreError, TokenStore, has_arena_cookies
from freeproxy.config import Settings, load_proxy_config
from freeproxy.providers.http import build_auth_headers


def giga_status(settings: Settings) -> tuple[bool, str]:
    """Return (healthy, detail) for the native GigaChat provider."""
    has_key = bool(settings.giga_auth_key.get_secret_value().strip())
    has_pair = bool(
        settings.giga_client_id.get_secret_value().strip()
        and settings.giga_client_secret.get_secret_value().strip()
    )
    ok = has_key or has_pair
    detail = "credentials configured" if ok else "GIGA_AUTH_KEY or GIGA_CLIENT_ID/SECRET missing"
    if ok and settings.giga_verify_ssl:
        bundle = settings.giga_ca_bundle
        if bundle is None or not Path(bundle).is_file():
            ok = False
            detail += "; GIGA_CA_BUNDLE unset or missing (TLS verification will fail)"
    elif ok:
        detail += "; TLS verification disabled"
    return ok, detail


def native_status(native: str, data: dict[str, Any]) -> tuple[bool, str]:
    """Return (healthy, detail) for a native web-chat provider's auth store."""
    if native == "arena":
        ok = has_arena_cookies(data)
        detail = (
            "session cookies configured (validity not checked)"
            if ok
            else "Arena cookies missing or incomplete; run `uv run freeproxy-auth login arena`"
        )
        return ok, detail
    ok = bool(data.get("token") or data.get("zai_token"))
    expires_at = data.get("expires_at")
    if isinstance(expires_at, (int, float)) and expires_at <= time.time():
        ok = False
    return ok, "auth store ok" if ok else "token missing or expired"


def native_auth_status(auth: TokenStore, native: str) -> tuple[bool, str]:
    """Read one provider from the store and report health without raising."""
    try:
        data = auth.provider(native) or {}
    except AuthStoreError as exc:
        detail = " ".join(str(exc).split()) or type(exc).__name__
        if len(detail) > 160:
            detail = detail[:157] + "..."
        return False, f"auth store unreadable: {detail}"
    return native_status(native, data)


def main() -> None:
    parser = argparse.ArgumentParser(description="Probe configured providers")
    parser.add_argument("--config", default="config/providers.json")
    parser.add_argument("--timeout", type=float, default=5.0)
    args = parser.parse_args()

    settings = Settings()
    config = load_proxy_config(Path(args.config), auth_store=settings.auth_store_path)
    auth = TokenStore(settings.auth_store_path)
    healthy = 0
    with httpx.Client(timeout=args.timeout, follow_redirects=False, trust_env=False) as client:
        for provider in config.providers:
            if not provider.enabled:
                print(f"SKIP {provider.id}: disabled")
                continue
            if provider.native:
                if provider.native == "giga":
                    ok, detail = giga_status(settings)
                    print(f"{'OK  ' if ok else 'FAIL'} {provider.id}: native giga ({detail})")
                    healthy += int(ok)
                    continue
                ok, detail = native_auth_status(auth, provider.native)
                print(f"{'OK  ' if ok else 'FAIL'} {provider.id}: native ({detail})")
                healthy += int(ok)
                continue
            try:
                response = client.get(
                    provider.health_check_url,
                    headers={
                        **provider.extra_headers,
                        **build_auth_headers(provider),
                    },
                )
                ok = 200 <= response.status_code < 300
                if ok:
                    try:
                        payload = response.json()
                        if isinstance(payload, dict):
                            ok = not (payload.get("ok") is False or payload.get("healthy") is False)
                    except ValueError:
                        pass
                print(
                    f"{'OK  ' if ok else 'FAIL'} {provider.id}: "
                    f"{response.status_code} {provider.health_check_url}"
                )
                healthy += int(ok)
            except httpx.HTTPError as exc:
                print(f"FAIL {provider.id}: {type(exc).__name__} {provider.health_check_url}")

    enabled = sum(1 for provider in config.providers if provider.enabled)
    print(f"\n{healthy}/{enabled} enabled providers healthy")
    if enabled and healthy == 0:
        raise SystemExit(1)
    if healthy == 0:
        print("No enabled providers; the gateway will not serve chat requests.", file=sys.stderr)


if __name__ == "__main__":
    main()
