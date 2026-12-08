"""Presence/source flags for manually configured providers.

Used by ``freeproxy-status`` and the UI auth page. Only booleans and a source
label are returned; API keys and folder IDs never leave this module.
"""

from __future__ import annotations

import re
from typing import Any

from ..config import is_placeholder_key

_FOLDER_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _valid_key(value: str) -> bool:
    return (
        bool(value)
        and "${" not in value
        and not any(ch in value for ch in "\r\n")
        and not is_placeholder_key(value)
    )


def _valid_folder(value: str) -> bool:
    return bool(_FOLDER_PATTERN.fullmatch(value))


def _source(env: str, config: str, store: str) -> str | None:
    if env:
        return "env"
    if config and config != store:
        return "config"
    if store:
        return "store"
    if config:
        return "config"
    return None


def yandex_auth_state(
    *,
    env_api_key: object = "",
    env_folder_id: object = "",
    config_api_key: object = "",
    config_folder_id: object = "",
    store_api_key: object = "",
    store_folder_id: object = "",
) -> dict[str, Any]:
    """Return redacted Yandex credential flags and their priority source."""
    env_key = _text(env_api_key)
    env_folder = _text(env_folder_id)
    config_key = _text(config_api_key)
    config_folder = _text(config_folder_id)
    store_key = _text(store_api_key)
    store_folder = _text(store_folder_id)

    if not _valid_key(env_key):
        env_key = ""
    if not _valid_folder(env_folder):
        env_folder = ""
    if not _valid_key(config_key):
        config_key = ""
    if not _valid_folder(config_folder):
        config_folder = ""
    if not _valid_key(store_key):
        store_key = ""
    if not _valid_folder(store_folder):
        store_folder = ""

    key = env_key or config_key or store_key
    folder = env_folder or config_folder or store_folder
    key_source = _source(env_key, config_key, store_key)
    folder_source = _source(env_folder, config_folder, store_folder)
    sources = {source for source in (key_source, folder_source) if source}
    if "env" in sources:
        source = "env"
    elif "config" in sources:
        source = "config"
    elif "store" in sources:
        source = "store"
    else:
        source = None

    return {
        "configured": bool(_valid_key(key) and _valid_folder(folder)),
        "token_length": 0,
        "expired": False,
        "has_cookies": False,
        "has_api_key": bool(_valid_key(key)),
        "has_folder_id": bool(_valid_folder(folder)),
        "source": source,
    }
