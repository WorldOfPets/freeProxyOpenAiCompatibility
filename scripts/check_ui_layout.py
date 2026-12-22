#!/usr/bin/env python
"""Check that the redesigned /ui console keeps its layout in dynamic states.

The script starts the same synthetic app as ``ui_screenshots.py`` (MockTransport
upstream, temporary auth store, no real accounts) and measures bounding boxes
before, during and after:

- dark theme default and the Settings theme radio switch;
- gateway pause on/off in the sidebar, including Home pill/primary updates;
- Settings rate-limit profile switch and facts;
- provider unchecked health, row check opening details, checked failed health
  rendering, failed recheck recovery and reset-counters action;
- GigaChat `GIGA_*` hint and pending verification command DOM;
- Settings pause failure error and sidebar pause success resync;
- Settings auth export confirmation and status;
- logs refresh;
- models direct-only count without aliases/duplicates and filter;
- chat confirmation dialog returns focus to the message input;
- legacy chat storage keys are cleared on reload without a session marker;
- 401 session expiry redirects to /ui/login, clears chat storage and keeps the
  gateway pill online;
- console/page errors and external requests at every viewport.

Viewports: 360x844, 600x900, 768x900, 960x640, 1180x780 and 1440x900 px.
It exits non-zero when a measured
control, panel or column shifts horizontally or a reserved status line changes
height.

Usage:

    uv run python scripts/check_ui_layout.py

Playwright's Chromium is required once:

    uv run playwright install chromium
"""

from __future__ import annotations

import argparse
import json
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx
from ui_screenshots import (
    _auth_paths,
    _config,
    _egress_pool,
    _free_port,
    _login,
    _prime_app,
    _settings,
    _start_server,
    _upstream,
)

from freeproxy.main import create_app

RECT_JS = """
(selMap) => {
  const out = {};
  for (const [key, sel] of Object.entries(selMap)) {
    const el = document.querySelector(sel);
    if (!el) {
      out[key] = null;
      continue;
    }
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    out[key] = {
      x: r.x + window.scrollX,
      y: r.y + window.scrollY,
      width: r.width,
      height: r.height,
      display: cs.display,
      visibility: cs.visibility,
    };
  }
  return out;
}
"""

SHELL_RECTS = {
    "topbar": ".topbar",
    "brand": ".brand",
    "nav": ".nav",
    "side": ".topbar__side",
    "mode": ".access-mode",
    "logout": "[data-logout-form]",
    "nav_toggle": "[data-nav-toggle]",
    "sidebar": "[data-sidebar]",
}

SETTINGS_THEME_RECTS = {
    "theme_panel": 'section[aria-labelledby="settings-theme-title"]',
    "choices": "[data-theme-choices]",
    "status": "[data-theme-status]",
    "topbar": ".topbar",
    "sidebar": "[data-sidebar]",
    "nav": ".nav",
}

PAUSE_RECTS = {
    "block": "[data-gateway-block]",
    "pill": "[data-gateway-pill]",
    "toggle": "[data-gateway-pause-toggle]",
    "label": "[data-gateway-pause-label]",
    "status": "[data-gateway-action-status]",
    "dock": "[data-gateway-dock]",
}

RATE_RECTS = {
    "panel": 'section[aria-labelledby="settings-limits-title"]',
    "choices": "[data-limit-choices]",
    "facts": "[data-limit-facts]",
    "warning": "[data-limit-warning]",
    "error": "[data-limit-error]",
}

PROVIDER_RECTS = {
    "head": ".page-head",
    "list": ".providers-list",
    "row": '[data-provider-row="deepseek"]',
    "pill": '[data-provider-row="deepseek"] .provider-row__pill',
    "action": '[data-provider-row="deepseek"] .provider-row__action',
    "details": '[data-provider-details="deepseek"]',
    "reset": '[data-provider-reset="deepseek"]',
    "reset_status": '[data-provider-row="deepseek"] [data-provider-reset-status]',
}

AUTH_RECTS = {
    "section": 'section[aria-labelledby="settings-auth-title"]',
    "button": "[data-auth-export-open]",
    "status": "[data-auth-export-status]",
    "error": "[data-auth-export-error]",
}

LOG_RECTS = {
    "toolbar": ".logs-toolbar",
    "status": "[data-logs-status]",
    "refresh": "[data-logs-refresh]",
    "copy": "[data-logs-copy]",
    "list": "[data-logs-list]",
}

MODEL_RECTS = {
    "head": ".page-head",
    "section": ".models-section",
    "filter": ".model-filter",
    "list": ".sheet-list",
}


class Report:
    def __init__(self) -> None:
        self.failures: list[str] = []

    def fail(self, message: str) -> None:
        self.failures.append(message)
        print(f"  FAIL {message}")

    def stable(
        self,
        label: str,
        states: dict[str, dict[str, Any]],
        keys: tuple[str, ...],
        *,
        axes: tuple[str, ...] = ("x", "y", "width", "height"),
        tolerance: float = 1.0,
    ) -> None:
        if len(states) < 2:
            self.fail(f"{label}: not enough states to compare")
            return
        max_delta = {axis: 0.0 for axis in axes}
        problems: list[str] = []
        for key in keys:
            missing = [name for name, state in states.items() if not state.get(key)]
            if missing:
                self.fail(f"{label}: {key} missing in {', '.join(missing)}")
                continue
            for axis in axes:
                values = [state[key][axis] for state in states.values()]
                spread = max(values) - min(values)
                max_delta[axis] = max(max_delta[axis], spread)
                if spread > tolerance:
                    rendered = ", ".join(
                        f"{name}={state[key][axis]:.2f}" for name, state in states.items()
                    )
                    problems.append(f"{key}.{axis}: {rendered}")
        if problems:
            self.fail(f"{label}: " + "; ".join(problems))
        else:
            parts = " ".join(f"d{axis[:1]}={max_delta[axis]:.2f}" for axis in axes)
            print(f"  ok   {label}: {parts}")


def measure(page: Any, rects: dict[str, str]) -> dict[str, Any]:
    return page.evaluate(RECT_JS, rects)


def wait_pending(page: Any, bucket: list[Any], *, label: str) -> Any:
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if bucket:
            return bucket[0]
        page.wait_for_timeout(10)
    raise RuntimeError(f"{label}: request was not issued")


def fulfill_json(route: Any, payload: dict[str, Any]) -> None:
    route.fulfill(
        status=200,
        content_type="application/json",
        body=json.dumps(payload, ensure_ascii=False),
    )


def expect_condition(
    page: Any,
    expression: str,
    *,
    label: str,
    report: Report,
    arg: Any = None,
) -> bool:
    try:
        page.wait_for_function(expression, arg=arg, timeout=5000)
    except Exception as exc:  # noqa: BLE001 - Playwright timeout/error text is the report
        report.fail(f"{label}: {str(exc).splitlines()[0]}")
        return False
    print(f"  ok   {label}")
    return True


_EXPECTED_CONSOLE_ERRORS: list[str] = []


def expect_console_error(fragment: str) -> None:
    """Allow one console error produced by a deliberately failed test route."""
    _EXPECTED_CONSOLE_ERRORS.append(fragment)


def watch_runtime_errors(page: Any, context: Any, base: str) -> list[str]:
    errors: list[str] = []

    def on_console(message: Any) -> None:
        if message.type == "error":
            for expected in list(_EXPECTED_CONSOLE_ERRORS):
                if expected in message.text:
                    _EXPECTED_CONSOLE_ERRORS.remove(expected)
                    return
            errors.append(f"console error: {message.text}")

    def on_pageerror(error: Any) -> None:
        errors.append(f"page error: {error}")

    def on_request(request: Any) -> None:
        url = request.url
        if url.startswith(base) or url.startswith(("data:", "blob:")):
            return
        errors.append(f"external request: {url}")

    page.on("console", on_console)
    page.on("pageerror", on_pageerror)
    context.on("request", on_request)
    return errors


def wait_fonts(page: Any) -> None:
    page.evaluate(
        """async () => {
          await Promise.all([
            document.fonts.load('12px "IBM Plex Sans"'),
            document.fonts.load('12px "IBM Plex Mono"'),
          ]);
          await document.fonts.ready;
          await new Promise((resolve) => requestAnimationFrame(() => resolve()));
        }"""
    )


def check_shell_theme(page: Any, base: str, report: Report) -> None:
    page.goto(f"{base}/ui", wait_until="load")
    page.wait_for_selector(".home-status")
    wait_fonts(page)
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"

    states: dict[str, dict[str, Any]] = {"dark": measure(page, SHELL_RECTS)}
    page.goto(f"{base}/ui/settings", wait_until="load")
    page.wait_for_selector(".settings-stack")
    wait_fonts(page)
    theme_states: dict[str, dict[str, Any]] = {"dark": measure(page, SETTINGS_THEME_RECTS)}
    for theme in ("light", "dark"):
        page.locator(f'input[data-theme-input][value="{theme}"]').check(force=True)
        page.wait_for_function(
            "(value) => document.documentElement.dataset.theme === value", arg=theme
        )
        theme_states[theme] = measure(page, SETTINGS_THEME_RECTS)
        states[theme] = measure(page, SHELL_RECTS)

    report.stable("shell layout across themes", states, tuple(SHELL_RECTS), axes=("x", "width"))
    report.stable(
        "settings theme controls",
        theme_states,
        ("theme_panel", "choices", "status", "topbar", "sidebar", "nav"),
        axes=("x", "width"),
    )


def check_gateway_pause(page: Any, base: str, report: Report) -> None:
    page.goto(f"{base}/ui", wait_until="load")
    page.wait_for_selector(".home-status")
    toggle = page.locator("[data-gateway-pause-toggle]")
    if not toggle.is_visible():
        nav_toggle = page.locator("[data-nav-toggle]")
        if nav_toggle.is_visible():
            nav_toggle.click()
    page.wait_for_selector("[data-gateway-pause-toggle]:not([disabled])")
    wait_fonts(page)

    bucket: list[Any] = []
    page.route("**/ui/api/gateway-pause", lambda route: bucket.append(route))
    expect_condition(
        page,
        "() => document.querySelector('[data-home-status-pill] .status-pill__label')?.textContent === 'Работает'",
        label="home pill running before pause",
        report=report,
    )
    states: dict[str, dict[str, Any]] = {"before": measure(page, PAUSE_RECTS)}
    page.click("[data-gateway-pause-toggle]")
    route = wait_pending(page, bucket, label="gateway pause")
    states["during"] = measure(page, PAUSE_RECTS)
    fulfill_json(route, {"paused": True})
    page.wait_for_function(
        "() => document.querySelector('[data-gateway-pause-label]')?.textContent === 'Продолжить'"
    )
    expect_condition(
        page,
        "() => document.querySelector('[data-home-status-pill]')?.dataset.state === 'warn'"
        " && document.querySelector('[data-home-status-pill] .status-pill__label')?.textContent === 'На паузе'",
        label="home pill updates to paused",
        report=report,
    )
    expect_condition(
        page,
        "() => (document.querySelector('[data-dashboard-primary]')?.textContent || '').includes('Продолжить работу')",
        label="home primary button updates to resume",
        report=report,
    )
    states["paused"] = measure(page, PAUSE_RECTS)

    bucket.clear()
    page.click("[data-gateway-pause-toggle]")
    route = wait_pending(page, bucket, label="gateway resume")
    fulfill_json(route, {"paused": False})
    page.wait_for_function(
        "() => document.querySelector('[data-gateway-pause-label]')?.textContent === 'Пауза'"
    )
    expect_condition(
        page,
        "() => document.querySelector('[data-home-status-pill]')?.dataset.state === 'ok'"
        " && document.querySelector('[data-home-status-pill] .status-pill__label')?.textContent === 'Работает'",
        label="home pill updates back to running",
        report=report,
    )
    expect_condition(
        page,
        "() => !(document.querySelector('[data-dashboard-primary]')?.textContent || '').includes('Продолжить работу')",
        label="home primary button restores",
        report=report,
    )
    states["resumed"] = measure(page, PAUSE_RECTS)
    page.unroute("**/ui/api/gateway-pause")

    report.stable(
        "gateway pause controls",
        states,
        ("block", "pill", "toggle", "dock"),
        axes=("x", "width"),
    )
    report.stable(
        "gateway pause status line",
        states,
        ("status",),
        axes=("height",),
    )


def check_rate_limit(page: Any, base: str, report: Report) -> None:
    page.goto(f"{base}/ui/settings", wait_until="load")
    page.wait_for_selector(".settings-stack")
    page.wait_for_selector("[data-settings-additional] summary")
    if not page.eval_on_selector("[data-settings-additional]", "el => el.open"):
        page.click("[data-settings-additional] summary")
    page.wait_for_selector("[data-limit-input]:not([disabled])")
    wait_fonts(page)

    current = page.eval_on_selector('input[name="limit-profile"]:checked', "el => el.value")
    target = "safe" if current != "safe" else "max"
    bucket: list[Any] = []
    page.route("**/ui/api/rate-limit", lambda route: bucket.append(route))
    states: dict[str, dict[str, Any]] = {"before": measure(page, RATE_RECTS)}
    page.locator(f'input[name="limit-profile"][value="{target}"]').check(force=True)
    route = wait_pending(page, bucket, label="rate limit")
    states["during"] = measure(page, RATE_RECTS)
    fulfill_json(
        route,
        {
            "profile": target,
            "profile_desired": target,
            "client_limits": {
                "rpm": 1000,
                "daily_requests": 10000,
                "global_rpm": 10000,
                "client_max_concurrency": 2,
                "global_max_concurrency": 10,
            },
            "status": "ok",
            "restart_required": [],
        },
    )
    page.wait_for_function(
        "(value) => document.querySelector('input[name=\"limit-profile\"]:checked')?.value === value",
        arg=target,
    )
    page.wait_for_selector(f'input[name="limit-profile"][value="{current}"]:not([disabled])')
    states["after"] = measure(page, RATE_RECTS)

    bucket.clear()
    page.locator(f'input[name="limit-profile"][value="{current}"]').check(force=True)
    route = wait_pending(page, bucket, label="rate limit restore")
    fulfill_json(
        route,
        {
            "profile": current,
            "profile_desired": current,
            "client_limits": {
                "rpm": 1000,
                "daily_requests": 10000,
                "global_rpm": 10000,
                "client_max_concurrency": 2,
                "global_max_concurrency": 10,
            },
            "status": "ok",
            "restart_required": [],
        },
    )
    page.wait_for_function(
        "(value) => document.querySelector('input[name=\"limit-profile\"]:checked')?.value === value",
        arg=current,
    )
    page.wait_for_selector(f'input[name="limit-profile"][value="{target}"]:not([disabled])')
    states["restored"] = measure(page, RATE_RECTS)
    page.unroute("**/ui/api/rate-limit")

    report.stable(
        "settings rate-limit controls",
        states,
        ("panel", "choices", "facts", "warning", "error"),
        axes=("x", "width"),
    )
    report.stable(
        "settings rate-limit panel height",
        states,
        ("panel", "choices", "facts"),
        axes=("height",),
    )


def check_providers(page: Any, base: str, report: Report) -> None:
    page.goto(f"{base}/ui/providers", wait_until="load")
    page.wait_for_selector(".provider-row")
    wait_fonts(page)

    unchecked = page.evaluate(
        """() => Array.from(document.querySelectorAll('[data-provider-row]'))
          .filter((row) => (row.textContent || '').includes('Не проверялось'))
          .map((row) => row.getAttribute('data-provider-row'))"""
    )
    if unchecked:
        print(f"  ok   provider unchecked health shows «Не проверялось»: {', '.join(unchecked)}")
    else:
        report.fail("provider unchecked health: no row renders «Не проверялось»")

    states: dict[str, dict[str, Any]] = {"before": measure(page, PROVIDER_RECTS)}
    page.click('[data-provider-details="deepseek"] summary')
    page.wait_for_function(
        "() => document.querySelector('[data-provider-details=\"deepseek\"]')?.open === true"
    )
    states["details"] = measure(page, PROVIDER_RECTS)

    button = page.locator('[data-provider-reset="deepseek"]')
    if button.count() == 0:
        report.fail("provider reset: deepseek reset button is not rendered")
        return
    bucket: list[Any] = []
    page.route("**/ui/api/providers/deepseek/reset", lambda route: bucket.append(route))
    button.click()
    route = wait_pending(page, bucket, label="provider reset")
    states["during"] = measure(page, PROVIDER_RECTS)
    fulfill_json(
        route,
        {"ok": True, "provider": "deepseek", "reset": ["breaker", "rpm", "daily"]},
    )
    page.wait_for_function(
        "() => document.querySelector('[data-provider-row=\"deepseek\"] [data-provider-reset-status]')"
        "?.textContent?.startsWith('Счётчики сброшены')"
    )
    states["after"] = measure(page, PROVIDER_RECTS)
    page.unroute("**/ui/api/providers/deepseek/reset")

    report.stable(
        "provider reset action",
        states,
        ("reset",),
        axes=("x", "width"),
    )

    # A row-level "Проверить связь" click must open the provider details and
    # show the sanitized health result there.
    qwen_details = page.locator('[data-provider-details="qwen"]')
    if qwen_details.count() == 0:
        report.fail("provider row check: qwen details are not rendered")
        return
    if qwen_details.evaluate("el => el.open"):
        page.click('[data-provider-details="qwen"] summary')
        page.wait_for_function(
            "() => document.querySelector('[data-provider-details=\"qwen\"]')?.open === false"
        )
    check_bucket: list[Any] = []
    page.route("**/ui/api/providers/qwen/check", lambda route: check_bucket.append(route))
    page.click('[data-provider-row="qwen"] [data-provider-action="check"]')
    check_route = wait_pending(page, check_bucket, label="provider row check")
    fulfill_json(
        check_route,
        {
            "ok": True,
            "provider": "qwen",
            "health": {"ok": True, "status_code": 200, "latency_ms": 12.5},
        },
    )
    expect_condition(
        page,
        "() => document.querySelector('[data-provider-details=\"qwen\"]')?.open === true",
        label="provider row check opens details",
        report=report,
    )
    expect_condition(
        page,
        "() => (document.querySelector('[data-provider-row=\"qwen\"] [data-provider-check-status]')?.textContent || '').includes('Проверка выполнена')",
        label="provider row check reports success",
        report=report,
    )
    page.unroute("**/ui/api/providers/qwen/check")

    # A checked failed network health payload is rendered as a failed check
    # with latency and a "Нет ответа" last error, not as "Не проверялось".
    failed_bucket: list[Any] = []
    page.route("**/ui/api/providers/qwen/check", lambda route: failed_bucket.append(route))
    page.click('[data-provider-row="qwen"] [data-provider-check="qwen"]')
    failed_route = wait_pending(page, failed_bucket, label="provider failed network check")
    fulfill_json(
        failed_route,
        {
            "ok": True,
            "provider": "qwen",
            "health": {
                "ok": False,
                "status_code": None,
                "latency_ms": 235,
                "checked": True,
            },
        },
    )
    expect_condition(
        page,
        "() => { const text = document.querySelector('[data-provider-row=\"qwen\"] [data-provider-health]')?.textContent || ''; return text.includes('Не отвечает') && text.includes('235 мс'); }",
        label="checked failed health shows «Не отвечает · 235 мс»",
        report=report,
    )
    expect_condition(
        page,
        "() => document.querySelector('[data-provider-row=\"qwen\"] [data-provider-last-error]')?.textContent === 'Нет ответа'",
        label="checked failed health shows «Нет ответа» last error",
        report=report,
    )
    page.unroute("**/ui/api/providers/qwen/check")

    # A failed recheck must re-enable the button and clear busy/spin state.
    def fail_provider_load(route: Any) -> None:
        if route.request.method == "GET":
            expect_console_error("status of 500")
            route.fulfill(
                status=500,
                content_type="application/json",
                body=json.dumps({"error": {"message": "recheck failed"}}),
            )
        else:
            route.continue_()

    page.route("**/ui/api/providers", fail_provider_load)
    page.click('[data-provider-row="deepseek"] [data-provider-recheck="deepseek"]')
    expect_condition(
        page,
        "() => { const box = document.querySelector('[data-provider-row=\"deepseek\"] [data-provider-error]'); return Boolean(box && !box.hidden && (box.textContent || '').includes('Не удалось проверить статус')); }",
        label="failed provider recheck shows row error",
        report=report,
    )
    expect_condition(
        page,
        "() => { const b = document.querySelector('[data-provider-row=\"deepseek\"] [data-provider-recheck=\"deepseek\"]'); return Boolean(b && !b.disabled && !b.dataset.busy && !b.dataset.spin && !b.hasAttribute('aria-busy')); }",
        label="failed provider recheck re-enables button without busy/spin",
        report=report,
    )
    page.unroute("**/ui/api/providers")


def check_auth_export(page: Any, base: str, report: Report) -> None:
    page.goto(f"{base}/ui/settings", wait_until="load")
    page.wait_for_selector(".settings-stack")
    page.wait_for_selector("[data-auth-export-open]")
    wait_fonts(page)

    bucket: list[Any] = []
    page.route("**/ui/api/auth/export", lambda route: bucket.append(route))
    states: dict[str, dict[str, Any]] = {"before": measure(page, AUTH_RECTS)}
    page.click("[data-auth-export-open]")
    page.wait_for_selector("[data-auth-export-dialog][open]")
    states["dialog"] = measure(page, AUTH_RECTS)
    page.click("[data-auth-export-confirm]")
    route = wait_pending(page, bucket, label="auth export")
    states["during"] = measure(page, AUTH_RECTS)
    fulfill_json(
        route,
        {
            "ok": True,
            "exported": [
                {"provider": provider, "name": "tokens.json"}
                for provider in ("glm", "qwen", "deepseek", "arena", "yandex")
            ],
        },
    )
    page.wait_for_function(
        "() => document.querySelector('[data-auth-export-status]')"
        "?.textContent?.startsWith('Файлы входа экспортированы')"
    )
    states["after"] = measure(page, AUTH_RECTS)
    page.unroute("**/ui/api/auth/export")
    report.stable(
        "auth export status",
        states,
        ("section", "button", "status", "error"),
        axes=("x", "width"),
    )


def check_logs(page: Any, base: str, report: Report) -> None:
    page.goto(f"{base}/ui/logs", wait_until="load")
    page.wait_for_selector(".log-row")
    wait_fonts(page)

    armed = {"value": False}
    bucket: list[Any] = []

    def handler(route: Any) -> None:
        if armed["value"]:
            bucket.append(route)
        else:
            route.continue_()

    page.route("**/ui/api/logs*", handler)
    states: dict[str, dict[str, Any]] = {"before": measure(page, LOG_RECTS)}
    armed["value"] = True
    page.click("[data-logs-refresh]")
    route = wait_pending(page, bucket, label="logs refresh")
    states["during"] = measure(page, LOG_RECTS)
    entries = [
        {
            "seq": 101,
            "ts": "2026-01-01T00:00:01",
            "level": "info",
            "logger": "freeproxy.gateway",
            "message": "first new entry",
        },
        {
            "seq": 102,
            "ts": "2026-01-01T00:00:02",
            "level": "warning",
            "logger": "freeproxy.gateway",
            "message": "second new entry",
        },
        {
            "seq": 103,
            "ts": "2026-01-01T00:00:03",
            "level": "error",
            "logger": "freeproxy.gateway",
            "message": "third new entry",
        },
    ]
    fulfill_json(route, {"entries": entries, "next_after": 103, "buffer_size": 3})
    page.wait_for_function("() => document.querySelectorAll('.log-row').length >= 3")
    states["after"] = measure(page, LOG_RECTS)
    page.unroute("**/ui/api/logs*")
    report.stable(
        "logs toolbar",
        states,
        ("toolbar", "status", "refresh", "copy", "list"),
        axes=("x", "width"),
    )
    report.stable(
        "logs toolbar height",
        states,
        ("toolbar", "status", "refresh", "copy"),
        axes=("height",),
    )


def check_models(page: Any, base: str, report: Report) -> None:
    page.goto(f"{base}/ui/models", wait_until="load")
    page.wait_for_selector(".alias-row")
    wait_fonts(page)

    def model_state() -> dict[str, Any]:
        return page.evaluate(
            """() => {
              const rows = Array.from(document.querySelectorAll('.model-row'));
              const ids = rows.map((row) =>
                (row.querySelector('.model-id code')?.textContent || '').trim()
              );
              const aliasNames = Array.from(
                document.querySelectorAll('.alias-row .alias-row__name code')
              ).map((node) => (node.textContent || '').trim());
              const count = (document.querySelector('.model-filter__count')?.textContent || '').trim();
              const match = /Показано (\\d+) из (\\d+)/.exec(count);
              return {
                ids,
                aliasNames,
                shown: match ? Number(match[1]) : null,
                total: match ? Number(match[2]) : null,
                count,
              };
            }"""
        )

    initial = model_state()
    if initial["shown"] is None or initial["total"] is None:
        report.fail(f"models count: unexpected text {initial['count']!r}")
    elif initial["shown"] != len(initial["ids"]) or initial["total"] != len(initial["ids"]):
        report.fail(
            f"models count mismatch: {initial['count']!r} vs {len(initial['ids'])} rendered rows"
        )
    elif len(set(initial["ids"])) != len(initial["ids"]):
        report.fail(f"models list contains duplicate ids: {initial['ids']}")
    elif set(initial["ids"]) & set(initial["aliasNames"]):
        report.fail(
            "models list renders aliases as models: "
            f"{sorted(set(initial['ids']) & set(initial['aliasNames']))}"
        )
    else:
        print(f"  ok   models direct-only count: {initial['count']}")

    states: dict[str, dict[str, Any]] = {"before": measure(page, MODEL_RECTS)}
    page.fill("[data-models-filter]", "deepseek")
    page.wait_for_function(
        "() => (document.querySelector('.model-filter__count')?.textContent || '').startsWith('Показано')"
    )
    filtered = model_state()
    if filtered["shown"] != len(filtered["ids"]) or filtered["total"] != initial["total"]:
        report.fail(
            f"models filtered count mismatch: {filtered['count']!r} vs {len(filtered['ids'])} rows"
        )
    else:
        print(f"  ok   models filtered count: {filtered['count']}")
    states["filtered"] = measure(page, MODEL_RECTS)
    page.fill("[data-models-filter]", "")
    states["cleared"] = measure(page, MODEL_RECTS)
    report.stable(
        "models filter layout",
        states,
        ("head", "section", "filter", "list"),
        axes=("x", "width"),
    )


def check_provider_commands(page: Any, base: str, report: Report) -> None:
    providers_payload = {
        "providers": [
            {
                "id": "giga",
                "name": "GigaChat",
                "enabled": True,
                "health": {
                    "ok": False,
                    "status_code": None,
                    "latency_ms": 0,
                    "checked": False,
                },
                "breaker": {},
                "models_count": 1,
                "chat_reuse": False,
                "verification": {"enabled": True, "pending": False},
            },
            {
                "id": "qwen",
                "name": "Qwen",
                "enabled": True,
                "health": {
                    "ok": False,
                    "status_code": None,
                    "latency_ms": 0,
                    "checked": False,
                },
                "breaker": {},
                "models_count": 1,
                "chat_reuse": False,
                "verification": {"enabled": True, "pending": True},
            },
        ],
        "egress": {},
    }
    auth_payload = {
        "store": "tokens.json",
        "providers": [],
        "repos": {},
        "giga": {"credentials": "MISSING"},
        "error": None,
    }
    page.route("**/ui/api/providers", lambda route: fulfill_json(route, providers_payload))
    page.route("**/ui/api/auth", lambda route: fulfill_json(route, auth_payload))
    try:
        page.goto(f"{base}/ui/providers", wait_until="load")
        page.wait_for_selector('[data-provider-row="giga"]')
        page.wait_for_selector('[data-provider-row="qwen"]')
        wait_fonts(page)
        info = page.evaluate(
            """() => {
              const text = (id) => document.querySelector(`[data-provider-row="${id}"]`)?.textContent || "";
              const action = (id) => (document.querySelector(`[data-provider-row="${id}"] [data-provider-action]`)?.textContent || "").trim();
              return {
                gigaText: text("giga"),
                gigaAction: action("giga"),
                qwenText: text("qwen"),
                qwenAction: action("qwen"),
              };
            }"""
        )
    finally:
        page.unroute("**/ui/api/providers")
        page.unroute("**/ui/api/auth")

    giga_ok = (
        "GIGA_* в .env" in info["gigaText"]
        and "GIGA_AUTH_KEY" in info["gigaText"]
        and "GIGA_CLIENT_SECRET" in info["gigaText"]
        and "Вход через freeproxy-auth для GigaChat не используется." in info["gigaText"]
        and "freeproxy-auth login giga" not in info["gigaText"]
        and info["gigaAction"] == "Как настроить"
    )
    if giga_ok:
        print("  ok   GigaChat provider shows GIGA_* hint without login command")
    else:
        report.fail(f"GigaChat provider command DOM mismatch: {info['gigaText']!r}")

    qwen_ok = (
        "uv run freeproxy-verify --provider qwen" in info["qwenText"]
        and "freeproxy-auth login qwen" not in info["qwenText"]
        and info["qwenAction"] == "Команда проверки"
    )
    if qwen_ok:
        print("  ok   pending provider shows verification command")
    else:
        report.fail(f"pending provider command DOM mismatch: {info['qwenText']!r}")


def check_settings_pause_sync(page: Any, base: str, report: Report) -> None:
    page.goto(f"{base}/ui/settings", wait_until="load")
    page.wait_for_selector(".settings-stack")
    page.wait_for_selector("[data-settings-additional] summary")
    if not page.eval_on_selector("[data-settings-additional]", "el => el.open"):
        page.click("[data-settings-additional] summary")
    page.wait_for_selector("[data-settings-pause-input]:not([disabled])")
    wait_fonts(page)

    bucket: list[Any] = []
    page.route("**/ui/api/gateway-pause", lambda route: bucket.append(route))
    try:
        page.locator("[data-settings-pause-input]").check(force=True)
        route = wait_pending(page, bucket, label="settings pause failure")
        expect_console_error("status of 500")
        route.fulfill(
            status=500,
            content_type="application/json",
            body=json.dumps({"error": {"message": "pause failed"}}),
        )
        expect_condition(
            page,
            "() => { const e = document.querySelector('[data-settings-pause-error]'); return Boolean(e && !e.hidden); }",
            label="settings pause failure shows inline error",
            report=report,
        )
        expect_condition(
            page,
            "() => document.querySelector('[data-settings-pause-input]')?.checked === false",
            label="settings pause failure restores checkbox",
            report=report,
        )

        bucket.clear()
        page.wait_for_function(
            "() => { const b = document.querySelector('[data-gateway-pause-toggle]'); return Boolean(b && !b.disabled); }"
        )
        page.evaluate("() => document.querySelector('[data-gateway-pause-toggle]').click()")
        route = wait_pending(page, bucket, label="sidebar pause success")
        fulfill_json(route, {"paused": True})
        expect_condition(
            page,
            "() => { const e = document.querySelector('[data-settings-pause-error]'); const i = document.querySelector('[data-settings-pause-input]'); const s = document.querySelector('[data-settings-pause-state]'); return Boolean(e && e.hidden && i && i.checked === true && (s?.textContent || '').includes('приостановлен')); }",
            label="sidebar pause success hides stale error and syncs settings",
            report=report,
        )

        bucket.clear()
        page.wait_for_function(
            "() => { const b = document.querySelector('[data-gateway-pause-toggle]'); return Boolean(b && !b.disabled); }"
        )
        page.evaluate("() => document.querySelector('[data-gateway-pause-toggle]').click()")
        route = wait_pending(page, bucket, label="sidebar resume success")
        fulfill_json(route, {"paused": False})
        expect_condition(
            page,
            "() => document.querySelector('[data-settings-pause-input]')?.checked === false",
            label="sidebar resume syncs settings checkbox back",
            report=report,
        )
    finally:
        page.unroute("**/ui/api/gateway-pause")


def check_chat_confirm_focus(page: Any, base: str, report: Report) -> None:
    page.goto(f"{base}/ui/playground", wait_until="load")
    page.wait_for_selector("#chat-model:not([disabled])")
    page.wait_for_selector("[data-chat-new]:not([disabled])")
    wait_fonts(page)
    page.fill("#chat-message", "проверка фокуса")
    page.click("[data-chat-new]")
    page.wait_for_selector("[data-chat-dialog][open]")
    page.click("[data-chat-dialog-confirm]")
    expect_condition(
        page,
        "() => !document.querySelector('[data-chat-dialog]')?.open"
        " && document.activeElement?.id === 'chat-message'",
        label="chat confirm returns focus to message input",
        report=report,
    )


def check_legacy_chat_keys(page: Any, report: Report) -> None:
    page.evaluate(
        """() => {
          sessionStorage.clear();
          sessionStorage.setItem("freeproxy.playground.history", "legacy-history");
          sessionStorage.setItem("freeproxy.playground.draft", "legacy-draft");
          sessionStorage.setItem("freeproxy.playground.conversation", "ui-legacy");
        }"""
    )
    page.reload(wait_until="load")
    page.wait_for_selector(".home-status")
    state = page.evaluate(
        """() => ({
          history: sessionStorage.getItem("freeproxy.playground.history"),
          draft: sessionStorage.getItem("freeproxy.playground.draft"),
          conversation: sessionStorage.getItem("freeproxy.playground.conversation"),
          marker: sessionStorage.getItem("freeproxy.playground.session"),
        })"""
    )
    if state["history"] or state["draft"] or state["conversation"] or not state["marker"]:
        report.fail(f"legacy chat keys were not cleared on reload: {state}")
    else:
        print("  ok   legacy chat keys cleared on reload without marker")


def check_session_expiry(
    browser: Any, base: str, width: int, height: int, scheme: str, report: Report
) -> None:
    context = browser.new_context(
        viewport={"width": width, "height": height},
        color_scheme=scheme,
        reduced_motion="reduce",
    )
    page = context.new_page()
    try:
        _login(page, base)
        page.evaluate(
            """() => {
              sessionStorage.setItem("freeproxy.playground.history", "legacy");
              sessionStorage.setItem("freeproxy.playground.session", "marker");
              localStorage.removeItem("__layout_gateway_labels");
              const record = () => {
                const label = document.querySelector("[data-gateway-pill-label]");
                const text = label ? label.textContent : "";
                if (!text) return;
                const list = JSON.parse(localStorage.getItem("__layout_gateway_labels") || "[]");
                if (list[list.length - 1] !== text) {
                  list.push(text);
                  localStorage.setItem("__layout_gateway_labels", JSON.stringify(list));
                }
              };
              record();
              const label = document.querySelector("[data-gateway-pill-label]");
              if (label) {
                const observer = new MutationObserver(record);
                observer.observe(label, { childList: true, characterData: true, subtree: true });
              }
            }"""
        )
        context.clear_cookies()
        page.evaluate("() => window.dispatchEvent(new Event('focus'))")
        page.wait_for_url(f"{base}/ui/login")
        state = page.evaluate(
            """() => ({
              keys: Object.keys(sessionStorage).filter((key) => key.startsWith("freeproxy.playground.")),
              labels: JSON.parse(localStorage.getItem("__layout_gateway_labels") || "[]"),
            })"""
        )
        if state["keys"]:
            report.fail(f"session expiry did not clear chat storage: {state['keys']}")
        elif "Нет связи" in state["labels"]:
            report.fail(f"session expiry marked gateway offline: {state['labels']}")
        else:
            print("  ok   session expiry redirects to /ui/login, clears storage, keeps pill online")
    finally:
        context.close()


def run_viewport(
    browser: Any, app: Any, base: str, width: int, height: int, scheme: str, report: Report
) -> None:
    mobile = width < 900
    context = browser.new_context(
        viewport={"width": width, "height": height},
        color_scheme=scheme,
        reduced_motion="reduce",
        is_mobile=mobile,
        has_touch=mobile,
    )
    page = context.new_page()
    errors = watch_runtime_errors(page, context, base)
    _EXPECTED_CONSOLE_ERRORS.clear()
    try:
        _login(page, base)
        wait_fonts(page)
        print(f"[{width}x{height}/{scheme}]")
        check_legacy_chat_keys(page, report)
        check_shell_theme(page, base, report)
        check_gateway_pause(page, base, report)
        check_settings_pause_sync(page, base, report)
        check_rate_limit(page, base, report)
        runtime = app.state.runtimes.get("deepseek")
        if runtime is not None:
            for _ in range(3):
                runtime.record_failure(status_code=503)
        check_providers(page, base, report)
        check_provider_commands(page, base, report)
        check_auth_export(page, base, report)
        check_logs(page, base, report)
        check_models(page, base, report)
        check_chat_confirm_focus(page, base, report)
    finally:
        context.close()
    if errors:
        report.fail(f"runtime errors at {width}x{height}/{scheme}: " + "; ".join(errors[:5]))
    else:
        print(f"  ok   no console/page errors or external requests at {width}x{height}/{scheme}")
    _EXPECTED_CONSOLE_ERRORS.clear()
    check_session_expiry(browser, base, width, height, scheme, report)


def _parse_viewport(value: str) -> tuple[int, int]:
    """Parse ``WIDTH`` or ``WIDTHxHEIGHT`` into a viewport pair."""
    text = value.strip().lower().replace("×", "x")
    if "x" in text:
        width_text, height_text = text.split("x", 1)
        return int(width_text), int(height_text)
    width = int(text)
    return width, 900 if width >= 561 else 844


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--viewport", type=_parse_viewport, action="append", default=[])
    parser.add_argument("--scheme", choices=("light", "dark"), action="append", default=[])
    args = parser.parse_args()

    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright не установлен: выполните `uv sync`.")
        return 1

    viewports: list[tuple[int, int]] = args.viewport or [
        (360, 844),
        (600, 900),
        (768, 900),
        (960, 640),
        (1180, 780),
        (1440, 900),
    ]
    schemes = args.scheme or ["light", "dark"]
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    report = Report()

    with tempfile.TemporaryDirectory(prefix="freeproxy-ui-layout-") as temp:
        auth_root = Path(temp).resolve()
        app = create_app(
            _settings(auth_root=auth_root),
            _config(),
            http_transport=httpx.MockTransport(_upstream),
            start_discovery=False,
            egress_pool=_egress_pool(),
            # Keep the Yandex source snapshot isolated from the repository .env.
            yandex_env={},
        )
        paths = _auth_paths(auth_root)
        server, thread = _start_server(app, port)
        try:
            app.state.auth_paths_loader = lambda: paths
            _prime_app(app, base)
            with sync_playwright() as playwright:
                try:
                    browser = playwright.chromium.launch()
                except PlaywrightError as exc:
                    print("Chromium для Playwright не установлен.")
                    print("Выполните: uv run playwright install chromium")
                    print(str(exc).splitlines()[0])
                    return 1
                try:
                    for width, height in viewports:
                        for scheme in schemes:
                            run_viewport(browser, app, base, width, height, scheme, report)
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)

    if report.failures:
        print(f"\nLayout check failed: {len(report.failures)} problem(s).")
        return 1
    print("\nLayout check passed: no horizontal shifts or reserved-line changes.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
