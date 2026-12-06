from __future__ import annotations

from collections.abc import Mapping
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


def _format_number(value: Any) -> str:
    """Group large counters with non-breaking spaces for the UI."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{number:,}".replace(",", "\u00a0")


def _format_duration(value: Any) -> str:
    """Render a compact Russian uptime such as ``2 ч 14 мин``."""
    try:
        total = max(0, int(float(value)))
    except (TypeError, ValueError):
        return "—"
    if total < 60:
        return f"{total} с"
    if total < 3600:
        minutes, seconds = divmod(total, 60)
        return f"{minutes} мин" + (f" {seconds} с" if seconds else "")
    if total < 86400:
        hours, remainder = divmod(total, 3600)
        minutes = remainder // 60
        return f"{hours} ч" + (f" {minutes} мин" if minutes else "")
    days, remainder = divmod(total, 86400)
    hours = remainder // 3600
    return f"{days} д" + (f" {hours} ч" if hours else "")


templates.env.filters["num"] = _format_number
templates.env.filters["duration"] = _format_duration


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
    headers: Mapping[str, str] | None = None,
) -> HTMLResponse:
    body = dict(context or {})
    csrf_token, authenticated = _current_csrf(request)
    body.setdefault("csrf_token", csrf_token)
    body.setdefault("authenticated", authenticated)
    body.setdefault("admin_key_required", bool(request.app.state.settings.admin_key))
    return templates.TemplateResponse(
        request,
        name,
        body,
        status_code=status_code,
        headers=headers,
    )


def render_error_page(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    *,
    csrf_token: str = "",
    headers: Mapping[str, str] | None = None,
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
        headers=headers,
    )


__all__ = [
    "PACKAGE_ROOT",
    "STATIC_DIR",
    "TEMPLATES_DIR",
    "render",
    "render_error_page",
    "templates",
]
