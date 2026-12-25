"""Compatibility shim: filesystem helpers moved to ``freeproxy.fslinks``.

The canonical implementation is stdlib-only; this module aliases it so existing
``freeproxy.auth.fslinks`` imports and monkeypatches keep working unchanged.
"""

from __future__ import annotations

import sys

from .. import fslinks as _fslinks
from ..fslinks import (
    _JUNCTION_TAG,
    _REPARSE_POINT_ATTRIBUTE,
    _SYMLINK_TAG,
    chmod_no_follow,
    ensure_private_dir,
    fchmod_fd,
    is_link_like,
)

__all__ = [
    "_JUNCTION_TAG",
    "_REPARSE_POINT_ATTRIBUTE",
    "_SYMLINK_TAG",
    "chmod_no_follow",
    "ensure_private_dir",
    "fchmod_fd",
    "is_link_like",
]

sys.modules[__name__] = _fslinks
