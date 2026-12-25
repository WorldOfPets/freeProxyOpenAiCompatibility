"""Install the managed OpenCode plugin that sends sticky-chat headers.

The plugin lives in the user's project (not in the wheel), so this module
keeps the canonical source as a Python string. ``ensure_plugin`` only creates
or updates a file whose first line is our marker; foreign files are left
untouched.

It raises :class:`OSError` for filesystem failures and refusals; the launcher
in ``opencode.py`` wraps those into user-facing ``OpenCodeError`` messages.
"""

from __future__ import annotations

import contextlib
import errno
import os
from pathlib import Path

from . import paths
from .auth.fslinks import is_link_like
from .setup.backup import atomic_write_bytes

PLUGIN_MARKER = "// Managed by FreeProxyAPI (freeproxy-opencode). Do not edit manually."
PLUGIN_SOURCE = (
    PLUGIN_MARKER
    + """
import { Plugin } from "@opencode/plugin"

export default Plugin.define({
  id: "freeproxy.sticky",
  async setup(ctx) {
    await ctx.session.hook(
      "http.request",
      (event) => {
        if (event.kind === "primary") {
          event.request.headers.set("X-Agent-Session", event.sessionID)
          event.request.headers.delete("X-FreeProxy-Stateless")
        } else {
          event.request.headers.delete("X-Agent-Session")
          event.request.headers.set("X-FreeProxy-Stateless", "1")
        }
      },
      { providerID: "freeproxy" },
    )
  },
})
"""
)
PLUGIN_RELATIVE_PATH = Path(".opencode") / "plugins" / "freeproxy-sticky" / "index.ts"
PLUGIN_MAX_BYTES = 1024 * 1024
_MARKER_BYTES = PLUGIN_MARKER.encode("utf-8")


def _refuse_link(path: Path) -> None:
    if is_link_like(path):
        raise OSError(
            errno.ELOOP,
            f"{path} is a symlink or junction; refusing to write through it",
            str(path),
        )


def _validate_directory(path: Path) -> None:
    _refuse_link(path)
    if os.path.lexists(path) and not path.is_dir():
        raise OSError(
            errno.ENOTDIR,
            f"{path} exists but is not a directory; refusing to write there",
            str(path),
        )


def _ensure_directory(path: Path) -> None:
    """Create one plugin directory, refusing links and non-directories."""
    _validate_directory(path)
    if os.path.lexists(path):
        return
    # A concurrent writer may create the entry; revalidate it below.
    with contextlib.suppress(FileExistsError):
        path.mkdir()
    _refuse_link(path)
    if not path.is_dir():
        raise OSError(
            errno.ENOTDIR,
            f"{path} exists but is not a directory; refusing to write there",
            str(path),
        )


def _validate_parent_chain(directories: list[Path], target: Path) -> None:
    """Re-check plugin parents and target right before an atomic write."""
    # Best effort: Windows has no no-follow directory-open primitive here, so
    # a directory can still be swapped for a junction between this check and
    # ``os.replace`` (TOCTOU). The plugin file carries no secrets, and the
    # final swap itself replaces a link instead of following it.
    for directory in directories:
        _refuse_link(directory)
        if not directory.is_dir():
            raise OSError(
                errno.ENOTDIR,
                f"{directory} exists but is not a directory; refusing to write there",
                str(directory),
            )
    _refuse_link(target)
    if os.path.lexists(target) and not target.is_file():
        raise OSError(
            errno.EINVAL,
            f"{target} exists but is not a regular file; refusing to overwrite it",
            str(target),
        )


def _foreign_note(target: Path) -> str:
    return f"Left existing {target} untouched (not managed by FreeProxyAPI)"


def ensure_plugin(cwd: Path | None = None) -> list[str]:
    """Install or update the managed OpenCode sticky-chat plugin.

    Returns user-facing notes for the launcher. Creates the file when missing,
    does nothing when it already matches, updates it atomically only when its
    first line is our marker, and leaves foreign or oversized files untouched
    with a note. Raises ``OSError`` for symlinks/junctions, non-regular
    targets and write failures.
    """
    root = cwd if cwd is not None else paths.working_dir()
    target = root / PLUGIN_RELATIVE_PATH
    directories = [
        root / ".opencode",
        root / ".opencode" / "plugins",
        root / ".opencode" / "plugins" / "freeproxy-sticky",
    ]
    for directory in directories:
        _validate_directory(directory)
    _refuse_link(target)
    if os.path.lexists(target) and not target.is_file():
        raise OSError(
            errno.EINVAL,
            f"{target} exists but is not a regular file; refusing to overwrite it",
            str(target),
        )

    payload = PLUGIN_SOURCE.encode("utf-8")
    if os.path.lexists(target):
        if target.stat().st_size > PLUGIN_MAX_BYTES:
            return [_foreign_note(target)]
        with target.open("rb") as handle:
            existing = handle.read(PLUGIN_MAX_BYTES + 1)
        if len(existing) > PLUGIN_MAX_BYTES:
            return [_foreign_note(target)]
        if existing == payload:
            return []
        first_line = existing.split(b"\n", 1)[0].rstrip(b"\r")
        if first_line != _MARKER_BYTES:
            return [_foreign_note(target)]
        _validate_parent_chain(directories, target)
        atomic_write_bytes(target, payload)
        return [f"Updated OpenCode sticky-chat plugin: {target}"]

    for directory in directories:
        _ensure_directory(directory)
    _validate_parent_chain(directories, target)
    atomic_write_bytes(target, payload)
    return [f"Installed OpenCode sticky-chat plugin: {target}"]
