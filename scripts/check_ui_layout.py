#!/usr/bin/env python
"""Check that the /ui console keeps its layout when dynamic states change.

The script starts the same synthetic app as ``ui_screenshots.py`` (MockTransport
upstream, temporary auth store, no real accounts) and measures bounding boxes
before, during and after:

- theme system -> dark -> light in light and dark OS colour schemes;
- gateway pause on/off;
- rate-limit profile switch and the pending concurrency badge, including the
  visible status text width against its slot;
- provider filter and reset-breaker action;
- auth export status;
- logs refresh counter.

Viewports: 360, 600, 768 and 1440 px. It exits non-zero when a measured
control or column moves horizontally, a reserved status line changes height,
or the visible rate-limit status text no longer fits its slot.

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

THEME_RECTS = {
    "topbar": ".topbar__inner",
    "brand": ".brand",
    "nav": "#main-nav",
    "side": ".topbar__side",
    "toggle": "[data-theme-toggle]",
    "mode": ".topbar__side .mode",
    "logout": "[data-logout-form]",
    "nav_toggle": "[data-nav-toggle]",
}

PAUSE_RECTS = {
    "strip": ".status-strip",
    "main": ".status-strip__main",
    "switch": ".gateway-switch",
    "toggle": ".gateway-switch .switch",
    "status": "[data-gateway-pause-status]",
    "profile": ".profile-control",
    "facts": ".status-strip__facts",
}

RATE_RECTS = {
    "control": ".profile-control",
    "seg": ".profile-seg",
    "pending": "[data-rate-limit-pending-badge]",
    "label": ".profile-control__label",
    "status": ".profile-control__status",
    "switch": ".gateway-switch",
    "facts": ".status-strip__facts",
    "main": ".status-strip__main",
}

PROVIDER_RECTS = {
    "filterbar": ".filterbar",
    "table": ".provider-table",
    "action_col": ".provider-table thead th:last-child",
    "chipbar": ".chipbar",
    "chip_all": '[data-provider-filter="all"]',
    "chip_healthy": '[data-provider-filter="healthy"]',
    "chip_degraded": '[data-provider-filter="degraded"]',
    "chip_disabled": '[data-provider-filter="disabled"]',
    "deepseek_row": 'tr[data-provider-card]:has([data-provider-reset="deepseek"])',
    "deepseek_cell": 'tr[data-provider-card]:has([data-provider-reset="deepseek"]) td:last-child',
    "deepseek_actions": 'tr[data-provider-card]:has([data-provider-reset="deepseek"]) .row-actions',
    "deepseek_button": '[data-provider-reset="deepseek"]',
    "deepseek_status": '[data-provider-reset-status="deepseek"]',
}

AUTH_RECTS = {
    "head": ".page-head",
    "status": "[data-auth-export-status]",
    "button": "[data-auth-export]",
    "section": 'section[aria-labelledby="providers-auth-title"]',
    "table": "table.auth-table",
}

LOG_RECTS = {
    "toolbar": ".logs-toolbar",
    "count": "[data-log-count]",
    "refresh": "[data-log-refresh]",
    "clear": "[data-log-clear]",
    "wrap": ".logs-wrap",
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


def status_text_metrics(page: Any) -> dict[str, Any]:
    """Width, line count and clipping of the visible rate-limit status text.

    Desktop shows a short label inside a 9em one-liner; below 721px the full
    sentence replaces it and may wrap, so ``clipped`` compares the rendered box
    with the slot instead of comparing raw text width with the slot width.
    """
    return page.evaluate(
        """() => {
          const short = document.querySelector('[data-rate-limit-status-text]');
          const detail = document.querySelector('[data-rate-limit-status-detail]');
          const slot = document.querySelector('[data-rate-limit-status]');
          const visible = short && short.getClientRects().length ? short : detail;
          if (!visible || !slot) {
            return { width: -1, lines: 0, clipped: false };
          }
          const range = document.createRange();
          range.selectNodeContents(visible);
          const box = visible.getBoundingClientRect();
          const bounds = slot.getBoundingClientRect();
          return {
            width: range.getBoundingClientRect().width,
            lines: range.getClientRects().length,
            clipped:
              box.width > bounds.width + 1 ||
              box.height > bounds.height + 1 ||
              visible.scrollWidth > visible.clientWidth + 1 ||
              visible.scrollHeight > visible.clientHeight + 1,
          };
        }"""
    )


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


def check_theme(page: Any, base: str, report: Report) -> None:
    page.goto(f"{base}/ui", wait_until="load")
    page.wait_for_selector(".status-strip")
    wait_fonts(page)

    states: dict[str, dict[str, Any]] = {}
    states["system"] = measure(page, THEME_RECTS)
    for expected in ("dark", "light", "system"):
        page.click("[data-theme-toggle]")
        page.wait_for_function(
            "(value) => document.documentElement.dataset.theme === value", arg=expected
        )
        states[expected] = measure(page, THEME_RECTS)
    report.stable("theme", states, tuple(THEME_RECTS))


def check_gateway_pause(page: Any, base: str, report: Report) -> None:
    page.goto(f"{base}/ui", wait_until="load")
    page.wait_for_selector("[data-gateway-pause]")
    wait_fonts(page)

    checkbox = page.locator("#gateway-pause")
    target = not checkbox.is_checked()
    bucket: list[Any] = []
    page.route("**/ui/api/gateway-pause", lambda route: bucket.append(route))
    states: dict[str, dict[str, Any]] = {"before": measure(page, PAUSE_RECTS)}
    page.evaluate(
        """(target) => {
          const input = document.querySelector('#gateway-pause');
          input.checked = target;
          input.dispatchEvent(new Event('change', {bubbles: true}));
        }""",
        target,
    )
    route = wait_pending(page, bucket, label="gateway pause")
    states["during"] = measure(page, PAUSE_RECTS)
    fulfill_json(route, {"paused": target})
    page.wait_for_function(
        "(text) => document.querySelector('[data-gateway-pause-status]')?.textContent === text",
        arg="Пауза включена." if target else "Пауза снята.",
    )
    states["after"] = measure(page, PAUSE_RECTS)

    # Error path: a long server message must stay inside the two reserved lines.
    bucket.clear()
    page.evaluate(
        """(target) => {
          const input = document.querySelector('#gateway-pause');
          input.checked = target;
          input.dispatchEvent(new Event('change', {bubbles: true}));
        }""",
        not target,
    )
    route = wait_pending(page, bucket, label="gateway pause error")
    route.fulfill(
        status=500,
        content_type="application/json",
        body=json.dumps(
            {
                "error": {
                    "message": (
                        "Слишком много активных запросов: дождитесь завершения "
                        "и повторите попытку позже."
                    )
                }
            },
            ensure_ascii=False,
        ),
    )
    page.wait_for_function(
        "() => document.querySelector('[data-gateway-pause-status]')"
        "?.textContent?.startsWith('Не удалось изменить паузу')"
    )
    states["error"] = measure(page, PAUSE_RECTS)
    page.unroute("**/ui/api/gateway-pause")

    report.stable(
        "gateway pause controls",
        {
            "before": states["before"],
            "during": states["during"],
            "after": states["after"],
        },
        ("strip", "main", "switch", "toggle", "status"),
        axes=("x", "width"),
    )
    report.stable(
        "gateway pause status line",
        {"after": states["after"], "error": states["error"]},
        ("status",),
        axes=("height",),
    )
    report.stable(
        "gateway pause error layout",
        {"after": states["after"], "error": states["error"]},
        ("switch", "facts", "main"),
        axes=("y", "height"),
    )


def check_rate_limit(page: Any, base: str, report: Report, *, width: int) -> None:
    page.goto(f"{base}/ui", wait_until="load")
    page.wait_for_selector("[data-rate-limit]")
    wait_fonts(page)

    current = page.eval_on_selector('input[name="rate-limit-profile"]:checked', "el => el.value")
    target = "safe" if current != "safe" else "max"
    bucket: list[Any] = []
    page.route("**/ui/api/rate-limit", lambda route: bucket.append(route))
    states: dict[str, dict[str, Any]] = {}
    widths: dict[str, dict[str, Any]] = {}
    meta: dict[str, dict[str, str | None]] = {}

    def capture(name: str) -> None:
        states[name] = measure(page, RATE_RECTS)
        widths[name] = status_text_metrics(page)
        meta[name] = page.eval_on_selector(
            "[data-rate-limit-status]",
            """(el) => ({
              text: el.querySelector('[data-rate-limit-status-text]')?.textContent ?? '',
              detail: el.querySelector('[data-rate-limit-status-detail]')?.textContent ?? '',
              title: el.querySelector('[data-rate-limit-status-text]')?.getAttribute('title'),
            })""",
        )

    capture("before")
    page.locator(f'input[name="rate-limit-profile"][value="{target}"]').check(force=True)
    route = wait_pending(page, bucket, label="rate limit")
    capture("during")
    fulfill_json(
        route,
        {
            "profile": target,
            "client_limits": {},
            "status": "partial",
            "restart_required": ["concurrency"],
        },
    )
    page.wait_for_function(
        "() => !document.querySelector('[data-rate-limit-pending-badge]')?.hidden"
    )
    capture("after")

    # Restore the original profile so later viewports start from the same state.
    bucket.clear()
    page.locator(f'input[name="rate-limit-profile"][value="{current}"]').check(force=True)
    route = wait_pending(page, bucket, label="rate limit restore")
    fulfill_json(
        route,
        {
            "profile": current,
            "client_limits": {},
            "status": "ok",
            "restart_required": [],
        },
    )
    page.wait_for_function(
        "(text) => document.querySelector('[data-rate-limit-status-text]')?.textContent === text",
        arg=f"Готово: {current}",
    )
    capture("success")

    # Error path: the shortest label must still carry the failure through the
    # tooltip and the hidden live region, and the controls must not move.
    bucket.clear()
    page.locator(f'input[name="rate-limit-profile"][value="{target}"]').check(force=True)
    route = wait_pending(page, bucket, label="rate limit error")
    route.fulfill(
        status=500,
        content_type="application/json",
        body=json.dumps(
            {"error": {"message": "Профиль недоступен, попробуйте позже."}},
            ensure_ascii=False,
        ),
    )
    page.wait_for_function(
        "() => document.querySelector('[data-rate-limit-status-text]')?.textContent === 'Ошибка'"
    )
    capture("error")
    page.unroute("**/ui/api/rate-limit")

    report.stable("rate limit badge", states, ("seg", "pending", "label"))
    report.stable(
        "rate limit surrounding layout",
        states,
        ("control", "status", "switch", "facts", "main"),
        axes=("y", "height"),
    )
    print(
        "  info status strip main height: "
        + ", ".join(f"{name}={state['main']['height']:.1f}" for name, state in states.items())
    )

    if width >= 768:
        for name, state in states.items():
            if abs(state["control"]["y"] - state["switch"]["y"]) > 1.5:
                report.fail(
                    f"desktop controls row: profile and switch differ in y during {name} "
                    f"({state['control']['y']:.2f} vs {state['switch']['y']:.2f})"
                )
    if width >= 1440:
        for name, state in states.items():
            if state["main"]["height"] > 110:
                report.fail(
                    f"desktop status strip is too tall during {name}: "
                    f"{state['main']['height']:.2f}px > 110px"
                )

    report.stable(
        "rate limit controls",
        states,
        ("seg", "pending", "label", "switch"),
        axes=("x", "y", "width"),
    )
    # Below 721px the control itself is as wide as its longest row (the status
    # gets its own full-width line), so only its position must stay put.
    report.stable("rate limit control position", states, ("control",), axes=("x", "y"))
    for name, metrics in widths.items():
        slot = states[name]["status"]
        if metrics["width"] < 0:
            report.fail(f"rate limit status: visible text is missing during {name}")
        elif metrics["clipped"]:
            report.fail(
                f"rate limit status is clipped during {name}: "
                f"text {metrics['width']:.1f}px over {metrics['lines']} line(s) "
                f"in a {slot['width']:.1f}x{slot['height']:.1f} slot"
            )
    print(
        "  info rate limit status label width: "
        + ", ".join(f"{name}={value['width']:.1f}" for name, value in widths.items())
        + f" (slot {states['before']['status']['width']:.1f}"
        + f"x{states['before']['status']['height']:.1f})"
    )

    # The full sentence must stay reachable in every non-empty state.
    for name, info in meta.items():
        if name == "before":
            if info["text"] or info["detail"] or info["title"]:
                report.fail(f"rate limit idle status is not empty: {info!r}")
        elif not info["detail"] or info["title"] != info["detail"]:
            report.fail(f"rate limit status during {name} lost the full message: {info!r}")


def check_providers(page: Any, base: str, report: Report, *, stacked: bool) -> None:
    page.goto(f"{base}/ui/providers", wait_until="load")
    page.wait_for_selector(".provider-table")
    wait_fonts(page)

    filter_states: dict[str, dict[str, Any]] = {}
    for value in ("all", "healthy", "degraded", "disabled", "all"):
        page.click(f'[data-provider-filter="{value}"]')
        filter_states[value] = measure(page, PROVIDER_RECTS)
    filter_keys = ("filterbar", "table") if stacked else ("filterbar", "table", "action_col")
    report.stable(
        "provider filter columns",
        filter_states,
        filter_keys,
        axes=("x", "width"),
    )
    report.stable(
        "provider filter vertical layout",
        filter_states,
        ("filterbar", "table"),
        axes=("y",),
    )
    report.stable(
        "provider filter bar height",
        filter_states,
        ("filterbar",),
        axes=("height",),
    )
    heights = ", ".join(
        f"{name}={state['table']['height']:.1f}" for name, state in filter_states.items()
    )
    print(f"  info provider table heights by filter: {heights}")

    # Count-change state: the chip must keep its slot when a count grows from
    # one digit to two (the real refresh path uses the same updateFilterCounts).
    chip_states: dict[str, dict[str, Any]] = {"before": measure(page, PROVIDER_RECTS)}
    page.evaluate(
        """() => {
          const count = document.querySelector('[data-provider-filter="all"] .chip__count');
          count.dataset.previous = count.textContent || '';
          count.textContent = '15';
        }"""
    )
    chip_states["changed"] = measure(page, PROVIDER_RECTS)
    page.evaluate(
        """() => {
          const count = document.querySelector('[data-provider-filter="all"] .chip__count');
          count.textContent = count.dataset.previous || '';
          delete count.dataset.previous;
        }"""
    )
    report.stable(
        "provider chip counts",
        chip_states,
        ("chipbar", "chip_all", "chip_healthy", "chip_degraded", "chip_disabled"),
        axes=("x", "width"),
    )

    button = page.locator('[data-provider-reset="deepseek"]')
    if button.count() == 0:
        report.fail("provider reset: deepseek reset button is not rendered")
        return
    bucket: list[Any] = []
    page.route("**/ui/api/providers/*/reset", lambda route: bucket.append(route))
    states: dict[str, dict[str, Any]] = {"before": measure(page, PROVIDER_RECTS)}
    button.click()
    route = wait_pending(page, bucket, label="provider reset")
    states["during"] = measure(page, PROVIDER_RECTS)
    # Let the real endpoint close the breaker, so "after" covers the actual
    # button -> "—" transition instead of a mocked response.
    route.continue_()
    page.wait_for_function(
        "() => document.querySelector('[data-provider-reset-status=\"deepseek\"]')"
        "?.textContent?.startsWith('Сброшено')"
    )
    page.wait_for_function(
        "() => document.querySelector('[data-provider-reset=\"deepseek\"]')?.hidden === true"
    )
    states["after"] = measure(page, PROVIDER_RECTS)
    page.unroute("**/ui/api/providers/*/reset")
    reset_keys = (
        ("table", "deepseek_cell", "deepseek_actions")
        if stacked
        else ("table", "action_col", "deepseek_cell", "deepseek_actions")
    )
    report.stable("provider reset action", states, reset_keys, axes=("x", "width"))
    report.stable("provider reset row height", states, ("deepseek_actions",), axes=("height",))


def check_auth_export(page: Any, base: str, report: Report) -> None:
    page.goto(f"{base}/ui/auth", wait_until="load")
    page.wait_for_selector(".auth-table")
    wait_fonts(page)

    bucket: list[Any] = []
    page.route("**/ui/api/auth/export", lambda route: bucket.append(route))
    page.once("dialog", lambda dialog: dialog.accept())
    states: dict[str, dict[str, Any]] = {"before": measure(page, AUTH_RECTS)}
    page.click("[data-auth-export]")
    route = wait_pending(page, bucket, label="auth export")
    states["during"] = measure(page, AUTH_RECTS)
    fulfill_json(
        route,
        {
            "exported": [
                {"provider": provider, "name": "tokens.json"}
                for provider in ("glm", "qwen", "deepseek", "arena", "yandex")
            ]
        },
    )
    page.wait_for_function(
        "() => document.querySelector('[data-auth-export-status]')"
        "?.textContent?.startsWith('Экспортировано')"
    )
    states["after"] = measure(page, AUTH_RECTS)
    page.unroute("**/ui/api/auth/export")
    report.stable("auth export status", states, ("status", "button", "section", "table"))


def check_logs(page: Any, base: str, report: Report) -> None:
    page.goto(f"{base}/ui/logs", wait_until="load")
    page.wait_for_selector(".logs-wrap")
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
    page.click("[data-log-clear]")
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
    fulfill_json(route, {"entries": entries, "next_after": 103})
    page.wait_for_function(
        "() => document.querySelector('[data-log-count]')?.textContent?.startsWith('3')"
    )
    states["after"] = measure(page, LOG_RECTS)
    page.unroute("**/ui/api/logs*")
    report.stable("logs toolbar", states, ("toolbar", "count", "refresh", "clear"))


def run_viewport(
    browser: Any, app: Any, base: str, width: int, scheme: str, report: Report
) -> None:
    mobile = width < 561
    context = browser.new_context(
        viewport={"width": width, "height": 900 if width >= 561 else 844},
        color_scheme=scheme,
        reduced_motion="reduce",
        is_mobile=mobile,
        has_touch=mobile,
    )
    page = context.new_page()
    try:
        _login(page, base)
        wait_fonts(page)
        print(f"[{width}px/{scheme}]")
        check_theme(page, base, report)
        check_gateway_pause(page, base, report)
        check_rate_limit(page, base, report, width=width)
        # Keep the reset-breaker column test deterministic: the synthetic
        # breaker may have cooled down while the earlier viewports ran.
        runtime = app.state.runtimes.get("deepseek")
        if runtime is not None:
            for _ in range(3):
                runtime.record_failure(status_code=503)
        check_providers(page, base, report, stacked=width < 1024)
        check_auth_export(page, base, report)
        check_logs(page, base, report)
    finally:
        context.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--viewport", type=int, action="append", default=[])
    parser.add_argument("--scheme", choices=("light", "dark"), action="append", default=[])
    args = parser.parse_args()

    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright не установлен: выполните `uv sync`.")
        return 1

    viewports = args.viewport or [360, 600, 768, 1440]
    schemes = args.scheme or ["light", "dark"]
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    app = create_app(
        _settings(),
        _config(),
        http_transport=httpx.MockTransport(_upstream),
        start_discovery=False,
        egress_pool=_egress_pool(),
        # Keep the Yandex source snapshot isolated from the repository .env.
        yandex_env={},
    )
    report = Report()

    with tempfile.TemporaryDirectory(prefix="freeproxy-ui-layout-") as temp:
        paths = _auth_paths(Path(temp).resolve())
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
                    for width in viewports:
                        for scheme in schemes:
                            run_viewport(browser, app, base, width, scheme, report)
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
