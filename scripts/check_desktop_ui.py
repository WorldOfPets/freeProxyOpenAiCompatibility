#!/usr/bin/env python
"""Check the committed Tauri launcher UI (desktop-ui/) behavior and layout.

Serves ``desktop-ui/`` over loopback, injects a fake ``__TAURI__.core.invoke``
bridge returning contract JSON envelopes, and drives Playwright Chromium
through: the first-run wizard (provider, login, deps including manual
fallback, download, final check writing ``wizard_completed``, open chat),
startup and stopped-gateway error paths, download busy/cancel paths, found
browser with tool-only dependency packages, and footer/button layout at
1180x780, 960x640 and 360x640. No gateway process, profile, secret or network
is used.

Usage:

    uv run python scripts/check_desktop_ui.py

Playwright's Chromium is required once:

    uv run playwright install chromium
"""

from __future__ import annotations

import contextlib
import functools
import http.server
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1] / "desktop-ui"
VIEWPORTS = ((1180, 780), (960, 640), (360, 640))

LAYOUT_JS = """
() => {
  const rect = (sel) => {
    const el = document.querySelector(sel);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return {
      right: r.right, bottom: r.bottom, width: r.width, height: r.height,
      scrollWidth: el.scrollWidth, clientWidth: el.clientWidth,
      visible: !el.hidden && cs.display !== "none" && cs.visibility !== "hidden" && r.width > 0,
    };
  };
  const main = document.getElementById("main");
  return {
    vw: window.innerWidth, vh: window.innerHeight,
    docScrollWidth: document.documentElement.scrollWidth,
    mainScrollWidth: main.scrollWidth, mainClientWidth: main.clientWidth,
    top: rect(".launcher-top"), footer: rect(".launcher-footer"),
    sheet: rect(".sheet"), primary: rect('[data-slot="primary"]'),
    back: rect('[data-slot="back"]'), secondary: rect('[data-slot="secondary"]'),
  };
}
"""


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        super().do_GET()


def start_server() -> tuple[http.server.ThreadingHTTPServer, threading.Thread, int]:
    handler = functools.partial(QuietHandler, directory=str(ROOT))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread, int(httpd.server_address[1])


def ok(command: str, data: Any) -> dict[str, Any]:
    return {"schema_version": 1, "ok": True, "command": command, "data": data, "warnings": []}


def err(command: str, code: str, message: str, details: dict[str, Any] | None = None) -> Any:
    error = {"code": code, "message": message, "hint": None, "details": details or {}}
    return {"schema_version": 1, "ok": False, "command": command, "error": error}


def wizard_ok(
    cmd: str, *, done: bool, step: int, provider: str | None, auth: list[str], ready: bool
) -> Any:
    data = {
        "completed": done,
        "step": step,
        "provider": provider,
        "auth_configured": auth,
        "browser_ready": ready,
    }
    return ok(cmd, data)


def browser_ok(cmd: str, ready: bool) -> Any:
    channel = "chromium" if ready else None
    version = "1.0" if ready else None
    return ok(cmd, {"available": ready, "channel": channel, "version": version})


def gateway_ok(cmd: str, *, up: bool = False, providers: list[dict[str, Any]] | None = None) -> Any:
    gateway = {"url": "http://127.0.0.1:8080", "up": up}
    return ok(cmd, {"gateway": gateway, "providers": providers or []})


class Report:
    def __init__(self) -> None:
        self.checks = 0
        self.scenarios = 0
        self.failures: list[str] = []
        self.scenario = ""

    def ok(self, condition: bool, label: str, detail: Any = None) -> bool:
        if condition:
            self.checks += 1
            return True
        suffix = f" -> {detail}" if detail is not None else ""
        message = f"{self.scenario}: {label}{suffix}"
        self.failures.append(message)
        print(f"  FAIL {message}")
        return False

    def equal(self, actual: Any, expected: Any, label: str) -> bool:
        return self.ok(actual == expected, label, f"actual={actual!r} expected={expected!r}")


def text(page: Any, selector: str) -> str:
    return str(page.locator(selector).first.inner_text()).strip()


def wait_for_text(page: Any, selector: str, value: str, timeout: int = 6000) -> None:
    page.locator(selector).filter(has_text=value).first.wait_for(timeout=timeout)


def wait_for_visible(page: Any, selector: str, timeout: int = 6000) -> None:
    page.locator(selector).first.wait_for(state="visible", timeout=timeout)


def settle(page: Any) -> None:
    page.evaluate(
        "() => document.fonts.ready.then(() => new Promise((r) => requestAnimationFrame(r)))"
    )


def run_scenario(
    browser: Any,
    base: str,
    report: Report,
    name: str,
    handler: Callable[[str, dict[str, Any]], Any],
    body: Callable[[Any, list[tuple[str, dict[str, Any]]]], None],
    *,
    width: int = 1180,
    height: int = 780,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    errors: list[str] = []
    report.scenario = name
    checks_before, failures_before = report.checks, len(report.failures)

    def bridge(command: str, args: dict[str, Any] | None = None) -> Any:
        recorded = args or {}
        calls.append((command, recorded))
        return handler(command, recorded)

    context = browser.new_context(viewport={"width": width, "height": height})
    page = context.new_page()
    page.expose_function("mockInvoke", bridge)
    page.add_init_script(
        "window.__TAURI__ = { core: { invoke: (c, a) => window.mockInvoke(c, a || {}) } };"
    )
    page.on(
        "console",
        lambda msg: errors.append(f"console: {msg.text}") if msg.type == "error" else None,
    )
    page.on("pageerror", lambda error: errors.append(f"pageerror: {error}"))

    def on_request(request: Any) -> None:
        url = request.url
        if not (url.startswith(base) or url.startswith(("data:", "blob:"))):
            errors.append(f"external request: {url}")

    context.on("request", on_request)
    try:
        page.goto(f"{base}/index.html", wait_until="load")
        body(page, calls)
    except Exception as exc:  # noqa: BLE001 - Playwright timeout/errors are the report
        first_line = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        report.failures.append(f"{name}: {first_line}")
        print(f"  FAIL {name}: {first_line}")
    finally:
        with contextlib.suppress(Exception):
            context.close()
    if errors:
        message = f"{name}: runtime errors: " + "; ".join(errors[:5])
        report.failures.append(message)
        print(f"  FAIL {message}")
    if len(report.failures) == failures_before:
        report.scenarios += 1
        print(f"PASS {name} ({report.checks - checks_before} checks)")
    report.scenario = ""


def scenario_wizard_flow(browser: Any, base: str, report: Report) -> None:
    s: dict[str, Any] = {"step": 1, "provider": None, "auth": [], "done": False}
    s.update(deps="idle", browser_ready=False, download="idle", finish=False)

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd,
                done=s["done"],
                step=s["step"],
                provider=s["provider"],
                auth=s["auth"],
                ready=s["browser_ready"],
            )
        if cmd == "settings_set":
            patch = args.get("patch") if isinstance(args.get("patch"), dict) else {}
            s["step"] = patch.get("wizard_step", s["step"])
            s["provider"] = patch.get("default_provider", s["provider"])
            s["done"] = s["done"] or patch.get("wizard_completed") is True
            return ok(cmd, {"saved": True})
        if cmd == "gateway_status":
            if args.get("options", {}).get("no_network"):
                providers = [{"id": pid, "enabled": True} for pid in ("qwen", "deepseek", "glm")]
                providers.append({"id": "disabled_one", "enabled": False})
                return gateway_ok(cmd, providers=providers)
            return gateway_ok(cmd, up=True)
        if cmd == "auth_login_start":
            s["auth"] = ["deepseek"]
            return ok(cmd, {"running": True, "provider": args["request"]["provider"]})
        if cmd == "job_state":
            job = args.get("job")
            if job == "browser_deps":
                if s["deps"] == "installing":
                    s["deps"] = "done"
                    result = ok("browser_deps", {"ok": True})
                    return ok(cmd, {"running": False, "result": result})
                return ok(cmd, {"running": False, "result": None})
            if job == "browser_download":
                if s["download"] != "running":
                    return ok(cmd, {"running": False, "result": None})
                if s["finish"]:
                    s["browser_ready"] = True
                    result = ok("browser_download", {"ok": True})
                    return ok(cmd, {"running": False, "result": result})
            return ok(cmd, {"running": True, "result": None})
        if cmd == "browser_status":
            return browser_ok(cmd, s["browser_ready"])
        if cmd == "browser_deps_check":
            if s["deps"] == "done":
                return ok(cmd, {"supported": True, "packages": [], "manual_command": None})
            packages = ["libnss3", "libatk1.0-0"]
            return ok(cmd, {"supported": True, "packages": packages, "manual_command": "apt"})
        if cmd == "browser_deps_install_start":
            s["deps"] = "installing"
            return ok(cmd, {"running": True})
        if cmd == "browser_download_start":
            s["download"], s["finish"] = "running", False
            return ok(cmd, {"running": True})
        if cmd == "download_progress":
            data = {"kind": "browser", "state": "downloading"}
            data.update(downloaded_bytes=250_000, total_bytes=1_000_000)
            return ok(cmd, data)
        if cmd == "gateway_start":
            return ok(cmd, {"pid": 1, "origin": "http://127.0.0.1:8080", "action": "started"})
        if cmd == "open_ui":
            return ok(cmd, {"url": "http://127.0.0.1:8080/ui/chat"})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        page.locator("h1").filter(has_text="Добро пожаловать").wait_for(timeout=6000)
        report.equal(text(page, "h1"), "Добро пожаловать в FreeProxyAPI", "step 1 heading")
        report.equal(text(page, "[data-top-step]"), "Шаг 1 из 5", "step 1 top label")
        report.equal(page.locator(".step-rail li").count(), 5, "step rail items")
        current = page.locator('.step-rail li[aria-current="step"]').count()
        report.equal(current, 1, "current step")
        report.equal(text(page, '[data-slot="primary"]'), "Начать", "step 1 primary")
        hidden = page.locator('[data-slot="back"]').is_hidden()
        hidden = hidden and page.locator('[data-slot="secondary"]').is_hidden()
        report.ok(hidden, "step 1 back/secondary hidden")

        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, "h1", "Выберите сервис")
        labels = page.locator(".provider-option__name").all_inner_texts()
        report.equal(labels, ["DeepSeek", "Qwen", "GLM"], "provider labels filtered and sorted")
        checked = page.locator(".provider-option input:checked").get_attribute("value")
        report.equal(checked, "deepseek", "default provider choice")
        first_option = page.locator(".provider-option").first.inner_text()
        report.ok("Рекомендуем" in first_option, "DeepSeek recommended tag")
        report.equal(text(page, '[data-slot="primary"]'), "Продолжить", "step 2 primary")

        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, "h1", "Войдите в DeepSeek в браузере")
        wait_for_text(page, ".status-row__text", "Вход выполнен.")
        report.equal(text(page, '[data-slot="primary"]'), "Дальше", "step 3 ready primary")
        pill_state = page.locator(".status-pill").get_attribute("data-state")
        report.equal(pill_state, "ok", "step 3 success pill")

        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, "h1", "Браузер для входа")
        wait_for_text(page, '[data-slot="primary"]', "Установить библиотеки")
        warning = page.locator(".inline-warning").filter(has_text="Chromium не запустится")
        report.ok(warning.is_visible(), "missing libs warning visible")
        page.locator("details.deps-details summary").click()
        packages = page.locator("details.deps-details li").all_inner_texts()
        report.equal(packages, ["libnss3", "libatk1.0-0"], "missing package list")
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, '[data-slot="secondary"]', "Отменить установку")
        report.equal(text(page, '[data-slot="primary"]'), "Устанавливаем…", "deps install primary")
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium", timeout=8000)
        report.ok(warning.is_hidden(), "deps warning hidden after install")

        page.locator('[data-slot="primary"]').click()
        wait_for_visible(page, '[role="progressbar"][aria-valuenow]')
        report.equal(text(page, ".progress-line"), "Скачано 244,1 КБ из 976,6 КБ", "progress text")
        report.equal(text(page, '[data-slot="secondary"]'), "Отменить загрузку", "cancel slot")
        s["finish"] = True
        wait_for_text(page, ".status-row__text", "Chromium найден.", timeout=8000)
        wait_for_text(page, '[data-slot="primary"]', "Дальше")
        done_text = text(page, '[data-progress-slot="true"]')
        report.ok("Chromium сохранён в кэше Playwright." in done_text, "download done message")

        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, "h1", "Готово! Шлюз работает")
        wait_for_text(page, '[data-slot="primary"]', "Открыть чат")
        report.equal(text(page, ".api-row code"), "http://127.0.0.1:8080/v1", "API url")
        tags = page.locator(".check-row .tag").all_inner_texts()
        report.equal(tags, ["Готово", "Готово", "Готово"], "step 5 check tags")
        report.ok(s["done"], "wizard_completed saved on success")

        page.locator('[data-slot="primary"]').click()
        wait_for_visible(page, ".loading-line")
        opening = [a for c, a in calls if c == "open_ui"]
        report.equal(opening, [{"request": {"screen": "chat"}}], "open chat calls open_ui")

    run_scenario(browser, base, report, "wizard-flow", handler, body)


def scenario_startup_and_gateway(browser: Any, base: str, report: Report) -> None:
    s = {"wizard": 0, "gateway": 0, "starts": 0}

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            s["wizard"] += 1
            if s["wizard"] == 1:
                return err(cmd, "init_failed", "raw english init failure")
            return wizard_ok(
                cmd, done=True, step=5, provider="deepseek", auth=["deepseek"], ready=True
            )
        if cmd == "gateway_status":
            s["gateway"] += 1
            if s["gateway"] == 1:
                return err(cmd, "backend_timeout", "raw english gateway timeout")
            return gateway_ok(cmd)
        if cmd == "gateway_start":
            s["starts"] += 1
            if s["starts"] == 1:
                return err(cmd, "port_in_use", "raw english port busy", {"port": 9090})
            return ok(cmd, {"pid": 2, "origin": "http://127.0.0.1:8080", "action": "started"})
        if cmd == "open_ui":
            return ok(cmd, {"url": "http://127.0.0.1:8080/ui"})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        page.locator(".status-pill").wait_for(timeout=6000)
        report.equal(text(page, ".status-pill"), "Ошибка", "init_failed pill")
        expected_init = "Не удалось подготовить настройки. Проверьте папку данных и повторите."
        report.equal(text(page, ".status-row__text"), expected_init, "init_failed russian detail")
        report.ok("raw english" not in page.locator("body").inner_text(), "raw init error hidden")
        report.equal(text(page, '[data-slot="primary"]'), "Повторить", "error retry primary")

        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, ".status-row__text", "Шлюз не ответил вовремя")
        expected_gw = "Шлюз не ответил вовремя. Попробуйте ещё раз."
        report.equal(text(page, ".status-row__text"), expected_gw, "backend_timeout detail")
        report.ok(
            "raw english" not in page.locator("body").inner_text(), "raw gateway error hidden"
        )

        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, ".status-pill", "Остановлен")
        state = page.locator(".status-pill").get_attribute("data-state")
        report.equal(state, "idle", "stopped pill state")
        expected_stopped = "Шлюз выключен. Нажмите «Запустить»."
        report.equal(text(page, ".status-row__text"), expected_stopped, "stopped detail")
        report.equal(text(page, '[data-slot="primary"]'), "Запустить", "stopped primary")

        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, ".status-pill", "Порт занят")
        expected_port = "Порт 9090 занят. Освободите его и нажмите «Запустить»."
        report.equal(text(page, ".status-row__text"), expected_port, "port in use detail")
        report.ok("raw english" not in page.locator("body").inner_text(), "raw port error hidden")
        busy = page.locator('[data-slot="primary"]').get_attribute("aria-busy")
        report.ok(busy is None, "primary not stuck busy after error")

        page.locator('[data-slot="primary"]').click()
        wait_for_visible(page, ".loading-line")
        opening = [a for c, a in calls if c == "open_ui"]
        report.equal(opening, [{"request": {"screen": "home"}}], "start success opens home")
        report.equal(s["starts"], 2, "gateway_start attempts")

    run_scenario(browser, base, report, "startup-errors-stopped-gateway", handler, body)


def scenario_download_busy_cancel(browser: Any, base: str, report: Report) -> None:
    s = {"mode": "busy", "phase": "idle", "cancel": False, "polls": 0, "ready": False}

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd, done=False, step=4, provider="deepseek", auth=["deepseek"], ready=s["ready"]
            )
        if cmd == "browser_status":
            return browser_ok(cmd, s["ready"])
        if cmd == "browser_deps_check":
            return ok(cmd, {"supported": False, "packages": [], "manual_command": None})
        if cmd == "job_state":
            if args.get("job") != "browser_download":
                return ok(cmd, {"running": False, "result": None})
            if s["phase"] == "cancel":
                if not s["cancel"]:
                    return ok(cmd, {"running": True, "result": None})
                result = err("browser_download", "download_cancelled", "cancelled")
                return ok(cmd, {"running": False, "result": result})
            if s["phase"] == "run":
                s["polls"] += 1
                if s["polls"] >= 2:
                    s["ready"] = True
                    result = ok("browser_download", {"ok": True})
                    return ok(cmd, {"running": False, "result": result})
                return ok(cmd, {"running": True, "result": None})
            # A stale successful job result must not be consumed after a busy error.
            return ok(cmd, {"running": False, "result": ok("browser_download", {"ok": True})})
        if cmd == "download_progress":
            data = {"kind": "browser", "state": "downloading"}
            data.update(downloaded_bytes=1024, total_bytes=4096)
            return ok(cmd, data)
        if cmd == "browser_download_start":
            if s["mode"] == "busy":
                s["mode"] = "cancel"
                return err(cmd, "download_busy", "another download already running")
            if s["mode"] == "cancel":
                s["phase"], s["cancel"] = "cancel", False
                return ok(cmd, {"running": True})
            s["phase"], s["polls"] = "run", 0
            return ok(cmd, {"running": True})
        if cmd == "download_cancel":
            s["cancel"] = True
            return ok(cmd, {"cancelled": True})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        wait_for_text(page, "h1", "Браузер для входа")
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium")
        before = len(calls)
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, ".error-region .inline-warning", "Другая загрузка уже идёт")
        polled = [c for c, _a in calls[before:]]
        report.equal(polled, ["browser_download_start"], "busy error does not poll stale job")
        report.ok(page.locator(".progress-line").count() == 0, "busy error leaves slot empty")
        report.equal(text(page, '[data-slot="primary"]'), "Скачать Chromium", "busy primary")
        busy = page.locator('[data-slot="primary"]').get_attribute("aria-busy")
        report.ok(busy is None, "busy primary not stuck")

        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, '[data-slot="secondary"]', "Отменить загрузку")
        page.locator('[data-slot="secondary"]').click()
        wait_for_text(page, ".progress-line", "Загрузка отменена. Можно скачать заново.")
        report.equal(text(page, '[data-slot="primary"]'), "Скачать Chromium", "cancelled primary")
        report.equal(
            text(page, '[data-slot="secondary"]'), "Проверить снова", "cancelled secondary"
        )
        error_text = page.locator(".error-region").inner_text().strip()
        report.equal(error_text, "", "cancelled error region empty")
        report.ok(any(c == "download_cancel" for c, _a in calls), "download_cancel invoked")

        s["mode"] = "run"
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, ".status-row__text", "Chromium найден.", timeout=8000)
        wait_for_text(page, '[data-slot="primary"]', "Дальше")
        done_text = text(page, '[data-progress-slot="true"]')
        report.ok("Chromium сохранён в кэше Playwright." in done_text, "retry success message")
        warnings = page.locator(".error-region .inline-warning").count()
        report.equal(warnings, 0, "busy warning cleared after retry")

    run_scenario(browser, base, report, "download-busy-cancel", handler, body)


def scenario_found_browser_with_deps(browser: Any, base: str, report: Report) -> None:
    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd, done=False, step=4, provider="deepseek", auth=["deepseek"], ready=True
            )
        if cmd == "browser_status":
            return ok(cmd, {"available": True, "channel": "chrome", "version": "138.0"})
        if cmd == "browser_deps_check":
            return ok(
                cmd,
                {
                    "supported": True,
                    "packages": ["xvfb", "fonts-noto-color-emoji"],
                    "manual_command": "sudo apt-get install -y xvfb fonts-noto-color-emoji",
                },
            )
        if cmd == "settings_set":
            return ok(cmd, {"saved": True})
        if cmd == "job_state":
            return ok(cmd, {"running": False, "result": None})
        if cmd == "gateway_status":
            return gateway_ok(cmd, up=True)
        if cmd == "gateway_start":
            return err(cmd, "backend_unavailable", "step 5 gateway start is not part of this test")
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        page.locator("h1").filter(has_text="Браузер для входа").wait_for(timeout=6000)
        wait_for_text(page, ".status-row__text", "Chrome найден.")
        report.equal(text(page, '[data-slot="primary"]'), "Дальше", "found browser primary")
        report.equal(
            text(page, '[data-slot="secondary"]'), "Проверить снова", "found browser secondary"
        )
        warning = page.locator(".warning-region .inline-warning").filter(
            has_text="Chromium не запустится"
        )
        report.ok(warning.is_hidden(), "deps warning hidden for found browser")
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, "[data-top-step]", "Шаг 5 из 5")
        saved = [
            args
            for cmd, args in calls
            if cmd == "settings_set" and args.get("patch", {}).get("wizard_step") == 5
        ]
        report.equal(saved, [{"patch": {"wizard_step": 5}}], "found browser advances to step 5")

    run_scenario(browser, base, report, "found-browser-with-deps", handler, body)


def scenario_deps_manual_fallback(browser: Any, base: str, report: Report) -> None:
    s: dict[str, Any] = {"started": False, "polls": 0}

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd, done=False, step=4, provider="deepseek", auth=["deepseek"], ready=False
            )
        if cmd == "browser_status":
            return browser_ok(cmd, False)
        if cmd == "browser_deps_check":
            return ok(
                cmd,
                {
                    "supported": True,
                    "packages": ["libnss3"],
                    "manual_command": "sudo apt-get install -y libnss3",
                },
            )
        if cmd == "browser_deps_install_start":
            s["started"] = True
            return ok(cmd, {"running": True})
        if cmd == "job_state":
            if args.get("job") == "browser_deps":
                if not s["started"]:
                    return ok(cmd, {"running": False, "result": None})
                s["polls"] += 1
                if s["polls"] == 1:
                    return ok(cmd, {"running": True, "result": None})
                return ok(
                    cmd,
                    {
                        "running": False,
                        "result": ok(
                            "browser_deps_install",
                            {
                                "supported": False,
                                "manual_command": "python -m playwright install-deps chromium",
                            },
                        ),
                    },
                )
            return ok(cmd, {"running": False, "result": None})
        if cmd == "settings_set":
            return ok(cmd, {"saved": True})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        page.locator("h1").filter(has_text="Браузер для входа").wait_for(timeout=6000)
        wait_for_text(page, '[data-slot="primary"]', "Установить библиотеки")
        warning = page.locator(".warning-region .inline-warning").filter(
            has_text="Chromium не запустится"
        )
        report.ok(warning.is_visible(), "deps warning before unsupported install")
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium", timeout=8000)
        report.equal(
            text(page, '[data-slot="primary"]'), "Скачать Chromium", "manual fallback primary"
        )
        report.equal(
            text(page, '[data-slot="secondary"]'), "Проверить снова", "manual fallback secondary"
        )
        report.ok(warning.is_visible(), "manual fallback warning visible")
        report.ok(
            "python -m playwright install-deps chromium" in text(page, ".warning-region"),
            "manual command shown",
        )
        report.ok(
            page.locator(".warning-region .copy-button").count() >= 1,
            "manual command copy button",
        )
        report.equal(page.locator(".error-region").inner_text().strip(), "", "fallback error empty")

    run_scenario(browser, base, report, "deps-manual-fallback", handler, body)


def scenario_deps_check_manual_fallback(browser: Any, base: str, report: Report) -> None:
    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd, done=False, step=4, provider="deepseek", auth=["deepseek"], ready=False
            )
        if cmd == "browser_status":
            return browser_ok(cmd, False)
        if cmd == "browser_deps_check":
            return ok(
                cmd,
                {
                    "supported": False,
                    "packages": [],
                    "manual_command": "python -m playwright install-deps chromium",
                },
            )
        if cmd == "job_state":
            return ok(cmd, {"running": False, "result": None})
        if cmd == "settings_set":
            return ok(cmd, {"saved": True})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        page.locator("h1").filter(has_text="Браузер для входа").wait_for(timeout=6000)
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium")
        warning = page.locator(".warning-region .inline-warning").filter(
            has_text="Chromium не запустится"
        )
        report.ok(warning.is_visible(), "manual check warning visible")
        report.ok(
            "python -m playwright install-deps chromium" in text(page, ".warning-region"),
            "manual check command shown",
        )
        report.equal(
            text(page, '[data-slot="primary"]'), "Скачать Chromium", "unsupported distro primary"
        )
        report.ok(
            page.locator(".warning-region .copy-button").count() >= 1,
            "manual check copy button",
        )

    run_scenario(browser, base, report, "deps-check-manual-fallback", handler, body)


def scenario_layout(browser: Any, base: str, report: Report, width: int, height: int) -> None:
    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(cmd, done=False, step=2, provider=None, auth=[], ready=False)
        if cmd == "settings_set":
            return ok(cmd, {"saved": True})
        if cmd == "gateway_status":
            if args.get("options", {}).get("no_network"):
                providers = [{"id": pid, "enabled": True} for pid in ("deepseek", "qwen", "glm")]
                return gateway_ok(cmd, providers=providers)
            return gateway_ok(cmd)
        if cmd == "auth_login_start":
            return ok(cmd, {"running": True, "provider": "deepseek"})
        if cmd == "job_state":
            return ok(cmd, {"running": True, "result": None})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        page.locator(".provider-option").first.wait_for(timeout=6000)
        settle(page)
        first = page.evaluate(LAYOUT_JS)
        check_layout(report, first, "step2")
        page.locator('[data-slot="primary"]:not([aria-disabled])').wait_for(timeout=6000)
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, '[data-slot="primary"]', "Проверить снова")
        settle(page)
        second = page.evaluate(LAYOUT_JS)
        check_layout(report, second, "step3", first["primary"]["height"])

    run_scenario(
        browser, base, report, f"layout-{width}x{height}", handler, body, width=width, height=height
    )


def check_layout(
    report: Report,
    box: dict[str, Any],
    label: str,
    expected_height: float | None = None,
) -> None:
    primary = box["primary"]
    fits = box["docScrollWidth"] <= box["vw"] and box["mainScrollWidth"] <= box["mainClientWidth"]
    report.ok(fits, f"{label}: no horizontal overflow", f"scroll={box['docScrollWidth']}")
    inside = box["sheet"]["right"] <= box["vw"] + 0.5 and box["footer"]["bottom"] <= box["vh"] + 0.5
    report.ok(inside, f"{label}: sheet and footer inside viewport")
    visible = (
        primary["visible"]
        and primary["right"] <= box["vw"] + 0.5
        and primary["bottom"] <= box["vh"] + 0.5
    )
    report.ok(visible, f"{label}: primary visible inside viewport")
    report.ok(abs(primary["height"] - 36) <= 1, f"{label}: primary height 36px", primary["height"])
    report.ok(primary["scrollWidth"] <= primary["clientWidth"], f"{label}: primary label fits")
    if expected_height is not None:
        stable = abs(primary["height"] - expected_height) <= 1
        report.ok(stable, f"{label}: button slot height stable")
    for slot in ("back", "secondary"):
        item = box[slot]
        if item and item["visible"]:
            slot_fits = abs(item["height"] - primary["height"]) <= 1
            slot_fits = slot_fits and item["scrollWidth"] <= item["clientWidth"]
            report.ok(slot_fits, f"{label}: {slot} height and label fit", item["height"])
    if box["vw"] >= 700:
        wide = abs(primary["width"] - 200) <= 1 and abs(box["footer"]["height"] - 64) <= 1
        if box["back"]["visible"]:
            wide = wide and abs(box["back"]["width"] - 112) <= 1
        report.ok(wide, f"{label}: desktop slot and footer widths", primary["width"])
    report.ok(abs(box["top"]["height"] - 56) <= 1, f"{label}: top strip 56px", box["top"]["height"])


def main() -> int:
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright не установлен: выполните `uv sync`.")
        return 1
    if not (ROOT / "index.html").is_file():
        print(f"Не найден desktop-ui/index.html: {ROOT}")
        return 1

    report = Report()
    server, thread, port = start_server()
    base = f"http://127.0.0.1:{port}"
    try:
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch()
            except PlaywrightError as exc:
                print("Chromium для Playwright не установлен.")
                print("Выполните: uv run playwright install chromium")
                print(str(exc).splitlines()[0])
                return 1
            try:
                scenario_wizard_flow(browser, base, report)
                scenario_startup_and_gateway(browser, base, report)
                scenario_download_busy_cancel(browser, base, report)
                scenario_found_browser_with_deps(browser, base, report)
                scenario_deps_manual_fallback(browser, base, report)
                scenario_deps_check_manual_fallback(browser, base, report)
                for width, height in VIEWPORTS:
                    scenario_layout(browser, base, report, width, height)
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    if report.failures:
        print(f"\nDesktop UI check failed: {len(report.failures)} problem(s).")
        return 1
    print(f"\nDesktop UI check passed: {report.scenarios} scenarios, {report.checks} checks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
