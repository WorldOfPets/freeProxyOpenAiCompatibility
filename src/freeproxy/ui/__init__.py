"""Local management UI (``/ui``).

The package is intentionally separate from ``/v1`` and ``/admin``: it renders
HTML from local Jinja templates, keeps an in-memory server-side session and
only calls shared services instead of duplicating proxy logic.
"""

from __future__ import annotations

from .errors import UIError
from .rendering import render_error_page
from .router import router
from .security import UISessionCapacityError, UISessionStore

__all__ = [
    "UIError",
    "UISessionCapacityError",
    "UISessionStore",
    "render_error_page",
    "router",
]
