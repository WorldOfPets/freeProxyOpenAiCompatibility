from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

from .. import paths
from ..config import DEFAULT_AUTH_STORE_PATH, resolve_auth_store_path

_PROVIDERS = ("deepseek", "qwen", "glm", "arena")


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


def _env() -> dict[str, str]:
    values: dict[str, str] = {}
    env_path = paths.env_file()
    if env_path.is_file():
        for key, value in dotenv_values(env_path).items():
            if value is not None:
                values[str(key)] = str(value)
    values.update(os.environ)
    return values


def _first_env(env: dict[str, str], *names: str) -> str | None:
    for name in names:
        value = (env.get(name) or "").strip()
        if value:
            return value
    return None


def auth_env() -> dict[str, str]:
    """Return ``.env`` values overlaid with the process environment."""
    return _env()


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
        deepseek_repo: str | Path | None = None,
        qwen_repo: str | Path | None = None,
        glm_repo: str | Path | None = None,
        browser_channel: str | None = None,
        chrome_path: str | None = None,
        playwright_browsers_path: str | None = None,
        timeout_seconds: int | None = None,
    ) -> AuthPaths:
        env = _env()
        return cls(
            store=(
                Path(store)
                if store
                else resolve_auth_store_path(env, default=paths.auth_store_path(env))
            ),
            browser_dir=Path(env.get("FP_AUTH_BROWSER_DIR") or paths.auth_browser_dir(env)),
            deepseek_repo=Path(deepseek_repo or env.get("FP_DEEPSEEK_REPO", "../FreeDeepseekAPI")),
            qwen_repo=Path(qwen_repo or env.get("FP_QWEN_REPO", "../FreeQwenApi")),
            glm_repo=Path(glm_repo or env.get("FP_GLM_REPO", "../GLM-Free-API")),
            browser_channel=browser_channel or env.get("FP_AUTH_BROWSER_CHANNEL", "chrome"),
            chrome_path=chrome_path or _first_env(env, "FP_AUTH_CHROME_PATH", "CHROME_PATH"),
            playwright_browsers_path=playwright_browsers_path
            or _first_env(env, "PLAYWRIGHT_BROWSERS_PATH"),
            timeout_seconds=timeout_seconds or int(env.get("FP_AUTH_TIMEOUT_SECONDS", "600")),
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
        }[provider]

    @staticmethod
    def providers() -> tuple[str, ...]:
        return _PROVIDERS
