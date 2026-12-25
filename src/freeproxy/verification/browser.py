"""Browser profile helpers shared by ``freeproxy-auth`` and ``freeproxy-verify``."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..auth.capture import capture
from ..auth.exporters import export_provider
from ..auth.fslinks import ensure_private_dir
from ..auth.paths import AuthPaths
from ..auth.store import AuthStoreError, TokenStore, has_arena_cookies, sane_expiry
from .instructions import instruction_for
from .models import VerificationSession

VERIFICATION_PROVIDERS = ("glm", "qwen", "deepseek", "arena")

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CaptureOutcome:
    """Secret-free summary of one browser capture."""

    provider: str
    store_path: Path
    opened: bool
    token_length: int = 0
    cookie_count: int = 0
    expires_at: int | None = None
    exported: tuple[str, ...] = field(default_factory=tuple)


def _ensure_profile_dir(provider: str, paths: AuthPaths) -> Path:
    """Create the browser profile directory with owner-only permissions.

    Chrome writes cookies and tokens into this directory, so it is created
    privately before the browser starts by the shared filesystem helper.
    """
    return ensure_private_dir(paths.browser_profile(provider))


async def capture_provider(
    provider: str,
    paths: AuthPaths,
    *,
    confirm: Callable[[], Awaitable[None]] | None = None,
    headless: bool = False,
    cdp_url: str | None = None,
    store: TokenStore | None = None,
    export_files: bool = True,
    open_browser: bool = True,
    rotate_auth_epoch: bool = True,
    capture_func: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> CaptureOutcome:
    """Capture and persist one provider session.

    ``open_browser=False`` (used by ``--dry-run``/``--no-open``) reads the
    existing store without starting Playwright. The browser is only ever
    opened for a real, user-confirmed login. ``rotate_auth_epoch=False`` keeps
    the current sticky-chat auth epoch: verification is not a new login.
    """
    if provider not in VERIFICATION_PROVIDERS:
        raise ValueError(f"provider '{provider}' has no browser profile")
    store = store or TokenStore(paths.store)

    if not open_browser:
        data = await asyncio.to_thread(_load_provider, store, provider)
        return _outcome(provider, store, data, opened=False)

    _ensure_profile_dir(provider, paths)
    data = await (capture_func or capture)(
        provider,
        paths,
        headless=headless,
        confirm=confirm,
        cdp_url=cdp_url,
    )
    await asyncio.to_thread(store.upsert, provider, data, rotate_auth_epoch=rotate_auth_epoch)

    exported: list[str] = []
    if export_files:
        exported = await asyncio.to_thread(_export, store, paths, provider)
    outcome = _outcome(provider, store, data, opened=True, exported=exported)
    if provider == "arena":
        print(f"[{provider}] Сохранено в {store.path} (cookies {outcome.cookie_count}).")
    else:
        print(f"[{provider}] Сохранено в {store.path} (token {outcome.token_length} chars).")
    return outcome


def _load_provider(store: TokenStore, provider: str) -> dict[str, Any]:
    try:
        return store.provider(provider) or {}
    except AuthStoreError:
        return {}


def _export(store: TokenStore, paths: AuthPaths, provider: str) -> list[str]:
    try:
        return [str(path) for path in export_provider(store, paths, provider)]
    except (OSError, AuthStoreError) as exc:
        # The token store is already written; a broken or unsafe legacy export
        # path must not turn a successful manual login into a failure.
        logger.warning("legacy %s export skipped: %s", provider, exc)
        return []


def _outcome(
    provider: str,
    store: TokenStore,
    data: dict[str, Any],
    *,
    opened: bool,
    exported: list[str] | None = None,
) -> CaptureOutcome:
    token = str(data.get("token") or "")
    cookies = data.get("cookies")
    cookie_count = len(cookies) if isinstance(cookies, list) else 0
    return CaptureOutcome(
        provider=provider,
        store_path=store.path,
        opened=opened,
        token_length=len(token),
        cookie_count=cookie_count,
        expires_at=sane_expiry(data.get("expires_at")),
        exported=tuple(exported or ()),
    )


def profile_info(provider: str, paths: AuthPaths) -> dict[str, Any]:
    """Non-secret profile coordinates used by the admin ``prepare`` endpoint."""
    if provider not in VERIFICATION_PROVIDERS:
        raise ValueError(f"provider '{provider}' has no browser profile")
    return {
        "profile_dir": str(paths.browser_profile(provider)),
        "store_path": str(paths.store),
        "browser_channel": paths.browser_channel,
        "chrome_path": paths.chrome_path,
        "timeout_seconds": paths.timeout_seconds,
    }


def instructions_for(session: VerificationSession) -> str:
    return instruction_for(session.provider, session.reason, session.action)


def validate_refreshed_credentials(
    provider: str,
    store_path: Path,
) -> tuple[bool, str]:
    """Check the token store after a manual login without contacting upstreams.

    Only used for ``verification_reason=auth``: a captcha or WAF may be solved
    without touching the store, but "auth expired" is only meaningful once a
    fresh token is actually present.
    """
    try:
        data = TokenStore(store_path).provider(provider) or {}
    except AuthStoreError:
        return False, "Auth store is unreadable; fix it and retry complete."
    if provider == "arena":
        if not has_arena_cookies(data):
            return (
                False,
                "Arena session cookies are still missing; finish the login in the "
                "browser profile and retry complete.",
            )
        return True, ""
    token = str(data.get("token") or "")
    if provider == "glm" and not token:
        token = str(data.get("zai_token") or "")
    if not token:
        return (
            False,
            f"{provider} token is still missing; finish the login in the browser "
            "profile and retry complete.",
        )
    expires_at = sane_expiry(data.get("expires_at"))
    if expires_at is not None and expires_at <= int(time.time()):
        return (
            False,
            f"{provider} token is still expired; sign in again and retry complete.",
        )
    return True, ""


__all__ = [
    "VERIFICATION_PROVIDERS",
    "CaptureOutcome",
    "capture_provider",
    "instructions_for",
    "profile_info",
    "validate_refreshed_credentials",
]
