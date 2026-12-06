from __future__ import annotations

from collections.abc import Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send

from ..api.dependencies import loopback_admin_violation
from ..config import Settings


class LoopbackOnlyStaticFiles(StaticFiles):
    """Static UI assets with the same loopback boundary as the UI pages.

    Without ``FP_ADMIN_API_KEY`` a foreign ``Host`` (or a forwarding header)
    must not be able to reach even the package CSS/JS. With an admin key the
    login page has to load these assets before authentication, so they remain
    public there.
    """

    def __init__(
        self,
        directory: str,
        *,
        settings_getter: Callable[[], Settings],
        **kwargs: Any,
    ) -> None:
        super().__init__(directory=directory, **kwargs)
        self._settings_getter = settings_getter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and not self._settings_getter().admin_key
            and loopback_admin_violation(Request(scope)) is not None
        ):
            response = PlainTextResponse("Forbidden", status_code=403)
            await response(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


__all__ = ["LoopbackOnlyStaticFiles"]
