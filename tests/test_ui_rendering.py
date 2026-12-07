"""Unit tests for the Jinja rendering helpers used by the local UI."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.requests import Request

from freeproxy.ui import rendering
from freeproxy.ui.security import SESSION_COOKIE, UISessionStore


def _request(
    *,
    ui_sessions: UISessionStore | None = None,
    cookie: str | None = None,
    admin_key: str = "",
) -> Request:
    headers: list[tuple[bytes, bytes]] = []
    if cookie is not None:
        headers.append((b"cookie", f"{SESSION_COOKIE}={cookie}".encode()))
    app = SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(admin_key=admin_key)))
    if ui_sessions is not None:
        app.state.ui_sessions = ui_sessions
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/ui",
        "headers": headers,
        "app": app,
        "state": {},
        "client": ("127.0.0.1", 1),
    }
    return Request(scope)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "0"),
        (999, "999"),
        (1000, "1\u00a0000"),
        (1234567, "1\u00a0234\u00a0567"),
        ("2500", "2\u00a0500"),
    ],
)
def test_format_number_groups_with_non_breaking_spaces(value: object, expected: str) -> None:
    assert rendering._format_number(value) == expected


@pytest.mark.parametrize("value", [None, "abc", object()])
def test_format_number_falls_back_to_text(value: object) -> None:
    assert rendering._format_number(value) == str(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "0 с"),
        (59, "59 с"),
        (60, "1 мин"),
        (61, "1 мин 1 с"),
        (3599, "59 мин 59 с"),
        (3600, "1 ч"),
        (3660, "1 ч 1 мин"),
        (86399, "23 ч 59 мин"),
        (86400, "1 д"),
        (90000, "1 д 1 ч"),
        (-5, "0 с"),
        ("90", "1 мин 30 с"),
        (90.9, "1 мин 30 с"),
    ],
)
def test_format_duration_uses_compact_units(value: object, expected: str) -> None:
    assert rendering._format_duration(value) == expected


@pytest.mark.parametrize("value", [None, "abc", float("nan"), object()])
def test_format_duration_falls_back_to_dash(value: object) -> None:
    assert rendering._format_duration(value) == "—"


def test_current_csrf_without_a_store_is_empty() -> None:
    assert rendering._current_csrf(_request()) == ("", False)


def test_current_csrf_without_a_matching_session_is_empty() -> None:
    store = UISessionStore()
    assert rendering._current_csrf(_request(ui_sessions=store, cookie="missing")) == ("", False)


def test_current_csrf_returns_the_session_token() -> None:
    store = UISessionStore()
    session = store.create(authenticated=True)

    assert rendering._current_csrf(_request(ui_sessions=store, cookie=session.id)) == (
        session.csrf_token,
        True,
    )


def test_render_error_page_sets_status_headers_and_csrf() -> None:
    store = UISessionStore()
    session = store.create(authenticated=True)

    response = rendering.render_error_page(
        _request(ui_sessions=store, cookie=session.id),
        404,
        "not_found",
        "Страница не найдена",
        headers={"X-Test": "yes"},
    )
    body = response.body.decode("utf-8")

    assert response.status_code == 404
    assert response.headers["X-Test"] == "yes"
    assert f'name="csrf-token" content="{session.csrf_token}"' in body
    assert "not_found" in body
    assert "Страница не найдена" in body
    assert "/ui/logs" in body


def test_render_error_page_without_a_session_has_an_empty_csrf_token() -> None:
    response = rendering.render_error_page(
        _request(admin_key="admin-key"), 500, "internal_error", "boom"
    )
    body = response.body.decode("utf-8")

    assert response.status_code == 500
    assert 'name="csrf-token" content=""' in body


def test_render_keeps_explicit_context_overrides() -> None:
    store = UISessionStore()
    session = store.create(authenticated=True)

    response = rendering.render(
        _request(ui_sessions=store, cookie=session.id),
        "error.html",
        {
            "status_code": 400,
            "code": "bad_request",
            "message": "bad",
            "csrf_token": "explicit-token",
            "authenticated": False,
            "admin_key_required": False,
        },
    )
    body = response.body.decode("utf-8")

    assert response.status_code == 200
    assert 'name="csrf-token" content="explicit-token"' in body
    assert session.csrf_token not in body
