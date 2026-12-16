from __future__ import annotations

import os
import re
import socket

DEFAULT_PORT = 8080
_DIGITS = re.compile(r"[0-9]+")
_WILDCARD_HOSTS = {"0.0.0.0", "::", "*"}


def parse_port(value: str | None, *, default: int = DEFAULT_PORT) -> int:
    """Parse an environment port, rejecting 0/out-of-range values.

    A blank value means the default; an explicit invalid value must never
    silently fall back, otherwise the launcher and health probe disagree.
    Only canonical decimal digits are accepted: ``int()`` would otherwise
    allow signs and underscores (``+1``, ``1_000``).
    """
    text = "" if value is None else str(value).strip()
    if not text:
        return default
    if not _DIGITS.fullmatch(text):
        raise ValueError("FP_PORT must be an integer between 1 and 65535")
    digits = text.lstrip("0")
    # Avoid int()'s digit-limit error on absurdly long (but digit-only) input.
    if not digits:
        port = 0
    elif len(digits) > 5:
        raise ValueError("FP_PORT must be an integer between 1 and 65535")
    else:
        port = int(digits, 10)
    if not 1 <= port <= 65535:
        raise ValueError("FP_PORT must be an integer between 1 and 65535")
    return port


def _windows_listener_active(host: str, port: int, family: int) -> bool | None:
    """Check for a live Windows listener after an exclusive-bind collision.

    Windows may keep a recently closed socket unavailable during TIME_WAIT.
    A connect probe distinguishes that state from an actively listening socket.
    """
    probe_host = host or ("::1" if family == socket.AF_INET6 else "127.0.0.1")
    try:
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.25)
            result = probe.connect_ex((probe_host, port))
            if result == 0:
                return True
            if result == 10061:  # WSAECONNREFUSED: no active listener
                return False
            return None
    except (OSError, OverflowError, TypeError, ValueError, UnicodeError):
        return None


def port_is_free(host: str, port: int) -> bool:
    """Return True when *host*:*port* can be bound locally."""
    raw_host = host.strip().strip("[]")
    family = socket.AF_INET6 if ":" in raw_host else socket.AF_INET
    if raw_host in _WILDCARD_HOSTS:
        raw_host = ""
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                # On Windows SO_REUSEADDR lets a second bind steal a port that
                # is already listening; SO_EXCLUSIVEADDRUSE is the real probe.
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((raw_host, port))
    except OSError as exc:
        if os.name == "nt" and (getattr(exc, "winerror", None) == 10048 or exc.errno == 10048):
            # Only a definitive connection-refused result proves a TIME_WAIT
            # collision without a listening service. Unknown results fail closed.
            return _windows_listener_active(raw_host, port, family) is False
        return False
    except (OverflowError, TypeError, ValueError, UnicodeError):
        return False
    return True
