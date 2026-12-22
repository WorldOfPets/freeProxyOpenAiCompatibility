"""Small, dependency-free helpers for redacting secrets and paths.

The UI and the in-memory log ring buffer must never expose client keys,
upstream tokens, cookies, absolute paths or request bodies.  These helpers are
deliberately conservative: they run on every log message and on every value
returned by ``/ui/api/*`` that could carry an operator-controlled path.
"""

from __future__ import annotations

import re
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

# ``Authorization: Bearer ...`` and ``Cookie: ...`` style headers first so the
# value is removed as a whole, then key/value pairs, then bare tokens.
_HEADER_RE = re.compile(
    r"(?i)\b(authorization|cookie|set-cookie|x-api-key|x-admin-key)\b\s*:\s*[^\r\n]+"
)
# Key names may be quoted (JSON) and values may be quoted or short. The key is
# kept for readability, the value is always replaced.
_KEY_VALUE_RE = re.compile(
    r"(?i)(?P<key_quote>[\"']?)(?P<key>"
    r"cookie|set-cookie|access[_-]?token|refresh[_-]?token|id[_-]?token|"
    r"client[_-]?key|authorization|token|api[\s_-]?key|access[\s_-]?key|secret|"
    r"client[\s_-]?secret|password|passwd|admin[\s_-]?key|key"
    r")\b(?P=key_quote)\s*(?P<sep>[=:])\s*"
    r"(?:"
    r"(?P<value_quote>[\"'])(?P<quoted_value>.*?)(?:(?P=value_quote)|$)"
    r"|"
    r"(?!\[redacted\])(?:bearer\s+)?(?P<value>[^\s,;&\"'}\]]+)"
    r")"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{4,}")
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")
_SECRET_TOKEN_RE = re.compile(r"\b[A-Za-z0-9_-]{32,}\b")
# Absolute filesystem paths in logs/UI text. API routes and URLs are left
# alone: a preceding slash/word blocks a match, so ``/v1/...``, ``/ui/...``
# and ``https://host/Users/...`` stay readable.
_ABS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_/])"
    r"(?:"
    r"/(?:Applications|workspace|Library|Network|System|Volumes|private|media|"
    r"Users|home|root|etc|srv|mnt|usr|opt|tmp|var|bin|lib|run|proc|dev|boot|"
    r"snap|app|data)"
    r"(?=/|$|\s|[\"'])"
    r"(?:(?!\s+[A-Za-z_][A-Za-z0-9_]*=)[^\"'<>])*"
    r"|[A-Za-z]:\\(?:(?!\s+[A-Za-z_][A-Za-z0-9_]*=)[^\"'<>])*"
    r"|\\\\[A-Za-z0-9._-]+\\"
    r"(?:(?!\s+[A-Za-z_][A-Za-z0-9_]*=)[^\"'<>])*"
    r")"
)


def redact_text(
    value: object,
    *,
    limit: int = 4000,
    redact_bare_tokens: bool = True,
    redact_paths: bool = True,
) -> str:
    """Return *value* as text with credentials and long tokens removed.

    ``redact_bare_tokens=False`` keeps labelled secrets protected (headers,
    ``token=``, ``Bearer``, ``sk-``) but preserves structured identifiers such
    as a 32-character ``request_id`` or ``verification_id``.
    ``redact_paths=False`` keeps absolute local paths for a caller that vetted
    a specific path field.
    """
    if value is None:
        return ""
    text = str(value)
    text = _HEADER_RE.sub(_header_replacement, text)
    text = _KEY_VALUE_RE.sub(_key_value_replacement, text)
    text = _BEARER_RE.sub("Bearer [redacted]", text)
    text = _SK_RE.sub("sk-[redacted]", text)
    if redact_paths:
        text = _ABS_PATH_RE.sub("[path]", text)
    # A bare high-entropy token (an upstream cookie value, for example) is not
    # labelled, but it is still a credential. Keep short IDs (request IDs,
    # session IDs) readable.
    if redact_bare_tokens:
        text = _SECRET_TOKEN_RE.sub("[redacted]", text)
    return text[:limit]


def _header_replacement(match: re.Match[str]) -> str:
    return f"{match.group(1)}: [redacted]"


def _key_value_replacement(match: re.Match[str]) -> str:
    quote = match.group("key_quote")
    return f"{quote}{match.group('key')}{quote}{match.group('sep')}[redacted]"


def safe_url(value: object) -> str:
    """Return an absolute URL without userinfo, or an empty string."""
    if value is None:
        return ""
    try:
        parts = urlsplit(str(value).strip())
    except ValueError:
        return ""
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return ""
    host = parts.hostname or ""
    if not host:
        return ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def safe_path(value: str | Path) -> str:
    """Describe a filesystem path without exposing an absolute prefix.

    Paths under the current working directory are relative, paths under the
    user's home directory use ``~/`` and anything else is reduced to its
    basename.
    """
    try:
        raw = Path(value).expanduser()
    except (TypeError, ValueError):
        return ""
    try:
        resolved = raw.resolve()
    except (OSError, RuntimeError):
        resolved = raw
    candidates: list[tuple[Path, str]] = []
    with suppress(OSError, RuntimeError):
        candidates.append((Path.cwd().resolve(), ""))
    with suppress(OSError, RuntimeError):
        candidates.append((Path.home().resolve(), "~/"))
    for root, prefix in candidates:
        try:
            relative = resolved.relative_to(root)
        except ValueError:
            continue
        text = f"{prefix}{relative.as_posix()}"
        return text or "."
    return raw.name or resolved.name or ""


__all__ = ["redact_text", "safe_path", "safe_url"]
