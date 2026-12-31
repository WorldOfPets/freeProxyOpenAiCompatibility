"""Loopback-only policy for the packaged app, not for server/CLI deployments."""

from __future__ import annotations

import ipaddress
import os
import stat
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

from .. import paths
from ..fslinks import is_link_like
from .envelope import ContractError

# Commands that use or configure a gateway endpoint. Stop and local recovery
# commands must remain available when the profile has become invalid.
GATEWAY_COMMANDS = frozenset(
    {
        "init",
        "start",
        "restart",
        "status",
        "doctor",
        "check",
        "models",
        "verify list",
        "opencode configure",
        "opencode launch",
        "opencode launch-plan",
    }
)


def _refuse() -> ContractError:
    return ContractError(
        "desktop_loopback_required",
        "Desktop requires a loopback gateway address.",
        hint="Set FP_HOST to 127.0.0.1 or ::1 in the app .env and its process environment.",
    )


def _loopback(host: str | None) -> str:
    value = (host or "").strip().lower()
    if value == "localhost":
        return "127.0.0.1"  # Never resolve a name for the actual desktop bind.
    address: ipaddress.IPv4Address | ipaddress.IPv6Address
    try:
        if value.startswith("[") and value.endswith("]"):
            address = ipaddress.IPv6Address(value[1:-1])
        else:
            address = ipaddress.ip_address(value)
    except ValueError:
        raise _refuse() from None
    if not address.is_loopback or "%" in value:
        raise _refuse()
    return str(address)


def _dotenv_hosts(path: Path) -> list[str | None]:
    # Refuse links, unreadable/undecodable files and special objects; only
    # a truly absent .env may take the fresh-install default.
    if is_link_like(path):
        raise _refuse()

    def opener(name: str, flags: int) -> int:
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

    try:
        with open(path, encoding="utf-8", opener=opener) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise _refuse()
            values = dotenv_values(stream=stream)
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError):
        raise _refuse() from None
    return [value for key, value in values.items() if key.upper() == "FP_HOST"]


def checked_host() -> str:
    selected = "127.0.0.1"
    for value in _dotenv_hosts(paths.env_file()):
        selected = _loopback(value)
    for name, value in os.environ.items():
        if name.upper() == "FP_HOST":
            selected = _loopback(value)
    return selected


def check_url(url: str | None) -> None:
    if url is not None:
        try:
            host = urlsplit(url).hostname
            if host == "localhost":
                raise _refuse()  # Never resolve a name for a desktop probe.
            _loopback(host)
        except ValueError:
            raise _refuse() from None
