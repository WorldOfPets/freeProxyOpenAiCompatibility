from __future__ import annotations

import mimetypes
from collections.abc import Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send

from ..api.dependencies import loopback_admin_violation
from ..config import Settings

# Some Windows registries and minimal images have no .woff2 mapping, so
# Starlette would serve fonts as application/octet-stream and browsers reject
# them. Register the correct type before any static response is built.
mimetypes.add_type("font/woff2", ".woff2")


class LoopbackOnlyStaticFiles(StaticFiles):
    """Static UI assets with the same access boundary as the UI pages.

    Without ``FP_ADMIN_API_KEY`` assets are served only when ``FP_LOCAL_UI=1``
    and the request comes from loopback with a loopback ``Host``; a foreign
    ``Host`` or a forwarding header gets 403. With an admin key the login page
    has to load these assets before authentication, so they remain public
    there.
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
        if scope["type"] == "http":
            settings = self._settings_getter()
            if not settings.admin_key and (
                not settings.local_ui or loopback_admin_violation(Request(scope)) is not None
            ):
                response = PlainTextResponse("Forbidden", status_code=403)
                await response(scope, receive, send)
                return
        await super().__call__(scope, receive, send)


__all__ = ["LoopbackOnlyStaticFiles"]
