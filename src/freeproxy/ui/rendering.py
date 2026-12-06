from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import Request
from starlette.responses import HTMLResponse
from starlette.templating import Jinja2Templates

from .security import SESSION_COOKIE

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = PACKAGE_ROOT / "templates" / "ui"
STATIC_DIR = PACKAGE_ROOT / "static" / "ui"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _current_csrf(request: Request) -> tuple[str, bool]:
    store = getattr(request.app.state, "ui_sessions", None)
    if store is None:
        return "", False
    session = store.get(request.cookies.get(SESSION_COOKIE))
    if session is None:
        return "", False
    return session.csrf_token, session.authenticated


def render(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
) -> HTMLResponse:
    body = dict(context or {})
    csrf_token, authenticated = _current_csrf(request)
    body.setdefault("csrf_token", csrf_token)
    body.setdefault("authenticated", authenticated)
    return templates.TemplateResponse(request, name, body, status_code=status_code)


def render_error_page(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    *,
    csrf_token: str = "",
) -> HTMLResponse:
    return render(
        request,
        "error.html",
        {
            "status_code": status_code,
            "code": code,
            "message": message,
            "csrf_token": csrf_token,
        },
        status_code=status_code,
    )


__all__ = [
    "PACKAGE_ROOT",
    "STATIC_DIR",
    "TEMPLATES_DIR",
    "render",
    "render_error_page",
    "templates",
]
