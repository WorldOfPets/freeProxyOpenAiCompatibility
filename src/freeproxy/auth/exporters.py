from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from .fslinks import is_link_like
from .paths import AuthPaths
from .store import AuthStoreError, TokenStore, sane_expiry, secure_write

# Qwen account ids come from an untrusted ``session/tokens.json`` and become a
# single directory component under ``session/accounts``. Keep the alphabet
# ASCII-only so Windows normalization and Unicode lookalikes cannot widen it.
_ACCOUNT_ID_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")


def _account_id(value: object) -> str | None:
    """Return *value* when it is a safe single-component account id."""
    if not isinstance(value, str) or value in {".", ".."}:
        return None
    if _ACCOUNT_ID_PATTERN.fullmatch(value) is None:
        return None
    return value


def _qwen_account_dir(session: Path, account_id: str) -> Path:
    """Resolve ``session/accounts/<account_id>`` and keep it inside the root.

    The id is validated first, but a symlinked/junction ``session``,
    ``session/accounts`` or an existing ``accounts/<id>`` link can still
    redirect the write outside the auth tree. Fail before creating directories
    or writing credentials.
    """
    if is_link_like(session):
        raise AuthStoreError(
            f"refusing to export Qwen credentials: {session} is a symlink or junction"
        )
    accounts_root = session / "accounts"
    if is_link_like(accounts_root):
        raise AuthStoreError(
            f"refusing to export Qwen credentials: {accounts_root} is a symlink or junction"
        )
    account_dir = accounts_root / account_id
    if is_link_like(account_dir):
        raise AuthStoreError(
            f"refusing to export Qwen credentials: {account_dir} is a symlink or junction"
        )
    try:
        resolved_root = accounts_root.resolve()
        resolved_dir = account_dir.resolve()
    except (OSError, RuntimeError) as exc:
        raise AuthStoreError(
            f"refusing to export Qwen credentials: cannot resolve {accounts_root}"
        ) from exc
    if not resolved_dir.is_relative_to(resolved_root):
        raise AuthStoreError(
            f"refusing to export Qwen credentials: {account_dir} escapes {accounts_root}"
        )
    return account_dir


def _export_dir(paths: AuthPaths, provider: str) -> Path:
    return paths.export_dir_for(provider)


def _repo_or_export(paths: AuthPaths, provider: str, repo: Path) -> Path:
    return repo if repo.is_dir() else _export_dir(paths, provider)


def _write_json(path: Path, payload: Any) -> None:
    secure_write(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    )


def _backup_unreadable(path: Path) -> Path:
    """Preserve a malformed existing export before replacing it.

    Delegates to the shared symlink-safe backup helper: an occupied
    ``.bak-*`` path (including a dangling symlink) is skipped via ``lexists``,
    the backup is created with ``O_EXCL|O_NOFOLLOW``, and a symlink source is
    backed up as a link instead of following it.
    """
    from ..setup.backup import backup_file

    backup = backup_file(path)
    if backup is None:
        raise FileNotFoundError(path)
    return backup


def export_deepseek(data: dict[str, Any], paths: AuthPaths) -> Path:
    target = _repo_or_export(paths, "deepseek", paths.deepseek_repo) / "deepseek-auth.json"
    cookies = data.get("cookies") or []
    cookie = str(data.get("cookie") or "")
    if not cookie and isinstance(cookies, list):
        cookie = "; ".join(
            f"{item.get('name')}={item.get('value')}"
            for item in cookies
            if isinstance(item, dict) and item.get("name") and item.get("value")
        )
    payload = {
        "token": str(data.get("token") or ""),
        "hif_dliq": str(data.get("hif_dliq") or ""),
        "hif_leim": str(data.get("hif_leim") or ""),
        "cookie": cookie,
        "wasmUrl": str(
            data.get("wasm_url")
            or "https://fe-static.deepseek.com/chat/static/sha3_wasm_bg.7b9ca65ddd.wasm"
        ),
    }
    _write_json(target, payload)
    return target


def export_qwen(data: dict[str, Any], paths: AuthPaths) -> list[Path]:
    base = _repo_or_export(paths, "qwen", paths.qwen_repo)
    session = base / "session"
    token = str(data.get("token") or "")
    cookies = data.get("cookies") or []
    baxia_headers = data.get("baxia_headers") or {}

    tokens_path = session / "tokens.json"
    existing: list[dict[str, Any]] = []
    if tokens_path.is_file():
        malformed = False
        try:
            loaded = json.loads(tokens_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                # Drop records that cannot map to a safe directory before they
                # can influence the path, the rewritten file or the id pool.
                existing = [
                    item
                    for item in loaded
                    if isinstance(item, dict) and _account_id(item.get("id")) is not None
                ]
            else:
                malformed = True
        except (OSError, UnicodeError, json.JSONDecodeError):
            malformed = True
        if malformed:
            _backup_unreadable(tokens_path)

    account = next((item for item in existing if item.get("token") == token), None)
    if account is None:
        used = {
            existing_id
            for item in existing
            if (existing_id := _account_id(item.get("id"))) is not None
        }
        base_ms = int(time.time() * 1000)
        suffix = 0
        account_id = f"acc_{base_ms}"
        while account_id in used:
            suffix += 1
            account_id = f"acc_{base_ms + suffix}"
        account = {
            "id": account_id,
            "token": token,
            "resetAt": None,
            "label": "freeproxy-auth",
        }
        existing.append(account)
    else:
        existing_id = _account_id(account.get("id"))
        if existing_id is None:  # pragma: no cover - sanitization above guarantees this
            raise AuthStoreError("refusing to export Qwen credentials: invalid account id")
        account_id = existing_id
    account_dir = _qwen_account_dir(session, account_id)
    account_dir.mkdir(parents=True, exist_ok=True)

    written: list[Path] = []
    token_path = session / "auth_token.txt"
    secure_write(token_path, token)
    written.append(token_path)

    _write_json(tokens_path, existing)
    written.append(tokens_path)

    account_token = account_dir / "token.txt"
    secure_write(account_token, token)
    written.append(account_token)

    if isinstance(cookies, list) and cookies:
        cookies_path = account_dir / "cookies.json"
        _write_json(cookies_path, cookies)
        written.append(cookies_path)

    if isinstance(baxia_headers, dict) and baxia_headers:
        baxia_path = session / "baxia.json"
        _write_json(baxia_path, {"headers": baxia_headers})
        written.append(baxia_path)

    return written


def write_upstream_env(data: dict[str, Any], paths: AuthPaths) -> Path | None:
    token = str(data.get("token") or "")
    if not token or "\n" in token or "\r" in token:
        return None
    path = paths.upstream_env_path
    secure_write(path, f"# Generated by freeproxy-auth\nZAI_TOKEN={token}\n")
    return path


def export_provider(store: TokenStore, paths: AuthPaths, provider: str) -> list[Path]:
    data = store.provider(provider)
    if not data:
        return []
    token = str(data.get("token") or "")
    if provider == "glm" and not token:
        # Older GLM captures stored the session as ZAI_TOKEN.
        token = str(data.get("zai_token") or "")
    if not token:
        return []
    expires_at = sane_expiry(data.get("expires_at"))
    if expires_at is not None and expires_at <= int(time.time()):
        return []
    if provider == "deepseek":
        return [export_deepseek(data, paths)]
    if provider == "qwen":
        return export_qwen(data, paths)
    if provider == "glm":
        path = write_upstream_env({**data, "token": token}, paths)
        return [path] if path else []
    return []


def export_all(store: TokenStore, paths: AuthPaths) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for provider in ("deepseek", "qwen", "glm"):
        files = export_provider(store, paths, provider)
        if files:
            result[provider] = [str(path) for path in files]
    return result
