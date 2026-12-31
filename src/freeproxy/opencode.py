"""Launcher that wires FreeProxyAPI into OpenCode.

The launcher checks the running gateway and the local/global OpenCode configs
that may receive the client key, makes sure a project ``opencode.jsonc`` and the
managed sticky-chat plugin exist, exports the first client API key into the
child environment and then replaces itself with the OpenCode process. It never
prints key values: the dry run only reports the environment variable name and a
redacted marker.
"""

from __future__ import annotations

import argparse
import errno
import ipaddress
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from . import opencode_install, paths
from .cli_io import make_output_robust
from .config import Settings, load_env_values, load_proxy_config, validation_errors
from .errors import ConfigurationError
from .fslinks import is_link_like
from .http_safety import InsecureHTTPError, check_http_key_safety
from .model_preference import preferred_provider_id, preferred_route, select_opencode_default
from .opencode_plugin import PLUGIN_RELATIVE_PATH
from .opencode_plugin import ensure_plugin as _ensure_plugin
from .sanitize import safe_path
from .setup.backup import atomic_write_bytes
from .tty import can_launch_tui

CONFIG_NAME = "opencode.jsonc"
EXAMPLE_RELATIVE = Path("examples") / CONFIG_NAME
KEY_ENV_NAME = "FREEPROXY_API_KEY"
_KEY_ENV_NAME_CASEFOLD = KEY_ENV_NAME.casefold()
_KEY_ENV_REFERENCE_CASEFOLD = f"{{env:{KEY_ENV_NAME}}}".casefold()
_OPENCODE_CHILD_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USERPROFILE",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMDATA",
        "APPDATA",
        "LOCALAPPDATA",
        "TEMP",
        "TMP",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "TERM",
        "COLORTERM",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XAUTHORITY",
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_RUNTIME_DIR",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "FP_HOME",
    }
)
_MAX_CONFIG_BYTES = 1024 * 1024
_O_BINARY = getattr(os, "O_BINARY", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_EXTRA_CONFIG_PATHS = (
    Path(".opencode") / "opencode.jsonc",
    Path(".opencode") / "opencode.json",
    Path("opencode.json"),
)
_GLOBAL_CONFIG_PATHS = (
    Path("opencode") / "opencode.jsonc",
    Path("opencode") / "opencode.json",
)
_SYSTEM_CONFIG_PATHS = (
    Path("/etc/opencode/opencode.jsonc"),
    Path("/etc/opencode/opencode.json"),
    Path("/Library/Application Support/opencode/opencode.jsonc"),
    Path("/Library/Application Support/opencode/opencode.json"),
)
# OpenCode needs a non-empty value even when the gateway runs anonymously.
ANONYMOUS_KEY = "local"
_NETWORK_TIMEOUT_SECONDS = 3.0
_WILDCARD_HOSTS = {"0.0.0.0", "::", "*"}
# ``os.O_NOFOLLOW`` is POSIX-only; on Windows it degrades to 0, so no-follow is
# unavailable there. The exclusive create still uses ``O_EXCL`` everywhere.
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_EXCLUSIVE_CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW
_COPY_CHUNK = 1 << 16
_BACKUP_ATTEMPTS = 1000

MISSING_KEY_HINT = (
    "Set FP_API_KEYS in .env (generate one with "
    '`uv run python -c "import secrets; print(secrets.token_urlsafe(32))"`), '
    "or set FP_ALLOW_ANONYMOUS=true for a loopback-only test instance."
)
INSTALL_HINT = (
    "Install OpenCode V2 (https://opencode.ai/docs/) and make sure the `opencode` "
    "binary is on PATH."
)


class OpenCodeError(Exception):
    """A launcher problem with a user-facing message and optional hint."""

    def __init__(
        self,
        message: str,
        hint: str | None = None,
        *,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.code = code


def normalise_base_url(value: str) -> str:
    """Validate a gateway base URL and return it with an explicit ``/v1`` path."""
    text = value.strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        raise ValueError("base URL is malformed") from None
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError("base URL must be an absolute http(s) URL")
    # Never echo userinfo: credentials in --base-url would leak into the output.
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("base URL must not contain credentials (user:pass@host)")
    if parts.query or parts.fragment:
        raise ValueError("base URL must not contain a query or fragment")
    path = parts.path.rstrip("/")
    if path not in {"", "/v1"}:
        raise ValueError("base URL path must be /v1 (or empty)")
    try:
        _ = parts.port
    except ValueError:
        raise ValueError("base URL has an invalid port") from None
    host = parts.hostname
    if not host or any(ch.isspace() for ch in host):
        raise ValueError("base URL must contain a valid host")
    return f"{parts.scheme}://{parts.netloc}/v1"


def _base_url_argument(value: str) -> str:
    try:
        return normalise_base_url(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _url_origin(value: str) -> tuple[str, str, int] | None:
    """Return normalized ``(scheme, host, port)`` or ``None`` when malformed."""
    try:
        parts = urlsplit(value.strip())
        if "@" in parts.netloc or "\\" in parts.netloc:
            return None
        if parts.username is not None or parts.password is not None:
            return None
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").strip().lower().rstrip(".")
        port = parts.port
    except ValueError:
        return None
    if scheme not in {"http", "https"} or not host:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host, port


def gateway_base(settings: Settings) -> str:
    host = settings.host.strip() or "127.0.0.1"
    if host in _WILDCARD_HOSTS:
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{settings.port}/v1"


def _gateway_base(settings: Settings) -> str:
    return gateway_base(settings)


def _workspace(cwd: Path | None) -> Path:
    return cwd if cwd is not None else paths.working_dir()


def load_settings(cwd: Path | None = None) -> Settings:
    """Load settings from ``cwd/.env`` (or the active workspace when omitted)."""
    root = _workspace(cwd)
    try:
        env_file = root / ".env"
        return Settings(_env_file=str(env_file) if env_file.is_file() else None)
    except ValidationError as exc:
        errors = validation_errors(exc)
        joined = " ".join(str(error.get("msg", "")) for error in errors)
        if "Client authentication is not configured" in joined or "FP_API_KEYS is empty" in joined:
            raise OpenCodeError(
                "no client API key is configured (FP_API_KEYS is empty and "
                "FP_ALLOW_ANONYMOUS is false).",
                MISSING_KEY_HINT,
            ) from None
        first = errors[0] if errors else {}
        location = ".".join(str(part) for part in first.get("loc", ())) or "settings"
        message = str(first.get("msg", "invalid value"))
        raise OpenCodeError(
            f"cannot load settings ({location}: {message}).",
            "Fix the listed FP_* values in .env, then retry.",
        ) from None
    except (OSError, UnicodeError) as exc:
        raise OpenCodeError(
            "cannot read .env while loading settings.",
            f"Check the file permissions and encoding ({type(exc).__name__}).",
        ) from None


def _manual_opencode_path() -> tuple[str | None, str | None]:
    try:
        from .contract.desktop import SettingsError, load_settings
    except ImportError:  # pragma: no cover - contract package is always available
        return None, None
    try:
        data = load_settings()
    except SettingsError:
        return None, "desktop settings are unreadable; ignoring opencode_path."
    value = data.get("opencode_path")
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, "configured opencode_path is invalid; ignoring it."
    return value, None


def resolve_binary() -> opencode_install.BinaryResolution:
    """Resolve the OpenCode binary from manual settings, managed data, then PATH."""
    manual, warning = _manual_opencode_path()
    return opencode_install.resolve_binary(manual_path=manual, warning=warning)


def status_snapshot(
    root: Path | None = None,
    *,
    binary: str | None = None,
    version: str | None = None,
    settings: Settings | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """Read-only OpenCode workspace status without key values.

    This helper never writes files and never spawns a process: callers that
    want the version probe resolve ``binary`` and run it themselves, then pass
    the result here. The UI endpoint intentionally leaves ``version`` unset.
    When *settings* is supplied (for example ``app.state.settings`` from the
    UI), it is used for ``base_url``/key/anonymous state instead of loading
    ``.env`` from the workspace; config/plugin/binary paths stay workspace-based.
    """
    workspace = _workspace(root).resolve()
    config_path = workspace / CONFIG_NAME
    plugin_path = workspace / PLUGIN_RELATIVE_PATH
    base_url: str | None = None
    settings_error: str | None = None
    key_configured = False
    anonymous = False
    resolved = settings
    if resolved is None:
        try:
            resolved = load_settings(workspace)
        except OpenCodeError as exc:
            settings_error = exc.message
    if resolved is not None:
        try:
            base_url = gateway_base(resolved)
        except (OSError, TypeError, ValueError):
            settings_error = "Не удалось прочитать настройки шлюза."
        else:
            keys = resolved.api_key_list
            key_configured = bool(keys)
            anonymous = not keys and resolved.allow_anonymous
    return {
        "cwd": safe_path(workspace),
        "config": {"path": safe_path(config_path), "exists": config_path.is_file()},
        "plugin": {"path": safe_path(plugin_path), "exists": plugin_path.is_file()},
        "base_url": base_url,
        "client_key_configured": key_configured,
        "anonymous": anonymous,
        "settings_error": settings_error,
        "found": binary is not None,
        "source": source if binary is not None else None,
        "binary": safe_path(binary) if binary is not None else None,
        "version": version,
    }


def _load_settings() -> Settings:
    return load_settings(paths.working_dir())


def _client_key(settings: Settings) -> tuple[str, bool]:
    """Return (key for the child environment, whether it is a real client key)."""
    keys = settings.api_key_list
    if keys:
        return keys[0], True
    if settings.allow_anonymous:
        return ANONYMOUS_KEY, False
    raise OpenCodeError(
        "no client API key is configured (FP_API_KEYS is empty and FP_ALLOW_ANONYMOUS is false).",
        MISSING_KEY_HINT,
    )


def _new_client() -> httpx.Client:
    return httpx.Client(
        timeout=_NETWORK_TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
    )


def _gateway_problem(base_url: str, api_key: str | None) -> tuple[str, str] | None:
    """Probe the gateway; return (message, hint) when it is not usable."""
    parts = urlsplit(base_url)
    origin = f"{parts.scheme}://{parts.netloc}"
    down_hint = "Start it with `uv run freeproxy` from the project root that has .env."

    try:
        with _new_client() as client:
            try:
                health = client.get(f"{origin}/health")
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, UnicodeError):
                return f"gateway is not reachable at {origin}.", down_hint
            if not 200 <= health.status_code < 300:
                return (
                    f"GET {origin}/health -> {health.status_code}.",
                    down_hint,
                )

            if api_key is None:
                return None
            try:
                models = client.get(
                    f"{base_url}/models",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, UnicodeError):
                return f"GET {base_url}/models failed.", "Check the gateway logs."
            if models.status_code in {401, 403}:
                return (
                    f"GET {base_url}/models -> {models.status_code}: the running gateway "
                    "does not accept the configured client key.",
                    "Make FP_API_KEYS match the key OpenCode sends and restart freeproxy "
                    "(a running gateway keeps its old key).",
                )
            if not 200 <= models.status_code < 300:
                return (
                    f"GET {base_url}/models -> {models.status_code}.",
                    "Check the gateway logs and `/readyz`.",
                )
    except (OSError, OverflowError, ValueError, UnicodeError, httpx.HTTPError, httpx.InvalidURL):
        return f"gateway is not reachable at {origin}.", down_hint
    return None


def _example_path() -> Path | None:
    """Find ``examples/opencode.jsonc`` in the workspace/checkout, then runtime."""
    package = Path(__file__).resolve()
    cwd = paths.working_dir().resolve()
    runtime_root = paths.runtime_root()
    runtime_resolved = runtime_root.resolve() if runtime_root is not None else None

    def inside_runtime(path: Path) -> bool:
        return runtime_resolved is not None and (
            path == runtime_resolved or runtime_resolved in path.parents
        )

    seen: set[Path] = set()
    for start in (cwd, package):
        if inside_runtime(start):
            continue
        for parent in (start, *start.parents):
            if parent in seen:
                continue
            seen.add(parent)
            candidate = parent / EXAMPLE_RELATIVE
            if candidate.is_file():
                return candidate
    return paths.runtime_asset("examples", CONFIG_NAME)


def _strip_jsonc_comments(text: str) -> str:
    """Remove ``//`` and ``/* */`` comments outside JSON strings."""
    out: list[str] = []
    index = 0
    length = len(text)
    in_string = False
    escaped = False
    while index < length:
        char = text[index]
        if in_string:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            index += 1
            continue
        if char == "/" and index + 1 < length:
            next_char = text[index + 1]
            if next_char == "/":
                index += 2
                while index < length and text[index] not in "\r\n":
                    index += 1
                out.append(" ")
                continue
            if next_char == "*":
                index += 2
                closed = False
                while index < length:
                    if text[index] == "*" and index + 1 < length and text[index + 1] == "/":
                        index += 2
                        closed = True
                        break
                    index += 1
                if not closed:
                    raise ValueError("unterminated JSONC block comment")
                out.append(" ")
                continue
        out.append(char)
        index += 1
    return "".join(out)


def _strip_trailing_commas(text: str) -> str:
    """Drop commas directly before ``}`` or ``]`` outside JSON strings."""
    out: list[str] = []
    index = 0
    length = len(text)
    in_string = False
    escaped = False
    while index < length:
        char = text[index]
        if in_string:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            index += 1
            continue
        if char == ",":
            lookahead = index + 1
            while lookahead < length and text[lookahead] in " \t\r\n":
                lookahead += 1
            previous = index - 1
            while previous >= 0 and text[previous] in " \t\r\n":
                previous -= 1
            if (
                lookahead < length
                and text[lookahead] in "}]"
                and previous >= 0
                and text[previous] not in "[{,"
            ):
                index += 1
                continue
        out.append(char)
        index += 1
    return "".join(out)


def _parse_jsonc(text: str) -> object:
    cleaned = _strip_trailing_commas(_strip_jsonc_comments(text))
    return json.loads(cleaned)


def _is_key_env_name(value: object) -> bool:
    return isinstance(value, str) and value.casefold() == _KEY_ENV_NAME_CASEFOLD


def _references_client_key(value: object) -> bool:
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if _KEY_ENV_REFERENCE_CASEFOLD in item.casefold():
                return True
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return False


def _provider_uses_client_key(provider_id: object, block: dict[object, object]) -> bool:
    if isinstance(provider_id, str) and provider_id == "freeproxy":
        return True
    env = block.get("env")
    if _is_key_env_name(env):
        return True
    if isinstance(env, list) and any(_is_key_env_name(item) for item in env):
        return True
    return _references_client_key(block)


def _collect_base_urls(value: object, out: list[str]) -> None:
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, child in item.items():
                if isinstance(key, str) and key.lower() == "baseurl" and isinstance(child, str):
                    out.append(child)
                else:
                    stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)


def _config_base_urls(data: object) -> list[str]:
    if not isinstance(data, dict):
        return []
    providers = data.get("providers")
    if not isinstance(providers, dict):
        return []
    urls: list[str] = []
    for provider_id, block in providers.items():
        if not isinstance(block, dict):
            continue
        if _provider_uses_client_key(provider_id, block):
            _collect_base_urls(block, urls)
    return urls


def _replace_gateway_base_urls(value: object, gateway_url: str) -> None:
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, child in item.items():
                if isinstance(key, str) and key.lower() == "baseurl" and isinstance(child, str):
                    item[key] = gateway_url
                else:
                    stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)


def _rewrite_example_data(data: object, gateway_url: str) -> object:
    """Point providers using the client key at the resolved local gateway URL."""
    if not isinstance(data, dict):
        return data
    providers = data.get("providers")
    if not isinstance(providers, dict):
        return data
    for provider_id, block in providers.items():
        if isinstance(block, dict) and _provider_uses_client_key(provider_id, block):
            _replace_gateway_base_urls(block, gateway_url)
    return data


def _rewrite_example_payload(payload: bytes, gateway_url: str) -> bytes:
    """Rewrite the trusted example template's gateway baseURL for this build."""
    has_bom = payload.startswith(b"\xef\xbb\xbf")
    try:
        text = payload.decode("utf-8-sig")
        data = _parse_jsonc(text)
    except (UnicodeError, ValueError, RecursionError):
        return payload
    old_urls = _config_base_urls(data)
    if not old_urls:
        return payload
    rewritten = text
    changed = False
    for old_url in old_urls:
        if old_url == gateway_url:
            continue
        old_literal = json.dumps(old_url)
        if old_literal in rewritten:
            rewritten = rewritten.replace(old_literal, json.dumps(gateway_url))
            changed = True
    if not changed or rewritten == text:
        return payload
    encoded = rewritten.encode("utf-8")
    return (b"\xef\xbb\xbf" + encoded) if has_bom else encoded


def _same_config_path(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def _read_config_jsonc(path: Path) -> object:
    flags = os.O_RDONLY | _O_BINARY | _O_NONBLOCK
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise OpenCodeError(
            f"cannot read OpenCode config {path} ({reason}).",
            "Fix file permissions or replace it with a valid opencode.jsonc.",
        ) from None
    try:
        try:
            info = os.fstat(descriptor)
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            raise OpenCodeError(
                f"cannot read OpenCode config {path} ({reason}).",
                "Fix file permissions or replace it with a valid opencode.jsonc.",
            ) from None
        if not stat.S_ISREG(info.st_mode):
            raise OpenCodeError(
                f"cannot read OpenCode config {path}: not a regular file.",
                "Replace it with a valid regular opencode.jsonc.",
            )
        if info.st_size > _MAX_CONFIG_BYTES:
            raise OpenCodeError(
                f"OpenCode config {path} is too large (limit {_MAX_CONFIG_BYTES} bytes).",
                "Use a smaller valid opencode.jsonc; oversized configs are refused before sending the key.",
            )
        chunks: list[bytes] = []
        remaining = _MAX_CONFIG_BYTES + 1
        while remaining > 0:
            try:
                chunk = os.read(descriptor, min(65536, remaining))
            except OSError as exc:
                reason = exc.strerror or type(exc).__name__
                raise OpenCodeError(
                    f"cannot read OpenCode config {path} ({reason}).",
                    "Fix file permissions or replace it with a valid opencode.jsonc.",
                ) from None
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    finally:
        os.close(descriptor)
    if len(raw) > _MAX_CONFIG_BYTES:
        raise OpenCodeError(
            f"OpenCode config {path} is too large (limit {_MAX_CONFIG_BYTES} bytes).",
            "Use a smaller valid opencode.jsonc; oversized configs are refused before sending the key.",
        )
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError:
        raise OpenCodeError(
            f"cannot read OpenCode config {path}: not valid UTF-8.",
            "Fix the config encoding or replace it with a valid opencode.jsonc.",
        ) from None
    try:
        data = _parse_jsonc(text)
    except RecursionError:
        raise OpenCodeError(
            f"invalid JSONC in OpenCode config {path}: nesting is too deep.",
            "Fix the config syntax; invalid configs are refused before sending the key.",
        ) from None
    except ValueError as exc:
        raise OpenCodeError(
            f"invalid JSONC in OpenCode config {path}: {exc}",
            "Fix the config syntax; invalid configs are refused before sending the key.",
        ) from None
    if not isinstance(data, dict):
        raise OpenCodeError(
            f"invalid OpenCode config {path}: expected a JSON object.",
            "Fix the config; invalid configs are refused before sending the key.",
        )
    return data


def _user_config_base() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser()
    return Path.home() / ".config"


def _opencode_config_paths(root: Path, *, force_config: bool, dry_run: bool) -> list[Path]:
    """Configs OpenCode may load for this run, including local/global overrides."""
    paths: list[Path] = []
    project = root / CONFIG_NAME
    use_example = False
    if force_config and not dry_run:
        use_example = True
    elif os.path.lexists(project):
        paths.append(project)
    else:
        use_example = True
    if use_example:
        example = _example_path()
        if example is not None and os.path.lexists(example):
            paths.append(example)
    for relative in _EXTRA_CONFIG_PATHS:
        candidate = root / relative
        if os.path.lexists(candidate):
            paths.append(candidate)
    user_base = _user_config_base()
    for relative in _GLOBAL_CONFIG_PATHS:
        candidate = user_base / relative
        if os.path.lexists(candidate):
            paths.append(candidate)
    for candidate in _SYSTEM_CONFIG_PATHS:
        if os.path.lexists(candidate):
            paths.append(candidate)
    unique: list[Path] = []
    seen: set[str] = set()
    for path in paths:
        key = os.path.normcase(os.path.abspath(path))
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def _opencode_config_base_urls(
    root: Path,
    *,
    force_config: bool,
    dry_run: bool,
    gateway_base_url: str | None = None,
) -> list[str]:
    urls: list[str] = []
    example = _example_path() if gateway_base_url is not None else None
    for path in _opencode_config_paths(root, force_config=force_config, dry_run=dry_run):
        data = _read_config_jsonc(path)
        if example is not None and _same_config_path(path, example):
            data = _rewrite_example_data(data, gateway_base_url or "")
        urls.extend(_config_base_urls(data))
    return urls


def _backup_base(target: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return target.with_name(f"{target.name}.bak-{stamp}")


def _backup_path(target: Path) -> Path:
    """First backup name free of any directory entry.

    ``os.path.lexists`` is used on purpose: a dangling symlink is still an
    entry, and treating it as free would make the copy follow it out of the
    project.
    """
    base = _backup_base(target)
    candidate = base
    counter = 1
    while os.path.lexists(candidate):
        candidate = base.with_name(f"{base.name}-{counter}")
        counter += 1
    return candidate


def _discard_backup(backup: Path) -> None:
    """Best-effort removal of a backup created in this run."""
    with suppress(OSError, NotImplementedError):
        backup.chmod(0o600)
    with suppress(OSError):
        backup.unlink()


def _write_backup(target: Path) -> Path:
    """Copy ``target`` to a fresh ``.bak-*`` file without following symlinks.

    The source is opened with ``O_NOFOLLOW`` and must be a regular file; bytes
    are streamed in chunks so a large config is never fully buffered.
    """
    # ``O_NOFOLLOW`` does not exist on Windows, so check the entry explicitly
    # to keep the no-follow guarantee on every platform.
    if target.is_symlink():
        raise OSError(errno.ELOOP, "source is a symlink", str(target))
    source = os.open(target, os.O_RDONLY | _NOFOLLOW)
    try:
        info = os.fstat(source)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "source is not a regular file", str(target))
        mode = (info.st_mode & 0o777) or 0o600
        for _ in range(_BACKUP_ATTEMPTS):
            backup = _backup_path(target)
            try:
                # O_EXCL refuses to reuse an existing entry; O_NOFOLLOW refuses
                # a symlink that appeared between the name scan and this open.
                descriptor = os.open(backup, _EXCLUSIVE_CREATE, mode)
            except OSError as exc:
                if exc.errno in {errno.EEXIST, errno.ELOOP}:
                    continue
                raise
            sink = None
            try:
                src = os.fdopen(source, "rb", closefd=False)
                try:
                    sink = os.fdopen(descriptor, "wb")
                    with sink:
                        shutil.copyfileobj(src, sink, _COPY_CHUNK)
                        sink.flush()
                        os.fsync(sink.fileno())
                finally:
                    src.close()
            except BaseException:
                if sink is None:
                    # ``os.fdopen`` failed before taking ownership of the fd.
                    with suppress(OSError):
                        os.close(descriptor)
                _discard_backup(backup)
                raise
            with suppress(OSError, NotImplementedError):
                os.utime(backup, ns=(info.st_atime_ns, info.st_mtime_ns), follow_symlinks=False)
            return backup
        raise OSError(errno.EEXIST, "no free backup name", str(target))
    finally:
        os.close(source)


def _refuse_unsafe_target(target: Path) -> None:
    """Refuse to write through a symlink/junction or over a non-regular file.

    ``is_link_like`` uses ``lstat`` and reparse tags, so it also catches broken
    links that ``exists``/``is_file`` report as absent. Writing would otherwise
    follow the link and clobber a file outside the project.
    """
    if is_link_like(target):
        raise OpenCodeError(
            f"{target} is a symlink or junction; refusing to write through it.",
            "Move it away (or replace it with a regular file), then retry --force.",
        )
    if os.path.lexists(target) and not target.is_file():
        raise OpenCodeError(
            f"{target} exists but is not a regular file; refusing to overwrite it.",
            "Move it away (or remove it), then retry --force.",
        )


def _config_gateway_url(cwd: Path | None = None) -> str | None:
    try:
        settings = load_settings(cwd) if cwd is not None else _load_settings()
        return normalise_base_url(gateway_base(settings))
    except (OpenCodeError, ValueError):
        return None


def _apply_desktop_model_preference(payload: bytes, root: Path) -> bytes:
    # A preference from the desktop must not change an unrelated project's config.
    if not paths.is_portable() or root.resolve() != paths.app_home().resolve():
        return payload
    provider_id = preferred_provider_id()
    if not provider_id:
        return payload
    try:
        settings = load_settings(root)
        registry = load_proxy_config(
            root / settings.providers_file,
            env=load_env_values(root / ".env"),
            auth_store=root / settings.auth_store_path,
        )
        provider = registry.provider_map.get(provider_id)
        if provider is None:
            return payload
        route = preferred_route(provider, provider.models)
        if route is None:
            return payload
        config = _parse_jsonc(payload.decode("utf-8-sig"))
        if not isinstance(config, dict) or not select_opencode_default(config, provider, route):
            return payload
    except (ConfigurationError, OpenCodeError, OSError, ValueError):
        return payload
    return (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def ensure_config(
    *,
    force: bool,
    cwd: Path | None = None,
    gateway_base_url: str | None = None,
) -> list[str]:
    """Create the project config from the example; never overwrite silently."""
    root = _workspace(cwd)
    target = root / CONFIG_NAME
    if target.exists() and not force:
        return []
    _refuse_unsafe_target(target)

    example = _example_path()
    if example is None:
        raise OpenCodeError(
            f"cannot find {EXAMPLE_RELATIVE.as_posix()} to create {CONFIG_NAME}.",
            "Run the launcher from a FreeProxyAPI checkout, or create "
            f"{CONFIG_NAME} manually (see docs/opencode.md).",
        )

    notes: list[str] = []
    backup: Path | None = None
    try:
        payload = example.read_bytes()
        resolved_gateway = gateway_base_url or _config_gateway_url(cwd)
        if resolved_gateway:
            payload = _rewrite_example_payload(payload, resolved_gateway)
        payload = _apply_desktop_model_preference(payload, root)
        if target.exists():
            backup = _write_backup(target)
            notes.append(f"Backed up {target} -> {backup}")
        # Same-directory temp file + os.replace: the writer never follows a
        # symlink at ``target`` and a failed write leaves no partial file.
        atomic_write_bytes(target, payload)
    except OSError as exc:
        if backup is not None:
            # The target is untouched, so this run's backup is redundant; a
            # failed write must not accumulate one ``.bak-*`` per attempt.
            _discard_backup(backup)
        raise OpenCodeError(
            f"cannot write {target} ({exc.strerror or type(exc).__name__}).",
            "Check the directory permissions, or copy examples/opencode.jsonc manually.",
        ) from None
    notes.append(f"Copied {example} -> {target}")
    return notes


def ensure_plugin(*, cwd: Path | None = None) -> list[str]:
    """Install the managed sticky-chat plugin, wrapping OSError for the CLI."""
    try:
        return _ensure_plugin(cwd=_workspace(cwd))
    except OSError as exc:
        raise OpenCodeError(
            "cannot install the OpenCode sticky-chat plugin "
            f"({exc.strerror or type(exc).__name__}).",
            "Check the project .opencode directory permissions or remove the "
            "conflicting entry, then retry.",
        ) from None


def build_command(
    binary: str | None = None,
    *,
    model: str | None,
    standalone: bool,
    passthrough: Sequence[str] = (),
) -> list[str]:
    if binary is None:
        resolution = resolve_binary()
        binary = resolution.path
        if binary is None:
            raise OpenCodeError(
                "the `opencode` binary was not found (manual path, managed install or PATH).",
                INSTALL_HINT,
            )
    command = [binary]
    if standalone:
        command.append("--standalone")
    if model:
        command.extend(["--model", model])
    command.extend(passthrough)
    return command


def _split_passthrough(argv: Sequence[str]) -> tuple[list[str], list[str]]:
    args = list(argv)
    if "--" in args:
        index = args.index("--")
        return args[:index], args[index + 1 :]
    return args, []


@dataclass(frozen=True)
class LaunchPlan:
    """Everything needed to start OpenCode without leaking the client key."""

    command: list[str]
    env: dict[str, str]
    base_url: str
    is_client_key: bool
    warning: str | None = None


def prepare(
    *,
    base_url: str | None = None,
    model: str | None = None,
    standalone: bool = True,
    passthrough: Sequence[str] = (),
    force_config: bool = False,
    dry_run: bool = False,
    cwd: Path | None = None,
    allow_insecure_http: bool = False,
    on_warning: Callable[[str], None] | None = None,
    desktop_loopback: bool = False,
) -> tuple[LaunchPlan, list[str]]:
    """Validate settings/gateway/binary and return a launch plan plus notes.

    Raises :class:`OpenCodeError` for any user-facing problem. The plan keeps the
    key inside its ``env`` mapping; callers must never print it. With
    ``dry_run`` neither the config nor the sticky-chat plugin is created,
    replaced or backed up. OpenCode config ``baseURL`` values that receive the
    key are checked together with ``base_url`` before the gateway probe, binary
    lookup or config/plugin write; *on_warning* receives each unique warning
    immediately after that gate.
    """
    root = _workspace(cwd)
    settings = load_settings(cwd) if cwd is not None else _load_settings()
    try:
        if base_url:
            try:
                resolved = normalise_base_url(base_url)
            except ValueError:
                resolved = base_url
        else:
            resolved = normalise_base_url(gateway_base(settings))
    except ValueError as exc:
        # urlsplit raises ValueError for a malformed bracketed host. Settings
        # rejects most of these first; this keeps direct prepare() callers and
        # any future bind-host form from printing a traceback.
        raise OpenCodeError(f"invalid gateway URL: {exc}") from None
    api_key, is_client_key = _client_key(settings)
    try:
        config_urls = _opencode_config_base_urls(
            root,
            force_config=force_config,
            dry_run=dry_run,
            gateway_base_url=resolved,
        )
    except TypeError:
        config_urls = _opencode_config_base_urls(
            root,
            force_config=force_config,
            dry_run=dry_run,
        )
    desktop_loopback = desktop_loopback or os.environ.get("FREEPROXY_DESKTOP") == "1"
    if desktop_loopback:
        try:
            address = ipaddress.ip_address(urlsplit(resolved).hostname or "")
            if not address.is_loopback:
                raise ValueError
        except ValueError:
            raise OpenCodeError("Desktop requires a numeric loopback gateway URL.") from None
    resolved_origin = _url_origin(resolved)
    if resolved_origin is None:
        raise OpenCodeError("invalid gateway URL: malformed base URL") from None
    # Gate before the gateway probe, binary lookup and config write: never send
    # the client key over plaintext HTTP to a non-loopback host without opt-in,
    # and never export it to a provider config whose origin differs from the
    # resolved local gateway origin. OpenCode sends FREEPROXY_API_KEY to
    # baseURLs in local, global and system configs too.
    warnings: list[str] = []
    for url in (resolved, *config_urls):
        if url != resolved:
            origin = _url_origin(url)
            if origin is None:
                try:
                    check_http_key_safety(
                        url,
                        has_secret=is_client_key,
                        allow_insecure_http=allow_insecure_http,
                    )
                except InsecureHTTPError as exc:
                    raise OpenCodeError(str(exc), code="insecure_http") from None
                raise OpenCodeError(
                    "refusing to export FREEPROXY_API_KEY: an OpenCode provider "
                    "config baseURL is malformed.",
                    "Point every provider that uses FREEPROXY_API_KEY at the local gateway URL.",
                    code="opencode_config_origin",
                ) from None
            if origin != resolved_origin:
                raise OpenCodeError(
                    "refusing to export FREEPROXY_API_KEY: an OpenCode provider "
                    "config baseURL does not match the local gateway origin.",
                    "Point every provider that uses FREEPROXY_API_KEY at the local "
                    "gateway URL, or remove the key reference.",
                    code="opencode_config_origin",
                ) from None
        try:
            item = check_http_key_safety(
                url,
                has_secret=is_client_key,
                allow_insecure_http=allow_insecure_http,
            )
        except InsecureHTTPError as exc:
            message = str(exc)
            # A malformed URL is never overridable, so do not suggest the flag there.
            hint = (
                None
                if "malformed base URL" in message
                else (
                    "Use an https:// gateway URL or pass --allow-insecure-http to explicitly "
                    "allow sending the client key over plaintext HTTP."
                )
            )
            raise OpenCodeError(message, hint, code="insecure_http") from None
        if item is not None and item not in warnings:
            warnings.append(item)
    warning = "\n".join(warnings) if warnings else None
    if on_warning is not None:
        for item in warnings:
            on_warning(item)

    problem = _gateway_problem(resolved, None if desktop_loopback else api_key)
    if problem is not None:
        raise OpenCodeError(*problem)

    resolution = resolve_binary()
    if resolution.warning and on_warning is not None:
        on_warning(resolution.warning)
    binary = resolution.path
    if binary is None:
        raise OpenCodeError(
            "the `opencode` binary was not found (manual path, managed install or PATH).",
            INSTALL_HINT,
        )

    if dry_run:
        notes: list[str] = []
    else:
        notes = ensure_config(
            force=force_config,
            cwd=root,
            gateway_base_url=resolved,
        )
        notes.extend(ensure_plugin(cwd=root))
    command = build_command(binary, model=model, standalone=standalone, passthrough=passthrough)
    env = {
        name: value
        for name, value in os.environ.items()
        if name.upper() in _OPENCODE_CHILD_ENV_NAMES
    }
    env[KEY_ENV_NAME] = api_key
    return LaunchPlan(
        command=command,
        env=env,
        base_url=resolved,
        is_client_key=is_client_key,
        warning=warning,
    ), notes


def _can_launch_tui() -> bool:
    """True only when both stdin and stdout are real terminals."""
    return can_launch_tui()


def _exec_launcher(command: Sequence[str], env: Mapping[str, str]) -> int:
    """Replace this process on POSIX or run and return the child code on Windows."""
    if os.name == "nt":
        return subprocess.run(list(command), env=dict(env), check=False).returncode
    os.execvpe(command[0], list(command), dict(env))
    return 0


def _print_error(error: OpenCodeError) -> None:
    print(f"freeproxy-opencode: error: {error.message}", file=sys.stderr)
    if error.hint:
        print(f"  hint: {error.hint}", file=sys.stderr)


def _print_warning(message: str) -> None:
    print(message, file=sys.stderr)


def _render_dry_run(command: Sequence[str], base_url: str) -> str:
    rendered = " ".join(shlex.quote(part) for part in command)
    return (
        "FreeProxyAPI OpenCode launcher (dry run)\n"
        f"  base URL: {base_url}\n"
        f"  env: {KEY_ENV_NAME}=<set>\n"
        f"  command: {rendered}"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="freeproxy-opencode",
        description="Launch OpenCode against a running FreeProxyAPI gateway.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the command and environment key name without starting OpenCode "
        "or writing files",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=f"recopy {EXAMPLE_RELATIVE.as_posix()} and back up an existing {CONFIG_NAME} "
        "(ignored with --dry-run)",
    )
    parser.add_argument(
        "--base-url",
        type=_base_url_argument,
        help="gateway base URL (default: FP_HOST/FP_PORT from settings)",
    )
    parser.add_argument("--model", help="model to pass to OpenCode (--model VALUE)")
    parser.add_argument(
        "--no-standalone",
        action="store_true",
        help="do not pass --standalone to OpenCode",
    )
    parser.add_argument(
        "--allow-insecure-http",
        action="store_true",
        help="allow sending the client API key over plaintext HTTP to a non-loopback host",
    )
    parser.add_argument("--desktop-loopback", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--allow-non-tty",
        action="store_true",
        help="allow launching OpenCode without an interactive terminal (GUI mode)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    make_output_robust()
    args_list = list(sys.argv[1:] if argv is None else argv)
    own_args, passthrough = _split_passthrough(args_list)
    args = build_parser().parse_args(own_args)

    if not args.dry_run and not args.allow_non_tty and not _can_launch_tui():
        _print_error(
            OpenCodeError(
                "the OpenCode TUI needs an interactive terminal "
                "(stdin and stdout must both be TTYs).",
                "Run `freeproxy-opencode` from a real terminal, use `--allow-non-tty` "
                "for a GUI launcher, or use `--dry-run` to print the launch command "
                "without starting OpenCode.",
            )
        )
        return 1

    try:
        plan, notes = prepare(
            base_url=args.base_url,
            model=args.model,
            standalone=not args.no_standalone,
            passthrough=passthrough,
            force_config=args.force,
            dry_run=args.dry_run,
            allow_insecure_http=args.allow_insecure_http,
            on_warning=_print_warning,
            desktop_loopback=args.desktop_loopback,
        )
        for note in notes:
            print(note)

        if args.dry_run:
            print(_render_dry_run(plan.command, plan.base_url))
            if not plan.is_client_key:
                print("  note: anonymous mode, using a placeholder client key")
            return 0

        try:
            return _exec_launcher(plan.command, plan.env)
        except OSError as exc:
            raise OpenCodeError(
                f"cannot start {plan.command[0]} ({exc.strerror or type(exc).__name__}).",
                INSTALL_HINT,
            ) from None
    except OpenCodeError as error:
        _print_error(error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
