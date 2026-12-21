"""Plaintext-HTTP safety checks for commands that send an API key.

Keys must never travel over plaintext HTTP to a non-loopback host without an
explicit opt-in. Loopback hosts (``127.0.0.1``, ``::1``, ``localhost``) stay
usable for local gateways but emit a warning when a key would be sent.
Non-loopback ``http://`` requires ``--allow-insecure-http`` and also warns.
Malformed URLs (including userinfo or a backslash in the netloc) fail closed
when a key would be sent and cannot be overridden with ``--allow-insecure-http``.

Failure contract for :func:`check_http_key_safety`:

* ``freeproxy-status``, ``freeproxy-check``, ``freeproxy-verify``,
  ``freeproxy-setup`` and ``freeproxy-models`` report a usage error (exit code
  2) and send nothing. With ``--json``, status/check/verify/models print one
  JSON error object on stdout and nothing on stderr; setup is plain text.
* ``freeproxy-doctor`` converts a refusal into a WARN finding that skips the
  authenticated ``/v1/models`` request; the refusal alone does not change its
  exit status.
* ``freeproxy-up`` converts a refusal into an ``UpError`` (exit code 1) before
  any HTTP request, doctor run, file write, backup or ``--keyless-ui`` admin-key
  clear.
* ``freeproxy-opencode`` checks the resolved gateway URL plus ``baseURL``
  values for OpenCode providers that receive ``FREEPROXY_API_KEY`` in local
  ``opencode.jsonc``, ``.opencode/opencode.json(c)``, ``opencode.json`` and
  global/system OpenCode configs that exist (``$XDG_CONFIG_HOME`` or
  ``~/.config/opencode``, ``/etc/opencode``, macOS Application Support);
  invalid/unreadable, oversized (>1 MiB) or overly nested JSONC fails closed.
  A refusal becomes an ``OpenCodeError`` (exit code 1) before any gateway probe,
  binary lookup, config write or dry-run.
* ``scripts/smoke.py`` prints ``FAIL`` and exits 1 before any HTTP request.

Warnings are written to stderr only and never contain the key value. Launchers
emit them before gateway probes, binary lookup and config writes.
"""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx

from .config import is_loopback_host


class InsecureHTTPError(ValueError):
    """A secret would be sent over plaintext HTTP to a non-loopback host."""


def httpx_rejects_url(base_url: str) -> bool:
    """Return True when ``httpx.URL`` rejects *base_url* before any request.

    CLIs use this to keep their existing "invalid gateway URL" error path for
    values httpx cannot parse (for example ``FP_HOST=127.0.0.1:8080``). URLs
    httpx accepts, including NFKC-confusable netlocs, still go through
    :func:`check_http_key_safety` and fail closed.
    """
    try:
        httpx.URL(base_url.strip())
    except httpx.InvalidURL:
        return True
    return False


def _parse_url(base_url: str) -> tuple[str, str] | None:
    """Return normalized (scheme, host) or None for a malformed URL.

    ``urlsplit`` rejects NFKC-confusable netlocs (for example a full-width
    colon) and malformed IPv6 brackets; accessing ``port`` validates the port.
    Userinfo (``@``/username/password) and backslashes in the netloc are
    rejected because WHATWG parsers (Node/Bun) can resolve them to a different
    host than Python ``urlsplit``. Missing http(s) scheme or host is also
    malformed for key-safety purposes. The raw URL is never echoed in errors
    because it may contain userinfo.
    """
    try:
        parts = urlsplit(base_url.strip())
        if "@" in parts.netloc or "\\" in parts.netloc:
            return None
        if parts.username is not None or parts.password is not None:
            return None
        host = (parts.hostname or "").strip().lower()
        _ = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not host:
        return None
    return scheme, host


def _scheme_and_host(base_url: str) -> tuple[str, str]:
    parsed = _parse_url(base_url)
    return parsed if parsed is not None else ("", "")


def uses_plaintext_http(base_url: str) -> bool:
    scheme, _ = _scheme_and_host(base_url)
    return scheme == "http"


def check_http_key_safety(
    base_url: str,
    *,
    has_secret: bool,
    allow_insecure_http: bool = False,
) -> str | None:
    """Validate *base_url* before a key is sent or configured.

    Returns a warning for stderr or ``None`` when no warning is needed.
    Raises :class:`InsecureHTTPError` for a malformed URL or a non-loopback
    ``http://`` target when *has_secret* is true and *allow_insecure_http* is
    false (a malformed URL is never overridable by ``allow_insecure_http``).
    The secret value itself is never accepted or echoed here.
    """
    parsed = _parse_url(base_url)
    if parsed is None:
        if has_secret:
            raise InsecureHTTPError(
                "refusing to send an API key to a malformed base URL; fix the URL and use https://"
            )
        return None
    scheme, host = parsed
    if scheme != "http" or not has_secret:
        return None
    if is_loopback_host(host):
        return (
            f"warning: sending an API key over plaintext HTTP to loopback host {host!r}; "
            "use https:// for remote or untrusted networks"
        )
    if allow_insecure_http:
        return (
            "warning: --allow-insecure-http is set; sending an API key over plaintext "
            f"HTTP to non-loopback host {host!r}"
        )
    raise InsecureHTTPError(
        "refusing to send an API key over plaintext HTTP to non-loopback host "
        f"{host!r}; use an https:// base URL or pass --allow-insecure-http to override"
    )
