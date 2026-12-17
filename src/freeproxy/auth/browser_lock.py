"""Detection and cleanup of Chromium profile singleton locks.

Chrome/Chromium stores the profile owner as a ``SingletonLock`` symlink whose
target is ``<hostname>-<pid>`` (for example ``MacBook-Air-2.local-82305``).
Playwright's persistent context uses the same lock. When the owner is still a
live gateway/Playwright/browser process we refuse to start a second browser on
the profile and explain how to free it. If the owner died or the PID was
reused by an unrelated process, only the stale lock files are removed.
"""

from __future__ import annotations

import errno
import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

LOCK_FILE_NAMES: tuple[str, ...] = ("SingletonLock", "SingletonSocket", "SingletonCookie")
MAX_PID = 2**31 - 1

LockOwnerKind = Literal["gateway", "browser", "unknown"]

_LOCK_ERROR_MARKERS: tuple[str, ...] = (
    "processsingleton",
    "process singleton",
    "singletonlock",
    "profile is already in use",
)
_BROWSER_MARKERS: tuple[str, ...] = (
    "chrome",
    "chromium",
    "msedge",
    "microsoft edge",
)
_GATEWAY_COMMAND_RE = re.compile(
    r"(?:^|\s)python(?:[0-9]+(?:\.[0-9]+)*)?\s+-m\s+freeproxy(?:\.__main__)?(?:\s|$)"
    r"|(?:^|[/\\\s])freeproxy(?:\.exe)?(?:\s|$)"
    r"|(?<!\S)freeproxy\.main:app(?:\s|$)"
    r"|\brun-driver\b"
)


@dataclass(frozen=True)
class ProfileLockOwner:
    """Live process that currently owns a browser profile."""

    pid: int
    kind: LockOwnerKind


def parse_lock_pid(target: str) -> int | None:
    """Extract the PID from a Chromium singleton-lock symlink target.

    The target is either ``<hostname>-<pid>`` or a bare PID. Anything else
    returns ``None`` instead of raising, so an unexpected target is treated as
    an unknown lock rather than blocking login.
    """
    value = target.strip()
    if not value or value.startswith("-"):
        return None
    segment = value.rsplit("-", 1)[-1] if "-" in value else value
    if not segment or not segment.isascii() or not segment.isdigit():
        return None
    try:
        pid = int(segment)
    except ValueError:
        return None
    if pid <= 0:
        return None
    return pid


def read_lock_pid(profile_dir: Path) -> int | None:
    """Return the PID from ``SingletonLock`` if it is a parseable symlink."""
    lock_path = profile_dir / "SingletonLock"
    try:
        if not os.path.islink(lock_path):
            return None
        target = os.readlink(lock_path)
    except OSError:
        return None
    if isinstance(target, bytes):
        target = target.decode("utf-8", "replace")
    return parse_lock_pid(target)


def is_pid_alive(pid: int) -> bool:
    """Check whether *pid* exists without sending a real signal."""
    if pid <= 0 or pid > MAX_PID:
        return False
    if os.name == "nt":
        # Windows locks are not hostname-pid symlinks, and os.kill(pid, 0)
        # would terminate the process there, so never probe on Windows.
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OverflowError:
        return False
    except OSError as exc:
        return exc.errno != errno.ESRCH
    return True


def process_state(pid: int) -> str | None:
    """Return the single-letter process state without failing on races."""
    if pid <= 0 or pid > MAX_PID:
        return None
    if sys.platform.startswith("linux"):
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw = ""
        if raw:
            close = raw.rfind(")")
            if close != -1:
                state = raw[close + 1 :].lstrip()[:1]
                if state:
                    return state
    if os.name == "nt":
        return None
    try:
        completed = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    state = completed.stdout.strip()
    return state or None


def is_zombie(pid: int) -> bool:
    state = process_state(pid)
    if not state:
        return False
    return state[0].upper() in {"Z", "X"}


def process_command(pid: int) -> str | None:
    """Return a process command line without shell expansion or env dumping."""
    if pid <= 0:
        return None
    if sys.platform.startswith("linux"):
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            raw = b""
        if raw:
            parts = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
            command = " ".join(parts).strip()
            if command:
                return command
    if os.name == "nt":
        return None
    try:
        completed = subprocess.run(
            ["ps", "-ww", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    command = completed.stdout.strip()
    return command or None


def classify_process(command: str | None) -> LockOwnerKind | None:
    """Classify a live lock owner by its command line.

    Returns ``None`` when the PID was reused by an unrelated process, meaning
    the lock is stale. Browser markers are checked before generic gateway
    substrings because browser command lines can include project profile paths
    (``freeProxyOpenAiCompatibility``) or ``ms-playwright`` paths.
    """
    if command is None:
        return "unknown"
    lowered = command.lower()
    if _GATEWAY_COMMAND_RE.search(lowered):
        return "gateway"
    if any(marker in lowered for marker in _BROWSER_MARKERS):
        return "browser"
    if "freeproxy" in lowered or "playwright" in lowered or "run-driver" in lowered:
        return "gateway"
    return None


def _inspect_pid(pid: int) -> ProfileLockOwner | None:
    if not is_pid_alive(pid):
        return None
    if is_zombie(pid):
        return None
    command = process_command(pid)
    if command is None:
        return ProfileLockOwner(pid=pid, kind="unknown")
    kind = classify_process(command)
    if kind is None:
        return None
    return ProfileLockOwner(pid=pid, kind=kind)


def remove_stale_lock_files(profile_dir: Path) -> None:
    """Best-effort removal of Chromium lock entries without following links."""
    for name in LOCK_FILE_NAMES:
        path = profile_dir / name
        try:
            metadata = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISDIR(metadata.st_mode):
            continue
        try:
            os.unlink(path)
        except OSError:
            continue


def check_profile_lock(profile_dir: Path) -> ProfileLockOwner | None:
    """Return the live profile owner, cleaning stale locks on the way.

    ``None`` means the profile is free to use (no lock, malformed/unreadable
    lock, or a stale lock that was removed).
    """
    pid = read_lock_pid(profile_dir)
    if pid is None:
        return None
    owner = _inspect_pid(pid)
    if owner is not None:
        return owner
    # Do not delete a lock that changed between the inspection and cleanup:
    # another browser may have just acquired the profile.
    current_pid = read_lock_pid(profile_dir)
    if current_pid != pid:
        return _inspect_pid(current_pid) if current_pid is not None else None
    remove_stale_lock_files(profile_dir)
    return None


def current_lock_owner(profile_dir: Path) -> ProfileLockOwner | None:
    """Return the live profile owner without modifying lock files."""
    pid = read_lock_pid(profile_dir)
    if pid is None:
        return None
    return _inspect_pid(pid)


def is_profile_lock_error(error: BaseException | str) -> bool:
    """Return True when an exception/message reports a busy browser profile."""
    text = (error if isinstance(error, str) else str(error)).lower()
    return any(marker in text for marker in _LOCK_ERROR_MARKERS)


def profile_lock_message(
    provider_name: str,
    provider_id: str,
    owner: ProfileLockOwner | None,
) -> str:
    """Build a user-facing error that never leaks raw Playwright call logs."""
    login = f"uv run freeproxy-auth login {provider_id}"
    if owner is None:
        return (
            f"{provider_name}: профиль браузера уже используется другим процессом "
            "(Chrome/Chromium или gateway). Закройте окно Chrome/Chromium или "
            f"остановите gateway (`uv run freeproxy-down`), затем повторите `{login}`."
        )
    if owner.kind == "gateway":
        return (
            f"{provider_name}: профиль браузера уже используется процессом PID {owner.pid} "
            "(запущенный gateway/Playwright). Остановите gateway командой "
            f"`uv run freeproxy-down`, затем повторите `{login}` и после входа снова "
            "запустите `uv run freeproxy-up`. Если открыта verification-сессия, "
            "`uv run freeproxy-verify` сам освободит профиль."
        )
    if owner.kind == "browser":
        return (
            f"{provider_name}: профиль браузера уже используется процессом PID {owner.pid} "
            "(Chrome/Chromium). Закройте окно Chrome/Chromium с этим профилем и повторите "
            f"`{login}`."
        )
    return (
        f"{provider_name}: профиль браузера уже используется процессом PID {owner.pid}. "
        "Остановите процесс, который использует профиль, и повторите "
        f"`{login}`."
    )
