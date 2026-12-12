from __future__ import annotations

import json
import math
import os
import re
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from ..config import is_placeholder_key
from .fslinks import chmod_no_follow, is_link_like
from .paths import is_secrets_root

_STORE_VERSION = 1
# JWT ``exp`` values are epoch seconds. Magnitudes past 2100-01-01 cannot be a
# real token lifetime and would overflow platform time formatting, so they are
# treated as unknown rather than crashing the status commands.
_MAX_EXPIRY_SECONDS = 4_102_444_800
_PROVIDERS = ("deepseek", "qwen", "glm", "arena", "yandex")
_ARENA_COOKIE_PREFIX = "arena-auth-prod-v1"
_YANDEX_FOLDER_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _first_link_like(path: Path) -> Path | None:
    """Return the first link-like component of *path*, including ancestors."""
    for candidate in (path, *path.parents):
        if is_link_like(candidate):
            return candidate
    return None


@contextmanager
def _cross_process_lock(path: Path) -> Iterator[None]:
    """Best-effort advisory lock around a read-modify-write of the store.

    ``freeproxy-auth`` and ``freeproxy-verify`` are separate processes; without
    this lock two simultaneous logins could drop one provider's entry. The lock
    file lives next to the store and is created with ``0600``.
    """
    lock_path = path.with_name(path.name + ".lock")
    linked = _first_link_like(lock_path)
    if linked is not None:
        raise AuthStoreError(f"refusing to lock {path}: {linked} is a symlink or junction")
    parent_existed = path.parent.exists()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed or is_secrets_root(lock_path.parent):
        chmod_no_follow(lock_path.parent, 0o700)

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise AuthStoreError(
            f"cannot open token-store lock {lock_path}: {exc.strerror or exc}"
        ) from exc
    try:
        handle = os.fdopen(fd, "a+b")
    except BaseException:
        os.close(fd)
        raise
    chmod_no_follow(lock_path, 0o600)
    try:
        if os.name == "posix":
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        else:  # pragma: no cover - exercised on Windows only
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        yield
    finally:
        with suppress(OSError):
            if os.name == "posix":
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            else:  # pragma: no cover - exercised on Windows only
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        handle.close()


# The same advisory lock protects the token store and the chat session store.
# Exposing it under a public name keeps both writers on one implementation.
cross_process_lock = _cross_process_lock


def has_arena_cookie_list(cookies: Any) -> bool:
    """Return True when a cookie list contains a complete Arena session."""
    if not isinstance(cookies, list):
        return False
    names = {
        str(cookie.get("name") or "").lower()
        for cookie in cookies
        if isinstance(cookie, dict) and cookie.get("value")
    }
    if _ARENA_COOKIE_PREFIX in names:
        return True
    chunk_prefix = _ARENA_COOKIE_PREFIX + "."
    chunks = []
    for name in names:
        if not name.startswith(chunk_prefix):
            continue
        suffix = name[len(chunk_prefix) :]
        if suffix.isascii() and suffix.isdigit():
            chunks.append(name)
    return len(chunks) >= 2


def has_arena_cookies(value: dict[str, Any] | None) -> bool:
    """Return True when the store contains a complete Arena session."""
    if not isinstance(value, dict):
        return False
    return has_arena_cookie_list(value.get("cookies"))


class AuthStoreError(RuntimeError):
    pass


def sane_expiry(value: object) -> int | None:
    """Return *value* as epoch seconds when plausible, otherwise ``None``.

    Only values that cannot be formatted safely are rejected: non-numeric
    types, booleans, non-finite floats and magnitudes past 2100-01-01. Finite
    negative values are kept so an already-expired timestamp still reports
    ``expired: True`` instead of turning into "unknown".
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        # ``bool`` is an ``int`` subclass; int(True) == 1 was an accidental
        # epoch-1 timestamp, never a real expiry, so it counts as unknown.
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        value = int(value)
    if abs(value) > _MAX_EXPIRY_SECONDS:
        return None
    return int(value)


def decode_jwt_expiry(token: str) -> int | None:
    """Return a JWT exp timestamp without verifying the signature."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    import base64

    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    exp = data.get("exp") if isinstance(data, dict) else None
    return sane_expiry(exp)


def secure_write(path: Path, text: str, *, mode: int = 0o600) -> None:
    if is_link_like(path.parent):
        raise AuthStoreError(f"refusing to write {path}: {path.parent} is a symlink or junction")
    existed = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not existed or is_secrets_root(path.parent):
        chmod_no_follow(path.parent, 0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp_name)


class TokenStore:
    def __init__(self, path: Path | str = Path("secrets/tokens.json")) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"version": _STORE_VERSION, "providers": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except UnicodeError as exc:
            raise AuthStoreError(f"Cannot read auth store {self.path}: not valid UTF-8") from exc
        except (OSError, json.JSONDecodeError, RecursionError) as exc:
            raise AuthStoreError(f"Cannot read auth store {self.path}: {exc}") from exc
        if not isinstance(data, dict):
            raise AuthStoreError(f"Auth store {self.path} is not a JSON object")
        providers = data.get("providers")
        if not isinstance(providers, dict):
            providers = {}
        return {"version": _STORE_VERSION, "providers": providers}

    def save(self, data: dict[str, Any]) -> None:
        with _cross_process_lock(self.path):
            self._save_unlocked(data)

    def _save_unlocked(self, data: dict[str, Any]) -> None:
        payload = {
            "version": _STORE_VERSION,
            "providers": data.get("providers", {}),
        }
        secure_write(
            self.path,
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )

    def provider(self, provider: str) -> dict[str, Any] | None:
        value = self.load()["providers"].get(provider)
        return value if isinstance(value, dict) else None

    def upsert(
        self,
        provider: str,
        values: dict[str, Any],
        *,
        rotate_auth_epoch: bool = True,
    ) -> dict[str, Any]:
        """Merge provider credentials into the store.

        ``rotate_auth_epoch=True`` is the login/refresh path: every call starts
        a new auth epoch so sticky upstream chats bound to the previous
        credentials are abandoned. Manual verification (``freeproxy-verify``)
        passes ``False`` so solving a captcha/WAF keeps the epoch, and a legacy
        store without an epoch stays without one.
        """
        if provider not in _PROVIDERS:
            raise AuthStoreError(f"Unknown provider: {provider}")
        with _cross_process_lock(self.path):
            data = self.load()
            provider_data = dict(data["providers"].get(provider) or {})
            provider_data.update(values)
            provider_data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            if rotate_auth_epoch:
                # Every login/credential refresh starts a new auth epoch so
                # sticky upstream chats bound to the previous credentials are
                # abandoned.
                provider_data["auth_epoch"] = uuid.uuid4().hex
            token = str(provider_data.get("token") or "")
            if token:
                expiry = decode_jwt_expiry(token)
                if expiry is not None:
                    provider_data["expires_at"] = expiry
                else:
                    provider_data.pop("expires_at", None)
            else:
                # A cleared token must not leave a legacy expiry behind.
                provider_data.pop("expires_at", None)
            data["providers"][provider] = provider_data
            self._save_unlocked(data)
            return provider_data

    def status(self) -> dict[str, Any]:
        data = self.load()["providers"]
        now = int(time.time())
        result: dict[str, Any] = {}
        for provider in _PROVIDERS:
            value = data.get(provider)
            if not isinstance(value, dict):
                result[provider] = {"configured": False}
                continue
            if provider == "yandex":
                api_key = str(value.get("api_key") or "").strip()
                valid_key = bool(
                    api_key
                    and "${" not in api_key
                    and not any(ch in api_key for ch in "\r\n")
                    and not is_placeholder_key(api_key)
                )
                folder_id = str(value.get("folder_id") or "").strip()
                valid_folder = bool(_YANDEX_FOLDER_PATTERN.fullmatch(folder_id))
                result[provider] = {
                    "configured": valid_key and valid_folder,
                    "token_length": 0,
                    "updated_at": value.get("updated_at"),
                    "expires_at": None,
                    "expired": False,
                    "has_cookies": False,
                    "has_baxia": False,
                    "has_deepseek_headers": False,
                    "has_api_key": valid_key,
                    "has_folder_id": valid_folder,
                }
                continue
            token = str(value.get("token") or "")
            if provider == "glm" and not token:
                # Legacy GLM captures kept the session as ``zai_token``.
                token = str(value.get("zai_token") or "")
            if provider == "arena":
                # Arena validity is defined by cookies; the JWT (when present)
                # is legacy state and must not gate the session.
                expires_int = None
            else:
                expires_at = value.get("expires_at")
                if isinstance(expires_at, (int, float)):
                    expires_int = sane_expiry(expires_at)
                else:
                    expires_int = decode_jwt_expiry(token) if token else None
            configured = has_arena_cookies(value) if provider == "arena" else bool(token)
            result[provider] = {
                "configured": configured,
                "token_length": len(token),
                "updated_at": value.get("updated_at"),
                "expires_at": expires_int,
                "expired": bool(expires_int and expires_int <= now),
                "has_cookies": bool(value.get("cookies") or value.get("cookie")),
                "has_baxia": bool(value.get("baxia_headers")),
                "has_deepseek_headers": bool(value.get("hif_dliq") or value.get("hif_leim")),
            }
        return result
