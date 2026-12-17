from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

from .. import paths
from ..config import DEFAULT_AUTH_STORE_PATH, resolve_auth_store_path_layers

_PROVIDERS = ("deepseek", "qwen", "glm", "arena", "yandex")
_BROWSER_CHANNELS = ("chrome", "chromium", "playwright", "bundled")


def _normalise_browser_channel(value: str | None) -> str:
    channel = (value or "").strip().lower() or "chrome"
    if channel not in _BROWSER_CHANNELS:
        raise ValueError(
            "FP_AUTH_BROWSER_CHANNEL must be one of chrome, chromium, playwright (or bundled)"
        )
    return channel


def is_secrets_root(path: Path) -> bool:
    """Return True when *path* is a secrets directory we may tighten to 0700."""
    if path.name.casefold() == "secrets":
        return True
    try:
        return os.path.normcase(str(path.resolve())) == os.path.normcase(
            str(DEFAULT_AUTH_STORE_PATH.parent.resolve())
        )
    except (OSError, RuntimeError, ValueError):
        return False


def _dotenv_values() -> dict[str, str]:
    values: dict[str, str] = {}
    env_path = paths.env_file()
    if env_path.is_file():
        for key, value in dotenv_values(env_path).items():
            if value is not None:
                values[str(key)] = str(value)
    return values


def _env() -> dict[str, str]:
    values = _dotenv_values()
    values.update(os.environ)
    return values


def _first_env(env: dict[str, str], *names: str) -> str | None:
    for name in names:
        value = (env.get(name) or "").strip()
        if value:
            return value
    return None


def _path_from_env(env: dict[str, str], name: str, default: Path) -> Path:
    """Resolve a path option, treating blank/whitespace values as unset.

    ``Path("")`` is the current working directory, so a blank
    ``FP_AUTH_BROWSER_DIR`` used to point browser profiles at the project root.
    """
    raw = (env.get(name) or "").strip()
    return Path(raw) if raw else default


def _explicit_path(value: str | Path | None, default: Path) -> Path:
    """Normalize an explicit path override.

    Blank/whitespace strings mean "not supplied" and fall back to *default*.
    ``Path`` arguments keep normal path semantics, so ``Path(".")`` is still an
    intentional current-directory override.
    """
    if value is None:
        return default
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return default
        return Path(stripped)
    return Path(value)


def auth_env() -> dict[str, str]:
    """Return ``.env`` values overlaid with the process environment."""
    return _env()


def _explicit_store_path(store: str | Path) -> Path:
    """Normalize an explicit store override.

    Blank strings are rejected because ``--store ""`` is usually a shell
    mistake. ``Path`` arguments keep normal path semantics, so ``Path(".")``
    remains an intentional current-directory store.
    """
    if isinstance(store, str):
        stripped = store.strip()
        if not stripped:
            raise ValueError("auth store path must not be blank")
        return Path(stripped)
    return Path(store)


def _timeout_seconds(value: str | None) -> int:
    text = "" if value is None else value.strip()
    if not text:
        return 600
    try:
        timeout = int(text)
    except ValueError:
        # Do not echo the raw value: it may be a typo pasted near secrets.
        raise ValueError("FP_AUTH_TIMEOUT_SECONDS must be an integer") from None
    if timeout <= 0:
        raise ValueError("FP_AUTH_TIMEOUT_SECONDS must be greater than zero")
    return timeout


@dataclass(frozen=True)
class AuthPaths:
    """Filesystem locations for auth capture and native upstream exports."""

    store: Path = DEFAULT_AUTH_STORE_PATH
    browser_dir: Path = Path("secrets/browser")
    deepseek_repo: Path = Path("../FreeDeepseekAPI")
    qwen_repo: Path = Path("../FreeQwenApi")
    glm_repo: Path = Path("../GLM-Free-API")
    browser_channel: str = "chrome"
    chrome_path: str | None = None
    playwright_browsers_path: str | None = None
    timeout_seconds: int = 600

    @classmethod
    def from_env(
        cls,
        *,
        store: str | Path | None = None,
        browser_dir: str | Path | None = None,
        deepseek_repo: str | Path | None = None,
        qwen_repo: str | Path | None = None,
        glm_repo: str | Path | None = None,
        browser_channel: str | None = None,
        chrome_path: str | None = None,
        playwright_browsers_path: str | None = None,
        timeout_seconds: int | None = None,
    ) -> AuthPaths:
        dotenv = _dotenv_values()
        env = {**dotenv, **os.environ}
        store_path = (
            resolve_auth_store_path_layers(
                dotenv,
                os.environ,
                default=paths.auth_store_path(env),
            )
            if store is None
            else _explicit_store_path(store)
        )
        timeout = _timeout_seconds(
            str(timeout_seconds)
            if timeout_seconds is not None
            else env.get("FP_AUTH_TIMEOUT_SECONDS")
        )
        return cls(
            store=store_path,
            browser_dir=_explicit_path(
                browser_dir,
                _path_from_env(env, "FP_AUTH_BROWSER_DIR", paths.auth_browser_dir(env)),
            ),
            deepseek_repo=_explicit_path(
                deepseek_repo,
                _path_from_env(env, "FP_DEEPSEEK_REPO", Path("../FreeDeepseekAPI")),
            ),
            qwen_repo=_explicit_path(
                qwen_repo, _path_from_env(env, "FP_QWEN_REPO", Path("../FreeQwenApi"))
            ),
            glm_repo=_explicit_path(
                glm_repo, _path_from_env(env, "FP_GLM_REPO", Path("../GLM-Free-API"))
            ),
            browser_channel=_normalise_browser_channel(
                browser_channel or env.get("FP_AUTH_BROWSER_CHANNEL")
            ),
            chrome_path=chrome_path or _first_env(env, "FP_AUTH_CHROME_PATH", "CHROME_PATH"),
            playwright_browsers_path=playwright_browsers_path
            or _first_env(env, "PLAYWRIGHT_BROWSERS_PATH"),
            timeout_seconds=timeout,
        )

    @property
    def secrets_dir(self) -> Path:
        return self.store.parent

    @property
    def export_dir(self) -> Path:
        return self.secrets_dir / "exports"

    @property
    def audit_log(self) -> Path:
        return self.secrets_dir / "audit.log"

    @property
    def upstream_env_path(self) -> Path:
        return self.secrets_dir / "upstream.env"

    def browser_profile(self, provider: str) -> Path:
        if provider not in _PROVIDERS:
            raise ValueError(f"unknown provider: {provider}")
        return self.browser_dir / provider

    def export_dir_for(self, provider: str) -> Path:
        if provider not in _PROVIDERS:
            raise ValueError(f"unknown provider: {provider}")
        return self.export_dir / provider

    def repo_for(self, provider: str) -> Path:
        return {
            "deepseek": self.deepseek_repo,
            "qwen": self.qwen_repo,
            "glm": self.glm_repo,
            "arena": Path("."),
            "yandex": self.export_dir,
        }[provider]

    @staticmethod
    def providers() -> tuple[str, ...]:
        return _PROVIDERS
