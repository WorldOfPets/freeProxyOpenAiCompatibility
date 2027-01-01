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
- non-auth-store providers (`auth_kind: none`) health-only states without
  login commands;
- Home fresh/checked/failed provider readiness copy and primary actions;
- Settings pause failure error and sidebar pause success resync;
- Settings auth export confirmation and status;
- logs initial latest load (`tail=1`), catch-up pages, stalled-poll abort by
  manual refresh and latest-window copy;
- models direct-only count without aliases/duplicates and filter;
- chat confirmation dialog returns focus to the message input;
- legacy chat storage keys are cleared on reload without a session marker;
- 401 session expiry redirects to /ui/login, clears chat storage and keeps the
  gateway pill online;
- dashboard readiness line: loading, ready, not-ready, paused, error and
  recheck states keep their reserved height and button position;
- desktop /ui sidebar gateway block (including restart and sidebar menu
  geometry) across running/stopping/stopped/starting/error/restarting/running
  and desktop /ui OpenCode launch fallback states (opened=false and
  opencode_launch_failed with no fallback command) without moving the launch
  button or status pill;
- desktop /ui settings browser panel: a found browser hides the tool-deps
  warning and skips `browser_deps_check`; missing browsers show packages, a
  manual command or a check error, clear stale manual fallback on errors and
  keep it in session storage across reload/expiry; the download button is
  disabled while dependencies install and a browser found during install wins;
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
import contextlib
import json
import shlex
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from check_desktop_ui import DEPS_MANUAL_STORAGE_KEY, DEPS_MANUAL_TTL_MS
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

READINESS_RECTS = {
    "line": "[data-readiness-line]",
    "state": "[data-readiness-state]",
    "button": "[data-readiness-check]",
}

DESKTOP_GATEWAY_RECTS = {
    "sidebar": "[data-sidebar]",
    "brand": ".brand",
    "nav": ".nav",
    "nav_link": ".nav__link",
    "nav_settings": ".nav__bottom .nav__link",
    "dot": "[data-gateway-dot]",
    "block": "[data-gateway-block]",
    "pill": "[data-gateway-pill]",
    "detail": "[data-gateway-detail]",
    "actions": ".gateway-block__actions",
    "start": '[data-gateway-action="start"]',
    "stop": '[data-gateway-action="stop"]',
    "restart": '[data-gateway-action="restart"]',
}

DESKTOP_HOME_RECTS = {
    "head": ".home-status__head",
    "note": "[data-home-status-note]",
    "api": ".home-api",
    "readiness": "[data-readiness-line]",
    "check": "[data-readiness-check]",
    "flow": ".home-flow",
}

DESKTOP_OPENCODE_RECTS = {
    "pill": "[data-opencode-desktop-pill]",
    "launch": "[data-opencode-primary] .button",
    "fallback": "[data-desktop-opencode-fallback]",
    "facts": ".opencode-facts",
    "status_region": "[data-opencode-status-region]",
    "page_head": ".page-head",
}


class Report:
    def __init__(self) -> None:
        self.failures: list[str] = []

    def fail(self, message: str) -> None:
        self.failures.append(message)
        print(f"  FAIL {message}")

    def ok(self, condition: bool, label: str, detail: Any = None) -> bool:
        if condition:
            print(f"  ok   {label}")
            return True
        suffix = f" -> {detail}" if detail is not None else ""
        self.fail(f"{label}{suffix}")
        return False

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
        passed = True
        max_delta = {axis: 0.0 for axis in axes}
        problems: list[str] = []
        for key in keys:
            missing = [name for name, state in states.items() if not state.get(key)]
            if missing:
                self.fail(f"{label}: {key} missing in {', '.join(missing)}")
                passed = False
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
            passed = False
        if passed:
            parts = " ".join(f"d{axis[:1]}={max_delta[axis]:.2f}" for axis in axes)
            print(f"  ok   {label}: {parts}")


def measure(page: Any, rects: dict[str, str]) -> dict[str, Any]:
    return page.evaluate(RECT_JS, rects)


def click_and_measure(
    page: Any,
    selector: str,
    rects: dict[str, str],
    *,
    text_selector: str | None = None,
) -> tuple[dict[str, Any], str]:
    text_expr = f"document.querySelector({json.dumps(text_selector)})" if text_selector else "null"
    result = page.evaluate(
        f"""() => {{
          const node = document.querySelector({json.dumps(selector)});
          if (!node) return null;
          node.click();
          const measure = {RECT_JS};
          const textNode = {text_expr};
          return {{
            layout: measure({json.dumps(rects)}),
            text: textNode ? (textNode.textContent || "").trim() : "",
          }};
        }}"""
    )
    if not isinstance(result, dict):
        return {}, ""
    return result.get("layout") or {}, str(result.get("text") or "")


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


def check_logs_tail_and_catchup(page: Any, base: str, report: Report) -> None:
    all_entries = [
        {
            "seq": seq,
            "ts": "2026-01-01T00:00:00",
            "level": "warning" if seq % 10 == 0 else "info",
            "logger": "freeproxy.gateway",
            "message": f"entry {seq}",
            "provider": "glm",
        }
        for seq in range(1, 251)
    ]
    polls: list[tuple[int, int]] = []

    def logs_route(route: Any) -> None:
        query = parse_qs(urlsplit(route.request.url).query)
        tail = query.get("tail", ["0"])[0]
        after = int(query.get("after", ["0"])[0] or 0)
        limit = int(query.get("limit", ["100"])[0] or 100)
        if tail in {"1", "true", "True"}:
            window = all_entries[-limit:]
            fulfill_json(
                route,
                {
                    "entries": window,
                    "next_after": all_entries[-1]["seq"],
                    "buffer_size": len(all_entries),
                },
            )
            return
        polls.append((after, limit))
        pending = [entry for entry in all_entries if entry["seq"] > after][:limit]
        next_after = pending[-1]["seq"] if pending else after
        fulfill_json(
            route,
            {"entries": pending, "next_after": next_after, "buffer_size": len(all_entries)},
        )

    page.route("**/ui/api/logs*", logs_route)
    try:
        page.goto(f"{base}/ui/logs", wait_until="load")
        page.wait_for_function("() => document.querySelectorAll('.log-row').length === 200")
        wait_fonts(page)
        first_message = page.evaluate(
            "() => document.querySelector('.log-row .log-row__message')?.textContent || ''"
        )
        last_message = page.evaluate(
            "() => { const rows = document.querySelectorAll('.log-row'); return rows[rows.length - 1]?.querySelector('.log-row__message')?.textContent || ''; }"
        )
        if "entry 51" in first_message and "entry 250" in last_message:
            print("  ok   logs initial request renders latest tail window (51..250)")
        else:
            report.fail(f"logs initial tail window mismatch: {first_message!r} .. {last_message!r}")

        page.locator("[data-logs-auto]").uncheck(force=True)
        expect_condition(
            page,
            "() => document.querySelector('[data-logs-status]')?.textContent === 'Автообновление выключено'",
            label="logs auto refresh switched off",
            report=report,
        )
        page.wait_for_timeout(100)
        all_entries.extend(
            {
                "seq": seq,
                "ts": "2026-01-01T00:00:00",
                "level": "warning" if seq % 10 == 0 else "info",
                "logger": "freeproxy.gateway",
                "message": f"entry {seq}",
                "provider": "glm",
            }
            for seq in range(251, 701)
        )
        polls.clear()
        page.click("[data-logs-refresh]")
        expect_condition(
            page,
            "() => document.querySelectorAll('.log-row').length === 500",
            label="logs manual refresh catches up all pages and trims to 500",
            report=report,
        )
        expect_condition(
            page,
            "() => { const rows = document.querySelectorAll('.log-row'); return rows.length === 500 && (rows[0]?.textContent || '').includes('entry 201') && (rows[rows.length - 1]?.textContent || '').includes('entry 700'); }",
            label="logs latest 500 entries are 201..700",
            report=report,
        )
        if polls == [(250, 200), (450, 200), (650, 200)]:
            print("  ok   logs catch-up polled after=250,450,650")
        else:
            report.fail(f"logs catch-up requests mismatch: {polls}")

        page.evaluate(
            """() => {
              window.__copiedLogs = "";
              Object.defineProperty(navigator, "clipboard", {
                configurable: true,
                value: { writeText: async (text) => { window.__copiedLogs = String(text); } },
              });
            }"""
        )
        page.click("[data-logs-copy]")
        page.wait_for_function("() => (window.__copiedLogs || '').length > 0")
        copied = page.evaluate("() => window.__copiedLogs")
        lines = copied.splitlines()
        if (
            len(lines) == 500
            and "entry 201" in lines[0]
            and "entry 700" in lines[-1]
            and "entry 200" not in copied
        ):
            print("  ok   logs copy uses the latest 500-entry window")
        else:
            report.fail(
                f"logs copy window mismatch: lines={len(lines)} first={lines[:1]!r} last={lines[-1:]!r}"
            )
    finally:
        page.unroute("**/ui/api/logs*")


def check_logs_stalled_poll_abort(page: Any, base: str, report: Report) -> None:
    all_entries = [
        {
            "seq": seq,
            "ts": "2026-01-01T00:00:00",
            "level": "info",
            "logger": "freeproxy.gateway",
            "message": f"entry {seq}",
            "provider": "glm",
        }
        for seq in range(1, 7)
    ]
    stalled_routes: list[Any] = []
    stalled = {"value": False}
    requests: list[tuple[int, int]] = []

    def logs_route(route: Any) -> None:
        query = parse_qs(urlsplit(route.request.url).query)
        tail = query.get("tail", ["0"])[0]
        after = int(query.get("after", ["0"])[0] or 0)
        limit = int(query.get("limit", ["100"])[0] or 100)
        if tail in {"1", "true", "True"}:
            initial = all_entries[:3]
            fulfill_json(
                route,
                {"entries": initial, "next_after": initial[-1]["seq"], "buffer_size": 3},
            )
            return
        requests.append((after, limit))
        if after == 3 and not stalled["value"]:
            stalled["value"] = True
            stalled_routes.append(route)
            return
        pending = [entry for entry in all_entries if entry["seq"] > after][:limit]
        next_after = pending[-1]["seq"] if pending else after
        fulfill_json(
            route,
            {"entries": pending, "next_after": next_after, "buffer_size": len(all_entries)},
        )

    page.route("**/ui/api/logs*", logs_route)
    try:
        page.goto(f"{base}/ui/logs", wait_until="load")
        page.wait_for_function("() => document.querySelectorAll('.log-row').length === 3")
        page.locator("[data-logs-auto]").uncheck(force=True)
        page.locator("[data-logs-auto]").check(force=True)
        deadline = time.monotonic() + 5.0
        while not stalled_routes and time.monotonic() < deadline:
            page.wait_for_timeout(20)
        if not stalled_routes:
            report.fail("stalled logs poll: initial poll request was not observed")
            return

        page.click("[data-logs-refresh]")
        expect_condition(
            page,
            "() => { const rows = document.querySelectorAll('.log-row'); return rows.length === 6 && (rows[rows.length - 1]?.textContent || '').includes('entry 6'); }",
            label="stalled logs poll aborted by manual refresh and caught up latest entries",
            report=report,
        )
        expect_condition(
            page,
            "() => { const error = document.querySelector('[data-logs-error]'); return Boolean(error && error.hidden); }",
            label="stalled logs poll manual refresh does not show timeout error",
            report=report,
        )
        if len(requests) >= 2 and requests[0] == (3, 200) and requests[1] == (3, 200):
            print("  ok   stalled logs poll restarted from committed after=3 cursor")
        else:
            report.fail(f"stalled logs poll request sequence mismatch: {requests}")
    finally:
        for stalled_route in stalled_routes:
            with contextlib.suppress(Exception):
                stalled_route.abort()
        with contextlib.suppress(Exception):
            page.locator("[data-logs-auto]").uncheck(force=True)
        page.unroute("**/ui/api/logs*")


def check_dashboard_readiness(page: Any, base: str, report: Report) -> None:
    ready_payload = {
        "health": {"status": "ok", "paused": False},
        "readyz": {
            "status": "ready",
            "rate_limit_profile": "balanced",
            "providers": {"glm": {"ok": True}},
            "status_code": 200,
        },
        "ready": True,
    }
    not_ready_payload = {
        "health": {"status": "ok", "paused": False},
        "readyz": {
            "status": "not_ready",
            "rate_limit_profile": "balanced",
            "providers": {"glm": {"ok": False}},
            "status_code": 503,
        },
        "ready": False,
    }
    missing_providers_payload = {
        "health": {"status": "ok", "paused": False},
        "readyz": {
            "status": "not_ready",
            "rate_limit_profile": "balanced",
            "status_code": 503,
        },
        "ready": False,
    }
    empty_providers_payload = {
        "health": {"status": "ok", "paused": False},
        "readyz": {
            "status": "not_ready",
            "rate_limit_profile": "balanced",
            "providers": {},
            "status_code": 503,
        },
        "ready": False,
    }
    paused_payload = {
        "health": {"status": "ok", "paused": True},
        "readyz": {
            "status": "paused",
            "paused": True,
            "rate_limit_profile": "balanced",
            "status_code": 503,
        },
        "ready": False,
    }
    bucket: list[Any] = []
    page.route("**/ui/api/readiness*", lambda route: bucket.append(route))
    try:
        page.goto(f"{base}/ui", wait_until="load")
        page.wait_for_selector("[data-readiness-line]")
        wait_fonts(page)
        route = wait_pending(page, bucket, label="dashboard readiness")
        states = {"loading": measure(page, READINESS_RECTS)}
        report.ok(
            "force=1" not in route.request.url,
            "dashboard readiness initial load is cached",
            route.request.url,
        )
        expect_condition(
            page,
            "() => document.querySelector('[data-readiness-line]')?.dataset.state === 'loading'"
            " && document.querySelector('[data-readiness-state]')?.textContent === 'Проверяем готовность…'",
            label="dashboard readiness loading state",
            report=report,
        )
        fulfill_json(route, ready_payload)
        expect_condition(
            page,
            "() => document.querySelector('[data-readiness-line]')?.dataset.state === 'ready'"
            " && (document.querySelector('[data-readiness-state]')?.textContent || '').includes('/readyz: готов')",
            label="dashboard readiness ready state",
            report=report,
        )
        states["ready"] = measure(page, READINESS_RECTS)
        bucket.clear()
        page.click("[data-readiness-check]")
        route = wait_pending(page, bucket, label="dashboard readiness recheck")
        report.ok(
            "force=1" in route.request.url,
            "dashboard readiness recheck forces a fresh probe",
            route.request.url,
        )
        expect_condition(
            page,
            "() => document.querySelector('[data-readiness-line]')?.dataset.state === 'loading'",
            label="dashboard readiness recheck loading",
            report=report,
        )
        states["recheck_loading"] = measure(page, READINESS_RECTS)
        fulfill_json(route, not_ready_payload)
        expect_condition(
            page,
            "() => document.querySelector('[data-readiness-line]')?.dataset.state === 'not_ready'"
            " && (document.querySelector('[data-readiness-state]')?.textContent || '').includes('не готов — сервисы недоступны')",
            label="dashboard readiness not-ready state",
            report=report,
        )
        states["not_ready"] = measure(page, READINESS_RECTS)
        bucket.clear()
        page.click("[data-readiness-check]")
        route = wait_pending(page, bucket, label="dashboard readiness missing providers")
        fulfill_json(route, missing_providers_payload)
        expect_condition(
            page,
            "() => document.querySelector('[data-readiness-line]')?.dataset.state === 'not_ready'"
            " && (document.querySelector('[data-readiness-state]')?.textContent || '').includes('не готов — нет данных')",
            label="dashboard readiness not-ready without providers field",
            report=report,
        )
        states["not_ready_missing"] = measure(page, READINESS_RECTS)
        bucket.clear()
        page.click("[data-readiness-check]")
        route = wait_pending(page, bucket, label="dashboard readiness empty providers")
        fulfill_json(route, empty_providers_payload)
        expect_condition(
            page,
            "() => document.querySelector('[data-readiness-line]')?.dataset.state === 'not_ready'"
            " && (document.querySelector('[data-readiness-state]')?.textContent || '').includes('не готов — нет включённых сервисов')",
            label="dashboard readiness not-ready with empty providers",
            report=report,
        )
        states["not_ready_empty"] = measure(page, READINESS_RECTS)
        bucket.clear()
        page.click("[data-readiness-check]")
        route = wait_pending(page, bucket, label="dashboard readiness paused")
        fulfill_json(route, paused_payload)
        expect_condition(
            page,
            "() => document.querySelector('[data-readiness-line]')?.dataset.state === 'paused'"
            " && (document.querySelector('[data-readiness-state]')?.textContent || '').includes('не готов — шлюз на паузе')",
            label="dashboard readiness paused state",
            report=report,
        )
        states["paused"] = measure(page, READINESS_RECTS)
        bucket.clear()
        page.click("[data-readiness-check]")
        route = wait_pending(page, bucket, label="dashboard readiness error")
        expect_condition(
            page,
            "() => document.querySelector('[data-readiness-line]')?.dataset.state === 'loading'",
            label="dashboard readiness error loading",
            report=report,
        )
        expect_console_error("status of 500")
        route.fulfill(
            status=500,
            content_type="application/json",
            body=json.dumps({"error": {"message": "readiness failed"}}),
        )
        expect_condition(
            page,
            "() => document.querySelector('[data-readiness-line]')?.dataset.state === 'error'"
            " && (document.querySelector('[data-readiness-state]')?.textContent || '').includes('ошибка проверки')",
            label="dashboard readiness error state",
            report=report,
        )
        states["error"] = measure(page, READINESS_RECTS)
        page.unroute("**/ui/api/readiness*")
        report.stable(
            "dashboard readiness line horizontal",
            states,
            ("line", "state", "button"),
            axes=("x", "width"),
        )
        report.stable(
            "dashboard readiness line height",
            states,
            ("line", "button"),
            axes=("height",),
        )
    finally:
        page.unroute("**/ui/api/readiness*")


def check_dashboard_readiness_pause_sync(page: Any, base: str, report: Report) -> None:
    ready_payload = {
        "health": {"status": "ok", "paused": False},
        "readyz": {
            "status": "ready",
            "rate_limit_profile": "balanced",
            "providers": {"glm": {"ok": True}},
            "status_code": 200,
        },
        "ready": True,
    }
    paused_payload = {
        "health": {"status": "ok", "paused": True},
        "readyz": {
            "status": "paused",
            "paused": True,
            "rate_limit_profile": "balanced",
            "status_code": 503,
        },
        "ready": False,
    }
    state = {"paused": False}
    requests: list[str] = []

    def overview_route(route: Any) -> None:
        fulfill_json(
            route,
            {
                "service": "FreeProxyAPI",
                "version": "0.1.0",
                "environment": "local",
                "uptime_seconds": 12.0,
                "default_alias": "auto",
                "gateway_paused": state["paused"],
                "browser": {"available": True, "channel": "chrome"},
                "providers": {
                    "total": 3,
                    "enabled": 3,
                    "healthy": 0,
                    "checked": 0,
                    "unchecked": 3,
                    "auth_required": 2,
                    "breaker_open": 0,
                },
                "auth": {"configured": 2, "giga": "MISSING"},
                "chat_sessions": {},
                "metrics": {},
            },
        )

    def readiness_route(route: Any) -> None:
        requests.append(route.request.url)
        fulfill_json(route, paused_payload if state["paused"] else ready_payload)

    def pause_route(route: Any) -> None:
        try:
            payload = json.loads(route.request.post_data or "{}")
        except (TypeError, ValueError):
            payload = {}
        state["paused"] = bool(payload.get("paused"))
        fulfill_json(route, {"paused": state["paused"]})

    page.route("**/ui/api/overview", overview_route)
    page.route("**/ui/api/readiness*", readiness_route)
    page.route("**/ui/api/gateway-pause", pause_route)
    try:
        page.goto(f"{base}/ui", wait_until="load")
        expect_condition(
            page,
            "() => document.querySelector('[data-readiness-line]')?.dataset.state === 'ready'"
            " && (document.querySelector('[data-readiness-state]')?.textContent || '').includes('/readyz: готов')",
            label="readiness pause sync: initial ready state",
            report=report,
        )
        if not page.locator("[data-gateway-pause-toggle]").is_visible():
            nav_toggle = page.locator("[data-nav-toggle]")
            if nav_toggle.is_visible():
                nav_toggle.click()
        page.wait_for_selector("[data-gateway-pause-toggle]:not([disabled])")

        requests.clear()
        page.click("[data-gateway-pause-toggle]")
        expect_condition(
            page,
            "() => document.querySelector('[data-readiness-line]')?.dataset.state === 'paused'"
            " && (document.querySelector('[data-readiness-state]')?.textContent || '').includes('не готов — шлюз на паузе')",
            label="readiness pause sync: pause refreshes line to paused",
            report=report,
        )
        report.ok(
            bool(requests) and all("force=1" not in url for url in requests),
            "readiness pause sync: pause uses cached readiness",
            requests,
        )

        page.wait_for_selector("[data-gateway-pause-toggle]:not([disabled])")
        requests.clear()
        page.click("[data-gateway-pause-toggle]")
        expect_condition(
            page,
            "() => document.querySelector('[data-readiness-line]')?.dataset.state === 'ready'"
            " && (document.querySelector('[data-readiness-state]')?.textContent || '').includes('/readyz: готов')",
            label="readiness pause sync: resume refreshes line to ready",
            report=report,
        )
        report.ok(
            bool(requests) and all("force=1" not in url for url in requests),
            "readiness pause sync: resume uses cached readiness",
            requests,
        )

        state["paused"] = True
        requests.clear()
        page.goto(f"{base}/ui", wait_until="load")
        expect_condition(
            page,
            "() => document.querySelector('[data-readiness-line]')?.dataset.state === 'paused'"
            " && (document.querySelector('[data-readiness-state]')?.textContent || '').includes('не готов — шлюз на паузе')",
            label="readiness pause sync: starting from paused renders paused line",
            report=report,
        )
        report.ok(
            bool(requests) and all("force=1" not in url for url in requests),
            "readiness pause sync: paused initial load uses cached readiness",
            requests,
        )
    finally:
        page.unroute("**/ui/api/overview")
        page.unroute("**/ui/api/readiness*")
        page.unroute("**/ui/api/gateway-pause")


def check_dashboard_checked_states(page: Any, base: str, report: Report) -> None:
    state = {
        "checked": 0,
        "healthy": 0,
        "auth_required": 2,
        "configured": 2,
    }

    def overview_route(route: Any) -> None:
        enabled = 2
        checked = state["checked"]
        healthy = state["healthy"]
        fulfill_json(
            route,
            {
                "service": "FreeProxyAPI",
                "version": "0.1.0",
                "environment": "local",
                "uptime_seconds": 12.0,
                "default_alias": "auto",
                "gateway_paused": False,
                "browser": {"available": True, "channel": "chrome"},
                "providers": {
                    "total": 3,
                    "enabled": enabled,
                    "healthy": healthy,
                    "checked": checked,
                    "unchecked": enabled - checked,
                    "auth_required": state["auth_required"],
                    "breaker_open": 0,
                },
                "auth": {"configured": state["configured"], "giga": "MISSING"},
                "chat_sessions": {},
                "metrics": {},
            },
        )

    page.route("**/ui/api/overview", overview_route)
    try:
        cases = (
            (0, 0, 2, 2, "Проверка не выполнялась", "Открыть чат"),
            (2, 2, 2, 2, "Готовы 2 из 2", "Открыть чат"),
            (2, 0, 2, 2, "Готовы 0 из 2", "Открыть сервисы"),
            # Only no-auth providers enabled: auth is satisfied without store login.
            (2, 2, 0, 0, "Готовы 2 из 2", "Открыть чат"),
            (0, 0, 1, 0, "Вход не выполнен", "Открыть сервисы"),
        )
        for checked, healthy, auth_required, configured, expected_status, expected_primary in cases:
            state["checked"] = checked
            state["healthy"] = healthy
            state["auth_required"] = auth_required
            state["configured"] = configured
            page.goto(f"{base}/ui", wait_until="load")
            page.wait_for_selector(".home-row")
            expect_condition(
                page,
                """(expected) => {
                  const row = Array.from(document.querySelectorAll('.home-row'))
                    .find((item) => (item.querySelector('.home-row__title')?.textContent || '') === 'Сервисы');
                  return (row?.querySelector('.home-row__status')?.textContent || '').trim() === expected;
                }""",
                label=(
                    f"home services status checked={checked} healthy={healthy} "
                    f"auth_required={auth_required} configured={configured}: {expected_status}"
                ),
                report=report,
                arg=expected_status,
            )
            expect_condition(
                page,
                "(expected) => (document.querySelector('[data-dashboard-primary]')?.textContent || '').includes(expected)",
                label=(
                    f"home primary checked={checked} healthy={healthy} "
                    f"auth_required={auth_required} configured={configured}: {expected_primary}"
                ),
                report=report,
                arg=expected_primary,
            )
    finally:
        page.unroute("**/ui/api/overview")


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
                "auth_kind": "giga",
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
                "auth_kind": "store",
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
            {
                "id": "pollinations",
                "name": "Pollinations",
                "enabled": True,
                "auth_kind": "none",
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
            {
                "id": "custom-ok",
                "name": "Custom OK",
                "enabled": True,
                "auth_kind": "none",
                "health": {
                    "ok": True,
                    "status_code": 200,
                    "latency_ms": 12,
                    "checked": True,
                },
                "breaker": {},
                "models_count": 1,
                "chat_reuse": False,
                "verification": {"enabled": True, "pending": False},
            },
            {
                "id": "custom-fail",
                "name": "Custom Fail",
                "enabled": True,
                "auth_kind": "none",
                "health": {
                    "ok": False,
                    "status_code": None,
                    "latency_ms": 235,
                    "checked": True,
                },
                "breaker": {},
                "models_count": 1,
                "chat_reuse": False,
                "verification": {"enabled": True, "pending": False},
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
        for provider_id in ("giga", "qwen", "pollinations", "custom-ok", "custom-fail"):
            page.wait_for_selector(f'[data-provider-row="{provider_id}"]')
        wait_fonts(page)
        info = page.evaluate(
            """() => {
              const text = (id) => document.querySelector(`[data-provider-row="${id}"]`)?.textContent || "";
              const action = (id) => (document.querySelector(`[data-provider-row="${id}"] [data-provider-action]`)?.textContent || "").trim();
              const status = (id) => (document.querySelector(`[data-provider-row="${id}"] .status-pill__label`)?.textContent || "").trim();
              const healthText = (id) => (document.querySelector(`[data-provider-row="${id}"] [data-provider-health]`)?.textContent || "").trim();
              const lastError = (id) => (document.querySelector(`[data-provider-row="${id}"] [data-provider-last-error]`)?.textContent || "").trim();
              return {
                gigaText: text("giga"),
                gigaAction: action("giga"),
                qwenText: text("qwen"),
                qwenAction: action("qwen"),
                pollinationsText: text("pollinations"),
                pollinationsAction: action("pollinations"),
                pollinationsStatus: status("pollinations"),
                customOkText: text("custom-ok"),
                customOkAction: action("custom-ok"),
                customOkStatus: status("custom-ok"),
                customFailText: text("custom-fail"),
                customFailAction: action("custom-fail"),
                customFailStatus: status("custom-fail"),
                customFailHealth: healthText("custom-fail"),
                customFailLastError: lastError("custom-fail"),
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

    pollinations_ok = (
        info["pollinationsStatus"] == "Не проверялось"
        and info["pollinationsAction"] == "Проверить связь"
        and "Нужен вход" not in info["pollinationsText"]
        and "freeproxy-auth login pollinations" not in info["pollinationsText"]
        and "freeproxy-verify --provider pollinations" not in info["pollinationsText"]
    )
    if pollinations_ok:
        print("  ok   auth_kind=none pending provider stays health-only without verify/login")
    else:
        report.fail(f"auth_kind=none pending DOM mismatch: {info['pollinationsText']!r}")

    custom_ok = (
        info["customOkStatus"] == "Готов"
        and info["customOkAction"] == "Проверить связь"
        and "Нужен вход" not in info["customOkText"]
        and "freeproxy-auth login custom-ok" not in info["customOkText"]
    )
    if custom_ok:
        print("  ok   auth_kind=none ready provider shows health-only state")
    else:
        report.fail(f"auth_kind=none ready DOM mismatch: {info['customOkText']!r}")

    custom_fail_ok = (
        info["customFailStatus"] == "Не отвечает"
        and info["customFailAction"] == "Проверить связь"
        and "Не отвечает" in info["customFailHealth"]
        and "235 мс" in info["customFailHealth"]
        and info["customFailLastError"] == "Нет ответа"
        and "Нужен вход" not in info["customFailText"]
        and "freeproxy-auth login custom-fail" not in info["customFailText"]
    )
    if custom_fail_ok:
        print("  ok   auth_kind=none failed provider shows health-only failure")
    else:
        report.fail(
            "auth_kind=none failed DOM mismatch: "
            f"{info['customFailStatus']!r} / {info['customFailHealth']!r} / "
            f"{info['customFailLastError']!r} / {info['customFailText']!r}"
        )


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


def check_chat_stop_preserves_draft(page: Any, base: str, report: Report) -> None:
    page.goto(f"{base}/ui/playground")
    page.wait_for_selector("#chat-model:not([disabled])")
    # Keep a synthetic response open until the user stops it. No provider or
    # real account is involved in this regression.
    page.evaluate(
        """() => {
          const original = window.fetch;
          window.fetch = (input, options) => {
            if (String(input).endsWith('/ui/api/test-chat')) {
              const stream = new ReadableStream({
                start(controller) {
                  controller.enqueue(new TextEncoder().encode(
                    'event: delta\\ndata: {"content":"Тестовый ответ"}\\n\\n'
                  ));
                }
              });
              return Promise.resolve(new Response(stream, {
                headers: { 'Content-Type': 'text/event-stream' }
              }));
            }
            return original.call(window, input, options);
          };
        }"""
    )
    page.fill("#chat-message", "Первый вопрос")
    page.press("#chat-message", "Enter")
    page.wait_for_selector("[data-chat-send].button--stop")
    page.fill("#chat-message", "Новый черновик")
    page.click("[data-chat-send]")
    page.wait_for_selector("[data-chat-send].button--primary")
    state = page.evaluate(
        """() => ({
          input: document.querySelector('#chat-message').value,
          draft: sessionStorage.getItem('freeproxy.playground.draft'),
          transcript: document.querySelector('[data-chat-transcript]').textContent
        })"""
    )
    report.ok(
        state["input"] == "Новый черновик"
        and state["draft"] == "Новый черновик"
        and "Первый вопрос" in state["transcript"],
        "stopping chat preserves the question and a newer draft",
        state,
    )
    page.reload()


def check_chat_history_limits(page: Any, base: str, report: Report) -> None:
    page.goto(f"{base}/ui/playground")
    page.wait_for_selector("#chat-model:not([disabled])")
    boundaries = page.evaluate(
        """async () => {
          const {chatHistoryLimitError: check} = await import('/ui/static/chat.js');
          const m = (content) => ({role: 'user', content});
          return [
            check(Array.from({length: 100}, () => m('x'))),
            check(Array.from({length: 101}, () => m('x'))),
            check(Array.from({length: 8}, () => m('x'.repeat(32000)))),
            check([...Array.from({length: 8}, () => m('x'.repeat(32000))), m('x')]),
            check([m('😀'.repeat(32000))]),
            check([m('😀'.repeat(32001))])
          ];
        }"""
    )
    report.ok(
        boundaries == [None, "history", None, "history", None, "message"],
        "chat history limits match server boundaries",
        boundaries,
    )
    page.evaluate(
        """() => {
          const history = Array.from({length: 100}, (_, i) => ({
            role: i % 2 ? 'assistant' : 'user', content: 'Сообщение ' + i
          }));
          sessionStorage.setItem('freeproxy.playground.history', JSON.stringify(history));
        }"""
    )
    page.reload()
    page.wait_for_selector("#chat-model:not([disabled])")
    page.fill("#chat-message", "Черновик после лимита")
    page.press("#chat-message", "Enter")
    page.wait_for_selector("[data-chat-error]:not([hidden])")
    report.ok(
        page.input_value("#chat-message") == "Черновик после лимита",
        "history limit preserves unsent input",
    )
    page.click("[data-chat-retry]")
    page.wait_for_selector("[data-chat-dialog][open]")
    page.click("[data-chat-dialog-confirm]")
    page.wait_for_selector("[data-chat-dialog][open]", state="hidden")
    report.ok(
        page.input_value("#chat-message") == "Черновик после лимита"
        and page.evaluate("sessionStorage.getItem('freeproxy.playground.draft')")
        == "Черновик после лимита",
        "new chat preserves the draft after reaching the history limit",
    )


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
        check_dashboard_checked_states(page, base, report)
        check_dashboard_readiness(page, base, report)
        check_dashboard_readiness_pause_sync(page, base, report)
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
        check_logs_tail_and_catchup(page, base, report)
        check_logs_stalled_poll_abort(page, base, report)
        check_models(page, base, report)
        check_chat_stop_preserves_draft(page, base, report)
        check_chat_history_limits(page, base, report)
        check_chat_confirm_focus(page, base, report)
    finally:
        context.close()
    if errors:
        report.fail(f"runtime errors at {width}x{height}/{scheme}: " + "; ".join(errors[:5]))
    else:
        print(f"  ok   no console/page errors or external requests at {width}x{height}/{scheme}")
    _EXPECTED_CONSOLE_ERRORS.clear()
    check_session_expiry(browser, base, width, height, scheme, report)


DESKTOP_DEPS_STORAGE_KEY = DEPS_MANUAL_STORAGE_KEY
DESKTOP_DEPS_EXPIRED_MS = DEPS_MANUAL_TTL_MS + 60_000
DESKTOP_PLAYWRIGHT_MANUAL = shlex.join(
    [sys.executable, "-I", "-m", "playwright", "install-deps", "chromium"]
)


def _desktop_browser_envelope(command: str, data: dict[str, Any]) -> dict[str, Any]:
    return {"schema_version": 1, "ok": True, "command": command, "data": data, "warnings": []}


def _desktop_browser_error(
    command: str,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "ok": False,
        "command": command,
        "error": {"code": code, "message": message, "hint": None, "details": details or {}},
    }


# Emulate the native IPC boundary, not the pre-broker JavaScript API. The
# layout tests still model user consent deterministically, but an accidental
# direct invocation of a privileged IPC command must fail this suite.
_DESKTOP_READ_IPC = frozenset(
    {
        "app_info",
        "browser_deps_check",
        "browser_status",
        "download_progress",
        "job_state",
        "opencode_release_info",
        "wizard_state",
    }
)
_DESKTOP_NO_PARAM_ACTIONS = frozenset(
    {
        "browser_deps_cancel",
        "browser_deps_install_start",
        "browser_download_start",
        "download_cancel",
        "gateway_restart",
        "gateway_start",
        "gateway_stop",
        "opencode_clear_path",
        "opencode_launch",
        "opencode_probe",
        "pick_executable",
    }
)


def _desktop_fake_ipc(
    command: str, args: dict[str, Any], report: Report
) -> tuple[str, dict[str, Any]]:
    """Strictly decode the current wire protocol for legacy semantic stubs."""

    def reject() -> tuple[str, dict[str, Any]]:
        report.fail(f"unexpected desktop IPC command/payload: {command}")
        raise AssertionError("desktop IPC request must use the scoped broker")

    if command in {"remote_gateway_status", "remote_opencode_status"} and not args:
        return command.removeprefix("remote_"), {}
    if command in _DESKTOP_READ_IPC:
        return command, args
    if command != "request_desktop_action" or set(args) != {"action"}:
        return reject()
    action = args["action"]
    if not isinstance(action, dict):
        return reject()
    operation = action.get("operation")
    if not isinstance(operation, str):
        return reject()
    if operation in _DESKTOP_NO_PARAM_ACTIONS and set(action) == {"operation"}:
        if operation == "opencode_probe":
            return "opencode_status", {"probe": True}
        return operation, {}
    if set(action) != {"operation", "params"} or not isinstance(action["params"], dict):
        return reject()
    params = action["params"]
    if (
        operation == "auth_login_start"
        and set(params) == {"provider", "restart"}
        and isinstance(params["provider"], str)
        and isinstance(params["restart"], bool)
    ):
        return operation, {"request": params}
    if (
        operation == "opencode_configure"
        and set(params) == {"force"}
        and isinstance(params["force"], bool)
    ):
        return operation, {"options": params}
    if (
        operation == "opencode_set_path"
        and set(params) == {"path"}
        and isinstance(params["path"], str)
    ):
        return operation, params
    if operation == "opencode_install_start" and set(params) == {"confirmation"}:
        preview = params["confirmation"]
        if isinstance(preview, dict) and set(preview) == {
            "version",
            "sha256",
            "url",
            "asset",
            "size",
        }:
            return operation, params
    return reject()


def _desktop_apt_command(packages: list[str]) -> str:
    return shlex.join(["sudo", "apt-get", "install", "-y", "--no-install-recommends", *packages])


def _desktop_browser_panel_loaded(page: Any, label: str, report: Report) -> bool:
    return expect_condition(
        page,
        "() => document.querySelector('[data-desktop-browser]') !== null && "
        "!document.querySelector('[data-desktop-browser] .desktop-browser-skeleton')",
        label=f"{label}: browser panel loaded",
        report=report,
    )


def check_desktop_browser_settings(browser: Any, base: str, report: Report) -> None:
    """Desktop /ui settings: deps warnings, manual fallback, errors and install busy state."""
    print("[desktop-settings/browser]")
    manual = DESKTOP_PLAYWRIGHT_MANUAL
    apt_libnss3 = _desktop_apt_command(["libnss3"])
    missing_browser = {"available": False, "channel": None, "version": None}
    cases: tuple[tuple[str, dict[str, Any]], ...] = (
        (
            "found-with-deps",
            {
                "browser": {"available": True, "channel": "chrome", "version": "138.0"},
                "deps": {
                    "supported": True,
                    "packages": ["xvfb", "fonts-noto-color-emoji"],
                    "manual_command": _desktop_apt_command(["xvfb", "fonts-noto-color-emoji"]),
                },
            },
        ),
        (
            "missing-supported",
            {
                "browser": missing_browser,
                "deps": {
                    "supported": True,
                    "packages": ["libnss3"],
                    "manual_command": apt_libnss3,
                },
            },
        ),
        (
            "missing-unsupported",
            {
                "browser": missing_browser,
                "deps": {"supported": False, "packages": [], "manual_command": manual},
            },
        ),
        (
            "install-unsupported",
            {
                "browser": missing_browser,
                "deps": {
                    "supported": True,
                    "packages": ["libnss3"],
                    "manual_command": apt_libnss3,
                },
                "install_result": {"supported": False, "manual_command": manual},
            },
        ),
        (
            "install-unsupported-packages-done",
            {
                "browser": missing_browser,
                "deps": {
                    "supported": True,
                    "packages": ["libnss3"],
                    "manual_command": apt_libnss3,
                },
                "install_result": {"supported": False, "manual_command": manual},
                "deps_after_install": {
                    "supported": True,
                    "packages": [],
                    "manual_command": None,
                },
            },
        ),
        (
            "install-browser-found",
            {
                "browser": missing_browser,
                "deps": {
                    "supported": True,
                    "packages": ["libnss3"],
                    "manual_command": apt_libnss3,
                },
                "install_result": {"installed": True, "supported": True},
                "install_changes_browser": True,
            },
        ),
        (
            "overlap-found-during-deps-check",
            {
                "browser": missing_browser,
                "deps": {
                    "supported": True,
                    "packages": ["libnss3"],
                    "manual_command": apt_libnss3,
                },
                "allow_download": True,
                "delay_deps_once": True,
            },
        ),
        (
            "deps-error-clears-manual",
            {
                "browser": missing_browser,
                "deps": {"supported": False, "packages": [], "manual_command": manual},
            },
        ),
        (
            "browser-error-clears-manual",
            {
                "browser": missing_browser,
                "deps": {"supported": False, "packages": [], "manual_command": manual},
            },
        ),
    )
    warning = "[data-desktop-browser-libs]"
    download_button = ".desktop-browser-panel .actions-row .button--primary"
    recheck_button = ".desktop-browser-panel .actions-row .button--secondary"
    browser_error = "[data-desktop-browser-error]"

    for label, config in cases:
        page = browser.new_page(viewport={"width": 1180, "height": 780})
        errors = watch_runtime_errors(page, page.context, base)
        state: dict[str, Any] = {
            "browser": dict(config["browser"]),
            "deps": dict(config["deps"]),
            "fail_browser": False,
            "fail_deps": False,
            "installing": False,
            "polls": 0,
            "download_started": False,
            "download_polls": 0,
            "deps_checks": 0,
            "browser_status_calls": 0,
            "install_starts": 0,
            "install_result": config.get("install_result"),
            "deps_after_install": config.get("deps_after_install"),
            "install_changes_browser": bool(config.get("install_changes_browser", False)),
            "allow_download": bool(config.get("allow_download", False)),
            "delay_deps_once": bool(config.get("delay_deps_once", False)),
        }

        def invoke(
            command: str,
            args: dict[str, Any],
            _state: dict[str, Any] = state,
        ) -> dict[str, Any]:
            command, args = _desktop_fake_ipc(command, args, report)
            if command == "app_info":
                return _desktop_browser_envelope(
                    command,
                    {
                        "version": "0.1.0",
                        "fp_home": "/tmp/fp-home",
                        "runtime_version": "test",
                        "runtime_dir": "/tmp/fp-home/runtime",
                    },
                )
            if command == "opencode_status":
                return _desktop_browser_envelope(command, {"found": False})
            if command == "browser_status":
                _state["browser_status_calls"] += 1
                if _state["fail_browser"]:
                    return _desktop_browser_error(
                        command, "backend_unavailable", "raw browser status failure"
                    )
                return _desktop_browser_envelope(command, _state["browser"])
            if command == "browser_deps_check":
                _state["deps_checks"] += 1
                if _state["fail_deps"]:
                    return _desktop_browser_error(
                        command, "browser_deps_failed", "raw deps check failure"
                    )
                return _desktop_browser_envelope(command, _state["deps"])
            if command == "browser_deps_install_start":
                _state["installing"] = True
                _state["polls"] = 0
                _state["install_starts"] += 1
                return _desktop_browser_envelope(command, {"running": True})
            if command == "job_state":
                if args.get("job") == "browser_deps" and _state["installing"]:
                    _state["polls"] += 1
                    if _state["polls"] == 1:
                        return _desktop_browser_envelope(command, {"running": True, "result": None})
                    _state["installing"] = False
                    if _state["install_changes_browser"]:
                        _state["browser"] = {
                            "available": True,
                            "channel": "chrome",
                            "version": "138.0",
                        }
                    result_data = _state["install_result"] or {
                        "installed": True,
                        "supported": True,
                    }
                    if _state["deps_after_install"] is not None:
                        _state["deps"] = dict(_state["deps_after_install"])
                    return _desktop_browser_envelope(
                        command,
                        {
                            "running": False,
                            "result": _desktop_browser_envelope(
                                "browser deps-install", result_data
                            ),
                        },
                    )
                if (
                    args.get("job") == "browser_download"
                    and _state["allow_download"]
                    and _state["download_started"]
                ):
                    _state["download_polls"] += 1
                    if _state["download_polls"] == 1:
                        return _desktop_browser_envelope(command, {"running": True, "result": None})
                    _state["browser"] = {
                        "available": True,
                        "channel": "chrome",
                        "version": "138.0",
                    }
                    return _desktop_browser_envelope(
                        command,
                        {
                            "running": False,
                            "result": _desktop_browser_envelope(
                                "browser download",
                                {"installed": True, "available": True, "channel": "chrome"},
                            ),
                        },
                    )
                return _desktop_browser_envelope(command, {"running": False, "result": None})
            if command == "browser_download_start":
                _state["download_started"] = True
                _state["download_polls"] = 0
                if _state["allow_download"]:
                    return _desktop_browser_envelope(command, {"running": True})
                return _desktop_browser_error(command, "unknown_error", "unexpected download")
            return _desktop_browser_envelope(command, {})

        try:
            _login(page, base)
            page.expose_function("fakeInvoke", invoke)
            page.add_init_script(
                "window.isTauri = true; window.__delayedDepsResolved = false; "
                "window.__TAURI__ = { core: { "
                "invoke: (c, a) => { "
                "if (c === 'browser_deps_check' && window.__delayDeps) { "
                "window.__delayDeps = false; "
                "return new Promise((resolve) => setTimeout(() => { "
                "Promise.resolve(window.fakeInvoke(c, a || {})).then((value) => { "
                "resolve(value); "
                "Promise.resolve().then(() => { window.__delayedDepsResolved = true; }); "
                "}); "
                "}, 1800)); } "
                "return window.fakeInvoke(c, a || {}); } } };"
            )
            if state["delay_deps_once"]:
                page.add_init_script("window.__delayDeps = true;")
            page.goto(f"{base}/ui/settings", wait_until="load")
            if label == "overlap-found-during-deps-check":
                expect_condition(
                    page,
                    f"() => document.querySelector('{download_button}') !== null",
                    label=f"{label}: download control rendered while deps check pending",
                    report=report,
                )
            elif not _desktop_browser_panel_loaded(page, label, report):
                continue
            if label == "found-with-deps":
                expect_condition(
                    page,
                    f"() => document.querySelector('{warning}').hidden === true",
                    label=f"{label}: hidden warning for found browser",
                    report=report,
                )
                expect_condition(
                    page,
                    f"() => document.querySelectorAll('{warning} button').length === 0",
                    label=f"{label}: no install or copy controls",
                    report=report,
                )
                if state["deps_checks"] != 0:
                    report.fail(f"{label}: browser_deps_check called for found browser")
                else:
                    print(f"  ok   {label}: browser_deps_check skipped for found browser")
                calls_before = state["browser_status_calls"]
                page.locator(recheck_button).click(timeout=5000)
                if not _desktop_browser_panel_loaded(page, f"{label} recheck", report):
                    continue
                expect_condition(
                    page,
                    f"() => document.querySelector('{warning}').hidden === true",
                    label=f"{label}: warning stays hidden after found recheck",
                    report=report,
                )
                if state["browser_status_calls"] <= calls_before:
                    report.fail(f"{label}: found recheck did not refresh browser_status")
                else:
                    print(f"  ok   {label}: found recheck refreshes browser_status")
                if state["deps_checks"] != 0:
                    report.fail(f"{label}: found recheck called browser_deps_check")
                else:
                    print(f"  ok   {label}: found recheck skips browser_deps_check")
            elif label == "missing-supported":
                expect_condition(
                    page,
                    f"() => {{ const el = document.querySelector('{warning}'); "
                    "return !el.hidden && el.textContent.includes('Установить библиотеки'); }",
                    label=f"{label}: warning offers install",
                    report=report,
                )
                expect_condition(
                    page,
                    f"() => {{ const b = document.querySelector('{download_button}'); "
                    "return b !== null && b.getAttribute('aria-disabled') !== 'true'; }",
                    label=f"{label}: download button enabled",
                    report=report,
                )
            elif label == "missing-unsupported":
                expect_condition(
                    page,
                    f"(command) => {{ const el = document.querySelector('{warning}'); "
                    "return !el.hidden && el.textContent.includes(command); }",
                    label=f"{label}: manual command shown",
                    report=report,
                    arg=manual,
                )
                expect_condition(
                    page,
                    f"() => document.querySelectorAll('{warning} .copy-button').length === 1 && "
                    f"!Array.from(document.querySelectorAll('{warning} button')).some("
                    "(b) => b.textContent.includes('Установить библиотеки'))",
                    label=f"{label}: manual copy and no install button",
                    report=report,
                )
            elif label in (
                "install-unsupported",
                "install-unsupported-packages-done",
                "install-browser-found",
                "overlap-found-during-deps-check",
            ):
                if label == "overlap-found-during-deps-check":
                    page.evaluate(f"() => document.querySelector('{download_button}').click()")
                    expect_condition(
                        page,
                        "() => { const panel = document.querySelector('[data-desktop-browser]'); "
                        "const status = panel ? panel.querySelector('.desktop-browser-status') : null; "
                        "return panel !== null && status !== null && "
                        "status.textContent.includes('Chrome') && status.textContent.includes('Найден'); }",
                        label=f"{label}: browser found while deps check pending",
                        report=report,
                    )
                    if page.evaluate("() => window.__delayedDepsResolved === true"):
                        report.fail(
                            f"{label}: browser was found only after delayed deps check settled"
                        )
                    else:
                        print(f"  ok   {label}: browser found before delayed deps check settled")
                    expect_condition(
                        page,
                        "() => window.__delayedDepsResolved === true",
                        label=f"{label}: delayed deps check settled",
                        report=report,
                    )
                    expect_condition(
                        page,
                        f"(command) => {{ const panel = document.querySelector('[data-desktop-browser]'); "
                        f"const status = panel ? panel.querySelector('.desktop-browser-status') : null; "
                        f"const el = document.querySelector('{warning}'); "
                        f"const err = document.querySelector('{browser_error}'); "
                        "const buttons = panel ? Array.from(panel.querySelectorAll('button')) : []; "
                        "return status !== null && status.textContent.includes('Chrome') && "
                        "status.textContent.includes('Найден') && err !== null && err.hidden === true && "
                        "el !== null && el.hidden === true && "
                        "!panel.textContent.includes(command) && "
                        "!buttons.some((b) => b.textContent.includes('Установить библиотеки')); }",
                        label=f"{label}: stale delayed deps result ignored after found",
                        report=report,
                        arg=manual,
                    )
                    if state["deps_checks"] != 1:
                        report.fail(
                            f"{label}: expected one delayed deps check, got {state['deps_checks']}"
                        )
                    else:
                        print(f"  ok   {label}: only the initial delayed deps check ran")
                    if (
                        page.evaluate(
                            "(key) => sessionStorage.getItem(key)", DESKTOP_DEPS_STORAGE_KEY
                        )
                        is not None
                    ):
                        report.fail(f"{label}: stale deps result stored manual for found browser")
                else:
                    expect_condition(
                        page,
                        f"() => {{ const b = document.querySelector('{download_button}'); "
                        "return b !== null && b.getAttribute('aria-disabled') !== 'true'; }",
                        label=f"{label}: download enabled before install",
                        report=report,
                    )
                    install_button = page.locator(f"{warning} button").filter(
                        has_text="Установить библиотеки"
                    )
                    if install_button.count() == 0:
                        report.fail(f"{label}: install button missing before install")
                        continue
                    install_button.first.click(timeout=5000)
                    expect_condition(
                        page,
                        f"() => {{ const b = document.querySelector('{download_button}'); "
                        "return b !== null && b.getAttribute('aria-disabled') === 'true'; }",
                        label=f"{label}: download disabled while installing",
                        report=report,
                    )
                    page.evaluate(f"() => document.querySelector('{download_button}').click()")
                    page.wait_for_timeout(150)
                    if state["download_started"]:
                        report.fail(f"{label}: download started while deps install is running")
                    else:
                        print(f"  ok   {label}: download click ignored while installing")
                if label == "install-unsupported":
                    expect_condition(
                        page,
                        f"(command) => {{ const el = document.querySelector('{warning}'); "
                        "return !el.hidden && el.textContent.includes(command); }",
                        label=f"{label}: manual command after unsupported install",
                        report=report,
                        arg=manual,
                    )
                    expect_condition(
                        page,
                        f"() => document.querySelectorAll('{warning} .copy-button').length === 1 && "
                        f"!Array.from(document.querySelectorAll('{warning} button')).some("
                        "(b) => b.textContent.includes('Установить библиотеки'))",
                        label=f"{label}: manual copy and no install button",
                        report=report,
                    )
                    expect_condition(
                        page,
                        f"() => {{ const b = document.querySelector('{download_button}'); "
                        "return b !== null && b.getAttribute('aria-disabled') !== 'true'; }",
                        label=f"{label}: download enabled after install result",
                        report=report,
                    )
                    if state["install_starts"] != 1:
                        report.fail(f"{label}: deps install started more than once")
                    page.evaluate(
                        """() => {
                          const fail = () => {
                            throw new DOMException("blocked", "SecurityError");
                          };
                          Storage.prototype.getItem = fail;
                          Storage.prototype.setItem = fail;
                          Storage.prototype.removeItem = fail;
                        }"""
                    )
                    checks_before = state["deps_checks"]
                    page.locator(recheck_button).click(timeout=5000)
                    if not _desktop_browser_panel_loaded(page, f"{label} blocked-storage", report):
                        continue
                    expect_condition(
                        page,
                        f"(command) => {{ const el = document.querySelector('{warning}'); "
                        "if (!el || el.hidden) return false; "
                        "const buttons = Array.from(el.querySelectorAll('button')); "
                        "return el.textContent.includes(command) && "
                        "!buttons.some((b) => b.textContent.includes('Установить библиотеки')); }",
                        label=f"{label}: manual survives blocked sessionStorage recheck",
                        report=report,
                        arg=manual,
                    )
                    if state["deps_checks"] <= checks_before:
                        report.fail(f"{label}: blocked-storage recheck did not refresh deps")
                    if state["install_starts"] != 1:
                        report.fail(f"{label}: blocked-storage recheck restarted install")
                    page.reload(wait_until="load")
                    if not _desktop_browser_panel_loaded(page, label, report):
                        continue
                    expect_condition(
                        page,
                        f"(command) => {{ const el = document.querySelector('{warning}'); "
                        "return !el.hidden && el.textContent.includes(command); }",
                        label=f"{label}: manual command restored after panel reload",
                        report=report,
                        arg=manual,
                    )
                    expect_condition(
                        page,
                        f"() => document.querySelectorAll('{warning} .copy-button').length === 1 && "
                        f"!Array.from(document.querySelectorAll('{warning} button')).some("
                        "(b) => b.textContent.includes('Установить библиотеки'))",
                        label=f"{label}: reload keeps one manual block without install button",
                        report=report,
                    )
                    if state["install_starts"] != 1:
                        report.fail(f"{label}: reload restarted deps install")
                    page.evaluate(
                        """({ key, expiredMs }) => {
                          const raw = sessionStorage.getItem(key);
                          if (!raw) {
                            throw new Error("manual fallback missing from session storage");
                          }
                          const data = JSON.parse(raw);
                          data.savedAt = Date.now() - expiredMs;
                          sessionStorage.setItem(key, JSON.stringify(data));
                        }""",
                        {"key": DESKTOP_DEPS_STORAGE_KEY, "expiredMs": DESKTOP_DEPS_EXPIRED_MS},
                    )
                    page.reload(wait_until="load")
                    if not _desktop_browser_panel_loaded(page, label, report):
                        continue
                    expect_condition(
                        page,
                        f"(command) => {{ const el = document.querySelector('{warning}'); "
                        "if (!el || el.hidden) return false; "
                        "const buttons = Array.from(el.querySelectorAll('button')); "
                        "return buttons.some((b) => b.textContent.includes('Установить библиотеки')) && "
                        "!el.textContent.includes(command) && "
                        "el.querySelector('.desktop-fallback-command') === null; }",
                        label=f"{label}: expired manual fallback allows install again",
                        report=report,
                        arg=manual,
                    )
                    if (
                        page.evaluate(
                            "(key) => sessionStorage.getItem(key)", DESKTOP_DEPS_STORAGE_KEY
                        )
                        is not None
                    ):
                        report.fail(f"{label}: expired manual fallback remained in session storage")
                elif label == "install-unsupported-packages-done":
                    expect_condition(
                        page,
                        f"(command) => {{ const panel = document.querySelector('[data-desktop-browser]'); "
                        "if (!panel) return false; "
                        f"const el = document.querySelector('{warning}'); "
                        f"const err = document.querySelector('{browser_error}'); "
                        f"const b = document.querySelector('{download_button}'); "
                        "const buttons = Array.from(panel.querySelectorAll('button')); "
                        "return el !== null && el.hidden === true && "
                        "err !== null && err.hidden === true && "
                        "b !== null && b.getAttribute('aria-disabled') !== 'true' && "
                        "!panel.textContent.includes(command) && "
                        "!buttons.some((item) => item.textContent.includes('Установить библиотеки')); }",
                        label=f"{label}: empty packages clear unsupported manual fallback",
                        report=report,
                        arg=manual,
                    )
                    if state["deps_checks"] != 2:
                        report.fail(
                            f"{label}: expected refreshed deps check after install, "
                            f"got {state['deps_checks']}"
                        )
                    if (
                        page.evaluate(
                            "(key) => sessionStorage.getItem(key)", DESKTOP_DEPS_STORAGE_KEY
                        )
                        is not None
                    ):
                        report.fail(f"{label}: empty packages left stored manual fallback")
                elif label == "install-browser-found":
                    expect_condition(
                        page,
                        f"(command) => {{ const panel = document.querySelector('[data-desktop-browser]'); "
                        "if (!panel) return false; "
                        "const status = panel.querySelector('.desktop-browser-status'); "
                        f"const err = document.querySelector('{browser_error}'); "
                        f"const el = document.querySelector('{warning}'); "
                        "const buttons = Array.from(panel.querySelectorAll('button')); "
                        "return status !== null && status.textContent.includes('Chrome') && "
                        "status.textContent.includes('Найден') && "
                        "err !== null && err.hidden === true && "
                        "el !== null && el.hidden === true && "
                        "!panel.textContent.includes(command) && "
                        "!buttons.some((b) => b.textContent.includes('Установить библиотеки')); }",
                        label=f"{label}: found browser shows found state and hides deps fallback",
                        report=report,
                        arg=manual,
                    )
                    expect_condition(
                        page,
                        f"() => {{ const b = document.querySelector('{download_button}'); "
                        "return b !== null && b.getAttribute('aria-disabled') !== 'true'; }",
                        label=f"{label}: download enabled after browser found",
                        report=report,
                    )
                    if state["deps_checks"] != 1:
                        report.fail(
                            f"{label}: extra browser_deps_check calls after browser found: "
                            f"{state['deps_checks']}"
                        )
                    else:
                        print(f"  ok   {label}: browser_deps_check skipped for found browser")
                    if (
                        page.evaluate(
                            "(key) => sessionStorage.getItem(key)", DESKTOP_DEPS_STORAGE_KEY
                        )
                        is not None
                    ):
                        report.fail(f"{label}: manual fallback stored for found browser")
            elif label in ("deps-error-clears-manual", "browser-error-clears-manual"):
                expect_condition(
                    page,
                    f"(command) => {{ const el = document.querySelector('{warning}'); "
                    "return el !== null && !el.hidden && el.textContent.includes(command); }",
                    label=f"{label}: manual command shown before error",
                    report=report,
                    arg=manual,
                )
                checks_before = state["deps_checks"]
                if label == "deps-error-clears-manual":
                    state["fail_deps"] = True
                    error_fragment = "Не удалось проверить библиотеки"
                else:
                    state["fail_browser"] = True
                    error_fragment = "Не удалось проверить браузер"
                page.locator(recheck_button).click(timeout=5000)
                expect_condition(
                    page,
                    f"(fragment) => {{ const el = document.querySelector('{browser_error}'); "
                    "return el !== null && el.hidden === false && el.textContent.includes(fragment); }",
                    label=f"{label}: error shown after failed check",
                    report=report,
                    arg=error_fragment,
                )
                expect_condition(
                    page,
                    f"() => {{ const el = document.querySelector('{warning}'); "
                    "const code = document.querySelector('.desktop-fallback-command'); "
                    "return el !== null && el.hidden === true && code === null; }",
                    label=f"{label}: warning and manual command hidden on error",
                    report=report,
                )
                if (
                    page.evaluate("(key) => sessionStorage.getItem(key)", DESKTOP_DEPS_STORAGE_KEY)
                    is not None
                ):
                    report.fail(f"{label}: stale manual remained in session storage after error")
                else:
                    print(f"  ok   {label}: error clears stored manual")
                if label == "browser-error-clears-manual" and state["deps_checks"] != checks_before:
                    report.fail(f"{label}: browser status error still called browser_deps_check")
                state["fail_deps"] = False
                state["fail_browser"] = False
                page.locator(recheck_button).click(timeout=5000)
                expect_condition(
                    page,
                    f"(command) => {{ const el = document.querySelector('{warning}'); "
                    "const err = document.querySelector('[data-desktop-browser-error]'); "
                    "return el !== null && !el.hidden && el.textContent.includes(command) && "
                    "err !== null && err.hidden === true; }",
                    label=f"{label}: recovery shows manual command without error",
                    report=report,
                    arg=manual,
                )
                expect_condition(
                    page,
                    f"() => document.querySelectorAll('{warning} .copy-button').length === 1 && "
                    f"document.querySelectorAll('{warning} .desktop-fallback-command').length === 1 && "
                    f"!Array.from(document.querySelectorAll('{warning} button')).some("
                    "(b) => b.textContent.includes('Установить библиотеки'))",
                    label=f"{label}: recovery keeps single warning and manual block",
                    report=report,
                )
            if errors:
                report.fail(f"{label}: runtime errors: " + "; ".join(errors[:5]))
            else:
                print(f"  ok   {label}: no console/page errors")
        finally:
            page.close()


def check_desktop_gateway_layout(browser: Any, base: str, report: Report) -> None:
    """Desktop /ui sidebar gateway block keeps its geometry across lifecycle states."""
    print("[desktop-/ui/gateway]")
    state: dict[str, Any] = {
        "gateway": {"url": "http://127.0.0.1:8080", "up": True, "paused": False},
        "start_calls": 0,
        "stop_calls": 0,
        "decline_stop": True,
        "status_error": None,
    }

    def invoke(command: str, args: dict[str, Any]) -> dict[str, Any]:
        command, args = _desktop_fake_ipc(command, args, report)
        if command == "gateway_status":
            if state["status_error"]:
                details = {"port": 8080} if state["status_error"] == "port_in_use" else {}
                return _desktop_browser_error(
                    command, state["status_error"], "raw status failure", details
                )
            return _desktop_browser_envelope(command, {"gateway": dict(state["gateway"])})
        if command == "gateway_stop":
            if state["decline_stop"]:
                state["decline_stop"] = False
                return _desktop_browser_error(command, "user_cancelled", "cancelled")
            state["stop_calls"] += 1
            state["gateway"] = {**state["gateway"], "up": False}
            return _desktop_browser_envelope(command, {"stopped": True})
        if command == "gateway_start":
            state["start_calls"] += 1
            if state["start_calls"] == 1:
                return _desktop_browser_error(command, "start_failed", "raw start failure")
            state["gateway"] = {**state["gateway"], "up": True}
            return _desktop_browser_envelope(
                command,
                {"pid": 2, "origin": "http://127.0.0.1:8080", "action": "started"},
            )
        if command == "gateway_restart":
            state["gateway"] = {**state["gateway"], "up": True}
            return _desktop_browser_envelope(
                command,
                {"pid": 3, "origin": "http://127.0.0.1:8080", "action": "restarted"},
            )
        return _desktop_browser_envelope(command, {})

    page = browser.new_page(viewport={"width": 1180, "height": 780})
    errors = watch_runtime_errors(page, page.context, base)
    readiness_requests: list[str] = []

    def on_request(request: Any) -> None:
        if "/ui/api/readiness" in request.url:
            readiness_requests.append(request.url)

    page.on("request", on_request)
    try:
        _login(page, base)
        readiness_requests.clear()
        page.expose_function("fakeInvoke", invoke)
        page.add_init_script(
            "window.setInterval = () => 0; window.isTauri = true; "
            "window.__TAURI__ = { core: { invoke: (c, a) => "
            "window.fakeInvoke(c, a || {}) } };"
        )
        page.goto(f"{base}/ui", wait_until="load")
        wait_fonts(page)
        expect_condition(
            page,
            "() => document.querySelector('[data-gateway-pill]')?.textContent?.includes('Работает')",
            label="desktop gateway initial running state",
            report=report,
        )
        states: dict[str, dict[str, Any]] = {}
        home_states: dict[str, dict[str, Any]] = {}
        note_metrics: dict[str, dict[str, Any] | None] = {}

        def capture_home(name: str) -> None:
            expect_condition(
                page,
                "() => { const line = document.querySelector('[data-readiness-line]');"
                " return Boolean(line && line.dataset.state !== 'loading'); }",
                label=f"desktop home readiness settled ({name})",
                report=report,
            )
            home_states[name] = measure(page, DESKTOP_HOME_RECTS)
            note_metrics[name] = page.evaluate(
                """() => {
                  const n = document.querySelector('[data-home-status-note]');
                  if (!n) return null;
                  const style = getComputedStyle(n);
                  const box = n.getBoundingClientRect();
                  const range = document.createRange();
                  range.selectNodeContents(n);
                  const rects = Array.from(range.getClientRects()).filter(
                    (r) => r.width > 0 && r.height > 0
                  );
                  const lines = new Set(rects.map((r) => Math.round(r.top))).size;
                  const outside = rects.some(
                    (r) =>
                      r.left < box.left - 1 ||
                      r.right > box.right + 1 ||
                      r.top < box.top - 1 ||
                      r.bottom > box.bottom + 1
                  );
                  const visible =
                    n.getClientRects().length > 0 &&
                    style.display !== 'none' &&
                    style.visibility !== 'hidden' &&
                    box.width > 0 &&
                    box.height > 0;
                  return {
                    scrollWidth: n.scrollWidth,
                    clientWidth: n.clientWidth,
                    scrollHeight: n.scrollHeight,
                    clientHeight: n.clientHeight,
                    lines,
                    outside,
                    visible,
                    text: n.textContent || '',
                    title: n.title || '',
                  };
                }"""
            )

        states["running"] = measure(page, DESKTOP_GATEWAY_RECTS)
        capture_home("running")
        report.ok(
            len(readiness_requests) == 1,
            "desktop initial load issues one readiness request",
            readiness_requests,
        )
        # First reject the native stop request. No gateway lifecycle operation
        # should have happened and the controls must become available again.
        page.locator('[data-gateway-action="stop"]').click()
        expect_condition(
            page,
            "() => document.querySelector('[data-gateway-pill]')?.textContent?.includes('Работает')"
            " && document.querySelector('[data-gateway-detail]')?.textContent?.includes('Действие отменено')",
            label="desktop denied native stop returns to running",
            report=report,
        )
        report.ok(
            state["stop_calls"] == 0 and state["gateway"]["up"] is True,
            "denied native stop leaves the fake gateway untouched",
        )
        states["stop_cancelled"] = measure(page, DESKTOP_GATEWAY_RECTS)
        # A status poll can finish after a lifecycle action. Hold the old
        # running snapshot until the stop has completed, then deliver it.
        page.evaluate(
            """() => {
              const core = window.__TAURI__.core;
              const original = core.invoke;
              core.invoke = (command, args) => {
                if (command !== 'remote_gateway_status') return original(command, args);
                core.invoke = original;
                return Promise.resolve(original(command, args)).then(snapshot =>
                  new Promise(resolve => {
                    window.__releaseStaleGatewayStatus = () => resolve(snapshot);
                  })
                );
              };
              window.dispatchEvent(new Event('focus'));
            }"""
        )
        page.wait_for_function("() => typeof window.__releaseStaleGatewayStatus === 'function'")
        stopping, stopping_label = click_and_measure(
            page,
            '[data-gateway-action="stop"]',
            DESKTOP_GATEWAY_RECTS,
            text_selector="[data-gateway-pill]",
        )
        report.ok(
            "Останавливается" in stopping_label,
            "desktop gateway stopping state captured",
            stopping_label,
        )
        states["stopping"] = stopping
        expect_condition(
            page,
            "() => document.querySelector('[data-gateway-pill]')?.textContent?.includes('Остановлен')",
            label="desktop gateway stopped state",
            report=report,
        )
        page.evaluate(
            """async () => {
              window.__releaseStaleGatewayStatus();
              await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            }"""
        )
        stopped_after_stale = "Остановлен" in page.locator("[data-gateway-pill]").inner_text()
        report.ok(stopped_after_stale, "stale status cannot overwrite completed stop")
        if not stopped_after_stale:
            return
        states["stopped"] = measure(page, DESKTOP_GATEWAY_RECTS)
        capture_home("stopped")
        starting, starting_label = click_and_measure(
            page,
            '[data-gateway-action="start"]',
            DESKTOP_GATEWAY_RECTS,
            text_selector="[data-gateway-pill]",
        )
        report.ok(
            "Запускается" in starting_label,
            "desktop gateway starting state captured",
            starting_label,
        )
        states["starting"] = starting
        expect_condition(
            page,
            "() => document.querySelector('[data-gateway-pill]')?.textContent?.includes('Ошибка запуска')"
            " && (document.querySelector('[data-gateway-detail]')?.textContent || '').includes('не запустился')",
            label="desktop gateway start error state",
            report=report,
        )
        states["error"] = measure(page, DESKTOP_GATEWAY_RECTS)
        page.locator('[data-gateway-action="start"]').click()
        expect_condition(
            page,
            "() => document.querySelector('[data-gateway-pill]')?.textContent?.includes('Работает')",
            label="desktop gateway running state after retry",
            report=report,
        )
        states["running_after_error"] = measure(page, DESKTOP_GATEWAY_RECTS)
        restarting, restarting_label = click_and_measure(
            page,
            '[data-gateway-action="restart"]',
            DESKTOP_GATEWAY_RECTS,
            text_selector="[data-gateway-pill]",
        )
        report.ok(
            "Перезапускается" in restarting_label,
            "desktop gateway restarting state captured",
            restarting_label,
        )
        states["restarting"] = restarting
        expect_condition(
            page,
            "() => document.querySelector('[data-gateway-pill]')?.textContent?.includes('Работает')",
            label="desktop gateway running state after restart",
            report=report,
        )
        states["running_after_restart"] = measure(page, DESKTOP_GATEWAY_RECTS)
        report.stable(
            "desktop /ui gateway horizontal layout",
            states,
            tuple(DESKTOP_GATEWAY_RECTS),
            axes=("x", "width"),
        )
        report.stable(
            "desktop /ui gateway vertical layout",
            states,
            tuple(DESKTOP_GATEWAY_RECTS),
            axes=("y", "height"),
        )

        state["gateway"] = {**state["gateway"], "paused": True}
        page.evaluate("() => window.dispatchEvent(new Event('focus'))")
        expect_condition(
            page,
            "() => (document.querySelector('[data-dashboard-primary]')?.textContent || '')"
            ".includes('Продолжить работу')",
            label="desktop gateway paused home state",
            report=report,
        )
        capture_home("paused")

        state["gateway"] = {**state["gateway"], "paused": False}
        error_states = (
            ("init_failed", "Ошибка запуска", "Не удалось подготовить настройки"),
            ("port_in_use", "Порт занят", "Порт 8080 занят"),
            ("gateway_missing", "Не найден", "Шлюз не установлен"),
            ("backend_unavailable", "Нет связи", "Нет связи с приложением"),
        )
        for code, pill_label, detail_fragment in error_states:
            state["status_error"] = code
            page.evaluate("() => window.dispatchEvent(new Event('focus'))")
            expect_condition(
                page,
                "(expected) => { const label = document.querySelector('[data-gateway-pill]')?.textContent || '';"
                " const detail = document.querySelector('[data-gateway-detail]')?.textContent || '';"
                " return label.includes(expected[0]) && detail.includes(expected[1]); }",
                label=f"desktop gateway {code} state",
                report=report,
                arg=[pill_label, detail_fragment],
            )
            capture_home(code)
        note = page.evaluate(
            "() => { const n = document.querySelector('[data-home-status-note]');"
            " return n ? { text: n.textContent || '', title: n.title || '' } : null; }"
        )
        report.ok(
            isinstance(note, dict)
            and note["text"] == "Нет связи с приложением. Перезапустите окно."
            and note["title"] == note["text"],
            "desktop home status note exposes full text via title",
            note,
        )
        truncated = [
            name
            for name, metrics in note_metrics.items()
            if not isinstance(metrics, dict)
            or not metrics["visible"]
            or metrics["text"] != metrics["title"]
            or metrics["scrollWidth"] > metrics["clientWidth"] + 1
            or metrics["scrollHeight"] > metrics["clientHeight"] + 1
            or metrics["outside"]
            or metrics["lines"] > 2
        ]
        report.ok(
            not truncated,
            "desktop home status note fits reserved two lines without truncation",
            {name: note_metrics.get(name) for name in truncated},
        )
        report.stable(
            "desktop /ui home layout across gateway states",
            home_states,
            tuple(key for key in DESKTOP_HOME_RECTS if key != "note"),
            axes=("x", "y", "width", "height"),
            tolerance=0.01,
        )
        report.stable(
            "desktop /ui home status note horizontal",
            home_states,
            ("note",),
            axes=("x", "width"),
            tolerance=0.01,
        )
        if errors:
            report.fail("desktop /ui gateway runtime errors: " + "; ".join(errors[:5]))
        else:
            print("  ok   desktop /ui gateway: no console/page errors")
    finally:
        page.close()


def check_desktop_opencode_layout(browser: Any, base: str, report: Report) -> None:
    """Desktop /ui OpenCode launch fallback appears below controls without moving them."""
    print("[desktop-/ui/opencode]")
    state: dict[str, Any] = {"launches": 0, "probe_calls": 0, "decline_launch": True}

    def invoke(command: str, args: dict[str, Any]) -> dict[str, Any]:
        command, args = _desktop_fake_ipc(command, args, report)
        if command == "opencode_status":
            if args.get("probe") is True:
                state["probe_calls"] += 1
            return _desktop_browser_envelope(
                command,
                {
                    "found": True,
                    "binary": "opencode",
                    "version": "1.0.0" if state["probe_calls"] else None,
                    "config": {"path": "opencode.jsonc", "exists": True},
                    "plugin": {
                        "path": ".opencode/plugins/freeproxy-sticky/index.ts",
                        "exists": True,
                    },
                    "base_url": "http://127.0.0.1:8080/v1",
                    "client_key_configured": True,
                    "anonymous": False,
                    "settings_error": None,
                },
            )
        if command == "job_state":
            return _desktop_browser_envelope(command, {"running": False, "result": None})
        if command == "opencode_launch":
            if state["decline_launch"]:
                state["decline_launch"] = False
                return _desktop_browser_error(command, "user_cancelled", "cancelled")
            state["launches"] += 1
            if state["launches"] == 1:
                return _desktop_browser_envelope(
                    command,
                    {
                        "opened": False,
                        "fallback_command": "opencode --model freeproxy/auto",
                    },
                )
            return _desktop_browser_error(
                command,
                "opencode_launch_failed",
                "raw launch failure",
            )
        return _desktop_browser_envelope(command, {})

    page = browser.new_page(viewport={"width": 1180, "height": 780})
    errors = watch_runtime_errors(page, page.context, base)
    try:
        _login(page, base)
        page.expose_function("fakeInvoke", invoke)
        page.add_init_script(
            "window.isTauri = true; window.__TAURI__ = { core: { invoke: (c, a) => "
            "window.fakeInvoke(c, a || {}) } };"
        )
        page.goto(f"{base}/ui/opencode", wait_until="load")
        expect_condition(
            page,
            "() => (document.querySelector('[data-opencode-primary] .button')?.textContent || '')"
            ".includes('Открыть в терминале')"
            " && Boolean(document.querySelector('[data-opencode-desktop-pill]'))",
            label="desktop opencode launch controls rendered",
            report=report,
        )
        wait_fonts(page)
        report.ok(
            state["probe_calls"] == 0, "desktop OpenCode startup never requests a binary probe"
        )
        page.get_by_role("button", name="Проверить снова", exact=True).click()
        expect_condition(
            page,
            "() => document.querySelector('[data-opencode-status-region]')?.textContent?.includes('Версия 1.0.0')",
            label="desktop explicit native version probe updates the version",
            report=report,
        )
        report.ok(
            state["probe_calls"] == 1, "exactly one native probe requested by the check button"
        )
        before = measure(page, DESKTOP_OPENCODE_RECTS)
        report.ok(
            before["fallback"]["display"] == "none",
            "desktop opencode fallback hidden before launch",
            before["fallback"],
        )
        page.locator("[data-opencode-primary] .button").click()
        expect_condition(
            page,
            "() => document.querySelector('[data-opencode-status-region]')?.textContent?.includes('Действие отменено')"
            " && document.querySelector('[data-desktop-opencode-fallback]')?.hidden === true",
            label="desktop denied native OpenCode launch keeps fallback hidden",
            report=report,
        )
        report.ok(state["launches"] == 0, "denied native launch does not start the fake terminal")
        denied_state = measure(page, DESKTOP_OPENCODE_RECTS)
        page.locator("[data-opencode-primary] .button").click()
        expect_condition(
            page,
            "() => { const el = document.querySelector('[data-desktop-opencode-fallback]'); "
            "return Boolean(el && !el.hidden && "
            "(el.textContent || '').includes('opencode --model freeproxy/auto')); }",
            label="desktop opencode fallback shown after opened=false",
            report=report,
        )
        fallback_state = measure(page, DESKTOP_OPENCODE_RECTS)
        report.ok(
            fallback_state["fallback"]["height"] > 0 and fallback_state["fallback"]["width"] > 0,
            "desktop opencode fallback block visible",
            fallback_state["fallback"],
        )
        report.ok(
            fallback_state["fallback"]["y"] >= before["pill"]["y"] + before["pill"]["height"] - 1,
            "desktop opencode fallback starts below status pill",
        )
        report.ok(
            fallback_state["facts"]["y"] > before["facts"]["y"],
            "desktop opencode fallback grows downward and pushes facts",
            f"before={before['facts']['y']:.2f} after={fallback_state['facts']['y']:.2f}",
        )
        page.locator("[data-opencode-primary] .button").click()
        expect_condition(
            page,
            "() => { const el = document.querySelector('[data-desktop-opencode-fallback]'); "
            "return Boolean(el && !el.hidden && "
            "(el.textContent || '').includes('Не удалось открыть терминал') && "
            "!el.querySelector('.desktop-fallback-command') && "
            "!(el.textContent || '').includes('opencode --model')); }",
            label="desktop opencode empty fallback shown after opencode_launch_failed",
            report=report,
        )
        error_state = measure(page, DESKTOP_OPENCODE_RECTS)
        report.ok(
            error_state["fallback"]["height"] > 0 and error_state["fallback"]["width"] > 0,
            "desktop opencode empty-fallback block is visible",
            error_state["fallback"],
        )
        fallback_text = page.locator("[data-desktop-opencode-fallback]").inner_text().strip()
        report.ok(
            "Запустите OpenCode в терминале вручную." in fallback_text,
            "desktop opencode empty fallback explains manual launch",
            fallback_text,
        )
        report.ok(
            error_state["facts"]["y"] > before["facts"]["y"],
            "desktop opencode empty fallback still pushes facts downward",
            f"before={before['facts']['y']:.2f} after={error_state['facts']['y']:.2f}",
        )
        report.ok(
            error_state["facts"]["y"]
            >= error_state["fallback"]["y"] + error_state["fallback"]["height"] - 1,
            "desktop opencode empty fallback stays above facts",
        )
        states = {
            "before": before,
            "launch_denied": denied_state,
            "fallback_data": fallback_state,
            "launch_failed": error_state,
        }
        report.stable("desktop opencode launch controls", states, ("pill", "launch"))
        report.stable(
            "desktop opencode fallback top anchor",
            {"fallback_data": fallback_state, "launch_failed": error_state},
            ("fallback",),
            axes=("x", "y", "width"),
        )
        if errors:
            report.fail("desktop /ui opencode runtime errors: " + "; ".join(errors[:5]))
        else:
            print("  ok   desktop /ui opencode: no console/page errors")
    finally:
        page.close()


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
                    check_desktop_browser_settings(browser, base, report)
                    check_desktop_gateway_layout(browser, base, report)
                    check_desktop_opencode_layout(browser, base, report)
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
