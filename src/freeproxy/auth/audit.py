"""Append-only audit log for destructive and export/import auth actions.

The log is a JSON Lines file under ``secrets/``. It records paths, provider
names and outcomes only: never tokens, cookies, passphrases or file contents.
A failure to write the log is reported on stderr but never interrupts the
operation that produced the audit record.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from .fslinks import chmod_no_follow, is_link_like
from .paths import is_secrets_root


def utc_timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def relative_display(path: Path | str, root: Path) -> str:
    """Show *path* relative to *root* (or the cwd) without leaking contents."""
    candidate = Path(path)
    for base in (root, Path.cwd()):
        try:
            return candidate.resolve().relative_to(base.resolve()).as_posix()
        except (OSError, ValueError):
            continue
    return str(candidate)


def _first_link_like(path: Path) -> Path | None:
    """Return the log file or its immediate parent when either is a link.

    Higher ancestors do not block logging: a project under a symlinked ``/tmp``
    or a redirected Windows profile is an ordinary working directory, and
    refusing there would silence the audit log without any security gain.
    """
    for candidate in (path, path.parent):
        if is_link_like(candidate):
            return candidate
    return None


def append_audit(
    path: Path,
    *,
    action: str,
    providers: Iterable[str],
    dry_run: bool,
    outcome: str,
    affected_paths: Iterable[Path | str] = (),
    root: Path | None = None,
) -> bool:
    """Append one JSON line. Returns ``False`` when the log could not be written."""
    try:
        linked = _first_link_like(path)
        if linked is not None:
            print(
                f"WARNING: refusing to write audit log through a symlink or junction: {linked}",
                file=sys.stderr,
            )
            return False
        base = root if root is not None else path.parent
        record = {
            "timestamp": utc_timestamp(),
            "action": action,
            "providers": sorted(set(providers)),
            "dry_run": bool(dry_run),
            "outcome": outcome,
            "paths": sorted({relative_display(item, base) for item in affected_paths}),
        }
        line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        parent_existed = path.parent.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        if not parent_existed or is_secrets_root(path.parent):
            chmod_no_follow(path.parent, 0o700)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        try:
            with os.fdopen(fd, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            with suppress(OSError):
                os.close(fd)
            raise
        chmod_no_follow(path, 0o600)
    except (OSError, RuntimeError, UnicodeError, TypeError, ValueError) as exc:
        reason = getattr(exc, "strerror", None) or exc.__class__.__name__
        print(f"WARNING: cannot write audit log {path}: {reason}", file=sys.stderr)
        return False
    return True
