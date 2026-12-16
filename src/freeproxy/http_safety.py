"""Plaintext-HTTP safety checks for commands that send an API key.

Keys must never travel over plaintext HTTP to a non-loopback host without an
explicit opt-in. Loopback hosts (``127.0.0.1``, ``::1``, ``localhost``) stay
usable for local gateways but emit a warning when a key would be sent.
Non-loopback ``http://`` requires ``--allow-insecure-http`` and also warns.

Failure contract: every CLI converts :class:`InsecureHTTPError` into an
argparse usage error (``parser.error``), so all four commands exit with code 2
and send no request. ``JsonErrorArgumentParser`` commands (``--json``) print a
JSON error object on stdout and nothing on stderr. Warnings are written to
stderr only and never contain the key value.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from .config import is_loopback_host


class InsecureHTTPError(ValueError):
    """A secret would be sent over plaintext HTTP to a non-loopback host."""


def _scheme_and_host(base_url: str) -> tuple[str, str]:
    try:
        parts = urlsplit(base_url.strip())
        host = parts.hostname or ""
    except ValueError:
        # A malformed host (e.g. an unbracketed host:port from FP_HOST) is
        # rejected later by httpx with its own clear error; no request can be
        # sent, so there is no key to protect here.
        return "", ""
    return parts.scheme.lower(), host.strip().lower()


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
    Raises :class:`InsecureHTTPError` for a non-loopback ``http://`` target
    when *has_secret* is true and *allow_insecure_http* is false. The secret
    value itself is never accepted or echoed here.
    """
    scheme, host = _scheme_and_host(base_url)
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
