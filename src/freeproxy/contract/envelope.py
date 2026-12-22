"""JSON envelope, typed errors and secret redaction for ``freeproxy-ctl``.

Every invocation writes exactly one ASCII-safe JSON object to stdout with a
trailing newline. Normal runs keep stderr empty. Error envelopes never include
seeded secret values, labelled credentials or raw log lines.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..cli_io import json_dumps
from ..config import is_placeholder_key
from ..sanitize import redact_text as sanitize_redact_text

SCHEMA_VERSION = 1

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130

_SECRET_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "COOKIE", "PASSPHRASE")
_CONFIG_SECRET_MARKERS = ("key", "token", "secret", "password", "cookie")
_MIN_SECRET_LENGTH = 4
_SHORT_SECRET_LENGTH = 8
_ANONYMOUS_KEY_PLACEHOLDER = "local"  # mirrors opencode.ANONYMOUS_KEY without importing it
_ANONYMOUS_KEY_ENV = "FREEPROXY_API_KEY"
_MAX_REDACT_DEPTH = 64
_DEPTH_WARNING = "response truncated at depth limit"
_SPLIT_RE = re.compile(r"[,\r\n]+")
_ENV_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


class ExecutablePath(str):
    """Marker for a vetted absolute local path kept verbatim by ``render``.

    Only the launch-plan execution fields use this wrapper. Secrets and URL
    userinfo are still redacted; the generic ``[path]`` rewrite is skipped.
    """


@dataclass
class ContractError(Exception):
    """Typed operation/usage failure rendered as the error envelope."""

    code: str
    message: str
    hint: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
    exit_code: int = EXIT_ERROR

    def __init__(
        self,
        code: str,
        message: str,
        *,
        hint: str | None = None,
        details: Mapping[str, Any] | None = None,
        exit_code: int = EXIT_ERROR,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.details = dict(details or {})
        self.exit_code = exit_code


def success(
    command: str,
    data: Mapping[str, Any] | Any,
    warnings: Sequence[str] = (),
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "ok": True,
        "command": command,
        "data": data,
        "warnings": list(warnings),
    }


def error(
    command: str,
    *,
    code: str,
    message: str,
    hint: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "ok": False,
        "command": command,
        "error": {
            "code": code,
            "message": message,
            "hint": hint,
            "details": dict(details or {}),
        },
    }


def _add_secret(found: set[str], value: str, *, anonymous_placeholder: bool = False) -> None:
    text = value.strip()
    if (
        len(text) >= _MIN_SECRET_LENGTH
        and not is_placeholder_key(text)
        and not (anonymous_placeholder and text == _ANONYMOUS_KEY_PLACEHOLDER)
    ):
        found.add(text)


def _split_values(value: object) -> list[str]:
    return [item.strip() for item in _SPLIT_RE.split(str(value)) if item.strip()]


def _env_lookup(values: Mapping[str, str], name: str) -> str | None:
    for key, value in values.items():
        if key.upper() == name.upper():
            stripped = str(value).strip()
            if stripped:
                return stripped
    return None


def _add_url_userinfo(found: set[str], value: object) -> None:
    for item in _split_values(value):
        if "://" not in item or "@" not in item:
            continue
        try:
            parts = urlsplit(item)
        except ValueError:
            continue
        if parts.password:
            _add_secret(found, parts.password)
        if parts.username:
            _add_secret(found, parts.username)


def _collect_config_secrets(found: set[str], data: object, values: Mapping[str, str]) -> None:
    stack: list[object] = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, child in item.items():
                is_secret_key = isinstance(key, str) and any(
                    marker in key.lower() for marker in _CONFIG_SECRET_MARKERS
                )
                if isinstance(child, str):
                    if is_secret_key and child.strip() and "${" not in child:
                        _add_secret(found, child)
                    for match in _ENV_REF_RE.finditer(child):
                        resolved = _env_lookup(values, match.group(1))
                        if resolved:
                            _add_secret(found, resolved)
                        if is_secret_key and match.group(2):
                            _add_secret(found, match.group(2))
                stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, str):
            for match in _ENV_REF_RE.finditer(item):
                resolved = _env_lookup(values, match.group(1))
                if resolved:
                    _add_secret(found, resolved)


def _read_config_secrets(found: set[str], values: Mapping[str, str], cwd: Path) -> None:
    raw_path = _env_lookup(values, "FP_PROVIDERS_FILE") or "config/providers.json"
    providers_file = Path(raw_path)
    if not providers_file.is_absolute():
        providers_file = cwd / providers_file
    candidates = [providers_file]
    local_override = providers_file.with_name("providers.local.json")
    if local_override != providers_file:
        candidates.append(local_override)
    for path in candidates:
        try:
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        _collect_config_secrets(found, data, values)


def secret_values(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Collect current secret-like values from ``.env``, env and providers config.

    Only values are returned, never names or file contents. Lists are split on
    commas/newlines; URL userinfo is extracted from any value (including
    HTTP_PROXY/HTTPS_PROXY); ``${VAR}`` references and literal secret keys in
    ``config/providers.json`` (and ``providers.local.json``) are included.
    """
    values: dict[str, str] = {}
    cwd = Path.cwd()
    try:
        from .. import paths, up

        cwd = paths.working_dir()
        values.update(up.read_dotenv(cwd))
    except Exception:  # pragma: no cover - diagnostics must never fail on redaction
        pass
    values.update(dict(os.environ) if env is None else dict(env))

    found: set[str] = set()
    for name, value in values.items():
        upper = name.upper()
        if any(marker in upper for marker in _SECRET_MARKERS):
            anonymous_source = upper == _ANONYMOUS_KEY_ENV
            for item in _split_values(value):
                _add_secret(found, item, anonymous_placeholder=anonymous_source)
        _add_url_userinfo(found, value)
    _read_config_secrets(found, values, cwd)
    return tuple(sorted(found, key=len, reverse=True))


@lru_cache(maxsize=256)
def _short_secret_pattern(secret: str) -> re.Pattern[str]:
    return re.compile(r"(?<![A-Za-z0-9_])" + re.escape(secret) + r"(?![A-Za-z0-9_])")


def replace_secrets(text: str, secrets: Sequence[str]) -> str:
    payload = text
    for secret in sorted((item for item in secrets if item), key=len, reverse=True):
        if secret not in payload:
            continue
        if len(secret) >= _SHORT_SECRET_LENGTH:
            payload = payload.replace(secret, "<redacted>")
        else:
            payload = _short_secret_pattern(secret).sub("<redacted>", payload)
    return payload


def strip_url_userinfo(text: str) -> str:
    """Remove ``user:pass@`` from URL-like strings in linear time.

    The authority ends at ``/``, ``?``, ``#``, whitespace or markup ``"<>``.
    Apostrophes are valid RFC 3986 userinfo characters and stay inside the
    authority; the userinfo is everything up to the last ``@`` in it, so an
    ``@`` in a query or fragment never changes the URL.
    """
    if "://" not in text or "@" not in text:
        return text
    out: list[str] = []
    pos = 0
    length = len(text)
    while pos < length:
        separator = text.find("://", pos)
        if separator == -1:
            out.append(text[pos:])
            break
        start = separator
        while start > pos and (text[start - 1].isalnum() or text[start - 1] in "+-."):
            start -= 1
        scheme = text[start:separator]
        if not scheme or not scheme[0].isalpha():
            out.append(text[pos : separator + 3])
            pos = separator + 3
            continue
        authority_start = separator + 3
        cursor = authority_start
        last_at = -1
        while cursor < length:
            char = text[cursor]
            if char == "@":
                last_at = cursor
            elif char in '/?#"<>' or char.isspace():
                break
            cursor += 1
        if last_at == -1:
            out.append(text[pos:cursor])
        else:
            out.append(text[pos:authority_start])
            out.append(text[last_at + 1 : cursor])
        pos = cursor
    return "".join(out)


def redact_message(
    text: str,
    secrets: Sequence[str],
    *,
    limit: int = 4000,
    redact_bare_tokens: bool = True,
) -> str:
    """Redact one free-form message with seeded values and generic patterns."""
    if limit <= 0:
        return ""
    raw = strip_url_userinfo(str(text))
    max_secret = max((len(item) for item in secrets), default=0)
    buffer_limit = limit + max_secret + 64
    payload = replace_secrets(raw[:buffer_limit], secrets)
    payload = sanitize_redact_text(
        payload,
        limit=buffer_limit,
        redact_bare_tokens=redact_bare_tokens,
    )
    payload = replace_secrets(payload, secrets)
    return strip_url_userinfo(payload)[:limit]


def _redact_executable_path(text: str, secrets: Sequence[str]) -> str:
    raw = strip_url_userinfo(str(text))
    max_secret = max((len(item) for item in secrets), default=0)
    buffer_limit = max(4096, len(raw) + max_secret + 64)
    payload = replace_secrets(raw, secrets)
    payload = sanitize_redact_text(
        payload,
        limit=buffer_limit,
        redact_bare_tokens=False,
        redact_paths=False,
    )
    payload = replace_secrets(payload, secrets)
    return strip_url_userinfo(payload)


def _redact_tree(
    value: Any,
    secrets: Sequence[str],
    *,
    redact_bare_tokens: bool,
    depth: int,
    max_depth: int,
    seen: set[int],
    truncated: list[bool],
) -> Any:
    if isinstance(value, ExecutablePath):
        return _redact_executable_path(value, secrets)
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return redact_message(value, secrets, redact_bare_tokens=redact_bare_tokens)
    if depth >= max_depth:
        truncated[0] = True
        return None
    if isinstance(value, Mapping):
        ident = id(value)
        if ident in seen:
            truncated[0] = True
            return None
        seen.add(ident)
        try:
            return {
                redact_message(
                    str(key), secrets, limit=1000, redact_bare_tokens=redact_bare_tokens
                ): _redact_tree(
                    item,
                    secrets,
                    redact_bare_tokens=redact_bare_tokens,
                    depth=depth + 1,
                    max_depth=max_depth,
                    seen=seen,
                    truncated=truncated,
                )
                for key, item in value.items()
            }
        finally:
            seen.discard(ident)
    if isinstance(value, (list, tuple)):
        ident = id(value)
        if ident in seen:
            truncated[0] = True
            return None
        seen.add(ident)
        try:
            return [
                _redact_tree(
                    item,
                    secrets,
                    redact_bare_tokens=redact_bare_tokens,
                    depth=depth + 1,
                    max_depth=max_depth,
                    seen=seen,
                    truncated=truncated,
                )
                for item in value
            ]
        finally:
            seen.discard(ident)
    return redact_message(str(value), secrets, redact_bare_tokens=redact_bare_tokens)


def _redact_tree_state(
    value: Any,
    secrets: Sequence[str],
    *,
    redact_bare_tokens: bool,
    max_depth: int,
) -> tuple[Any, bool]:
    truncated = [False]
    result = _redact_tree(
        value,
        secrets,
        redact_bare_tokens=redact_bare_tokens,
        depth=0,
        max_depth=max_depth,
        seen=set(),
        truncated=truncated,
    )
    return result, truncated[0]


def redact_tree(
    value: Any,
    secrets: Sequence[str],
    *,
    redact_bare_tokens: bool = True,
    max_depth: int = _MAX_REDACT_DEPTH,
) -> Any:
    """Sanitize every string in a JSON payload, bounded in depth.

    ``redact_bare_tokens=False`` preserves structured identifiers (session or
    verification IDs) while still removing headers, Bearer/sk tokens, URL
    userinfo and absolute paths. Non-finite floats become ``None``.
    """
    return _redact_tree_state(
        value,
        secrets,
        redact_bare_tokens=redact_bare_tokens,
        max_depth=max_depth,
    )[0]


def render(envelope: Mapping[str, Any], *, secrets: Sequence[str] = ()) -> str:
    """Redact *envelope* and serialize it as one ASCII-safe JSON line."""
    payload = dict(envelope)
    payload["command"] = redact_message(str(payload.get("command", "")), secrets, limit=200)
    if payload.get("ok") is True:
        data, truncated = _redact_tree_state(
            payload.get("data"),
            secrets,
            redact_bare_tokens=False,
            max_depth=_MAX_REDACT_DEPTH,
        )
        payload["data"] = data
        warnings = payload.get("warnings")
        warning_list = list(warnings) if isinstance(warnings, list) else []
        if truncated and _DEPTH_WARNING not in warning_list:
            warning_list.append(_DEPTH_WARNING)
        if isinstance(warnings, list) or warning_list:
            payload["warnings"] = [
                redact_message(str(item), secrets, limit=1000) for item in warning_list
            ]
    else:
        raw_error = payload.get("error")
        if isinstance(raw_error, Mapping):
            details = raw_error.get("details")
            hint = raw_error.get("hint")
            redacted_details, truncated = _redact_tree_state(
                details if details is not None else {},
                secrets,
                redact_bare_tokens=True,
                max_depth=_MAX_REDACT_DEPTH,
            )
            if truncated:
                if isinstance(redacted_details, dict):
                    redacted_details = {**redacted_details, "truncated": True}
                else:
                    redacted_details = {"value": redacted_details, "truncated": True}
            payload["error"] = {
                "code": redact_message(str(raw_error.get("code", "")), secrets, limit=200),
                "message": redact_message(str(raw_error.get("message", "")), secrets),
                "hint": (redact_message(str(hint), secrets) if hint is not None else None),
                "details": redacted_details,
            }
    return json_dumps(payload, separators=(",", ":"), allow_nan=False) + "\n"


__all__ = [
    "EXIT_ERROR",
    "EXIT_INTERRUPTED",
    "EXIT_OK",
    "EXIT_USAGE",
    "SCHEMA_VERSION",
    "ContractError",
    "ExecutablePath",
    "error",
    "redact_message",
    "redact_tree",
    "render",
    "replace_secrets",
    "secret_values",
    "strip_url_userinfo",
    "success",
]
