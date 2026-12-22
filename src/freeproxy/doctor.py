"""Read-only diagnostics for a FreeProxyAPI installation.

The doctor answers one question for a new user: "what is wrong, and what do I
run to fix it?". It never prints secret values: only paths, presence, lengths,
file modes and HTTP status codes.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import ipaddress
import os
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values
from pydantic import ValidationError

from . import paths
from .auth.store import AuthStoreError, TokenStore
from .cli_io import JsonErrorArgumentParser, json_dumps, make_output_robust
from .config import (
    ConfigurationError,
    Settings,
    env_flag,
    env_value,
    is_loopback_host,
    is_placeholder_key,
    load_proxy_config,
    parse_env_bool,
    resolve_auth_store_path_layers,
    resolve_giga_env,
    validation_errors,
)
from .egress import (
    EgressProxyMode,
    ProxyEndpoint,
    host_matches_allowlist,
    parse_proxy_regions,
    parse_proxy_urls,
)
from .http_safety import InsecureHTTPError, check_http_key_safety
from .ports import port_is_free

Level = Literal["ok", "warn", "error"]

OK: Level = "ok"
WARN: Level = "warn"
ERROR: Level = "error"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
PROVIDERS = ("deepseek", "qwen", "glm", "arena")
_NETWORK_TIMEOUT_SECONDS = 3.0
_TRUE_VALUES = {"1", "true", "yes", "on"}

_LEVEL_COLORS = {OK: "\033[32m", WARN: "\033[33m", ERROR: "\033[31m"}
_RESET = "\033[0m"


def _playwright_cache_dir(
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Return the platform default Playwright browser cache directory.

    ``PLAYWRIGHT_BROWSERS_PATH`` wins when it points at a user directory;
    Playwright treats the special value ``0`` as "store browsers in the package",
    which is not a location the doctor can inspect.
    """
    platform = sys.platform if platform is None else platform
    env = os.environ if env is None else env
    home = Path.home() if home is None else home

    override = (env.get("PLAYWRIGHT_BROWSERS_PATH") or "").strip()
    if override and override != "0":
        return Path(override).expanduser()
    if platform.startswith("darwin"):
        return home / "Library" / "Caches" / "ms-playwright"
    if platform.startswith("win"):
        local_appdata = (env.get("LOCALAPPDATA") or "").strip()
        base = Path(local_appdata) if local_appdata else home / "AppData" / "Local"
        return base / "ms-playwright"
    return home / ".cache" / "ms-playwright"


def _chrome_override(env: Mapping[str, str]) -> Path | None:
    """Return the explicit browser override from the environment, if any."""
    override = (env_value(env, "FP_AUTH_CHROME_PATH") or "").strip() or (
        env.get("CHROME_PATH") or ""
    ).strip()
    if not override:
        return None
    return Path(override).expanduser()


def _chrome_candidates(
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> list[Path]:
    """Return Chrome locations to probe, honouring the auth capture overrides."""
    platform = sys.platform if platform is None else platform
    env = os.environ if env is None else env

    candidates: list[Path] = []

    def add(path: str | Path) -> None:
        candidate = Path(path).expanduser()
        if candidate not in candidates:
            candidates.append(candidate)

    override = _chrome_override(env)
    if override is not None:
        add(override)
    if platform.startswith("darwin"):
        for path in (
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ):
            add(path)
    elif platform.startswith("win"):
        for root in (
            env.get("PROGRAMFILES"),
            env.get("PROGRAMFILES(X86)"),
            env.get("LOCALAPPDATA"),
        ):
            if root and root.strip():
                base = Path(root)
                add(base / "Google" / "Chrome" / "Application" / "chrome.exe")
                add(base / "Microsoft" / "Edge" / "Application" / "msedge.exe")
    else:
        for path in (
            "/opt/google/chrome/chrome",
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/usr/bin/microsoft-edge",
        ):
            add(path)

    path_env = env.get("PATH")
    if path_env:
        for name in (
            "google-chrome",
            "google-chrome-stable",
            "chromium",
            "chromium-browser",
            "microsoft-edge",
        ):
            found = shutil.which(name, path=path_env)
            if found:
                add(found)
    return candidates


@dataclass(frozen=True)
class Finding:
    """One diagnostic result. Messages must never contain secret values."""

    level: Level
    check: str
    message: str
    hint: str | None = None
    # Structural marker for findings the first-run wizard repairs in stage 2.
    repairable: bool = False


@dataclass
class _Context:
    cwd: Path
    raw: dict[str, str]
    env_file: Path | None
    settings: Settings | None
    store_path: Path = Path("secrets/tokens.json")
    store_status: dict[str, dict[str, Any]] | None = None
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    target_ok: bool = True


def _clip(text: object, limit: int) -> str:
    collapsed = " ".join(str(text).split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 3] + "..."


def _flag(value: str | None, *, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in _TRUE_VALUES


def _read_error(exc: BaseException) -> str:
    if isinstance(exc, UnicodeError):
        return "not valid UTF-8"
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    return type(exc).__name__


def _windows_acl_issues(path: Path) -> tuple[list[str] | None, str | None]:
    """Return unexpected ACL SIDs using .NET, without PowerShell Get-Acl."""
    script = r"""
$ErrorActionPreference = 'Stop'
$path = $env:FP_DOCTOR_ACL_PATH
$item = Get-Item -LiteralPath $path -Force
if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
    [Console]::Out.WriteLine('ERROR:reparse point')
    exit 3
}
if ($item.PSIsContainer) {
    $acl = [System.IO.Directory]::GetAccessControl($path)
} else {
    $acl = [System.IO.File]::GetAccessControl($path)
}
$owner = $acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value
$current = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$allowed = @($current, 'S-1-5-18', 'S-1-5-32-544')
$rules = $acl.GetAccessRules(
    $true,
    $true,
    [System.Security.Principal.SecurityIdentifier]
)
$unexpected = @()
if ($owner -notin $allowed) { $unexpected += $owner }
$unexpected += @(
    $rules |
        ForEach-Object { $_.IdentityReference.Value } |
        Where-Object { $_ -notin $allowed } |
        Sort-Object -Unique
)
$unexpected = @($unexpected | Sort-Object -Unique)
if ($unexpected.Count -gt 0) {
    [Console]::Out.WriteLine('UNSAFE:' + ($unexpected -join ','))
    exit 2
}
[Console]::Out.WriteLine('SAFE')
"""
    environment = dict(os.environ)
    environment["FP_DOCTOR_ACL_PATH"] = str(path)
    try:
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                script,
            ],
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return None, _read_error(exc)

    output = completed.stdout.strip()
    if completed.returncode == 0 and output == "SAFE":
        return [], None
    if completed.returncode == 2 and output.startswith("UNSAFE:"):
        return [sid for sid in output.removeprefix("UNSAFE:").split(",") if sid], None
    if output == "ERROR:reparse point":
        return None, "the .env path is a reparse point"
    return None, f"ACL query exited with status {completed.returncode}"


def _windows_env_acl_finding(path: Path) -> Finding:
    issues, error = _windows_acl_issues(path)
    if error is not None:
        return Finding(
            WARN,
            "env",
            f"Cannot verify the Windows ACL for {path} ({error}).",
            "Use a local NTFS directory and allow the Windows PowerShell ACL check to run.",
        )
    if issues:
        return Finding(
            WARN,
            "env",
            f"Windows ACL for {path} grants access to additional principals: {', '.join(issues)}.",
            "Restrict the file to its owner, SYSTEM, and Administrators; rerun the portable launcher to repair FP_HOME ACLs.",
        )
    return Finding(
        OK,
        "env",
        f"Windows ACL for {path} is limited to its owner, SYSTEM, and Administrators.",
    )


def _dotenv(path: Path) -> tuple[dict[str, str], str | None]:
    if not path.is_file():
        return {}, None
    try:
        values = dotenv_values(path)
    except (OSError, UnicodeError) as exc:
        return {}, f"cannot read {path}: {_read_error(exc)}"
    return {str(key): str(value) for key, value in values.items() if value is not None}, None


def _read_sources(cwd: Path) -> tuple[dict[str, str], dict[str, str], str | None]:
    """Return ``(process env, .env values, error)`` without merging them."""
    file_values, error = _dotenv(cwd / ".env")
    return dict(os.environ), file_values, error


def _is_repo_root(path: Path) -> bool:
    return (path / ".git").exists() or (path / "pyproject.toml").is_file()


def _parent_repo_env(cwd: Path) -> Path | None:
    """Find a parent `.env` only inside a directory that looks like the project root.

    Walking every parent would pick up unrelated files such as `$HOME/.env`;
    the doctor only reports a parent `.env` when the parent has `pyproject.toml`
    or `.git`.
    """
    for parent in cwd.parents:
        if not _is_repo_root(parent):
            continue
        candidate = parent / ".env"
        return candidate if candidate.is_file() else None
    return None


def _env_findings(cwd: Path, raw: dict[str, str]) -> tuple[list[Finding], Path | None]:
    findings: list[Finding] = []
    local_env = cwd / ".env"
    loaded_env: Path | None = None

    if local_env.is_file():
        loaded_env = local_env
        findings.append(Finding(OK, "env", f".env loaded from {local_env}."))
        if os.name == "nt":
            findings.append(_windows_env_acl_finding(local_env))
            return findings, loaded_env
        try:
            mode = local_env.stat().st_mode & 0o777
        except OSError:
            findings.append(
                Finding(
                    WARN,
                    "env",
                    f"Cannot stat {local_env}; check its permissions.",
                    "chmod 600 .env",
                )
            )
        else:
            if mode & 0o077 or not mode & 0o400:
                findings.append(
                    Finding(
                        WARN,
                        "env",
                        f".env mode is {mode:04o}; only the owner should be able to read it.",
                        "chmod 600 .env",
                    )
                )
            else:
                findings.append(Finding(OK, "env", f".env permissions are {mode:04o}."))
    else:
        parent_env = _parent_repo_env(cwd)
        if parent_env is not None:
            findings.append(
                Finding(
                    WARN,
                    "env",
                    f"No .env in {cwd}, but {parent_env} exists. "
                    "freeproxy reads .env from the current working directory.",
                    f"Run freeproxy from {parent_env.parent}, or copy .env into {cwd}.",
                )
            )
        else:
            findings.append(
                Finding(
                    OK,
                    "env",
                    f"No .env in {cwd}; relying on process environment variables.",
                )
            )

    return findings, loaded_env


def _clean_host(value: str) -> tuple[str | None, str | None]:
    """Validate FP_HOST; return (host, error). Never raises."""
    host = value.strip()
    if not host:
        return None, "is empty"
    if any(ch.isspace() for ch in host):
        return None, "contains whitespace"
    if "://" in host:
        return None, "must be a bare hostname/IP, not a URL (remove the scheme)"
    if any(ch in host for ch in "/?#"):
        return None, "must not contain a path, query or fragment"
    if host.startswith("["):
        if not host.endswith("]") or len(host) < 3:
            return None, "has unbalanced IPv6 brackets"
        try:
            ipaddress.ip_address(host[1:-1])
        except ValueError:
            return None, "has an invalid address inside IPv6 brackets"
        return host, None
    if "]" in host:
        return None, "has unbalanced IPv6 brackets"
    if host == "*":
        # Wildcard binds are mapped to loopback for the health probe.
        return host, None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        # Any valid IPv4/IPv6 literal, including `::`, `::1` and `fe80::1`.
        return host, None
    if ":" in host:
        return None, "must not include a port; set FP_PORT instead"
    return host, None


def _clean_port(value: str) -> tuple[int | None, str | None]:
    """Validate FP_PORT; return (port, error). Never raises."""
    text = value.strip()
    if not text:
        return None, "is empty"
    try:
        port = int(text, 10)
    except ValueError:
        return None, "is not an integer"
    if not 1 <= port <= 65535:
        return None, "must be between 1 and 65535"
    return port, None


def _bind_findings(raw: dict[str, str]) -> tuple[str, int, bool, list[Finding]]:
    """Validate the gateway bind target before any socket or URL is built.

    Returns (host, port, valid, findings). Invalid values become an ERROR
    finding instead of an `OverflowError`/`httpx.InvalidURL` traceback.
    """
    findings: list[Finding] = []
    host = DEFAULT_HOST
    port = DEFAULT_PORT
    valid = True

    raw_host = env_value(raw, "FP_HOST")
    if raw_host is not None and not raw_host.strip():
        valid = False
        findings.append(
            Finding(
                ERROR,
                "env",
                "FP_HOST is empty or whitespace, which uvicorn treats as all interfaces.",
                "Set FP_HOST=127.0.0.1 (the default) or another explicit address.",
            )
        )
    elif raw_host is not None:
        cleaned_host, host_error = _clean_host(raw_host)
        if cleaned_host is None:
            valid = False
            findings.append(
                Finding(
                    ERROR,
                    "env",
                    f"FP_HOST is invalid: {_clip(raw_host, 60)} ({host_error}).",
                    "Set FP_HOST to a bare hostname or IP (for example 127.0.0.1); "
                    "put the port in FP_PORT.",
                )
            )
        else:
            host = cleaned_host

    raw_port = env_value(raw, "FP_PORT")
    if raw_port is not None and raw_port.strip():
        cleaned_port, port_error = _clean_port(raw_port)
        if cleaned_port is None:
            valid = False
            findings.append(
                Finding(
                    ERROR,
                    "env",
                    f"FP_PORT {port_error}: {_clip(raw_port, 20)}.",
                    "Set FP_PORT to an integer between 1 and 65535 (default 8080).",
                )
            )
        else:
            port = cleaned_port

    if valid:
        findings.append(
            Finding(
                OK,
                "env",
                f"Gateway bind: host={host} port={port} "
                f"(defaults {DEFAULT_HOST}:{DEFAULT_PORT} when unset).",
            )
        )
    return host, port, valid, findings


def _format_validation_errors(errors: Sequence[Mapping[str, Any]]) -> str:
    parts: list[str] = []
    for error in errors[:5]:
        location = ".".join(str(part) for part in error.get("loc", ())) or "settings"
        # Keep the full actionable hint (field name + fix); only cap runaway text.
        message = _clip(error.get("msg", "invalid value"), 600)
        parts.append(f"{location}: {message}")
    return _clip("; ".join(parts), 1500)


def _validation_summary(exc: ValidationError) -> str:
    return _format_validation_errors(validation_errors(exc))


def _load_settings(
    env_file: Path | None, env_error: str | None = None
) -> tuple[Settings | None, list[Finding]]:
    try:
        settings = Settings(_env_file=str(env_file) if env_file is not None else None)
    except ValidationError as exc:
        errors = validation_errors(exc)
        non_placeholder = [
            error
            for error in errors
            if "public placeholder" not in str(error.get("msg", "")).lower()
        ]
        if not non_placeholder:
            # The client-auth section reports placeholder keys with a more
            # specific hint and already covers the admin key; do not duplicate
            # the same ERROR twice.
            return None, []
        summary = _format_validation_errors(non_placeholder)
        # The first-run wizard creates .env with a generated key in stage 2, so
        # the empty-authentication error is repairable there. Other settings
        # errors (bad port/host, proxy config, ...) stay blocking.
        repairable = "Client authentication is not configured" in summary
        return None, [
            Finding(
                ERROR,
                "settings",
                f"Settings validation failed: {summary}",
                "Fix the listed FP_* fields in .env, then rerun freeproxy-doctor.",
                repairable=repairable,
            )
        ]
    except (OSError, UnicodeError) as exc:
        source = env_file if env_file is not None else "the environment"
        return None, [
            Finding(
                ERROR,
                "settings",
                f"Cannot load settings from {source}: {_read_error(exc)}.",
                "Fix or restore .env (it must be readable and UTF-8 encoded), "
                "then rerun freeproxy-doctor.",
            )
        ]
    if env_error is not None:
        return settings, [
            Finding(
                ERROR,
                "settings",
                f"Cannot read .env: {env_error}.",
                "Fix or restore .env (it must be readable and UTF-8 encoded), "
                "then rerun freeproxy-doctor.",
            )
        ]
    findings = [
        Finding(
            OK,
            "settings",
            f"Settings loaded: auth_store={settings.auth_store_path}, "
            f"providers={settings.providers_file}, log_level={settings.log_level}.",
        )
    ]
    return settings, findings


def _raw_keys(raw: dict[str, str]) -> list[str]:
    value = env_value(raw, "FP_API_KEYS") or ""
    return [item.strip() for item in value.split(",") if item.strip()]


def _client_auth_findings(
    raw: dict[str, str],
    settings: Settings | None,
    *,
    host: str = DEFAULT_HOST,
) -> list[Finding]:
    findings: list[Finding] = []
    keys = _raw_keys(raw)
    unique = list(dict.fromkeys(keys))
    remote_bind = not is_loopback_host(host)
    anonymous = (
        settings.allow_anonymous if settings is not None else env_flag(raw, "FP_ALLOW_ANONYMOUS")
    )

    if not keys:
        findings.append(
            Finding(
                WARN,
                "client-auth",
                "No client API keys are configured (FP_API_KEYS is empty).",
                'Generate one with `uv run python -c "import secrets; '
                'print(secrets.token_urlsafe(32))"` and set FP_API_KEYS.',
            )
        )
    else:
        lengths = ", ".join(f"key#{index}={len(key)}" for index, key in enumerate(keys, start=1))
        findings.append(
            Finding(
                OK,
                "client-auth",
                f"{len(keys)} client API key(s) configured; {lengths}.",
            )
        )
        for index, key in enumerate(keys, start=1):
            if is_placeholder_key(key):
                if anonymous:
                    findings.append(
                        Finding(
                            ERROR,
                            "client-auth",
                            f"Client API key #{index} is a public placeholder; the "
                            "gateway will refuse to start even with anonymous access.",
                            "Remove the placeholder from FP_API_KEYS (leave it empty "
                            "for anonymous loopback mode) or run "
                            "`uv run freeproxy-up --force-env`.",
                            repairable=True,
                        )
                    )
                elif remote_bind:
                    findings.append(
                        Finding(
                            ERROR,
                            "client-auth",
                            f"Client API key #{index} is a public placeholder, but "
                            f"FP_HOST={host} exposes the gateway beyond loopback.",
                            "Replace it with a generated random key and restart freeproxy; "
                            "never publish a placeholder as the client key.",
                            repairable=True,
                        )
                    )
                else:
                    findings.append(
                        Finding(
                            ERROR,
                            "client-auth",
                            f"Client API key #{index} is a public placeholder; anyone who "
                            "knows it can authenticate.",
                            "Replace it with a generated random key and restart freeproxy; "
                            "run `uv run freeproxy-up --force-env` to replace it automatically.",
                            repairable=True,
                        )
                    )
            if len(key) < 16:
                findings.append(
                    Finding(
                        WARN,
                        "client-auth",
                        f"Client API key #{index} is too short ({len(key)} chars; minimum 16).",
                        "Generate a new key with secrets.token_urlsafe(32).",
                    )
                )
        if len(unique) != len(keys):
            findings.append(
                Finding(
                    WARN,
                    "client-auth",
                    f"Duplicate client API keys: {len(keys)} entries but "
                    f"{len(unique)} distinct values.",
                    "Remove duplicates from FP_API_KEYS.",
                )
            )

    if anonymous:
        findings.append(
            Finding(
                WARN,
                "client-auth",
                "Anonymous access is enabled (FP_ALLOW_ANONYMOUS=true): the gateway is open.",
                "Set FP_ALLOW_ANONYMOUS=false for anything except a loopback-only test.",
            )
        )

    admin_key = (env_value(raw, "FP_ADMIN_API_KEY") or "").strip()
    local_ui = env_flag(raw, "FP_LOCAL_UI")
    if not admin_key:
        if local_ui:
            findings.append(
                Finding(
                    WARN,
                    "client-auth",
                    "FP_ADMIN_API_KEY is not set but FP_LOCAL_UI is enabled; "
                    "/ui and /admin/* are open to loopback callers.",
                    "Use this only on a trusted single-user machine: a same-host "
                    "reverse proxy is not detected and can bypass the loopback "
                    "check. Set FP_ADMIN_API_KEY for a shared or proxied host.",
                )
            )
        else:
            findings.append(
                Finding(
                    WARN,
                    "client-auth",
                    "FP_ADMIN_API_KEY is not set; /ui and /admin/* are disabled.",
                    "Run `uv run freeproxy-up --keyless-ui` to clear "
                    "FP_ADMIN_API_KEY in .env (with a backup) and set FP_LOCAL_UI=1 "
                    "for a loopback-only UI, set a separate FP_ADMIN_API_KEY "
                    "(at least 16 chars), or enable FP_LOCAL_UI=true for a keyless "
                    "loopback-only UI.",
                )
            )
    elif is_placeholder_key(admin_key):
        findings.append(
            Finding(
                ERROR,
                "client-auth",
                "FP_ADMIN_API_KEY is a public placeholder; the gateway will refuse to start.",
                "Replace it with a generated random key and restart freeproxy; "
                "run `uv run freeproxy-up --force-env` to replace it automatically.",
                repairable=True,
            )
        )
    elif len(admin_key) < 16:
        findings.append(
            Finding(
                ERROR,
                "client-auth",
                "FP_ADMIN_API_KEY is shorter than 16 characters; the gateway will refuse to start.",
                "Set a longer key, or run `uv run freeproxy-up --keyless-ui` to clear "
                "it (with a backup) and enable the loopback-only UI.",
            )
        )
    else:
        findings.append(
            Finding(OK, "client-auth", f"Admin API key is set (length {len(admin_key)}).")
        )
    return findings


def _expiry_text(expires_at: int | None) -> str:
    if not expires_at:
        return "expiry unknown"
    try:
        delta = int(expires_at) - int(time.time())
    except (OverflowError, TypeError, ValueError):
        return "expiry unknown"
    if delta <= 0:
        return f"expired {_duration(-delta)} ago"
    return f"expires in {_duration(delta)}"


def _duration(seconds: int) -> str:
    days, remainder = divmod(max(seconds, 0), 86_400)
    hours, remainder = divmod(remainder, 3_600)
    minutes = remainder // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _auth_login_hint(provider: str) -> str:
    if provider == "glm":
        return (
            "Native GLM is fail-closed on captcha and signing in does not make it "
            "chat-capable. Use `uv run freeproxy-auth login deepseek` (or qwen / arena) "
            "or disable glm in config/providers.json."
        )
    return f"uv run freeproxy-auth login {provider}"


def _auth_store_findings(ctx: _Context) -> list[Finding]:
    findings: list[Finding] = []
    store = TokenStore(ctx.store_path)
    ctx.store_status = None

    if not store.path.is_file():
        # One finding for the missing store; per-provider results need a store.
        findings.append(
            Finding(
                WARN,
                "auth-store",
                f"Auth store not found: {store.path}.",
                "Run `uv run freeproxy-auth login deepseek` (or qwen / arena) "
                "from the project root.",
            )
        )
        return findings
    try:
        status = store.status()
        providers_raw = store.load()["providers"]
    except (AuthStoreError, OSError, OverflowError) as exc:
        # One finding for an unreadable store; no duplicate per-provider noise.
        findings.append(
            Finding(
                WARN,
                "auth-store",
                f"Auth store is not readable: {store.path} ({_clip(exc, 160)}).",
                "Restore the file, or recreate it with `uv run freeproxy-auth login <provider>`.",
            )
        )
        return findings

    # GLM natively accepts either `token` or `zai_token`; TokenStore.status only
    # counts `token`, so mirror the native fallback here.
    if not status.get("glm", {}).get("configured"):
        glm_value = providers_raw.get("glm")
        if isinstance(glm_value, dict):
            zai_token = str(glm_value.get("zai_token") or "")
            if zai_token:
                status["glm"] = {
                    **status["glm"],
                    "configured": True,
                    "token_length": len(zai_token),
                }

    ctx.store_status = status
    enabled = _enabled_store_providers(ctx)
    for provider in PROVIDERS:
        if enabled is not None and provider not in enabled:
            continue
        state = status[provider]
        if not state.get("configured"):
            findings.append(
                Finding(
                    WARN,
                    "auth-store",
                    f"{provider}: no token in {store.path}.",
                    _auth_login_hint(provider),
                )
            )
            continue
        if state.get("expired"):
            findings.append(
                Finding(
                    WARN,
                    "auth-store",
                    f"{provider}: token is expired (length {state.get('token_length', 0)}).",
                    _auth_login_hint(provider),
                )
            )
            continue
        cookies = "yes" if state.get("has_cookies") else "no"
        findings.append(
            Finding(
                OK,
                "auth-store",
                f"{provider}: token length {state.get('token_length', 0)}, "
                f"cookies={cookies}, {_expiry_text(state.get('expires_at'))}.",
            )
        )
    return findings


def _gigachat_findings(
    raw: dict[str, str],
    *,
    giga_enabled: bool = False,
    settings: Settings | None = None,
    process_env: dict[str, str] | None = None,
    env_file_values: dict[str, str] | None = None,
) -> list[Finding]:
    findings: list[Finding] = []
    if settings is not None:
        # Settings already resolves both GIGA_* and the FP_GIGA_* aliases.
        auth_key = settings.giga_auth_key.get_secret_value().strip()
        client_id = settings.giga_client_id.get_secret_value().strip()
        client_secret = settings.giga_client_secret.get_secret_value().strip()
        ca_bundle = str(settings.giga_ca_bundle).strip() if settings.giga_ca_bundle else ""
        verify_enabled = settings.giga_verify_ssl
    else:
        # Fall back to raw values when Settings validation failed, using the
        # same source priority as Settings: process env, then .env.
        source_env = process_env if process_env is not None else raw
        auth_key = resolve_giga_env(source_env, "GIGA_AUTH_KEY", env_file_values) or ""
        client_id = resolve_giga_env(source_env, "GIGA_CLIENT_ID", env_file_values) or ""
        client_secret = resolve_giga_env(source_env, "GIGA_CLIENT_SECRET", env_file_values) or ""
        ca_bundle = resolve_giga_env(source_env, "GIGA_CA_BUNDLE", env_file_values) or ""
        verify_raw = resolve_giga_env(source_env, "GIGA_VERIFY_SSL", env_file_values)
        try:
            verify_enabled = parse_env_bool(verify_raw, name="GIGA_VERIFY_SSL")
        except ValueError as exc:
            findings.append(
                Finding(
                    ERROR,
                    "gigachat",
                    str(exc) + ".",
                    "Use true/false, yes/no, on/off or 1/0.",
                )
            )
            # Keep diagnosing the rest of the installation with the safe default.
            verify_enabled = True

    has_credentials = bool(auth_key) or bool(client_id and client_secret)
    # A half client pair only matters when there is no auth key to fall back on.
    partial = not auth_key and bool(client_id) != bool(client_secret)
    presence = (
        f"auth_key={'SET' if auth_key else 'MISSING'}, "
        f"client_id={'SET' if client_id else 'MISSING'}, "
        f"client_secret={'SET' if client_secret else 'MISSING'}"
    )
    if partial:
        findings.append(
            Finding(
                WARN,
                "gigachat",
                f"GigaChat credentials are incomplete: {presence}.",
                "Set both GIGA_CLIENT_ID and GIGA_CLIENT_SECRET, or use GIGA_AUTH_KEY.",
            )
        )
    elif has_credentials:
        findings.append(Finding(OK, "gigachat", f"GigaChat credentials: {presence}."))
    elif giga_enabled:
        findings.append(
            Finding(
                WARN,
                "gigachat",
                "GigaChat provider is enabled but GIGA_AUTH_KEY / complete "
                "GIGA_CLIENT_ID+GIGA_CLIENT_SECRET are missing.",
                "Set GIGA_AUTH_KEY (or both GIGA_CLIENT_ID and GIGA_CLIENT_SECRET), "
                "or disable the giga provider in config/providers.json.",
            )
        )
    else:
        findings.append(Finding(OK, "gigachat", "GigaChat is not configured (no credentials)."))

    ca_ok: bool | None = None
    if ca_bundle:
        ca_path = Path(ca_bundle).expanduser()
        if not ca_path.is_file():
            ca_ok = False
            level = ERROR if has_credentials and verify_enabled else WARN
            findings.append(
                Finding(
                    level,
                    "gigachat",
                    f"GIGA_CA_BUNDLE points to {ca_path}, which does not exist.",
                    _ca_hint(),
                )
            )
        else:
            try:
                ssl.create_default_context(cafile=str(ca_path))
            except (OSError, ssl.SSLError, ValueError):
                ca_ok = False
                level = ERROR if has_credentials and verify_enabled else WARN
                findings.append(
                    Finding(
                        level,
                        "gigachat",
                        f"GIGA_CA_BUNDLE does not load as a CA bundle: {ca_path}.",
                        _ca_hint(),
                    )
                )
            else:
                ca_ok = True
                findings.append(Finding(OK, "gigachat", f"GIGA_CA_BUNDLE loads: {ca_path}."))
    elif has_credentials:
        ca_ok = False
        if verify_enabled:
            findings.append(
                Finding(
                    ERROR,
                    "gigachat",
                    "GigaChat credentials are set, TLS verification is enabled, "
                    "but GIGA_CA_BUNDLE is missing.",
                    _ca_hint(),
                )
            )
        else:
            findings.append(
                Finding(
                    WARN,
                    "gigachat",
                    "GigaChat TLS verification is disabled (GIGA_VERIFY_SSL=false).",
                    "Install the Sber root CA and point GIGA_CA_BUNDLE at it; "
                    "use GIGA_VERIFY_SSL=false only for local testing.",
                )
            )

    if has_credentials and not verify_enabled and ca_ok is not False:
        # Still surface the weakened TLS posture when a bundle was supplied,
        # but do not stack a second warning on top of the missing-bundle one.
        already_warned = any(
            item.check == "gigachat"
            and item.level == WARN
            and "verification is disabled" in item.message
            for item in findings
        )
        if not already_warned:
            findings.append(
                Finding(
                    WARN,
                    "gigachat",
                    "GigaChat TLS verification is disabled (GIGA_VERIFY_SSL=false).",
                    "Enable GIGA_VERIFY_SSL and set GIGA_CA_BUNDLE for production.",
                )
            )

    if not has_credentials and ca_bundle and ca_ok:
        findings.append(Finding(OK, "gigachat", "GIGA_CA_BUNDLE is set and loadable."))
    return findings


def _ca_hint() -> str:
    return (
        "Export the Sber root CA to a PEM bundle and set GIGA_CA_BUNDLE to it "
        "(for example via `uv run freeproxy-ca install`). "
        "Do not disable TLS verification for production traffic."
    )


def _playwright_available() -> bool:
    return importlib.util.find_spec("playwright") is not None


_BROWSER_PROBE_TIMEOUT_SECONDS = 5.0


def _is_executable_file(path: Path) -> bool:
    """True when *path* is a regular executable file for the current OS."""
    try:
        info = path.stat()
    except (OSError, ValueError):
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    if os.name == "nt":
        return path.suffix.lower() in {".exe", ".bat", ".cmd"}
    return bool(info.st_mode & 0o111)


_BROWSER_PROBE_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMDATA",
        "TEMP",
        "TMP",
        "TMPDIR",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "SHELL",
    }
)


def _browser_probe_env() -> dict[str, str]:
    """Return only safe environment variables needed to start the browser."""
    return {
        key: value for key, value in os.environ.items() if key.upper() in _BROWSER_PROBE_ENV_NAMES
    }


def _browser_probe_popen_kwargs(windows: bool | None = None) -> dict[str, Any]:
    if windows is None:
        windows = os.name == "nt"
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": _browser_probe_env(),
    }
    if windows:
        kwargs["creationflags"] = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    else:
        kwargs["start_new_session"] = True
    return kwargs


def _kill_windows_process_tree(process: subprocess.Popen[str]) -> None:
    with contextlib.suppress(OSError, subprocess.SubprocessError, ValueError):
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        )
    with contextlib.suppress(OSError):
        process.kill()


def _kill_posix_process_group(process: subprocess.Popen[str]) -> None:
    killpg = getattr(os, "killpg", None)
    sigkill = getattr(signal, "SIGKILL", None)
    if callable(killpg) and isinstance(sigkill, int):
        try:
            killpg(process.pid, sigkill)
            return
        except (OSError, ValueError):
            pass
    if process.poll() is None:
        with contextlib.suppress(OSError):
            process.kill()


def _reap_browser_probe_process(process: subprocess.Popen[str]) -> None:
    try:
        process.communicate(timeout=1)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        with contextlib.suppress(OSError):
            process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            process.wait(timeout=1)
    finally:
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                with contextlib.suppress(OSError, ValueError):
                    stream.close()


def _kill_browser_probe_process(
    process: subprocess.Popen[str], *, windows: bool | None = None
) -> None:
    """Terminate the probe and its whole process tree, then reap it."""
    if windows is None:
        windows = os.name == "nt"
    if windows:
        _kill_windows_process_tree(process)
    else:
        _kill_posix_process_group(process)
    _reap_browser_probe_process(process)


def _probe_browser_executable(executable: str | Path) -> bool:
    """Run a short headless smoke test of *executable* without raising.

    Returns ``False`` without spawning anything when the path is missing or
    not executable (unit tests often use plain temporary files). The probe is
    bounded by a short timeout and always uses a throwaway profile directory.
    It runs in its own process group/session so a hung browser and its
    descendants can be terminated together, and gets a strict allowlist
    environment without secrets or proxy variables plus flags that disable
    background networking.
    """
    path = Path(executable)
    if not _is_executable_file(path):
        return False
    try:
        with tempfile.TemporaryDirectory(prefix="freeproxy-browser-probe-") as profile:
            command = [
                str(path),
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--no-proxy-server",
                "--disable-background-networking",
                "--disable-component-update",
                "--disable-sync",
                "--disable-default-apps",
                "--disable-extensions",
                "--host-resolver-rules=MAP * ~NOTFOUND",
                f"--user-data-dir={profile}",
                "--dump-dom",
                "about:blank",
            ]
            process = subprocess.Popen(command, **_browser_probe_popen_kwargs())
            try:
                stdout, _stderr = process.communicate(timeout=_BROWSER_PROBE_TIMEOUT_SECONDS)
            except (OSError, subprocess.SubprocessError, ValueError):
                _kill_browser_probe_process(process)
                return False
            except BaseException:
                _kill_browser_probe_process(process)
                raise
            return process.returncode == 0 and bool((stdout or "").strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def _bundled_chromium_candidates(chromium_dir: Path) -> list[Path]:
    """Known Playwright bundled Chromium executable layouts."""
    candidates = [
        chromium_dir / "chrome-linux" / "chrome",
        chromium_dir / "chrome-linux64" / "chrome",
        chromium_dir / "chrome-win" / "chrome.exe",
        chromium_dir / "chrome-win64" / "chrome.exe",
    ]
    try:
        mac_roots = sorted(chromium_dir.glob("chrome-mac*"))
    except OSError:
        mac_roots = []
    for mac_root in mac_roots:
        candidates.extend(
            [
                mac_root / "Chromium.app" / "Contents" / "MacOS" / "Chromium",
                mac_root
                / "Google Chrome for Testing.app"
                / "Contents"
                / "MacOS"
                / "Google Chrome for Testing",
                mac_root / "Chromium.app" / "Contents" / "MacOS" / "Google Chrome for Testing",
            ]
        )
    return candidates


def _bundled_chromium_executable(
    chromium_dirs: Sequence[Path],
) -> Path | None:
    for directory in chromium_dirs:
        for candidate in _bundled_chromium_candidates(directory):
            if _is_executable_file(candidate):
                return candidate
    return None


def _browser_probe_findings(executable: Path, *, label: str) -> list[Finding]:
    if not executable.exists():
        return [
            Finding(
                WARN,
                "browser",
                f"{label} was not found at {executable}.",
                "Fix FP_AUTH_CHROME_PATH / CHROME_PATH, set "
                "FP_AUTH_BROWSER_CHANNEL to a working browser, or run "
                "`uv run playwright install chromium`.",
            )
        ]
    if not _is_executable_file(executable):
        return [
            Finding(
                WARN,
                "browser",
                f"{label} is present but is not executable: {executable}.",
                "Make it executable with `chmod +x`, set FP_AUTH_CHROME_PATH / "
                "FP_AUTH_BROWSER_CHANNEL to a working browser, or run "
                "`uv run playwright install chromium`.",
            )
        ]
    if _probe_browser_executable(executable):
        return [
            Finding(
                OK,
                "browser",
                f"{label} startup check passed: {executable}.",
            )
        ]
    return [
        Finding(
            WARN,
            "browser",
            f"{label} is present but could not be launched: {executable}.",
            "Check the browser installation or permissions (`chmod +x`), run "
            "`uv run playwright install chromium`, or set "
            "FP_AUTH_CHROME_PATH / FP_AUTH_BROWSER_CHANNEL.",
        )
    ]


_BROWSER_CHANNELS = ("chrome", "chromium", "playwright", "bundled")


def _ignored_browser_override_finding(override: Path) -> Finding:
    if override.exists():
        message = (
            "FP_AUTH_CHROME_PATH/CHROME_PATH override is not executable and is "
            f"ignored, runtime falls back to auto-detected browsers: {override}."
        )
    else:
        message = (
            "FP_AUTH_CHROME_PATH/CHROME_PATH override was not found and is "
            f"ignored, runtime falls back to auto-detected browsers: {override}."
        )
    return Finding(
        WARN,
        "browser",
        message,
        "Fix the override path or make it executable with `chmod +x`; set "
        "FP_AUTH_CHROME_PATH / FP_AUTH_BROWSER_CHANNEL to a working browser, or run "
        "`uv run playwright install chromium`.",
    )


def _browser_findings(raw: dict[str, str]) -> list[Finding]:
    findings: list[Finding] = []
    if not _playwright_available():
        findings.append(
            Finding(
                WARN,
                "browser",
                "Python package `playwright` is not importable.",
                "Run `uv sync` and then `uv run playwright install chromium`.",
            )
        )
    else:
        findings.append(Finding(OK, "browser", "Package `playwright` is importable."))

    raw_channel = (env_value(raw, "FP_AUTH_BROWSER_CHANNEL") or "").strip()
    channel = raw_channel.lower() or "chrome"
    if channel not in _BROWSER_CHANNELS:
        findings.append(
            Finding(
                WARN,
                "browser",
                f"Unknown FP_AUTH_BROWSER_CHANNEL={_clip(raw_channel or channel, 40)!r}; "
                f"expected one of {', '.join(_BROWSER_CHANNELS)}.",
                "Set FP_AUTH_BROWSER_CHANNEL to chrome, chromium, playwright, or bundled, "
                "or unset it to use chrome.",
            )
        )
        return findings

    cache_dir = _playwright_cache_dir(env=raw)
    chromium_dirs = sorted(cache_dir.glob("chromium-*")) if cache_dir.is_dir() else []
    chrome_candidates = _chrome_candidates(env=raw)
    override = _chrome_override(raw)
    bundled_executable = _bundled_chromium_executable(chromium_dirs)

    if channel == "chrome":
        selected_chrome: Path | None = None
        if override is not None:
            if _is_executable_file(override):
                selected_chrome = override
            else:
                findings.append(_ignored_browser_override_finding(override))
        if selected_chrome is None:
            # An invalid override is ignored by the runtime; keep checking the
            # remaining candidates (and bundled Chromium below).
            fallback_candidates = [
                path for path in chrome_candidates if override is None or path != override
            ]
            fallback_executable = next(
                (
                    path
                    for path in fallback_candidates
                    if path.is_file() and _is_executable_file(path)
                ),
                None,
            )
            fallback_path = next(
                (path for path in fallback_candidates if path.is_file()),
                None,
            )
            selected_chrome = fallback_executable or fallback_path
        if selected_chrome is not None:
            probe_findings = _browser_probe_findings(selected_chrome, label="Chrome")
            if not any(item.level == WARN for item in probe_findings):
                findings.append(
                    Finding(
                        OK,
                        "browser",
                        f"Browser channel=chrome; Chrome-compatible browser found at "
                        f"{selected_chrome}.",
                    )
                )
            findings.extend(probe_findings)
        elif chromium_dirs:
            checked = ", ".join(str(path) for path in chrome_candidates) or "no candidates"
            findings.append(
                Finding(
                    WARN,
                    "browser",
                    f"FP_AUTH_BROWSER_CHANNEL=chrome, but Google Chrome was not found "
                    f"(checked: {checked}); login falls back to bundled Chromium at "
                    f"{chromium_dirs[0]}.",
                    "Install Google Chrome, or set FP_AUTH_BROWSER_CHANNEL=chromium "
                    "to use the bundled Chromium.",
                )
            )
            if bundled_executable is None:
                findings.append(
                    Finding(
                        WARN,
                        "browser",
                        f"Bundled Chromium directory found in {cache_dir} "
                        f"({chromium_dirs[0].name}) but its executable is missing or "
                        "not executable.",
                        "Run `uv run playwright install chromium`, or make the "
                        "existing binary executable with `chmod +x`.",
                    )
                )
            else:
                findings.extend(
                    _browser_probe_findings(bundled_executable, label="Bundled Chromium")
                )
        else:
            checked = ", ".join(str(path) for path in chrome_candidates) or "no candidates"
            findings.append(
                Finding(
                    WARN,
                    "browser",
                    f"FP_AUTH_BROWSER_CHANNEL=chrome, but no Google Chrome was found "
                    f"(checked: {checked}) and no chromium-* build exists in {cache_dir}.",
                    "Install Google Chrome, or run `uv run playwright install chromium` "
                    "and set FP_AUTH_BROWSER_CHANNEL=chromium.",
                )
            )
    elif chromium_dirs:
        if bundled_executable is None:
            findings.append(
                Finding(
                    WARN,
                    "browser",
                    f"Bundled Chromium directory found in {cache_dir} "
                    f"({chromium_dirs[0].name}) but its executable is missing or "
                    "not executable.",
                    "Run `uv run playwright install chromium`, make the existing "
                    "binary executable with `chmod +x`, or set "
                    "FP_AUTH_CHROME_PATH / FP_AUTH_BROWSER_CHANNEL.",
                )
            )
        else:
            source_dir = next(
                (
                    directory
                    for directory in chromium_dirs
                    if directory == bundled_executable or directory in bundled_executable.parents
                ),
                chromium_dirs[0],
            )
            probe_findings = _browser_probe_findings(bundled_executable, label="Bundled Chromium")
            if not any(item.level == WARN for item in probe_findings):
                findings.append(
                    Finding(
                        OK,
                        "browser",
                        f"Bundled Chromium found: {cache_dir} ({source_dir.name}).",
                    )
                )
            findings.extend(probe_findings)
    else:
        if channel in {"playwright", "bundled"}:
            findings.append(
                Finding(
                    WARN,
                    "browser",
                    f"FP_AUTH_BROWSER_CHANNEL={channel} requests bundled Chromium, "
                    f"but no chromium-* build is installed in {cache_dir}.",
                    "Run `uv run playwright install chromium`.",
                )
            )
        else:
            findings.append(
                Finding(
                    WARN,
                    "browser",
                    f"No chromium-* build found in {cache_dir}.",
                    "uv run playwright install chromium",
                )
            )
    return findings


def _browser_override_paths(env: Mapping[str, str]) -> list[Path]:
    """Return both browser overrides individually, skipping malformed ones.

    The runtime tries ``FP_AUTH_CHROME_PATH`` and ``CHROME_PATH`` one by one, so
    an invalid first value must not hide a valid second one.
    """
    paths: list[Path] = []
    for name in ("FP_AUTH_CHROME_PATH", "CHROME_PATH"):
        raw = (env_value(env, name) or "").strip()
        if not raw:
            continue
        try:
            candidate = Path(raw).expanduser()
        except (OSError, RuntimeError, TypeError, ValueError):
            continue
        if candidate not in paths:
            paths.append(candidate)
    return paths


def browser_readiness(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Return a lightweight browser availability summary without spawning anything.

    Mirrors the runtime channel selection (``chrome``/``chromium`` try both
    overrides, system candidates and PATH names; ``playwright``/``bundled`` use
    only bundled Chromium), checks only file existence/executable bits, never
    imports Playwright and never returns filesystem paths. Any unexpected
    environment/path error degrades to ``unavailable`` instead of a 500.
    """
    raw = os.environ if env is None else env
    try:
        raw_channel = (env_value(raw, "FP_AUTH_BROWSER_CHANNEL") or "").strip()
        channel = raw_channel.lower() or "chrome"
        if channel not in _BROWSER_CHANNELS:
            return {"available": False, "channel": None}
        cache_dir = _playwright_cache_dir(env=raw)
        try:
            chromium_dirs = sorted(cache_dir.glob("chromium-*")) if cache_dir.is_dir() else []
        except (OSError, ValueError):
            chromium_dirs = []
        bundled_executable = _bundled_chromium_executable(chromium_dirs)
        if channel in {"chrome", "chromium"}:
            overrides = _browser_override_paths(raw)
            for override in overrides:
                if _is_executable_file(override):
                    return {"available": True, "channel": channel}
            try:
                candidates = _chrome_candidates(env=raw)
            except (OSError, RuntimeError, TypeError, ValueError):
                candidates = []
            for path in candidates:
                if path in overrides:
                    continue
                try:
                    if path.is_file() and _is_executable_file(path):
                        return {"available": True, "channel": channel}
                except (OSError, ValueError):
                    continue
            path_env = env_value(raw, "PATH")
            if path_env:
                names = (
                    (
                        "chromium",
                        "chromium-browser",
                        "google-chrome",
                        "google-chrome-stable",
                        "microsoft-edge",
                    )
                    if channel == "chromium"
                    else (
                        "google-chrome",
                        "google-chrome-stable",
                        "chromium",
                        "chromium-browser",
                        "microsoft-edge",
                    )
                )
                for name in names:
                    try:
                        found = shutil.which(name, path=path_env)
                    except (OSError, TypeError, ValueError):
                        found = None
                    if found and _is_executable_file(Path(found)):
                        return {"available": True, "channel": channel}
            if bundled_executable is not None:
                return {
                    "available": True,
                    "channel": "bundled" if channel == "chrome" else channel,
                }
            return {"available": False, "channel": None}
        if bundled_executable is not None:
            return {"available": True, "channel": channel}
        return {"available": False, "channel": None}
    except (OSError, RuntimeError, TypeError, ValueError):
        return {"available": False, "channel": None}


def _resolve_path(cwd: Path, value: Path | str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else cwd / path


def _providers_file(ctx: _Context) -> Path:
    """Resolve the providers registry path exactly like the settings loader."""
    if ctx.settings is not None:
        return _resolve_path(ctx.cwd, ctx.settings.providers_file)
    return _resolve_path(
        ctx.cwd, env_value(ctx.raw, "FP_PROVIDERS_FILE") or "config/providers.json"
    )


def _giga_provider_enabled(ctx: _Context) -> bool:
    """Return True when the providers registry has an enabled native giga provider.

    Config read/validation errors are reported by `_providers_findings`; here they
    just mean we cannot tell, so the GigaChat check stays silent about enablement.
    """
    try:
        config = load_proxy_config(
            _providers_file(ctx),
            env=ctx.raw,
            auth_store=ctx.settings.auth_store_path if ctx.settings else None,
        )
    except (ConfigurationError, OSError, UnicodeError):
        return False
    return any(provider.enabled and provider.native == "giga" for provider in config.providers)


def _enabled_store_providers(ctx: _Context) -> set[str] | None:
    """Return native providers backed by the auth store and enabled in config.

    Returns ``None`` when the registry cannot be read or validated, so callers
    keep reporting every provider instead of hiding real problems. Config errors
    themselves are surfaced by `_providers_findings`.
    """
    try:
        config = load_proxy_config(
            _providers_file(ctx),
            env=ctx.raw,
            auth_store=ctx.settings.auth_store_path if ctx.settings else None,
        )
    except (ConfigurationError, OSError, UnicodeError):
        return None
    return {
        provider.native
        for provider in config.providers
        if provider.enabled and provider.native in PROVIDERS
    }


def _providers_findings(ctx: _Context) -> list[Finding]:
    findings: list[Finding] = []
    providers_file = _providers_file(ctx)
    if ctx.settings is not None:
        default_alias = ctx.settings.default_alias
    else:
        default_alias = env_value(ctx.raw, "FP_DEFAULT_ALIAS") or "auto"

    try:
        config = load_proxy_config(
            providers_file,
            env=ctx.raw,
            auth_store=ctx.settings.auth_store_path if ctx.settings else None,
        )
    except ConfigurationError as exc:
        findings.append(
            Finding(
                ERROR,
                "providers",
                f"Providers config is invalid: {_clip(exc, 400)}",
                "Fix config/providers.json (JSON syntax, provider IDs/prefixes, aliases) "
                "or update FP_PROVIDERS_FILE.",
            )
        )
        return findings
    except (OSError, UnicodeError) as exc:
        findings.append(
            Finding(
                ERROR,
                "providers",
                f"Cannot read providers config {providers_file}: {_read_error(exc)}.",
                "Restore config/providers.json (it must be readable and UTF-8 encoded) "
                "or update FP_PROVIDERS_FILE.",
            )
        )
        return findings

    enabled = [provider for provider in config.providers if provider.enabled]
    aliases = ", ".join(sorted(config.aliases)) or "none"
    if not enabled:
        findings.append(
            Finding(
                WARN,
                "providers",
                f"No enabled providers in {providers_file}; the gateway cannot serve chat.",
                "Set enabled=true for at least one provider in config/providers.json.",
            )
        )
    else:
        names = ", ".join(provider.id for provider in enabled)
        model_count = sum(len(provider.models) for provider in enabled)
        findings.append(
            Finding(
                OK,
                "providers",
                f"{len(enabled)} enabled provider(s): {_clip(names, 160)}; "
                f"{model_count} declared model(s); aliases: {_clip(aliases, 160)}.",
            )
        )

    for provider in enabled:
        if provider.demo:
            findings.append(
                Finding(
                    WARN,
                    "providers",
                    f"Demo provider `{provider.id}` is enabled: prompts leave the machine "
                    "and go to a public best-effort service that may log or cache them.",
                    "Use it only for a short installation check; unset FP_DEMO_PROVIDER "
                    "or set enabled=false in config/providers.json to disable it.",
                )
            )

    if any(provider.enabled and provider.native == "arena" for provider in config.providers):
        if ctx.settings is not None:
            arena_headless = ctx.settings.arena_headless
        else:
            arena_headless = _flag(env_value(ctx.raw, "FP_ARENA_HEADLESS"), default=True)
        if arena_headless:
            findings.append(
                Finding(
                    WARN,
                    "providers",
                    "Arena provider is enabled in headless mode; Cloudflare/reCAPTCHA may "
                    "block requests, and health checks only verify cookies.",
                    "Set FP_ARENA_HEADLESS=false to run a visible Chrome and pass the "
                    "challenge manually, or disable Arena in the providers config.",
                )
            )

    if default_alias not in config.aliases:
        findings.append(
            Finding(
                WARN,
                "providers",
                f"Default alias `{_clip(default_alias, 40)}` is not defined in {providers_file}.",
                "Add the alias to config/providers.json or change FP_DEFAULT_ALIAS.",
            )
        )

    for provider in enabled:
        if not provider.native:
            continue
        if provider.native == "giga":
            # GigaChat credentials live in GIGA_* env vars, not the token store;
            # _gigachat_findings reports their presence and CA state.
            continue
        if ctx.store_status is None:
            # The single auth-store finding already explains the missing store.
            continue
        state = (ctx.store_status or {}).get(provider.native) or {}
        if state.get("configured") and not state.get("expired"):
            continue
        findings.append(
            Finding(
                WARN,
                "providers",
                f"Native provider `{provider.id}` is enabled but has no usable token.",
                _auth_login_hint(provider.native),
            )
        )
    return findings


def _egress_allowlist_findings(
    provider: Any,
    mode: EgressProxyMode,
) -> list[Finding]:
    """Check that an egress destination allowlist covers real upstream hosts.

    Generic providers have known URLs, so a mismatch is reported precisely:
    chat coverage is mandatory whenever the pool is active, while
    models/health only matter in ``all`` mode. Native providers hide their
    upstream hosts inside the native app, so the doctor can only remind the
    operator to include them.
    """
    allow_hosts = provider.egress_allow_hosts
    if allow_hosts is None:
        return []
    if provider.native == "arena":
        if mode is EgressProxyMode.ALL:
            return [
                Finding(
                    WARN,
                    "egress",
                    f"Provider '{provider.id}' (Arena) sets egress_allow_hosts, but it "
                    "applies only to catalog HTTP in all mode; browser chat stays direct.",
                    "Include the real Arena catalog host in egress_allow_hosts. The "
                    "browser session and chat are not governed by this allowlist; use a "
                    "destination ACL on the proxy itself for browser traffic.",
                )
            ]
        return [
            Finding(
                WARN,
                "egress",
                f"Provider '{provider.id}' (Arena) sets egress_allow_hosts, but mode="
                f"{mode.value} leaves both catalog HTTP and browser chat direct, so the "
                "allowlist has no effect.",
                "Set FP_PROXY_MODE=all to proxy the Arena catalog HTTP and apply the "
                "allowlist, or remove egress_allow_hosts. For browser traffic use a "
                "destination ACL on the proxy itself.",
            )
        ]
    if provider.native is not None:
        return [
            Finding(
                WARN,
                "egress",
                f"Provider '{provider.id}' sets egress_allow_hosts for a native provider; "
                "the gateway cannot verify that every real upstream host is covered.",
                "Include every host the native HTTP path contacts (chat, token refresh, "
                "model list/catalog). Qwen/Arena browser traffic stays direct with "
                "egress_browser=false and is not governed by this allowlist.",
            )
        ]

    findings: list[Finding] = []
    for label, url in (
        ("base_url", provider.base_url),
        ("models_url", provider.models_url),
        ("health_check_url", provider.health_check_url),
    ):
        host = urlsplit(url).hostname
        if host is None or host_matches_allowlist(host, allow_hosts):
            continue
        level: Level = ERROR if label == "base_url" or mode is EgressProxyMode.ALL else WARN
        findings.append(
            Finding(
                level,
                "egress",
                f"Provider '{provider.id}' has egress_allow_hosts that does not cover "
                f"the {label} host '{host}'; requests to it fail closed.",
                f"Add '{host}' to egress_allow_hosts in config/providers.json or set it "
                "to null to allow every destination. In egress mode models/health stay "
                "direct; all mode proxies them too.",
            )
        )
    return findings


def _restricted_proxy_ip(value: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Match ProxyPool's private/local address policy without importing internals."""
    return (
        not value.is_global
        or value.is_private
        or value.is_loopback
        or value.is_link_local
        or value.is_reserved
        or value.is_multicast
        or value.is_unspecified
    )


def _provider_has_viable_egress_endpoint(
    provider: Any,
    endpoints: list[ProxyEndpoint],
    regions: dict[str, str],
) -> bool:
    """Return True only when the pool can actually carry this provider's chat.

    Browser egress (Qwen/Arena) needs an HTTP(S) endpoint; HTTP transports also
    accept SOCKS5. A provider-bound region must contain at least one such
    endpoint. The caller already reports missing URLs/regions as ERROR, so this
    helper only gates the non-blocking auth-direct WARNING.
    """
    candidates = endpoints
    if provider.egress_region is not None:
        candidates = [
            endpoint
            for endpoint in endpoints
            if regions.get(endpoint.safe_url) == provider.egress_region
        ]
    if not candidates:
        return False
    if provider.native in {"qwen", "arena"} and provider.egress_browser:
        return any(endpoint.is_http for endpoint in candidates)
    return True


def _egress_findings(
    ctx: _Context,
    *,
    process_env: dict[str, str] | None = None,
    env_file_values: dict[str, str] | None = None,
    include_network: bool = False,
) -> list[Finding]:
    findings: list[Finding] = []

    if ctx.settings is not None:
        mode = ctx.settings.proxy_mode
        urls = ctx.settings.proxy_urls.get_secret_value()
        allow_private = ctx.settings.proxy_allow_private
    else:
        # Raw fallback when Settings failed: match pydantic-settings'
        # case-insensitive environment lookup.
        mode_text = (env_value(ctx.raw, "FP_PROXY_MODE") or "").strip()
        try:
            mode = EgressProxyMode(mode_text) if mode_text else EgressProxyMode.OFF
        except ValueError:
            # The settings error already names the invalid value.
            mode = EgressProxyMode.OFF
        urls = env_value(ctx.raw, "FP_PROXY_URLS") or ""
        allow_private = env_flag(ctx.raw, "FP_PROXY_ALLOW_PRIVATE")

    endpoints: list[ProxyEndpoint] | None = None
    if not urls.strip():
        if mode is not EgressProxyMode.OFF:
            findings.append(
                Finding(
                    ERROR,
                    "egress",
                    f"FP_PROXY_MODE={mode.value} requires at least one proxy URL, "
                    "but FP_PROXY_URLS is empty.",
                    "Set FP_PROXY_URLS to a comma-separated list of http(s) or "
                    "socks5/socks5h proxy URLs, or set FP_PROXY_MODE=off.",
                )
            )
        else:
            findings.append(
                Finding(OK, "egress", "Egress proxy pool is disabled (FP_PROXY_MODE=off).")
            )
    else:
        try:
            endpoints = parse_proxy_urls(urls, allow_private=True)
        except ValueError as exc:
            # parse_proxy_urls never echoes the URL or its credentials.
            findings.append(
                Finding(
                    ERROR,
                    "egress",
                    f"FP_PROXY_URLS is invalid: {_clip(exc, 200)}.",
                    "Every entry must be an absolute http(s) or socks5/socks5h proxy "
                    "URL without a path, query or fragment.",
                )
            )
        else:
            if mode is EgressProxyMode.OFF:
                findings.append(
                    Finding(
                        OK,
                        "egress",
                        f"FP_PROXY_URLS: {len(endpoints)} valid proxy URL(s); "
                        "the pool is disabled (FP_PROXY_MODE=off).",
                    )
                )
            else:
                findings.append(
                    Finding(
                        OK,
                        "egress",
                        f"FP_PROXY_URLS: {len(endpoints)} valid proxy URL(s), mode={mode.value}.",
                    )
                )
                if not allow_private:
                    try:
                        parse_proxy_urls(urls, allow_private=False)
                    except ValueError as exc:
                        findings.append(
                            Finding(
                                ERROR,
                                "egress",
                                "FP_PROXY_URLS contains a private or local proxy address: "
                                f"{_clip(exc, 200)}.",
                                "Use a public proxy address, or set FP_PROXY_ALLOW_PRIVATE=true "
                                "only for a trusted local proxy.",
                            )
                        )
                    if include_network:
                        for endpoint in endpoints:
                            try:
                                literal = ipaddress.ip_address(endpoint.host.strip("[]"))
                            except ValueError:
                                literal = None
                            if literal is not None:
                                continue
                            try:
                                infos = socket.getaddrinfo(
                                    endpoint.host,
                                    endpoint.port,
                                    type=socket.SOCK_STREAM,
                                )
                            except (OSError, OverflowError, UnicodeError):
                                findings.append(
                                    Finding(
                                        WARN,
                                        "egress",
                                        f"FP_PROXY_URLS host '{endpoint.host}' could not be "
                                        "resolved; the pool will mark that endpoint failed "
                                        "at startup.",
                                        "Check DNS from this machine. ProxyPool fail-closes "
                                        "an endpoint whose hostname cannot be resolved.",
                                    )
                                )
                                continue
                            resolved: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
                            for info in infos:
                                try:
                                    address = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
                                except (IndexError, TypeError, ValueError):
                                    continue
                                resolved.append(address)
                            restricted = next(
                                (address for address in resolved if _restricted_proxy_ip(address)),
                                None,
                            )
                            if restricted is not None:
                                findings.append(
                                    Finding(
                                        ERROR,
                                        "egress",
                                        f"FP_PROXY_URLS host '{endpoint.host}' resolves to a "
                                        f"private or local address ({restricted}); the pool "
                                        "refuses to start.",
                                        "Use a public proxy address, or set "
                                        "FP_PROXY_ALLOW_PRIVATE=true only for a trusted local "
                                        "proxy.",
                                    )
                                )
                            elif not resolved:
                                findings.append(
                                    Finding(
                                        WARN,
                                        "egress",
                                        f"FP_PROXY_URLS host '{endpoint.host}' resolved to no "
                                        "usable IP address; the pool will mark that endpoint "
                                        "failed at startup.",
                                        "Check DNS from this machine.",
                                    )
                                )

    if ctx.settings is not None:
        regions_raw: object = ctx.settings.proxy_regions
    else:
        regions_raw = env_value(ctx.raw, "FP_PROXY_REGIONS") or ""
    regions: dict[str, str] = {}
    regions_ok = True
    try:
        regions = parse_proxy_regions(regions_raw, endpoints or [])
    except ValueError as exc:
        regions_ok = False
        # The helper names only the entry index or canonical safe_url; the raw
        # JSON and any credentials never reach the finding.
        findings.append(
            Finding(
                ERROR,
                "egress",
                f"FP_PROXY_REGIONS is invalid: {_clip(exc, 200)}.",
                "Use a JSON object mapping each configured proxy safe_url (scheme://host:port, "
                "no credentials) to a lowercase region tag such as eu, us, college or warp.",
            )
        )
    else:
        if regions:
            findings.append(
                Finding(
                    OK,
                    "egress",
                    f"FP_PROXY_REGIONS: {len(regions)} endpoint(s) assigned to a region.",
                )
            )

    try:
        config = load_proxy_config(
            _providers_file(ctx),
            env=ctx.raw,
            auth_store=ctx.settings.auth_store_path if ctx.settings else None,
        )
    except (ConfigurationError, OSError, UnicodeError):
        # The providers check already reports an unreadable/invalid registry.
        config = None
    if config is None:
        return findings

    opted_in = [provider for provider in config.providers if provider.egress_proxy]
    enabled_opted_in = [provider for provider in opted_in if provider.enabled]
    if mode is not EgressProxyMode.OFF:
        if not enabled_opted_in:
            findings.append(
                Finding(
                    WARN,
                    "egress",
                    f"Egress proxy pool (mode={mode.value}) is configured, but no enabled "
                    "provider sets egress_proxy=true; the pool is unused.",
                    'Set "egress_proxy": true for at least one enabled provider in '
                    "config/providers.json, or set FP_PROXY_MODE=off.",
                )
            )
    elif opted_in:
        findings.append(
            Finding(
                WARN,
                "egress",
                f"FP_PROXY_MODE=off, but {len(opted_in)} provider(s) set "
                "egress_proxy=true; the opt-in is ignored.",
                "Set FP_PROXY_MODE=egress (or all) with FP_PROXY_URLS, or remove "
                "egress_proxy from config/providers.json.",
            )
        )

    if mode is not EgressProxyMode.OFF:
        region_tags = set(regions.values())
        for provider in enabled_opted_in:
            if provider.egress_region is None or provider.egress_region in region_tags:
                continue
            findings.append(
                Finding(
                    ERROR,
                    "egress",
                    f"Provider '{provider.id}' requires egress region "
                    f"'{provider.egress_region}', but no configured proxy is assigned "
                    "to that region.",
                    f"Add a '{provider.egress_region}' entry for at least one proxy "
                    "safe_url to FP_PROXY_REGIONS, fix a typo, or remove egress_region "
                    "from config/providers.json. Startup fails and requests fail closed; "
                    "there is no cross-region fallback.",
                )
            )

    if mode is not EgressProxyMode.OFF:
        for provider in enabled_opted_in:
            if not provider.egress_browser:
                continue
            if provider.egress_region is not None and provider.egress_region not in set(
                regions.values()
            ):
                # The missing-region ERROR above already explains this.
                continue
            http_endpoints = [
                endpoint
                for endpoint in (endpoints or [])
                if endpoint.is_http
                and (
                    provider.egress_region is None
                    or regions.get(endpoint.safe_url) == provider.egress_region
                )
            ]
            if not http_endpoints:
                region_hint = (
                    f" in region '{provider.egress_region}'"
                    if provider.egress_region is not None
                    else ""
                )
                findings.append(
                    Finding(
                        ERROR,
                        "egress",
                        f"Provider '{provider.id}' enables browser egress"
                        f"{region_hint}, but the pool has no http(s) proxy.",
                        "Browser egress in phase 2 intentionally supports only HTTP(S): "
                        "Playwright itself supports SOCKSv5, but SOCKS5 is not implemented "
                        "for browser traffic. Add an http:// or https:// proxy"
                        f"{region_hint} or disable egress_browser.",
                    )
                )

    arena_region_without_browser = [
        provider
        for provider in enabled_opted_in
        if provider.native == "arena"
        and provider.egress_region is not None
        and not provider.egress_browser
    ]
    if mode is not EgressProxyMode.OFF and arena_region_without_browser:
        names = ", ".join(provider.id for provider in arena_region_without_browser)
        if mode is EgressProxyMode.ALL:
            findings.append(
                Finding(
                    WARN,
                    "egress",
                    f"{names}: egress_region applies only to Arena catalog HTTP in all "
                    "mode; browser chat stays direct.",
                    "Set egress_browser=true to route the Arena browser through the region, "
                    "or use a destination ACL on the proxy. The catalog-only region filter "
                    "is intentional without browser egress.",
                )
            )
        else:
            findings.append(
                Finding(
                    WARN,
                    "egress",
                    f"{names}: egress_region has no effect in mode={mode.value}; Arena "
                    "catalog HTTP and browser chat stay direct.",
                    "Set FP_PROXY_MODE=all to apply the region to Arena catalog HTTP, or "
                    "set egress_browser=true to route the browser; otherwise remove "
                    "egress_region.",
                )
            )

    browser_direct = [
        provider
        for provider in enabled_opted_in
        if provider.native in {"qwen", "arena"} and not provider.egress_browser
    ]
    if mode is not EgressProxyMode.OFF and browser_direct:
        names = ", ".join(provider.id for provider in browser_direct)
        findings.append(
            Finding(
                WARN,
                "egress",
                f"{names}: egress_proxy=true, but egress_browser=false; "
                "browser traffic stays direct.",
                "Qwen chat will not use egress; Arena only proxies catalog HTTP in "
                'all mode. Set "egress_browser": true to proxy the browser.',
            )
        )

    if mode is not EgressProxyMode.OFF:
        auth_direct = [
            provider
            for provider in enabled_opted_in
            if (
                (provider.native in {"qwen", "arena"} and provider.egress_browser)
                or (provider.native in {"glm", "deepseek"} and provider.egress_proxy)
            )
            and _provider_has_viable_egress_endpoint(provider, endpoints or [], regions)
            and regions_ok
        ]
        if auth_direct:
            names = ", ".join(provider.id for provider in auth_direct)
            findings.append(
                Finding(
                    WARN,
                    "egress",
                    f"{names}: auth and verification stay direct even though egress is "
                    "enabled; when freeproxy-auth/freeproxy-verify launch the browser "
                    "themselves they pass --no-proxy-server (--cdp-url attaches to an "
                    "external Chrome instead), so login/verification and proxied traffic "
                    "may leave from different IPs and can trigger WAF/Cloudflare challenges.",
                    "If direct login works, remove egress (egress_proxy/egress_browser) "
                    "for this provider in config/providers.json. If login must go through "
                    "the proxy, start Chrome manually with --proxy-server and use "
                    "`uv run freeproxy-auth login <provider> --cdp-url <url>`; "
                    "freeproxy-verify has no such flag, and automatic auth egress is "
                    "not implemented. See docs/egress-proxy.md.",
                )
            )

    if mode is not EgressProxyMode.OFF:
        for provider in config.providers:
            if provider.enabled and provider.egress_allow_hosts is not None:
                findings.extend(_egress_allowlist_findings(provider, mode))

    if mode is not EgressProxyMode.OFF:
        for provider in enabled_opted_in:
            if provider.native is not None:
                continue
            for label, url in (
                ("base_url", provider.base_url),
                ("models_url", provider.models_url),
                ("health_check_url", provider.health_check_url),
            ):
                if urlsplit(url).scheme.lower() != "https":
                    findings.append(
                        Finding(
                            ERROR,
                            "egress",
                            f"Provider '{provider.id}' opts into egress but {label} is not "
                            "HTTPS; provider credentials would cross a plaintext proxy.",
                            "Use https:// for all upstream URLs, or disable egress_proxy "
                            "for this provider.",
                        )
                    )

    giga_opted_in = [
        provider
        for provider in enabled_opted_in
        if provider.native == "giga" and provider.egress_proxy
    ]
    if mode is not EgressProxyMode.OFF and giga_opted_in:
        if ctx.settings is not None:
            verify_ssl = ctx.settings.giga_verify_ssl
        else:
            verify_raw = resolve_giga_env(
                process_env if process_env is not None else ctx.raw,
                "GIGA_VERIFY_SSL",
                env_file_values,
            )
            try:
                verify_ssl = parse_env_bool(verify_raw, name="GIGA_VERIFY_SSL")
            except ValueError:
                # The settings error already explains the invalid value.
                verify_ssl = True
        if not verify_ssl:
            findings.append(
                Finding(
                    ERROR,
                    "egress",
                    "The giga provider opts into the egress proxy, but "
                    "GIGA_VERIFY_SSL=false; proxied GigaChat traffic would skip TLS "
                    "verification.",
                    "Set GIGA_VERIFY_SSL=true (or remove it) before enabling "
                    "egress_proxy for the giga provider.",
                )
            )
    return findings


def _gateway_base(host: str, port: int) -> str:
    if host in {"0.0.0.0", "::", "*"}:
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}"


def _port_is_free(host: str, port: int) -> bool:
    return port_is_free(host, port)


def _new_client() -> httpx.Client:
    return httpx.Client(
        timeout=_NETWORK_TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
    )


def _model_count(response: httpx.Response) -> int | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    return len(data) if isinstance(data, list) else None


def _readyz_reason(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    parts: list[str] = []
    status = payload.get("status")
    if isinstance(status, str) and status:
        parts.append(f"status={_clip(status, 40)}")
    providers = payload.get("providers")
    if isinstance(providers, dict):
        failed = [
            str(name)
            for name, value in providers.items()
            if isinstance(value, dict) and value.get("ok") is False
        ]
        if failed:
            parts.append("not ready: " + ", ".join(sorted(failed)[:5]))
    return _clip("; ".join(parts), 160)


def _gateway_findings(ctx: _Context, *, allow_insecure_http: bool = False) -> list[Finding]:
    findings: list[Finding] = []
    if not ctx.target_ok:
        # FP_HOST/FP_PORT are invalid; the env ERROR finding already explains it.
        return findings

    host = ctx.host.strip() or DEFAULT_HOST
    if host in {"0.0.0.0", "::", "*"}:
        host = DEFAULT_HOST
    port = ctx.port
    try:
        base = _gateway_base(ctx.host, port)
    except (ValueError, UnicodeError, OverflowError, OSError, httpx.InvalidURL):
        findings.append(
            Finding(
                WARN,
                "gateway",
                "Gateway probe URL could not be built from FP_HOST/FP_PORT.",
                "Set FP_HOST to a bare hostname/IP and FP_PORT to 1-65535.",
            )
        )
        return findings

    try:
        with _new_client() as client:
            try:
                health = client.get(f"{base}/health")
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, UnicodeError):
                findings.append(
                    Finding(
                        WARN,
                        "gateway",
                        f"Gateway is not reachable at {base}.",
                        "Start it with `uv run freeproxy` from the project root that has .env.",
                    )
                )
                if _port_is_free(host, port):
                    findings.append(
                        Finding(
                            OK,
                            "gateway",
                            f"Port {port} is free, so `uv run freeproxy` can bind it.",
                        )
                    )
                else:
                    findings.append(
                        Finding(
                            WARN,
                            "gateway",
                            f"Port {port} is already in use, but nothing answered /health.",
                            "Check for a stale process or change FP_PORT.",
                        )
                    )
                return findings

            if 200 <= health.status_code < 300:
                findings.append(
                    Finding(
                        OK,
                        "gateway",
                        f"Gateway is up at {base} (GET /health -> {health.status_code}).",
                    )
                )
            else:
                findings.append(
                    Finding(
                        WARN,
                        "gateway",
                        f"GET /health -> {health.status_code} at {base}.",
                        "Check the gateway logs; `uv run freeproxy` should be running.",
                    )
                )

            try:
                ready = client.get(f"{base}/readyz")
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, UnicodeError):
                findings.append(
                    Finding(
                        WARN,
                        "gateway",
                        "GET /readyz failed; readiness is unknown.",
                        "Check the gateway logs.",
                    )
                )
            else:
                if ready.status_code == 200:
                    findings.append(Finding(OK, "gateway", "GET /readyz -> 200 (ready)."))
                else:
                    reason = _readyz_reason(ready)
                    detail = f" ({reason})" if reason else ""
                    findings.append(
                        Finding(
                            WARN,
                            "gateway",
                            f"GET /readyz -> {ready.status_code}{detail}.",
                            "Authorize at least one provider with "
                            "`uv run freeproxy-auth login <provider>`.",
                        )
                    )

            keys = _raw_keys(ctx.raw)
            if ctx.settings is not None and not keys:
                keys = ctx.settings.api_key_list
            if not keys:
                findings.append(
                    Finding(
                        WARN,
                        "gateway",
                        "Skipping /v1/models: no client API key is configured.",
                        "Set FP_API_KEYS to verify the authenticated models endpoint.",
                    )
                )
            else:
                blocked = False
                try:
                    # A loopback HTTP warning must not add a finding or change
                    # the existing summary counts; only a refusal blocks the
                    # authenticated /v1/models request.
                    check_http_key_safety(
                        base,
                        has_secret=True,
                        allow_insecure_http=allow_insecure_http,
                    )
                except InsecureHTTPError as exc:
                    blocked = True
                    findings.append(
                        Finding(
                            WARN,
                            "gateway",
                            f"Skipping /v1/models: {exc}.",
                            "Use an https:// gateway origin or pass "
                            "--allow-insecure-http to allow sending the client key "
                            "over plaintext HTTP.",
                        )
                    )
                if not blocked:
                    try:
                        models = client.get(
                            f"{base}/v1/models",
                            headers={"Authorization": f"Bearer {keys[0]}"},
                        )
                    except (
                        httpx.HTTPError,
                        httpx.InvalidURL,
                        ValueError,
                        OSError,
                        UnicodeError,
                    ):
                        findings.append(
                            Finding(
                                WARN,
                                "gateway",
                                "GET /v1/models failed.",
                                "Check the gateway logs.",
                            )
                        )
                    else:
                        if models.status_code in {401, 403}:
                            findings.append(
                                Finding(
                                    ERROR,
                                    "gateway",
                                    f"GET /v1/models -> {models.status_code}: the running "
                                    "gateway does not accept the configured client key.",
                                    "Make FP_API_KEYS match the value sent by the client and "
                                    "restart freeproxy (a running gateway keeps its old key). "
                                    f"If port {port} is served by a stale gateway or a gateway "
                                    "from another checkout, stop it and start "
                                    "`uv run freeproxy` from the current project root.",
                                )
                            )
                        elif 200 <= models.status_code < 300:
                            count = _model_count(models)
                            detail = f", {count} model(s)" if count is not None else ""
                            findings.append(
                                Finding(
                                    OK,
                                    "gateway",
                                    f"GET /v1/models -> {models.status_code}{detail}.",
                                )
                            )
                        else:
                            findings.append(
                                Finding(
                                    WARN,
                                    "gateway",
                                    f"GET /v1/models -> {models.status_code}.",
                                    "Check the gateway logs and `/readyz`.",
                                )
                            )
    except (OSError, OverflowError, ValueError, UnicodeError, httpx.HTTPError, httpx.InvalidURL):
        findings.append(
            Finding(
                WARN,
                "gateway",
                f"Gateway check failed at {base}.",
                "Start it with `uv run freeproxy`.",
            )
        )
    return findings


def run_checks(
    *,
    include_network: bool = True,
    cwd: Path | None = None,
    allow_insecure_http: bool = False,
) -> list[Finding]:
    """Run every diagnostic and return findings in presentation order."""
    base = (cwd if cwd is not None else paths.working_dir()).resolve()
    process_env, env_file_values, env_error = _read_sources(base)
    raw = {**env_file_values, **process_env}

    findings: list[Finding] = []
    env_findings, env_file = _env_findings(base, raw)
    findings.extend(env_findings)

    host, port, target_ok, bind_findings = _bind_findings(raw)
    findings.extend(bind_findings)

    settings, settings_findings = _load_settings(env_file, env_error)
    findings.extend(settings_findings)

    findings.extend(_client_auth_findings(raw, settings, host=host))

    if settings is not None:
        store_path = settings.auth_store_path
    else:
        # Settings validation failed, but the store path still needs the same
        # layer precedence: process env over .env, canonical alias first.
        dotenv, _ = _dotenv(env_file) if env_file is not None else ({}, None)
        store_path = resolve_auth_store_path_layers(dotenv, os.environ)
    ctx = _Context(
        cwd=base,
        raw=raw,
        env_file=env_file,
        settings=settings,
        store_path=_resolve_path(base, store_path),
        host=host,
        port=port,
        target_ok=target_ok,
    )
    findings.extend(_auth_store_findings(ctx))
    findings.extend(
        _gigachat_findings(
            raw,
            giga_enabled=_giga_provider_enabled(ctx),
            settings=settings,
            process_env=process_env,
            env_file_values=env_file_values,
        )
    )
    findings.extend(_browser_findings(raw))
    findings.extend(_providers_findings(ctx))
    findings.extend(
        _egress_findings(
            ctx,
            process_env=process_env,
            env_file_values=env_file_values,
            include_network=include_network,
        )
    )
    if include_network:
        findings.extend(_gateway_findings(ctx, allow_insecure_http=allow_insecure_http))
    return findings


def summarize(findings: Sequence[Finding]) -> dict[str, int]:
    counts = Counter(item.level for item in findings)
    return {"ok": counts.get(OK, 0), "warn": counts.get(WARN, 0), "error": counts.get(ERROR, 0)}


def payload(findings: Sequence[Finding]) -> dict[str, Any]:
    return {
        "findings": [
            {key: value for key, value in asdict(item).items() if key != "repairable"}
            for item in findings
        ],
        "summary": summarize(findings),
    }


def _supports_color(stream: Any) -> bool:
    return bool(getattr(stream, "isatty", lambda: False)()) and "NO_COLOR" not in os.environ


def render(findings: Sequence[Finding], *, color: bool = False) -> str:
    lines = ["FreeProxyAPI doctor", ""]
    for item in findings:
        label = item.level.upper()
        if color:
            label = f"{_LEVEL_COLORS[item.level]}{label}{_RESET}"
        lines.append(f"{label:<5} {item.check:<12} {item.message}")
        if item.hint:
            lines.append(f"      {'':<12} hint: {item.hint}")
    counts = summarize(findings)
    lines.append("")
    lines.append(f"Summary: {counts['ok']} OK, {counts['warn']} WARN, {counts['error']} ERROR")
    if counts["error"]:
        lines.append("Result: fix the ERROR findings above.")
    else:
        lines.append("Result: no blocking problems found.")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = JsonErrorArgumentParser(
        prog="freeproxy-doctor",
        description="Read-only diagnostics for a FreeProxyAPI installation.",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--no-network",
        action="store_true",
        help="skip the gateway health/readiness probes",
    )
    parser.add_argument(
        "--allow-insecure-http",
        action="store_true",
        help="allow sending the client API key over plaintext HTTP to a non-loopback host",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    make_output_robust()
    args = build_parser().parse_args(argv)

    findings = run_checks(
        include_network=not args.no_network,
        allow_insecure_http=args.allow_insecure_http,
    )
    counts = summarize(findings)

    if args.json:
        print(json_dumps(payload(findings), indent=2))
    else:
        print(render(findings, color=_supports_color(sys.stdout)))

    return 1 if counts["error"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
