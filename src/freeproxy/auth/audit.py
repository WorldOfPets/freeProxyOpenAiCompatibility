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
        path.parent.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            path.parent.chmod(0o700)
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
        with suppress(OSError):
            path.chmod(0o600)
    except (OSError, RuntimeError, UnicodeError, TypeError, ValueError) as exc:
        reason = getattr(exc, "strerror", None) or exc.__class__.__name__
        print(f"WARNING: cannot write audit log {path}: {reason}", file=sys.stderr)
        return False
    return True
