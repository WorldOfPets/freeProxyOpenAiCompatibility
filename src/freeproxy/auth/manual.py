"""Manual API-key login for providers without a browser session.

Only Yandex AI Studio is supported today. Its credentials are a service-account
API key plus a folder ID, so there is nothing to capture from localStorage or
cookies. The command opens the cloud console for a human, then asks for the two
values locally. Secrets are never echoed or logged.
"""

from __future__ import annotations

import asyncio
import getpass
import re
import webbrowser
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass

from ..config import is_placeholder_key
from .capture import AuthCaptureError
from .paths import AuthPaths
from .store import TokenStore

FOLDER_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@dataclass(frozen=True)
class ManualLoginSpec:
    provider: str
    name: str
    console_url: str
    instructions: str


MANUAL_LOGIN_SPECS: dict[str, ManualLoginSpec] = {
    "yandex": ManualLoginSpec(
        provider="yandex",
        name="YandexGPT (Yandex AI Studio)",
        console_url="https://console.yandex.cloud/",
        instructions=(
            "YandexGPT использует API-ключ сервисного аккаунта и folder ID, "
            "а не браузерную сессию.\n"
            "1. В консоли Yandex Cloud создайте/выберите сервисный аккаунт.\n"
            "2. Выдайте ему роли ai.languageModels.user и ai.models.viewer "
            "(или yc.ai.models.viewer).\n"
            "3. Создайте API-ключ и скопируйте folder ID каталога."
        ),
    )
}


class _SkipManualLogin(Exception):
    """The user left a required value empty.

    Used only when a caller opts into ``allow_skip=True`` (kept for
    compatibility and tests; ``login all`` no longer includes Yandex).
    """


def _valid_api_key(value: str) -> bool:
    return (
        bool(value)
        and "${" not in value
        and not any(ch in value for ch in "\r\n")
        and not is_placeholder_key(value)
    )


def _valid_folder_id(value: str) -> bool:
    return bool(FOLDER_PATTERN.fullmatch(value))


def _existing_value(value: object, *, folder: bool) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if folder:
        return text if _valid_folder_id(text) else ""
    return text if _valid_api_key(text) else ""


def _open_console(url: str) -> None:
    with suppress(Exception):
        webbrowser.open(url)


async def _prompt_value(
    provider: str,
    prompt: str,
    *,
    existing: str,
    secret: bool,
    allow_skip: bool,
    validator: Callable[[str], bool] | None = None,
    invalid_message: str = "Недопустимое значение.",
) -> str:
    reader = getpass.getpass if secret else input
    while True:
        try:
            raw = await asyncio.to_thread(reader, prompt)
        except (EOFError, OSError):
            if allow_skip:
                raise _SkipManualLogin from None
            raise AuthCaptureError(f"[{provider}] ввод прерван") from None
        value = raw.strip()
        if not value:
            if existing:
                return existing
            if allow_skip:
                raise _SkipManualLogin
            raise AuthCaptureError(f"[{provider}] обязательное значение не задано")
        if validator is not None and not validator(value):
            print(invalid_message)
            continue
        return value


async def manual_login(
    provider: str,
    *,
    paths: AuthPaths,
    store: TokenStore | None = None,
    headless: bool = False,
    allow_skip: bool = False,
) -> bool:
    """Ask for manual API-key credentials and store them.

    Returns ``True`` when an entry was saved and ``False`` only when the
    caller passed ``allow_skip=True`` and the user left a required value
    empty. An explicit ``login yandex`` (and any other call without
    ``allow_skip``) raises :class:`AuthCaptureError` instead. Yandex is not
    part of ``login all`` and always needs an explicit provider name.
    """
    spec = MANUAL_LOGIN_SPECS.get(provider)
    if spec is None:
        raise AuthCaptureError(f"Unknown manual-login provider: {provider}")

    token_store = store or TokenStore(paths.store)
    try:
        existing = token_store.provider(provider) or {}
    except Exception as exc:  # noqa: BLE001 - a broken store must be actionable
        raise AuthCaptureError(
            f"[{provider}] не удалось прочитать token store ({type(exc).__name__})"
        ) from None

    existing_key = _existing_value(existing.get("api_key"), folder=False)
    existing_folder = _existing_value(existing.get("folder_id"), folder=True)

    print(f"\n[{provider}] {spec.name}")
    print(spec.instructions)
    if existing_key and existing_folder:
        print(f"[{provider}] Сохранённые значения найдены: Enter — оставить их.")
    if not headless:
        _open_console(spec.console_url)

    key_prompt = f"[{provider}] API-ключ"
    folder_prompt = f"[{provider}] Folder ID"
    if existing_key:
        key_prompt += " (Enter — оставить сохранённый)"
    if existing_folder:
        folder_prompt += " (Enter — оставить сохранённый)"
    key_prompt += ": "
    folder_prompt += ": "

    try:
        api_key = await _prompt_value(
            provider,
            key_prompt,
            existing=existing_key,
            secret=True,
            allow_skip=allow_skip,
            validator=_valid_api_key,
            invalid_message="API-ключ содержит недопустимые символы.",
        )
        folder_id = await _prompt_value(
            provider,
            folder_prompt,
            existing=existing_folder,
            secret=False,
            allow_skip=allow_skip,
            validator=_valid_folder_id,
            invalid_message=(
                "Folder ID должен содержать 1–64 символа: A-Z, a-z, 0-9, '_' или '-'."
            ),
        )
    except _SkipManualLogin:
        print(f"[{provider}] Пропущено: значения не заданы.")
        return False

    values: dict[str, str] = {"api_key": api_key, "folder_id": folder_id}
    try:
        await asyncio.to_thread(token_store.upsert, provider, values)
    except Exception as exc:  # noqa: BLE001 - keep the message secret-free
        raise AuthCaptureError(
            f"[{provider}] не удалось сохранить credentials ({type(exc).__name__})"
        ) from None
    print(f"[{provider}] Сохранено: api_key=yes, folder=yes.")
    return True
