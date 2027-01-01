#!/usr/bin/env python
"""Render docs screenshots of the Tauri launcher UI (desktop-ui/) at 1180x780.

Serves ``desktop-ui/`` over loopback, injects the fake ``__TAURI__.core.invoke``
bridge shared with ``scripts/check_desktop_ui.py`` and captures the wizard,
browser, stopped-gateway, success and error screens into
``docs/images/desktop/``. No gateway process, profile, secret or network is
used.

Usage:

    uv run python scripts/desktop_ui_screenshots.py

Playwright's Chromium is required once:

    uv run playwright install chromium
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_desktop_ui import (  # noqa: E402
    browser_ok,
    err,
    gateway_ok,
    ok,
    settle,
    start_server,
    wizard_ok,
)

VIEWPORT = {"width": 1180, "height": 780}
BRIDGE_SCRIPT = (
    "window.__pendingInvokes = 0;"
    "window.__TAURI__ = { core: { invoke: (command, args) => {"
    "window.__pendingInvokes += 1;"
    "return Promise.resolve(window.mockInvoke(command, args || {})).finally(() => {"
    "window.__pendingInvokes -= 1; }); } } };"
)
SETTLE_SCRIPT = """() => new Promise((resolve) => {
  let quiet = 0;
  const step = () => {
    if (window.__pendingInvokes === 0) { quiet += 1; } else { quiet = 0; }
    if (quiet >= 6) { resolve(); } else { requestAnimationFrame(step); }
  };
  step();
})"""


def _handler(
    wizard: dict[str, Any],
    *,
    gateway_up: bool = False,
    auth_running: bool = False,
    wizard_error: tuple[str, str] | None = None,
) -> Any:
    def handle(command: str, args: dict[str, Any]) -> Any:
        if command == "wizard_state":
            if wizard_error is not None:
                return err(command, wizard_error[0], wizard_error[1])
            return wizard_ok(
                command,
                done=bool(wizard.get("done", False)),
                step=int(wizard.get("step", 1)),
                provider=wizard.get("provider"),
                auth=list(wizard.get("auth", [])),
                ready=bool(wizard.get("ready", False)),
            )
        if command == "gateway_status":
            if args.get("options", {}).get("no_network") is True:
                providers = [
                    {"id": provider_id, "enabled": True}
                    for provider_id in ("qwen", "deepseek", "glm")
                ]
                return gateway_ok(command, providers=providers)
            return gateway_ok(command, up=gateway_up)
        if command == "gateway_start":
            return ok(command, {"pid": 1, "origin": "http://127.0.0.1:8080", "action": "started"})
        if command == "settings_set":
            return ok(command, {"saved": True})
        if command == "auth_login_start":
            return ok(command, {"running": True, "provider": args["request"]["provider"]})
        if command == "job_state":
            if args.get("job") == "auth":
                return ok(command, {"running": auth_running, "result": None})
            return ok(command, {"running": False, "result": None})
        if command == "browser_status":
            return browser_ok(command, bool(wizard.get("ready", False)))
        if command == "browser_deps_check":
            return ok(command, {"supported": False, "packages": [], "manual_command": None})
        if command == "open_ui":
            return ok(command, {"url": "http://127.0.0.1:8080/ui"})
        return err(command, "unknown_error", f"unhandled {command}")

    return handle


def capture(
    browser: Any,
    base: str,
    output: Path,
    name: str,
    wizard: dict[str, Any],
    *,
    wait_for: tuple[str, str],
    click_primary_after: str | None = None,
    wait_primary: str | None = None,
    wait_secondary: str | None = None,
    **handler_options: Any,
) -> Path:
    context = browser.new_context(viewport=VIEWPORT, color_scheme="dark", reduced_motion="reduce")
    external_requests: list[str] = []

    def on_request(request: Any) -> None:
        url = request.url
        if not (url.startswith(base) or url.startswith(("data:", "blob:"))):
            external_requests.append(url)

    def route_request(route: Any) -> None:
        url = route.request.url
        if url.startswith(base) or url.startswith(("data:", "blob:")):
            route.continue_()
        else:
            external_requests.append(url)
            route.abort()

    context.on("request", on_request)
    context.route("**/*", route_request)
    page = context.new_page()
    page.expose_function("mockInvoke", _handler(wizard, **handler_options))
    page.add_init_script(BRIDGE_SCRIPT)
    try:
        page.goto(f"{base}/index.html", wait_until="load")
        if click_primary_after is not None:
            page.locator("h1").filter(has_text=click_primary_after).wait_for(timeout=6000)
            page.locator('[data-slot="primary"]').click()
        selector, expected = wait_for
        page.locator(selector).filter(has_text=expected).first.wait_for(timeout=6000)
        if wait_primary is not None:
            page.locator('[data-slot="primary"]').filter(has_text=wait_primary).wait_for(
                timeout=6000
            )
            page.wait_for_function(
                "() => document.querySelector('[data-slot=\"primary\"]')"
                "?.getAttribute('aria-disabled') !== 'true'",
                timeout=6000,
            )
        if wait_secondary is not None:
            page.locator('[data-slot="secondary"]').filter(has_text=wait_secondary).wait_for(
                timeout=6000
            )
        settle(page)
        page.evaluate(SETTLE_SCRIPT)
        page.wait_for_timeout(150)
        path = output / f"{name}.png"
        page.screenshot(path=str(path), full_page=False, animations="disabled", caret="hide")
    finally:
        context.close()
    if external_requests:
        raise RuntimeError(
            "non-loopback request blocked: " + ", ".join(sorted(set(external_requests)))
        )
    return path


def run_browser(base: str, output: Path) -> int:
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright не установлен: выполните `uv sync`.")
        return 1

    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except PlaywrightError as exc:
            print("Chromium для Playwright не установлен.")
            print("Выполните: uv run playwright install chromium")
            print(str(exc).splitlines()[0])
            return 1
        try:
            captured = [
                capture(
                    browser,
                    base,
                    output,
                    "welcome",
                    {"step": 1},
                    wait_for=("h1", "Добро пожаловать в FreeProxyAPI"),
                    wait_primary="Начать",
                ),
                capture(
                    browser,
                    base,
                    output,
                    "service",
                    {"step": 1, "provider": None},
                    wait_for=(".provider-option__name", "DeepSeek"),
                    click_primary_after="Добро пожаловать в FreeProxyAPI",
                    wait_primary="Продолжить",
                ),
                capture(
                    browser,
                    base,
                    output,
                    "login-wait",
                    {"step": 3, "provider": "deepseek", "ready": True},
                    wait_for=(".status-row__text", "Ждём, пока вы войдёте…"),
                    auth_running=True,
                ),
                capture(
                    browser,
                    base,
                    output,
                    "browser-found",
                    {"step": 4, "provider": "deepseek", "auth": ["deepseek"], "ready": True},
                    wait_for=(".status-row__text", "Chromium найден."),
                    wait_primary="Дальше",
                ),
                capture(
                    browser,
                    base,
                    output,
                    "browser-missing",
                    {"step": 4, "provider": "deepseek", "auth": ["deepseek"], "ready": False},
                    wait_for=(".status-row__text", "Нужен Chrome или Chromium."),
                    wait_primary="Скачать Chromium",
                    wait_secondary="Проверить снова",
                ),
                capture(
                    browser,
                    base,
                    output,
                    "gateway-stopped",
                    {
                        "done": True,
                        "step": 5,
                        "provider": "deepseek",
                        "auth": ["deepseek"],
                        "ready": True,
                    },
                    wait_for=(".status-row__text", "Шлюз выключен. Нажмите «Запустить»."),
                    wait_primary="Запустить",
                ),
                capture(
                    browser,
                    base,
                    output,
                    "success",
                    {
                        "done": False,
                        "step": 5,
                        "provider": "deepseek",
                        "auth": ["deepseek"],
                        "ready": True,
                    },
                    wait_for=("h1", "Готово! Шлюз работает"),
                    wait_primary="Открыть чат",
                    gateway_up=True,
                ),
                capture(
                    browser,
                    base,
                    output,
                    "error",
                    {},
                    wait_for=(
                        ".status-row__text",
                        "Не удалось подготовить настройки. Проверьте папку данных и повторите.",
                    ),
                    wait_primary="Повторить",
                    wizard_error=("init_failed", "cannot prepare settings"),
                ),
            ]
        finally:
            browser.close()
    for path in captured:
        print(f"saved {path} ({path.stat().st_size // 1024} KiB)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "docs" / "images" / "desktop",
        help="directory for PNG screenshots (default: docs/images/desktop)",
    )
    args = parser.parse_args()
    output: Path = args.output
    output.mkdir(parents=True, exist_ok=True)

    server, thread, port = start_server()
    base = f"http://127.0.0.1:{port}"
    try:
        code = run_browser(base, output)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
