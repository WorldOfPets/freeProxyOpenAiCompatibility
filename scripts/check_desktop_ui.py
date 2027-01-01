#!/usr/bin/env python
"""Check the committed Tauri launcher UI (desktop-ui/) behavior and layout.

Serves ``desktop-ui/`` over loopback, injects a fake ``__TAURI__.core.invoke``
bridge returning contract JSON envelopes, and drives Playwright Chromium
through: the first-run wizard (provider, login, deps including manual
fallback, download, final check writing ``wizard_completed``, open chat),
startup and stopped-gateway error paths with footer/status layout stability
at every transition, download busy/cancel paths, found browser with tool-only
dependency packages (skipping ``browser_deps_check``), download success
skipping dependency checks, download browser-check errors, manual fallback
persistence and expiry, dependency/browser error cleanup, browser found during
install, optional browser step skip (step 4 link, step 5 warning, continue
without browser, pending-transition guards, save error recovery, normal
found-browser path unchanged), and footer/button layout at 1180x780, 960x640,
360x640, 768x900 and 1440x900. No gateway process, profile, secret or network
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
import json
import re
import shlex
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1] / "desktop-ui"
VIEWPORTS = ((1180, 780), (960, 640), (360, 640), (768, 900), (1440, 900))


def _desktop_storage_key() -> str:
    source = (ROOT / "app.js").read_text(encoding="utf-8")
    match = re.search(r'const DEPS_MANUAL_STORAGE_KEY = "([^"]+)";', source)
    assert match is not None, "DEPS_MANUAL_STORAGE_KEY missing from desktop-ui/app.js"
    return match.group(1)


def _desktop_manual_ttl_ms() -> int:
    source = (ROOT / "app.js").read_text(encoding="utf-8")
    match = re.search(r"const DEPS_MANUAL_TTL_MS = (\d+) \* 60 \* 1000;", source)
    assert match is not None, "DEPS_MANUAL_TTL_MS missing from desktop-ui/app.js"
    return int(match.group(1)) * 60 * 1000


DEPS_MANUAL_STORAGE_KEY = _desktop_storage_key()
DEPS_MANUAL_TTL_MS = _desktop_manual_ttl_ms()
DEPS_MANUAL_EXPIRED_MS = DEPS_MANUAL_TTL_MS + 60_000
PLAYWRIGHT_MANUAL_COMMAND = shlex.join(
    [sys.executable, "-I", "-m", "playwright", "install-deps", "chromium"]
)


def apt_manual_command(packages: list[str]) -> str:
    return shlex.join(["sudo", "apt-get", "install", "-y", "--no-install-recommends", *packages])


LAYOUT_JS = """
() => {
  const rect = (sel) => {
    const el = document.querySelector(sel);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return {
      x: r.x + window.scrollX, y: r.y + window.scrollY,
      right: r.right, bottom: r.bottom, width: r.width, height: r.height,
      scrollWidth: el.scrollWidth, clientWidth: el.clientWidth,
      visible: !el.hidden && cs.display !== "none" && cs.visibility !== "hidden" && r.width > 0,
    };
  };
  const main = document.getElementById("main");
  const pillLabel = document.querySelector(".status-row .status-pill .status-pill__label");
  return {
    vw: window.innerWidth, vh: window.innerHeight,
    docScrollWidth: document.documentElement.scrollWidth,
    mainScrollWidth: main.scrollWidth, mainClientWidth: main.clientWidth,
    top: rect(".launcher-top"), footer: rect(".launcher-footer"),
    sheet: rect(".sheet"), primary: rect('[data-slot="primary"]'),
    back: rect('[data-slot="back"]'), secondary: rect('[data-slot="secondary"]'),
    statusRow: rect(".status-row"), pill: rect(".status-row .status-pill"),
    loadingLine: rect(".loading-line"),
    pillLabel: pillLabel ? pillLabel.textContent || "" : "",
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


def auth_job_ok(cmd: str, provider: str) -> Any:
    result = ok("auth login", {"providers": [{"provider": provider}]})
    return ok(cmd, {"running": False, "result": result})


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
            self.ok(False, f"{label}: not enough states to compare")
            return
        passed = True
        max_delta = {axis: 0.0 for axis in axes}
        problems: list[str] = []
        for key in keys:
            missing = [name for name, state in states.items() if not state.get(key)]
            if missing:
                self.ok(False, f"{label}: {key} missing in {', '.join(missing)}")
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
            self.ok(False, f"{label}: " + "; ".join(problems))
            passed = False
        if passed:
            parts = " ".join(f"d{axis[:1]}={max_delta[axis]:.2f}" for axis in axes)
            self.ok(True, label)
            print(f"  ok   {self.scenario}: {label}: {parts}")


def click_and_capture(page: Any, selector: str, layout_js: str = LAYOUT_JS) -> dict[str, Any]:
    result = page.evaluate(
        f"""() => {{
          const node = document.querySelector({json.dumps(selector)});
          if (!node) return null;
          node.click();
          const measure = {layout_js};
          return measure();
        }}"""
    )
    return result if isinstance(result, dict) else {}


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
    hang_commands: tuple[str, ...] = (),
    defer_commands: tuple[str, ...] = (),
    init_script: str = "",
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    errors: list[str] = []
    report.scenario = name
    checks_before, failures_before = report.checks, len(report.failures)

    def bridge(command: str, args: dict[str, Any] | None = None) -> Any:
        recorded = args or {}
        if command == "__hung_command__":
            actual = str(recorded.get("command") or "")
            actual_args = recorded.get("args") if isinstance(recorded.get("args"), dict) else {}
            calls.append((actual, actual_args))
            return ok(actual, {"hung": True})
        calls.append((command, recorded))
        return handler(command, recorded)

    context = browser.new_context(viewport={"width": width, "height": height})
    page = context.new_page()
    page.expose_function("mockInvoke", bridge)
    page.add_init_script(
        f"window.__hangCommands = {json.dumps(list(hang_commands))};"
        f"window.__deferCommands = {json.dumps(list(defer_commands))};"
        "window.__deferredInvokes = [];"
        "window.__releaseDeferred = (command) => {"
        "const index = window.__deferredInvokes.findIndex((item) => item.command === command);"
        "if (index < 0) return false;"
        "const item = window.__deferredInvokes.splice(index, 1)[0];"
        "item.resolve(); return true; };"
        "window.__TAURI__ = { core: { invoke: (c, a) => { "
        "if (window.__hangCommands.includes(c)) { "
        "window.mockInvoke('__hung_command__', { command: c, args: a || {} }); "
        "return new Promise(() => {}); } "
        "if (window.__deferCommands.includes(c)) { "
        "window.__deferCommands = window.__deferCommands.filter((item) => item !== c); "
        "return new Promise((resolve) => { window.__deferredInvokes.push({ "
        "command: c, args: a || {}, resolve: () => { "
        "Promise.resolve(window.mockInvoke(c, a || {})).then(resolve); } }); }); } "
        "return window.mockInvoke(c, a || {}); } } };"
    )
    if init_script:
        page.add_init_script(init_script)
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
    s.update(deps="idle", browser_ready=True, download="idle", finish=False)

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
            if job == "auth" and s["auth"]:
                return auth_job_ok(cmd, s["auth"][0])
            if job == "browser_deps":
                if s["deps"] == "installing":
                    s["deps"] = "done"
                    result = ok("browser deps-install", {"installed": True, "supported": True})
                    return ok(cmd, {"running": False, "result": result})
                return ok(cmd, {"running": False, "result": None})
            if job == "browser_download":
                if s["download"] != "running":
                    return ok(cmd, {"running": False, "result": None})
                if s["finish"]:
                    s["browser_ready"] = True
                    result = ok(
                        "browser download",
                        {"installed": True, "available": True, "channel": "chromium"},
                    )
                    return ok(cmd, {"running": False, "result": result})
            return ok(cmd, {"running": True, "result": None})
        if cmd == "browser_status":
            return browser_ok(cmd, s["browser_ready"])
        if cmd == "browser_deps_check":
            if s["deps"] == "done":
                return ok(cmd, {"supported": True, "packages": [], "manual_command": None})
            packages = ["libnss3", "libatk1.0-0"]
            return ok(
                cmd,
                {
                    "supported": True,
                    "packages": packages,
                    "manual_command": apt_manual_command(packages),
                },
            )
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
        wait_for_text(page, ".status-row__text", "Chromium найден.")
        report.ok(
            page.locator("[data-skip-browser]").is_hidden(),
            "browser present: skip link hidden",
        )
        report.equal(
            text(page, '[data-slot="primary"]'), "Дальше", "browser present: step 4 primary"
        )
        report.equal(
            [cmd for cmd, _ in calls if cmd == "browser_deps_check"],
            [],
            "browser present: step 4 skips browser_deps_check",
        )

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


def scenario_clean_profile_without_browser(browser: Any, base: str, report: Report) -> None:
    s: dict[str, Any] = {
        "step": 1,
        "provider": None,
        "auth": [],
        "done": False,
        "browser_ready": False,
        "deps": "idle",
        "deps_finish": False,
        "download": "idle",
        "finish": False,
        "fail_setup_save": True,
        "fail_skip_save": True,
        "fail_back_save": True,
    }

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
            if patch.get("wizard_step") == 4 and s["fail_setup_save"]:
                return err(cmd, "settings_error", "raw setup save failure")
            if patch.get("wizard_step") == 5 and s["fail_skip_save"]:
                s["fail_skip_save"] = False
                return err(cmd, "settings_error", "raw skip save failure")
            if patch.get("wizard_step") == 2 and s["step"] == 3 and s["fail_back_save"]:
                return err(cmd, "settings_error", "raw back save failure")
            s["step"] = patch.get("wizard_step", s["step"])
            s["provider"] = patch.get("default_provider", s["provider"])
            s["done"] = s["done"] or patch.get("wizard_completed") is True
            return ok(cmd, {"saved": True})
        if cmd == "gateway_status":
            if args.get("options", {}).get("no_network"):
                providers = [{"id": pid, "enabled": True} for pid in ("qwen", "deepseek", "glm")]
                return gateway_ok(cmd, providers=providers)
            return gateway_ok(cmd, up=True)
        if cmd == "auth_login_start":
            s["auth"] = ["deepseek"]
            return ok(cmd, {"running": True, "provider": args["request"]["provider"]})
        if cmd == "job_state":
            job = args.get("job")
            if job == "auth" and s["auth"]:
                return auth_job_ok(cmd, s["auth"][0])
            if job == "browser_deps":
                if s["deps"] != "installing":
                    return ok(cmd, {"running": False, "result": None})
                if not s["deps_finish"]:
                    return ok(cmd, {"running": True, "result": None})
                s["deps"] = "done"
                result = ok("browser deps-install", {"installed": True, "supported": True})
                return ok(cmd, {"running": False, "result": result})
            if job == "browser_download":
                if s["download"] != "running":
                    return ok(cmd, {"running": False, "result": None})
                if s["finish"]:
                    s["browser_ready"] = True
                    result = ok(
                        "browser download",
                        {"installed": True, "available": True, "channel": "chromium"},
                    )
                    return ok(cmd, {"running": False, "result": result})
                return ok(cmd, {"running": True, "result": None})
            return ok(cmd, {"running": True, "result": None})
        if cmd == "browser_status":
            return browser_ok(cmd, s["browser_ready"])
        if cmd == "browser_deps_check":
            if s["deps"] == "done":
                return ok(cmd, {"supported": True, "packages": [], "manual_command": None})
            packages = ["libnss3", "libatk1.0-0"]
            return ok(
                cmd,
                {
                    "supported": True,
                    "packages": packages,
                    "manual_command": apt_manual_command(packages),
                },
            )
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
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, "h1", "Выберите сервис")
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, "h1", "Войдите в DeepSeek в браузере")
        wait_for_text(
            page,
            ".status-row__text",
            "Браузер не найден. Настройте браузер, чтобы войти в сервис.",
        )
        report.equal(text(page, ".status-pill"), "Нужен браузер", "clean: missing browser pill")
        report.equal(
            page.locator(".status-pill").get_attribute("data-state"),
            "warn",
            "clean: missing browser pill state",
        )
        report.equal(
            text(page, '[data-slot="primary"]'), "Настроить браузер", "clean: browser setup primary"
        )
        report.ok(
            page.locator('[data-slot="secondary"]').is_hidden(),
            "clean: secondary hidden on missing browser",
        )
        report.ok(
            "Chrome или Chromium" in text(page, ".sheet__body"),
            "clean: step 3 explains browser requirement",
        )
        report.ok(
            all(cmd != "auth_login_start" for cmd, _ in calls),
            "clean: no doomed login attempt without browser",
        )

        page.locator('[data-slot="back"]').click()
        wait_for_text(
            page,
            "[data-transition-error]",
            "Не удалось сохранить настройки. Проверьте приложение и повторите.",
        )
        page.wait_for_timeout(1200)
        report.equal(
            text(page, ".status-row__text"),
            "Браузер не найден. Настройте браузер, чтобы войти в сервис.",
            "clean: failed back without browser keeps missing-browser status",
        )
        report.equal(
            text(page, ".status-pill"),
            "Нужен браузер",
            "clean: failed back without browser keeps missing-browser pill",
        )
        report.equal(s["step"], 3, "clean: failed back persists no step")

        page.locator('[data-slot="primary"]').click()
        wait_for_text(
            page,
            "[data-transition-error]",
            "Не удалось сохранить настройки. Проверьте приложение и повторите.",
        )
        report.equal(
            text(page, "h1"),
            "Войдите в DeepSeek в браузере",
            "clean: setup save error stays on step 3",
        )
        report.equal(s["step"], 3, "clean: setup save error does not persist step 4")
        report.ok(
            "raw setup save failure" not in page.locator("body").inner_text(),
            "clean: raw setup save error hidden",
        )
        report.ok(
            page.locator('[data-slot="primary"]').get_attribute("aria-busy") is None
            and page.locator('[data-slot="primary"]').get_attribute("aria-disabled") is None,
            "clean: primary re-enabled after setup save error",
        )

        s["fail_setup_save"] = False
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, "h1", "Браузер для входа")
        report.equal(s["step"], 4, "clean: browser setup link saves wizard_step 4")
        report.ok(
            {"wizard_step": 4}
            in [args.get("patch") for cmd, args in calls if cmd == "settings_set"],
            "clean: browser setup link persists wizard_step 4",
        )
        wait_for_text(page, '[data-slot="primary"]', "Установить библиотеки")

        page.locator('[data-slot="back"]').click()
        wait_for_text(page, "h1", "Войдите в DeepSeek в браузере")
        wait_for_text(
            page,
            ".status-row__text",
            "Браузер не найден. Настройте браузер, чтобы войти в сервис.",
        )
        report.equal(s["step"], 3, "clean: step 4 back returns to step 3")

        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, "h1", "Браузер для входа")
        wait_for_text(page, '[data-slot="primary"]', "Установить библиотеки")
        warning = page.locator(".inline-warning").filter(has_text="Chromium не запустится")
        report.ok(warning.is_visible(), "clean: missing libs warning visible")
        page.locator("details.deps-details summary").click()
        packages = page.locator("details.deps-details li").all_inner_texts()
        report.equal(packages, ["libnss3", "libatk1.0-0"], "clean: missing package list")
        page.locator("[data-skip-browser]").click()
        wait_for_text(
            page,
            "[data-transition-error]",
            "Не удалось сохранить настройки. Проверьте приложение и повторите.",
        )
        page.locator('[data-slot="primary"]').click()
        report.equal(
            page.locator("[data-transition-error]").count(),
            0,
            "clean: starting deps install clears stale transition error",
        )
        wait_for_text(page, '[data-slot="secondary"]', "Отменить установку")
        report.equal(
            text(page, '[data-slot="primary"]'), "Устанавливаем…", "clean: deps install primary"
        )
        page.wait_for_timeout(700)
        report.equal(
            text(page, '[data-slot="primary"]'),
            "Устанавливаем…",
            "clean: deps install state persists while job runs",
        )
        report.equal(
            text(page, '[data-slot="secondary"]'),
            "Отменить установку",
            "clean: deps cancel stays available while job runs",
        )
        s["deps_finish"] = True
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium", timeout=8000)
        report.ok(warning.is_hidden(), "clean: deps warning hidden after install")

        page.locator('[data-slot="primary"]').click()
        wait_for_visible(page, '[role="progressbar"][aria-valuenow]')
        report.equal(
            text(page, ".progress-line"), "Скачано 244,1 КБ из 976,6 КБ", "clean: progress text"
        )
        report.equal(
            text(page, '[data-slot="secondary"]'), "Отменить загрузку", "clean: cancel slot"
        )
        s["finish"] = True
        wait_for_text(page, ".status-row__text", "Chromium найден.", timeout=8000)
        wait_for_text(page, '[data-slot="primary"]', "Дальше")
        done_text = text(page, '[data-progress-slot="true"]')
        report.ok(
            "Chromium сохранён в кэше Playwright." in done_text, "clean: download done message"
        )

        page.locator('[data-slot="back"]').click()
        wait_for_text(page, "h1", "Войдите в DeepSeek в браузере")
        wait_for_text(page, ".status-row__text", "Вход выполнен.")
        report.equal(
            [cmd for cmd, _ in calls if cmd == "auth_login_start"],
            ["auth_login_start"],
            "clean: login starts after browser setup and back",
        )

        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, "h1", "Браузер для входа")
        wait_for_text(page, ".status-row__text", "Chromium найден.")
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, "h1", "Готово! Шлюз работает")
        wait_for_text(page, '[data-slot="primary"]', "Открыть чат")
        report.equal(
            page.locator(".check-row .tag").all_inner_texts(),
            ["Готово", "Готово", "Готово"],
            "clean: step 5 checks pass after browser setup and login",
        )
        report.ok(s["done"], "clean: wizard_completed saved after full clean flow")
        page.locator('[data-slot="primary"]').click()
        wait_for_visible(page, ".loading-line")
        opening = [a for c, a in calls if c == "open_ui"]
        report.equal(opening, [{"request": {"screen": "chat"}}], "clean: open chat calls open_ui")

    run_scenario(browser, base, report, "clean-profile-without-browser", handler, body)


def scenario_step3_auth_clears_transition_error(browser: Any, base: str, report: Report) -> None:
    s = {"job": "running"}

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd,
                done=False,
                step=3,
                provider="deepseek",
                auth=["deepseek"],
                ready=True,
            )
        if cmd == "settings_set":
            patch = args.get("patch") if isinstance(args.get("patch"), dict) else {}
            if patch.get("wizard_step") == 2:
                return err(cmd, "settings_error", "raw back save failure")
            return ok(cmd, {"saved": True})
        if cmd == "auth_login_start":
            return ok(cmd, {"running": True, "provider": args["request"]["provider"]})
        if cmd == "job_state":
            if s["job"] == "complete":
                return auth_job_ok(cmd, "deepseek")
            if s["job"] == "failed":
                result = err("auth login", "auth_failed", "failed")
                return ok(cmd, {"running": False, "result": result})
            return ok(cmd, {"running": True, "result": None})
        if cmd == "gateway_status":
            return gateway_ok(cmd, up=True)
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        wait_for_text(page, "h1", "Войдите в DeepSeek в браузере")
        wait_for_text(page, ".status-row__text", "Вход выполнен.")
        report.equal(
            text(page, '[data-slot="primary"]'), "Дальше", "configured browser: primary Дальше"
        )
        report.equal(
            text(page, '[data-slot="secondary"]'),
            "Открыть браузер ещё раз",
            "configured browser: keeps restart login secondary",
        )
        page.locator('[data-slot="back"]').click()
        wait_for_text(
            page,
            "[data-transition-error]",
            "Не удалось сохранить настройки. Проверьте приложение и повторите.",
        )
        report.ok(
            page.locator('[data-slot="secondary"]').get_attribute("aria-disabled") is None,
            "configured browser: secondary enabled after failed back",
        )
        page.locator('[data-slot="secondary"]').click()
        wait_for_text(page, ".status-row__text", "Ждём, пока вы войдёте…")
        report.equal(
            page.locator("[data-transition-error]").count(),
            0,
            "configured browser: restart auth clears stale transition error",
        )
        report.equal(
            [cmd for cmd, _ in calls if cmd == "auth_login_start"],
            ["auth_login_start"],
            "configured browser: secondary starts login after failed back",
        )
        # A saved session is present throughout. It must not be accepted as
        # evidence that a *new* browser login has completed.
        page.wait_for_timeout(1200)
        report.equal(
            text(page, ".status-row__text"),
            "Ждём, пока вы войдёте…",
            "relogin: saved token cannot override a running job",
        )
        s["job"] = "failed"
        wait_for_text(
            page,
            ".status-row__text",
            "Вход пока не завершён. Пройдите проверку в браузере и нажмите «Проверить снова». "
            "Если окно закрылось, нажмите «Открыть браузер ещё раз».",
            timeout=6000,
        )
        report.equal(
            text(page, '[data-slot="primary"]'),
            "Проверить снова",
            "relogin: failed job does not unlock next step",
        )
        s["job"] = "complete"
        page.locator('[data-slot="secondary"]').click()
        wait_for_text(page, '[data-slot="primary"]', "Я вошёл")
        report.equal(
            text(page, ".status-row__text"),
            "Подтвердите, что вы вошли в нужный аккаунт в браузере.",
            "relogin: confirmation after successful job",
        )
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, '[data-slot="primary"]', "Дальше")
        report.equal(
            text(page, ".status-row__text"),
            "Вход выполнен.",
            "relogin: confirmation completes login",
        )

    run_scenario(browser, base, report, "step3-auth-clears-transition-error", handler, body)


def scenario_step3_configured_without_browser(browser: Any, base: str, report: Report) -> None:
    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd,
                done=False,
                step=3,
                provider="deepseek",
                auth=["deepseek"],
                ready=False,
            )
        if cmd == "settings_set":
            return ok(cmd, {"saved": True})
        if cmd == "browser_status":
            return browser_ok(cmd, False)
        if cmd == "browser_deps_check":
            return ok(cmd, {"supported": False, "packages": [], "manual_command": None})
        if cmd == "job_state":
            return ok(cmd, {"running": False, "result": None})
        if cmd == "auth_login_start":
            return ok(cmd, {"running": True, "provider": args["request"]["provider"]})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        wait_for_text(page, "h1", "Войдите в DeepSeek в браузере")
        wait_for_text(page, ".status-row__text", "Вход выполнен.")
        body_text = text(page, ".sheet__body")
        report.ok(
            "Вход в DeepSeek уже выполнен" in body_text
            and "Откроется окно браузера" not in body_text,
            "configured without browser: neutral copy",
            body_text,
        )
        report.ok(
            "Нужен браузер" not in body_text,
            "configured without browser: not missing-browser branch",
            body_text,
        )
        report.equal(
            text(page, '[data-slot="primary"]'),
            "Дальше",
            "configured without browser: primary Дальше",
        )
        report.equal(
            text(page, '[data-slot="secondary"]'),
            "Настроить браузер",
            "configured without browser: secondary browser setup",
        )
        report.equal(
            [cmd for cmd, _ in calls if cmd == "auth_login_start"],
            [],
            "configured without browser: secondary does not start login",
        )
        page.locator('[data-slot="secondary"]').click()
        wait_for_text(page, "h1", "Браузер для входа")
        report.ok(
            {"wizard_step": 4}
            in [args.get("patch") for cmd, args in calls if cmd == "settings_set"],
            "configured without browser: secondary saves wizard_step 4",
        )
        report.equal(
            [cmd for cmd, _ in calls if cmd == "auth_login_start"],
            [],
            "configured without browser: no login start after setup click",
        )

    run_scenario(browser, base, report, "step3-configured-without-browser", handler, body)


def scenario_step2_failed_back_reenables_primary(browser: Any, base: str, report: Report) -> None:
    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(cmd, done=False, step=2, provider=None, auth=[], ready=True)
        if cmd == "settings_set":
            patch = args.get("patch") if isinstance(args.get("patch"), dict) else {}
            if patch.get("wizard_step") == 1:
                return err(cmd, "settings_error", "raw back save failure")
            return ok(cmd, {"saved": True})
        if cmd == "gateway_status":
            if args.get("options", {}).get("no_network"):
                providers = [{"id": pid, "enabled": True} for pid in ("qwen", "deepseek", "glm")]
                return gateway_ok(cmd, providers=providers)
            return gateway_ok(cmd, up=True)
        if cmd == "gateway_start":
            return ok(cmd, {"pid": 1, "origin": "http://127.0.0.1:8080", "action": "started"})
        if cmd == "job_state":
            return ok(cmd, {"running": False, "result": None})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        wait_for_text(page, "h1", "Выберите сервис")
        page.wait_for_function("() => window.__deferredInvokes.length === 1", timeout=6000)
        page.locator('[data-slot="back"]').click()
        page.wait_for_function("() => window.__deferredInvokes.length === 2", timeout=6000)
        page.evaluate("() => window.__releaseDeferred('gateway_status')")
        wait_for_text(page, ".provider-option", "DeepSeek")
        page.wait_for_timeout(100)
        page.evaluate("() => window.__releaseDeferred('settings_set')")
        wait_for_text(
            page,
            "[data-transition-error]",
            "Не удалось сохранить настройки. Проверьте приложение и повторите.",
        )
        report.ok(
            page.locator('[data-slot="primary"]').get_attribute("aria-disabled") is None
            and page.locator('[data-slot="primary"]').get_attribute("aria-busy") is None,
            "step 2 failed back: primary re-enabled after provider list resolves",
        )
        report.equal(
            text(page, '[data-slot="primary"]'),
            "Продолжить",
            "step 2 failed back: primary label stays Продолжить",
        )
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, "h1", "Войдите в DeepSeek в браузере")
        report.ok(
            any(
                cmd == "settings_set"
                and args.get("patch", {}).get("wizard_step") == 3
                and args.get("patch", {}).get("default_provider") == "deepseek"
                for cmd, args in calls
            ),
            "step 2 failed back: primary advances to step 3",
        )

    run_scenario(
        browser,
        base,
        report,
        "step2-failed-back-reenables-primary",
        handler,
        body,
        defer_commands=("gateway_status", "settings_set"),
    )


def scenario_step4_spin_timer_during_lock(browser: Any, base: str, report: Report) -> None:
    s = {"started": False}

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd,
                done=False,
                step=4,
                provider="deepseek",
                auth=["deepseek"],
                ready=False,
            )
        if cmd == "settings_set":
            patch = args.get("patch") if isinstance(args.get("patch"), dict) else {}
            if patch.get("wizard_step") == 3:
                return err(cmd, "settings_error", "raw back save failure")
            return ok(cmd, {"saved": True})
        if cmd == "browser_status":
            return browser_ok(cmd, False)
        if cmd == "browser_deps_check":
            return ok(cmd, {"supported": False, "packages": [], "manual_command": None})
        if cmd == "browser_download_start":
            s["started"] = True
            return ok(cmd, {"running": True})
        if cmd == "job_state":
            if args.get("job") == "browser_download" and s["started"]:
                return ok(cmd, {"running": True, "result": None})
            return ok(cmd, {"running": False, "result": None})
        if cmd == "download_progress":
            data = {"kind": "browser", "state": "downloading"}
            data.update(downloaded_bytes=1024, total_bytes=4096)
            return ok(cmd, data)
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        page.locator("h1").filter(has_text="Браузер для входа").wait_for(timeout=6000)
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium")
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, '[data-slot="primary"]', "Скачиваем…")
        page.locator('[data-slot="back"]').click()
        page.wait_for_function("() => window.__deferredInvokes.length === 1", timeout=6000)
        page.wait_for_timeout(500)
        report.ok(
            page.locator('[data-slot="primary"]').get_attribute("data-spin") == "true",
            "spin race: spinner appears during lock",
        )
        page.evaluate("() => window.__releaseDeferred('settings_set')")
        wait_for_text(
            page,
            "[data-transition-error]",
            "Не удалось сохранить настройки. Проверьте приложение и повторите.",
        )
        report.equal(
            text(page, '[data-slot="primary"]'),
            "Скачиваем…",
            "spin race: primary label preserved",
        )
        report.ok(
            page.locator('[data-slot="primary"]').get_attribute("aria-busy") == "true"
            and page.locator('[data-slot="primary"]').get_attribute("data-spin") == "true",
            "spin race: primary keeps busy and data-spin after failed transition",
        )
        report.equal(
            text(page, '[data-slot="secondary"]'),
            "Отменить загрузку",
            "spin race: cancel action preserved",
        )

    run_scenario(
        browser,
        base,
        report,
        "step4-spin-timer-during-lock",
        handler,
        body,
        defer_commands=("settings_set",),
    )


def scenario_step4_failed_back_restores_state(browser: Any, base: str, report: Report) -> None:
    s = {
        "deps": "idle",
        "deps_finish": False,
        "download_started": False,
        "fail_browser_once": False,
    }

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd,
                done=False,
                step=4,
                provider="deepseek",
                auth=["deepseek"],
                ready=False,
            )
        if cmd == "settings_set":
            patch = args.get("patch") if isinstance(args.get("patch"), dict) else {}
            if patch.get("wizard_step") == 3:
                return err(cmd, "settings_error", "raw back save failure")
            return ok(cmd, {"saved": True})
        if cmd == "browser_status":
            if s["fail_browser_once"]:
                s["fail_browser_once"] = False
                return err(cmd, "backend_unavailable", "raw browser status failure")
            return browser_ok(cmd, False)
        if cmd == "browser_deps_check":
            if s["deps"] == "done":
                return ok(cmd, {"supported": True, "packages": [], "manual_command": None})
            return ok(
                cmd,
                {
                    "supported": True,
                    "packages": ["libnss3"],
                    "manual_command": apt_manual_command(["libnss3"]),
                },
            )
        if cmd == "browser_deps_install_start":
            s["deps"] = "installing"
            return ok(cmd, {"running": True})
        if cmd == "browser_download_start":
            s["download_started"] = True
            return ok(cmd, {"running": True})
        if cmd == "job_state":
            job = args.get("job")
            if job == "browser_deps":
                if s["deps"] != "installing":
                    return ok(cmd, {"running": False, "result": None})
                if not s["deps_finish"]:
                    return ok(cmd, {"running": True, "result": None})
                s["deps"] = "done"
                result = ok("browser deps-install", {"installed": True, "supported": True})
                return ok(cmd, {"running": False, "result": result})
            if job == "browser_download" and s["download_started"]:
                return ok(cmd, {"running": True, "result": None})
            return ok(cmd, {"running": False, "result": None})
        if cmd == "download_progress":
            data = {"kind": "browser", "state": "downloading"}
            data.update(downloaded_bytes=1024, total_bytes=4096)
            return ok(cmd, data)
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def primary_state(page: Any) -> dict[str, Any]:
        return page.evaluate(
            """() => {
              const b = document.querySelector('[data-slot="primary"]');
              return b ? {
                busy: b.getAttribute("aria-busy"),
                disabled: b.getAttribute("aria-disabled"),
                spin: b.dataset.spin || null,
              } : {};
            }"""
        )

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        page.locator("h1").filter(has_text="Браузер для входа").wait_for(timeout=6000)
        wait_for_text(page, '[data-slot="primary"]', "Установить библиотеки")
        report.ok(
            page.locator("[data-skip-browser]").is_visible(),
            "failed back: skip visible before transition",
        )

        page.locator('[data-slot="back"]').click()
        page.wait_for_function("() => window.__deferredInvokes.length === 1", timeout=6000)
        report.ok(
            page.locator("[data-skip-browser]").get_attribute("aria-disabled") == "true"
            and page.locator("[data-skip-browser]").get_attribute("aria-busy") == "true",
            "failed back: skip link locked while transition pending",
        )
        page.evaluate("() => window.__releaseDeferred('settings_set')")
        wait_for_text(
            page,
            "[data-transition-error]",
            "Не удалось сохранить настройки. Проверьте приложение и повторите.",
        )
        report.ok(
            page.locator("[data-skip-browser]").get_attribute("aria-disabled") is None
            and page.locator("[data-skip-browser]").get_attribute("aria-busy") is None,
            "failed back: skip link restored after failed transition",
        )
        report.equal(text(page, "h1"), "Браузер для входа", "failed back: stays on step 4")

        s["fail_browser_once"] = True
        page.locator('[data-slot="secondary"]').click()
        page.wait_for_function(
            "() => document.querySelector('[data-transition-error]') === null &&"
            " document.querySelector('.status-pill')?.textContent === 'Ошибка' &&"
            " document.querySelector('[data-slot=\"primary\"]')?.textContent.includes('Проверить снова')",
            timeout=6000,
        )
        report.equal(
            page.locator("[data-transition-error]").count(),
            0,
            "failed browser status after failed transition clears stale error",
        )
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, '[data-slot="primary"]', "Установить библиотеки")

        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, '[data-slot="secondary"]', "Отменить установку")
        report.equal(
            page.locator("[data-transition-error]").count(),
            0,
            "failed back: starting deps install clears stale error",
        )
        page.wait_for_timeout(700)
        install_state = primary_state(page)
        report.equal(
            text(page, '[data-slot="primary"]'), "Устанавливаем…", "install: primary label"
        )
        report.ok(
            install_state.get("busy") == "true" and install_state.get("disabled") == "true",
            "install: primary busy and disabled",
            install_state,
        )
        report.equal(
            text(page, '[data-slot="secondary"]'),
            "Отменить установку",
            "install: cancel action visible",
        )

        page.locator('[data-slot="back"]').click()
        wait_for_text(
            page,
            "[data-transition-error]",
            "Не удалось сохранить настройки. Проверьте приложение и повторите.",
        )
        after_install_back = primary_state(page)
        report.equal(
            text(page, '[data-slot="primary"]'),
            "Устанавливаем…",
            "failed back during install: primary label preserved",
        )
        report.ok(
            after_install_back == install_state,
            "failed back during install: primary busy/disabled/spin restored",
            f"before={install_state} after={after_install_back}",
        )
        report.equal(
            text(page, '[data-slot="secondary"]'),
            "Отменить установку",
            "failed back during install: cancel action preserved",
        )
        report.ok(
            page.locator("[data-skip-browser]").is_hidden(),
            "failed back during install: skip hidden",
        )

        s["deps_finish"] = True
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium", timeout=8000)
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, '[data-slot="secondary"]', "Отменить загрузку")
        report.equal(
            page.locator("[data-transition-error]").count(),
            0,
            "failed back: starting download clears stale error",
        )
        page.wait_for_timeout(700)
        download_state = primary_state(page)
        report.equal(text(page, '[data-slot="primary"]'), "Скачиваем…", "download: primary label")
        report.ok(
            download_state.get("busy") == "true" and download_state.get("disabled") == "true",
            "download: primary busy and disabled",
            download_state,
        )

        page.locator('[data-slot="back"]').click()
        wait_for_text(
            page,
            "[data-transition-error]",
            "Не удалось сохранить настройки. Проверьте приложение и повторите.",
        )
        after_download_back = primary_state(page)
        report.equal(
            text(page, '[data-slot="primary"]'),
            "Скачиваем…",
            "failed back during download: primary label preserved",
        )
        report.ok(
            after_download_back == download_state,
            "failed back during download: primary busy/disabled/spin restored",
            f"before={download_state} after={after_download_back}",
        )
        report.equal(
            text(page, '[data-slot="secondary"]'),
            "Отменить загрузку",
            "failed back during download: cancel action preserved",
        )
        report.ok(
            page.locator("[data-skip-browser]").is_hidden(),
            "failed back during download: skip hidden",
        )

    run_scenario(
        browser,
        base,
        report,
        "step4-failed-back-restores-state",
        handler,
        body,
        defer_commands=("settings_set",),
    )


def scenario_step4_transition_rerender_race(browser: Any, base: str, report: Report) -> None:
    s = {"deps": "idle", "deps_finish": False}

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd,
                done=False,
                step=4,
                provider="deepseek",
                auth=["deepseek"],
                ready=False,
            )
        if cmd == "settings_set":
            patch = args.get("patch") if isinstance(args.get("patch"), dict) else {}
            if patch.get("wizard_step") == 3:
                return err(cmd, "settings_error", "raw back save failure")
            return ok(cmd, {"saved": True})
        if cmd == "browser_status":
            return browser_ok(cmd, False)
        if cmd == "browser_deps_check":
            if s["deps"] == "done":
                return ok(cmd, {"supported": True, "packages": [], "manual_command": None})
            return ok(
                cmd,
                {
                    "supported": True,
                    "packages": ["libnss3"],
                    "manual_command": apt_manual_command(["libnss3"]),
                },
            )
        if cmd == "browser_deps_install_start":
            s["deps"] = "installing"
            return ok(cmd, {"running": True})
        if cmd == "job_state":
            if args.get("job") == "browser_deps" and s["deps"] == "installing":
                if not s["deps_finish"]:
                    return ok(cmd, {"running": True, "result": None})
                s["deps"] = "done"
                return ok(
                    cmd,
                    {
                        "running": False,
                        "result": ok(
                            "browser deps-install",
                            {"installed": True, "supported": True},
                        ),
                    },
                )
            return ok(cmd, {"running": False, "result": None})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        page.locator("h1").filter(has_text="Браузер для входа").wait_for(timeout=6000)
        wait_for_text(page, '[data-slot="primary"]', "Установить библиотеки")
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, '[data-slot="secondary"]', "Отменить установку")
        page.wait_for_timeout(700)

        page.locator('[data-slot="back"]').click()
        page.wait_for_function("() => window.__deferredInvokes.length === 1", timeout=6000)
        report.ok(
            page.locator('[data-slot="primary"]').get_attribute("aria-busy") == "true",
            "race: transition pending locks install primary",
        )

        s["deps_finish"] = True
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium", timeout=8000)
        report.ok(
            page.locator('[data-slot="primary"]').get_attribute("aria-busy") is None
            and page.locator('[data-slot="primary"]').get_attribute("aria-disabled") is None,
            "race: job completion renders enabled primary while transition pending",
        )

        page.evaluate("() => window.__releaseDeferred('settings_set')")
        wait_for_text(
            page,
            "[data-transition-error]",
            "Не удалось сохранить настройки. Проверьте приложение и повторите.",
        )
        primary = page.evaluate(
            """() => {
              const b = document.querySelector('[data-slot="primary"]');
              return b ? {
                text: b.textContent.trim(),
                hidden: b.hidden,
                busy: b.getAttribute("aria-busy"),
                disabled: b.getAttribute("aria-disabled"),
                spin: b.dataset.spin || null,
                dataBusy: b.dataset.busy || null,
              } : null;
            }"""
        )
        report.ok(
            isinstance(primary, dict)
            and primary["text"] == "Скачать Chromium"
            and primary["hidden"] is False
            and primary["busy"] is None
            and primary["disabled"] is None
            and primary["spin"] is None
            and primary["dataBusy"] is None,
            "race: failed transition does not restore stale primary busy/disabled/hidden",
            primary,
        )
        secondary = page.evaluate(
            """() => {
              const b = document.querySelector('[data-slot="secondary"]');
              return b ? {
                text: b.textContent.trim(),
                hidden: b.hidden,
                busy: b.getAttribute("aria-busy"),
                disabled: b.getAttribute("aria-disabled"),
              } : null;
            }"""
        )
        report.ok(
            isinstance(secondary, dict)
            and secondary["text"] == "Проверить снова"
            and secondary["hidden"] is False
            and secondary["busy"] is None
            and secondary["disabled"] is None,
            "race: failed transition keeps new secondary state",
            secondary,
        )
        report.ok(
            page.locator("[data-skip-browser]").is_visible()
            and page.locator("[data-skip-browser]").get_attribute("aria-disabled") is None
            and page.locator("[data-skip-browser]").get_attribute("aria-busy") is None,
            "race: failed transition leaves newly visible skip link enabled",
        )

    run_scenario(
        browser,
        base,
        report,
        "step4-transition-rerender-race",
        handler,
        body,
        defer_commands=("settings_set",),
    )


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
        states: dict[str, dict[str, Any]] = {}
        page.locator(".status-pill").wait_for(timeout=6000)
        settle(page)
        report.equal(text(page, ".status-pill"), "Ошибка", "init_failed pill")
        expected_init = "Не удалось подготовить настройки. Проверьте папку данных и повторите."
        report.equal(text(page, ".status-row__text"), expected_init, "init_failed russian detail")
        report.ok("raw english" not in page.locator("body").inner_text(), "raw init error hidden")
        report.equal(text(page, '[data-slot="primary"]'), "Повторить", "error retry primary")
        states["initial_error"] = page.evaluate(LAYOUT_JS)

        states["retry_loading"] = click_and_capture(page, '[data-slot="primary"]')
        loading = states["retry_loading"].get("loadingLine")
        report.ok(
            bool(loading and loading["visible"]),
            "retry shows loading screen immediately",
            states["retry_loading"].get("pillLabel"),
        )
        wait_for_text(page, ".status-row__text", "Шлюз не ответил вовремя")
        expected_gw = "Шлюз не ответил вовремя. Попробуйте ещё раз."
        report.equal(text(page, ".status-row__text"), expected_gw, "backend_timeout detail")
        report.ok(
            "raw english" not in page.locator("body").inner_text(), "raw gateway error hidden"
        )
        settle(page)
        states["backend_timeout"] = page.evaluate(LAYOUT_JS)

        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, ".status-pill", "Остановлен")
        state = page.locator(".status-pill").get_attribute("data-state")
        report.equal(state, "idle", "stopped pill state")
        expected_stopped = "Шлюз выключен. Нажмите «Запустить»."
        report.equal(text(page, ".status-row__text"), expected_stopped, "stopped detail")
        report.equal(text(page, '[data-slot="primary"]'), "Запустить", "stopped primary")
        settle(page)
        states["stopped"] = page.evaluate(LAYOUT_JS)

        states["busy_start"] = click_and_capture(page, '[data-slot="primary"]')
        report.equal(
            states["busy_start"].get("pillLabel"),
            "Запускается…",
            "busy start captured before reply",
        )
        wait_for_text(page, ".status-pill", "Порт занят")
        expected_port = "Порт 9090 занят. Освободите его и нажмите «Запустить»."
        report.equal(text(page, ".status-row__text"), expected_port, "port in use detail")
        report.ok("raw english" not in page.locator("body").inner_text(), "raw port error hidden")
        busy = page.locator('[data-slot="primary"]').get_attribute("aria-busy")
        report.ok(busy is None, "primary not stuck busy after error")
        settle(page)
        states["port_in_use"] = page.evaluate(LAYOUT_JS)

        page.locator('[data-slot="primary"]').click()
        wait_for_visible(page, ".loading-line")
        settle(page)
        states["success"] = page.evaluate(LAYOUT_JS)
        opening = [a for c, a in calls if c == "open_ui"]
        report.equal(opening, [{"request": {"screen": "home"}}], "start success opens home")
        report.equal(s["starts"], 2, "gateway_start attempts")

        main_states = {
            name: states[name]
            for name in (
                "initial_error",
                "backend_timeout",
                "stopped",
                "busy_start",
                "port_in_use",
            )
        }
        report.stable("launcher footer primary", main_states, ("primary",))
        report.stable("launcher footer back geometry", main_states, ("back",), tolerance=0.5)
        report.ok(
            all(
                state.get("back") is not None and state["back"]["visible"] is False
                for state in main_states.values()
            ),
            "launcher footer back hidden in all states",
        )
        report.stable("launcher status pill", main_states, ("pill",))
        report.stable(
            "launcher status row horizontal", main_states, ("statusRow",), axes=("x", "width")
        )
        report.stable("launcher status row height", main_states, ("statusRow",), axes=("height",))
        report.stable("launcher top strip across states", states, ("top",))
        report.stable("launcher footer height across states", states, ("footer",))

    run_scenario(browser, base, report, "startup-errors-stopped-gateway", handler, body)


def scenario_skip_browser(browser: Any, base: str, report: Report) -> None:
    s: dict[str, Any] = {"step": 4, "done": False, "patches": []}

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd,
                done=s["done"],
                step=s["step"],
                provider="deepseek",
                auth=["deepseek"],
                ready=False,
            )
        if cmd == "browser_status":
            return browser_ok(cmd, False)
        if cmd == "browser_deps_check":
            return ok(cmd, {"supported": True, "packages": [], "manual_command": None})
        if cmd == "job_state":
            return ok(cmd, {"running": False, "result": None})
        if cmd == "settings_set":
            patch = args.get("patch") if isinstance(args.get("patch"), dict) else {}
            s["patches"].append(patch)
            if "wizard_step" in patch:
                s["step"] = patch["wizard_step"]
            if patch.get("wizard_completed") is True:
                s["done"] = True
            return ok(cmd, {"saved": True})
        if cmd == "gateway_start":
            return ok(cmd, {"pid": 1, "origin": "http://127.0.0.1:8080", "action": "started"})
        if cmd == "gateway_status":
            return gateway_ok(cmd, up=True)
        if cmd == "open_ui":
            return ok(cmd, {"url": "http://127.0.0.1:8080/ui/chat"})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        page.locator("h1").filter(has_text="Браузер для входа").wait_for(timeout=6000)
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium")
        report.ok(
            page.locator("[data-skip-browser]").is_visible(),
            "skip browser link visible for missing browser",
        )
        report.equal(
            text(page, "[data-skip-browser]"),
            "Пропустить настройку браузера",
            "skip browser label",
        )
        report.equal(
            text(page, '[data-slot="secondary"]'), "Проверить снова", "missing browser secondary"
        )
        page.locator("[data-skip-browser]").click()
        wait_for_text(page, "h1", "Проверка не завершена")
        report.equal(text(page, "[data-top-step]"), "Шаг 5 из 5", "skip opens step 5")
        report.equal(
            text(page, '[data-slot="primary"]'),
            "Продолжить без браузера",
            "step 5 continue without browser primary",
        )
        report.equal(text(page, '[data-slot="secondary"]'), "Назад", "step 5 incomplete secondary")
        step5_warning = text(page, ".error-region")
        report.ok(
            "Qwen" in step5_warning and "браузер" in step5_warning,
            "step 5 explains missing browser",
            step5_warning,
        )
        report.equal(s["step"], 5, "wizard_step 5 persisted on skip")

        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, "h1", "Готово! Шлюз работает")
        wait_for_text(page, '[data-slot="primary"]', "Открыть чат")
        report.equal(
            text(page, '[data-slot="secondary"]'),
            "Настроить OpenCode",
            "skip completed secondary",
        )
        warning = page.locator('.warning-region .inline-warning[data-browser-skipped="true"]')
        report.ok(warning.is_visible(), "browser-skipped warning visible")
        warning_text = warning.inner_text().strip()
        report.ok(
            "Qwen" in warning_text
            and "вход в сервисы" in warning_text
            and "браузер" in warning_text,
            "browser-skipped warning names Qwen and service logins",
            warning_text,
        )
        report.ok(s["done"], "wizard_completed saved after continue without browser")
        report.ok(
            {"wizard_completed": True} in s["patches"],
            "continue without browser saves wizard_completed",
        )
        report.equal(
            page.locator(".error-region").inner_text().strip(),
            "",
            "skip error region cleared",
        )
        report.ok(
            all(cmd != "browser_download_start" for cmd, _ in calls),
            "skip does not start browser download",
        )

    run_scenario(browser, base, report, "skip-browser", handler, body)

    found: dict[str, Any] = {"step": 4, "done": False}

    def found_handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd,
                done=found["done"],
                step=found["step"],
                provider="deepseek",
                auth=["deepseek"],
                ready=True,
            )
        if cmd == "browser_status":
            return ok(cmd, {"available": True, "channel": "chrome", "version": "138.0"})
        if cmd == "browser_deps_check":
            return err(cmd, "browser_deps_failed", "browser_deps_check must not run")
        if cmd == "job_state":
            return ok(cmd, {"running": False, "result": None})
        if cmd == "settings_set":
            patch = args.get("patch") if isinstance(args.get("patch"), dict) else {}
            if "wizard_step" in patch:
                found["step"] = patch["wizard_step"]
            if patch.get("wizard_completed") is True:
                found["done"] = True
            return ok(cmd, {"saved": True})
        if cmd == "gateway_start":
            return ok(cmd, {"pid": 1, "origin": "http://127.0.0.1:8080", "action": "started"})
        if cmd == "gateway_status":
            return gateway_ok(cmd, up=True)
        if cmd == "open_ui":
            return ok(cmd, {"url": "http://127.0.0.1:8080/ui/chat"})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def found_body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        page.locator("h1").filter(has_text="Браузер для входа").wait_for(timeout=6000)
        wait_for_text(page, ".status-row__text", "Chrome найден.")
        report.ok(
            page.locator("[data-skip-browser]").is_hidden(),
            "skip browser hidden when browser is found",
        )
        report.equal(
            text(page, '[data-slot="primary"]'), "Дальше", "found browser primary unchanged"
        )
        report.equal(
            text(page, '[data-slot="secondary"]'),
            "Проверить снова",
            "found browser secondary unchanged",
        )
        report.equal(
            [cmd for cmd, _ in calls if cmd == "browser_deps_check"],
            [],
            "found browser does not run browser_deps_check",
        )
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, "h1", "Готово! Шлюз работает")
        wait_for_text(page, '[data-slot="primary"]', "Открыть чат")
        report.ok(found["done"], "found browser path completes wizard")
        report.equal(
            page.locator('.warning-region [data-browser-skipped="true"]').count(),
            0,
            "found browser path has no skipped-browser warning",
        )

    run_scenario(browser, base, report, "skip-browser-found-normal", found_handler, found_body)


def scenario_skip_browser_errors(browser: Any, base: str, report: Report) -> None:
    lock: dict[str, Any] = {"step": 5, "done": False, "patches": []}

    def lock_handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd,
                done=lock["done"],
                step=lock["step"],
                provider="deepseek",
                auth=["deepseek"],
                ready=False,
            )
        if cmd == "browser_status":
            return browser_ok(cmd, False)
        if cmd == "job_state":
            return ok(cmd, {"running": False, "result": None})
        if cmd == "settings_set":
            patch = args.get("patch") if isinstance(args.get("patch"), dict) else {}
            lock["patches"].append(patch)
            if "wizard_step" in patch:
                lock["step"] = patch["wizard_step"]
            if patch.get("wizard_completed") is True:
                lock["done"] = True
            return ok(cmd, {"saved": True})
        if cmd == "gateway_start":
            return ok(cmd, {"pid": 1, "origin": "http://127.0.0.1:8080", "action": "started"})
        if cmd == "gateway_status":
            return gateway_ok(cmd, up=True)
        if cmd == "open_ui":
            return ok(cmd, {"url": "http://127.0.0.1:8080/ui/chat"})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def lock_body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        wait_for_text(page, "h1", "Проверка не завершена")
        wait_for_text(page, '[data-slot="primary"]', "Продолжить без браузера")
        page.locator('[data-slot="primary"]').click()
        page.wait_for_function("() => window.__deferredInvokes.length === 1")
        report.ok(
            page.locator('[data-slot="primary"]').get_attribute("aria-busy") == "true",
            "continue holds primary busy while save is delayed",
        )
        report.ok(
            page.locator('[data-slot="secondary"]').get_attribute("aria-disabled") == "true"
            and page.locator('[data-slot="secondary"]').get_attribute("aria-busy") == "true",
            "continue marks footer slots disabled and busy while locked",
        )
        page.evaluate("() => document.querySelector('[data-slot=\"secondary\"]').click()")
        page.wait_for_timeout(100)
        report.ok(
            not lock["patches"],
            "back click during delayed continue does not persist wizard_step 4",
            lock["patches"],
        )
        report.equal(
            text(page, "h1"),
            "Проверка не завершена",
            "back click during delayed continue stays on step 5",
        )
        page.evaluate("() => window.__releaseDeferred('settings_set')")
        wait_for_text(page, "h1", "Готово! Шлюз работает")
        report.equal(
            lock["patches"],
            [{"wizard_completed": True}],
            "delayed continue persists only wizard_completed",
        )
        report.ok(
            not any(patch.get("wizard_step") == 4 for patch in lock["patches"]),
            "delayed continue never saves wizard_step 4",
        )
        report.ok(lock["done"], "delayed continue completes wizard")

    run_scenario(
        browser,
        base,
        report,
        "skip-browser-continue-lock",
        lock_handler,
        lock_body,
        defer_commands=("settings_set",),
    )

    skip_error: dict[str, Any] = {"step": 4, "skip_fails": True}

    def skip_error_handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd,
                done=False,
                step=skip_error["step"],
                provider="deepseek",
                auth=["deepseek"],
                ready=False,
            )
        if cmd == "browser_status":
            return browser_ok(cmd, False)
        if cmd == "browser_deps_check":
            return ok(cmd, {"supported": True, "packages": [], "manual_command": None})
        if cmd == "job_state":
            return ok(cmd, {"running": False, "result": None})
        if cmd == "settings_set":
            patch = args.get("patch") if isinstance(args.get("patch"), dict) else {}
            if patch.get("wizard_step") == 5 and skip_error["skip_fails"]:
                return err(cmd, "settings_error", "raw skip save failure")
            if "wizard_step" in patch:
                skip_error["step"] = patch["wizard_step"]
            return ok(cmd, {"saved": True})
        if cmd == "gateway_start":
            return ok(cmd, {"pid": 1, "origin": "http://127.0.0.1:8080", "action": "started"})
        if cmd == "gateway_status":
            return gateway_ok(cmd, up=True)
        if cmd == "open_ui":
            return ok(cmd, {"url": "http://127.0.0.1:8080/ui/chat"})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def skip_error_body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        wait_for_text(page, "h1", "Браузер для входа")
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium")
        page.locator("[data-skip-browser]").click()
        wait_for_text(
            page,
            "[data-transition-error]",
            "Не удалось сохранить настройки. Проверьте приложение и повторите.",
        )
        report.equal(text(page, "h1"), "Браузер для входа", "skip save error stays on step 4")
        report.equal(skip_error["step"], 4, "skip save error does not persist step 5")
        report.ok(
            page.locator("[data-skip-browser]").get_attribute("aria-disabled") is None,
            "skip link re-enabled after save error",
        )
        report.ok(
            "raw skip save failure" not in page.locator("body").inner_text(),
            "raw skip save error hidden",
        )
        skip_error["skip_fails"] = False
        page.locator("[data-skip-browser]").click()
        wait_for_text(page, "h1", "Проверка не завершена")
        report.equal(skip_error["step"], 5, "skip save succeeds after retry")

    run_scenario(
        browser, base, report, "skip-browser-save-error", skip_error_handler, skip_error_body
    )

    guard: dict[str, Any] = {"step": 4}

    def guard_handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd,
                done=False,
                step=guard["step"],
                provider="deepseek",
                auth=["deepseek"],
                ready=False,
            )
        if cmd == "browser_status":
            return browser_ok(cmd, False)
        if cmd == "browser_deps_check":
            return ok(cmd, {"supported": True, "packages": [], "manual_command": None})
        if cmd == "job_state":
            return ok(cmd, {"running": False, "result": None})
        if cmd == "settings_set":
            patch = args.get("patch") if isinstance(args.get("patch"), dict) else {}
            if "wizard_step" in patch:
                guard["step"] = patch["wizard_step"]
            return ok(cmd, {"saved": True})
        if cmd == "gateway_start":
            return ok(cmd, {"pid": 1, "origin": "http://127.0.0.1:8080", "action": "started"})
        if cmd == "gateway_status":
            return gateway_ok(cmd, up=True)
        if cmd == "open_ui":
            return ok(cmd, {"url": "http://127.0.0.1:8080/ui/chat"})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def guard_body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        wait_for_text(page, "h1", "Браузер для входа")
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium")
        wait_for_text(page, '[data-slot="secondary"]', "Проверить снова")
        page.locator("[data-skip-browser]").click()
        page.wait_for_function("() => window.__deferredInvokes.length === 1")
        report.ok(
            all(
                page.locator(f'[data-slot="{slot}"]').get_attribute("aria-disabled") == "true"
                and page.locator(f'[data-slot="{slot}"]').get_attribute("aria-busy") == "true"
                for slot in ("primary", "secondary")
            ),
            "skip save locks footer slots with aria-disabled and busy",
        )
        before = len(calls)
        page.evaluate(
            """() => {
              for (const slot of document.querySelectorAll('[data-slot]')) {
                if (!slot.hidden) slot.click();
              }
            }"""
        )
        page.wait_for_timeout(100)
        follow_up = [cmd for cmd, _ in calls[before:]]
        report.ok(
            all(
                cmd not in {"browser_download_start", "browser_status", "browser_deps_check"}
                for cmd in follow_up
            ),
            "footer actions blocked while skip save is pending",
            follow_up,
        )
        page.evaluate("() => window.__releaseDeferred('settings_set')")
        wait_for_text(page, "h1", "Проверка не завершена")
        report.equal(guard["step"], 5, "delayed skip advances to step 5")

    run_scenario(
        browser,
        base,
        report,
        "skip-browser-pending-guards",
        guard_handler,
        guard_body,
        defer_commands=("settings_set",),
    )

    continue_error: dict[str, Any] = {"done": False, "continue_fails": True}

    def continue_error_handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd,
                done=continue_error["done"],
                step=5,
                provider="deepseek",
                auth=["deepseek"],
                ready=False,
            )
        if cmd == "browser_status":
            return browser_ok(cmd, False)
        if cmd == "job_state":
            return ok(cmd, {"running": False, "result": None})
        if cmd == "settings_set":
            patch = args.get("patch") if isinstance(args.get("patch"), dict) else {}
            if patch.get("wizard_completed") is True and continue_error["continue_fails"]:
                return err(cmd, "settings_error", "raw continue save failure")
            if patch.get("wizard_completed") is True:
                continue_error["done"] = True
            return ok(cmd, {"saved": True})
        if cmd == "gateway_start":
            return ok(cmd, {"pid": 1, "origin": "http://127.0.0.1:8080", "action": "started"})
        if cmd == "gateway_status":
            return gateway_ok(cmd, up=True)
        if cmd == "open_ui":
            return ok(cmd, {"url": "http://127.0.0.1:8080/ui/chat"})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def continue_error_body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        wait_for_text(page, "h1", "Проверка не завершена")
        wait_for_text(page, '[data-slot="primary"]', "Продолжить без браузера")
        page.locator('[data-slot="primary"]').click()
        wait_for_text(
            page,
            ".error-region",
            "Не удалось сохранить настройки. Проверьте приложение и повторите.",
        )
        report.equal(
            text(page, "h1"), "Проверка не завершена", "continue save error stays on step 5"
        )
        report.ok(not continue_error["done"], "continue save error does not complete wizard")
        report.ok(
            page.locator('[data-slot="primary"]').get_attribute("aria-busy") is None,
            "continue primary re-enabled after error",
        )
        report.ok(
            "raw continue save failure" not in page.locator("body").inner_text(),
            "raw continue save error hidden",
        )
        continue_error["continue_fails"] = False
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, "h1", "Готово! Шлюз работает")
        report.ok(continue_error["done"], "continue succeeds after retry")

    run_scenario(
        browser,
        base,
        report,
        "skip-browser-continue-error",
        continue_error_handler,
        continue_error_body,
    )

    installing: dict[str, Any] = {"started": False}

    def installing_handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd,
                done=False,
                step=4,
                provider="deepseek",
                auth=["deepseek"],
                ready=False,
            )
        if cmd == "browser_status":
            return browser_ok(cmd, False)
        if cmd == "browser_deps_check":
            return ok(
                cmd,
                {
                    "supported": True,
                    "packages": ["libnss3"],
                    "manual_command": apt_manual_command(["libnss3"]),
                },
            )
        if cmd == "browser_deps_install_start":
            installing["started"] = True
            return ok(cmd, {"running": True})
        if cmd == "job_state":
            if args.get("job") == "browser_deps" and installing["started"]:
                return ok(cmd, {"running": True, "result": None})
            return ok(cmd, {"running": False, "result": None})
        if cmd == "settings_set":
            return ok(cmd, {"saved": True})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def installing_body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        wait_for_text(page, "h1", "Браузер для входа")
        wait_for_text(page, '[data-slot="primary"]', "Установить библиотеки")
        report.ok(
            page.locator("[data-skip-browser]").is_visible(),
            "skip browser visible before deps install",
        )
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, '[data-slot="secondary"]', "Отменить установку")
        report.ok(
            page.locator("[data-skip-browser]").is_hidden(),
            "skip browser hidden while deps install runs",
        )

    run_scenario(
        browser, base, report, "skip-browser-deps-installing", installing_handler, installing_body
    )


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
                result = err("browser download", "download_cancelled", "cancelled")
                return ok(cmd, {"running": False, "result": result})
            if s["phase"] == "run":
                s["polls"] += 1
                if s["polls"] >= 2:
                    s["ready"] = True
                    result = ok(
                        "browser download",
                        {"installed": True, "available": True, "channel": "chromium"},
                    )
                    return ok(cmd, {"running": False, "result": result})
                return ok(cmd, {"running": True, "result": None})
            # A stale successful job result must not be consumed after a busy error.
            return ok(
                cmd,
                {
                    "running": False,
                    "result": ok(
                        "browser download",
                        {"installed": True, "available": True, "channel": "chromium"},
                    ),
                },
            )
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
        report.ok(
            page.locator("[data-skip-browser]").is_visible(),
            "skip browser visible before download",
        )
        before = len(calls)
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, ".error-region .inline-warning", "Другая загрузка уже идёт")
        polled = [c for c, _a in calls[before:]]
        report.equal(polled, ["browser_download_start"], "busy error does not poll stale job")
        report.ok(page.locator(".progress-line").count() == 0, "busy error leaves slot empty")
        report.equal(text(page, '[data-slot="primary"]'), "Скачать Chromium", "busy primary")
        busy = page.locator('[data-slot="primary"]').get_attribute("aria-busy")
        report.ok(busy is None, "busy primary not stuck")
        report.ok(
            page.locator("[data-skip-browser]").is_hidden(),
            "skip browser hidden in download busy state",
        )

        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, '[data-slot="secondary"]', "Отменить загрузку")
        report.ok(
            page.locator("[data-skip-browser]").is_hidden(),
            "skip browser hidden while download runs",
        )
        page.locator('[data-slot="secondary"]').click()
        wait_for_text(page, ".progress-line", "Загрузка отменена. Можно скачать заново.")
        report.equal(text(page, '[data-slot="primary"]'), "Скачать Chromium", "cancelled primary")
        report.equal(
            text(page, '[data-slot="secondary"]'), "Проверить снова", "cancelled secondary"
        )
        error_text = page.locator(".error-region").inner_text().strip()
        report.equal(error_text, "", "cancelled error region empty")
        report.ok(any(c == "download_cancel" for c, _a in calls), "download_cancel invoked")
        report.ok(
            page.locator("[data-skip-browser]").is_visible(),
            "skip browser visible again after download cancel",
        )

        s["mode"] = "run"
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, ".status-row__text", "Chromium найден.", timeout=8000)
        wait_for_text(page, '[data-slot="primary"]', "Дальше")
        done_text = text(page, '[data-progress-slot="true"]')
        report.ok("Chromium сохранён в кэше Playwright." in done_text, "retry success message")
        warnings = page.locator(".error-region .inline-warning").count()
        report.equal(warnings, 0, "busy warning cleared after retry")

    run_scenario(browser, base, report, "download-busy-cancel", handler, body)


def scenario_download_busy_reload(browser: Any, base: str, report: Report) -> None:
    s = {"started": False, "running": False, "status_calls": 0}

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd, done=False, step=4, provider="deepseek", auth=["deepseek"], ready=False
            )
        if cmd == "browser_status":
            s["status_calls"] += 1
            return browser_ok(cmd, False)
        if cmd == "browser_deps_check":
            return ok(cmd, {"supported": False, "packages": [], "manual_command": None})
        if cmd == "job_state":
            if args.get("job") == "browser_download" and s["running"]:
                return ok(cmd, {"running": True, "result": None})
            return ok(cmd, {"running": False, "result": None})
        if cmd == "download_progress":
            data = {"kind": "browser", "state": "downloading"}
            data.update(downloaded_bytes=1024, total_bytes=4096)
            return ok(cmd, data)
        if cmd == "browser_download_start":
            if not s["started"]:
                s["started"] = True
                s["running"] = True
                return err(cmd, "download_busy", "another download already running")
            return ok(cmd, {"running": True})
        if cmd == "download_cancel":
            s["running"] = False
            return ok(cmd, {"cancelled": True})
        if cmd == "settings_set":
            return ok(cmd, {"saved": True})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        wait_for_text(page, "h1", "Браузер для входа")
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium")
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, ".error-region .inline-warning", "Другая загрузка уже идёт")
        report.ok(
            page.locator("[data-skip-browser]").is_hidden(),
            "busy reload: skip hidden in busy state",
        )
        report.equal(
            text(page, '[data-slot="secondary"]'), "Проверить снова", "busy reload: secondary"
        )

        status_before = s["status_calls"]
        page.locator('[data-slot="secondary"]').click()
        page.wait_for_function(
            "() => { const skip = document.querySelector('[data-skip-browser]');"
            " const secondary = document.querySelector('[data-slot=\"secondary\"]');"
            " const progress = document.querySelector('[role=\"progressbar\"][aria-valuenow]');"
            " return Boolean(skip && skip.getClientRects().length === 0 && secondary &&"
            " secondary.textContent.includes('Отменить загрузку') && progress); }",
            timeout=6000,
        )
        report.ok(
            s["status_calls"] > status_before,
            "busy reload: reload refreshed browser_status",
        )
        report.equal(
            text(page, '[data-slot="primary"]'),
            "Скачиваем…",
            "busy reload: download primary restored",
        )
        report.equal(
            [cmd for cmd, _ in calls if cmd == "browser_download_start"],
            ["browser_download_start"],
            "busy reload: reload does not start another download",
        )

    run_scenario(browser, base, report, "download-busy-reload", handler, body)


REATTACH_WATCH_JS = """(() => {
  window.__watchReattach = true;
  window.__skipSeenVisible = false;
  window.__footerSeenActive = false;
  const check = () => {
    if (!window.__watchReattach) return;
    const skip = document.querySelector("[data-skip-browser]");
    if (skip && skip.getClientRects().length > 0) window.__skipSeenVisible = true;
    const primary = document.querySelector('[data-slot="primary"]');
    const secondary = document.querySelector('[data-slot="secondary"]');
    const back = document.querySelector('[data-slot="back"]');
    if (
      primary && !primary.hidden &&
      (primary.getAttribute("aria-busy") !== "true" ||
        primary.getAttribute("aria-disabled") !== "true")
    ) {
      window.__footerSeenActive = true;
    }
    if (secondary && !secondary.hidden) window.__footerSeenActive = true;
    if (back && !back.hidden && back.getAttribute("aria-disabled") !== "true") {
      window.__footerSeenActive = true;
    }
  };
  const observer = new MutationObserver(check);
  observer.observe(document, {
    subtree: true,
    childList: true,
    attributes: true,
    attributeFilter: ["hidden", "aria-busy", "aria-disabled"],
  });
  document.addEventListener("DOMContentLoaded", check);
  check();
})();"""


def scenario_download_reattach_window(browser: Any, base: str, report: Report) -> None:
    s = {"running": False, "busy_started": False, "skip_fails": True}

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd, done=False, step=4, provider="deepseek", auth=["deepseek"], ready=False
            )
        if cmd == "browser_status":
            return browser_ok(cmd, False)
        if cmd == "browser_deps_check":
            return ok(cmd, {"supported": False, "packages": [], "manual_command": None})
        if cmd == "job_state":
            if args.get("job") == "browser_download" and s["running"]:
                return ok(cmd, {"running": True, "result": None})
            return ok(cmd, {"running": False, "result": None})
        if cmd == "download_progress":
            data = {"kind": "browser", "state": "downloading"}
            data.update(downloaded_bytes=1024, total_bytes=4096)
            return ok(cmd, data)
        if cmd == "browser_download_start":
            if not s["busy_started"]:
                s["busy_started"] = True
                s["running"] = True
                return err(cmd, "download_busy", "another download already running")
            return ok(cmd, {"running": True})
        if cmd == "download_cancel":
            s["running"] = False
            return ok(cmd, {"cancelled": True})
        if cmd == "settings_set":
            patch = args.get("patch") if isinstance(args.get("patch"), dict) else {}
            if patch.get("wizard_step") == 5 and s["skip_fails"]:
                return err(cmd, "settings_error", "raw skip save failure")
            return ok(cmd, {"saved": True})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        page.locator("h1").filter(has_text="Браузер для входа").wait_for(timeout=6000)
        page.wait_for_function("() => window.__deferredInvokes.length === 1", timeout=6000)
        report.ok(
            page.locator("[data-skip-browser]").is_hidden(),
            "reattach initial: skip hidden while job_state pending",
        )
        report.equal(
            text(page, '[data-slot="primary"]'),
            "Проверяем браузер…",
            "reattach initial: primary busy label",
        )
        report.ok(
            page.locator('[data-slot="primary"]').get_attribute("aria-busy") == "true"
            and page.locator('[data-slot="primary"]').get_attribute("aria-disabled") == "true",
            "reattach initial: primary busy and disabled",
        )
        report.ok(
            page.locator('[data-slot="secondary"]').is_hidden(),
            "reattach initial: secondary hidden",
        )
        report.ok(
            page.locator('[data-slot="back"]').get_attribute("aria-disabled") == "true",
            "reattach initial: back disabled",
        )
        flags = page.evaluate(
            "() => ({ skip: window.__skipSeenVisible, footer: window.__footerSeenActive })"
        )
        report.ok(
            not flags["skip"] and not flags["footer"],
            "reattach initial: skip/footer never active during reattach",
            flags,
        )
        page.evaluate("() => { window.__watchReattach = false; }")
        page.evaluate("() => window.__releaseDeferred('job_state')")
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium")
        report.ok(
            page.locator("[data-skip-browser]").is_visible(),
            "reattach initial: skip visible after reattach finished",
        )

        page.locator("[data-skip-browser]").click()
        wait_for_text(
            page,
            "[data-transition-error]",
            "Не удалось сохранить настройки. Проверьте приложение и повторите.",
        )
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, ".error-region .inline-warning", "Другая загрузка уже идёт")
        report.equal(
            page.locator("[data-transition-error]").count(),
            0,
            "start download clears stale transition error",
        )
        report.ok(
            page.locator("[data-skip-browser]").is_hidden(),
            "reattach busy: skip hidden in busy state",
        )

        page.evaluate(
            """() => {
              window.__skipSeenVisible = false;
              window.__footerSeenActive = false;
              window.__watchReattach = true;
              window.__deferCommands = ["job_state"];
              document.querySelector('[data-slot="secondary"]').click();
            }"""
        )
        page.wait_for_function("() => window.__deferredInvokes.length === 1", timeout=6000)
        report.ok(
            page.locator("[data-skip-browser]").is_hidden(),
            "reattach reload: skip hidden while job_state pending",
        )
        report.equal(
            text(page, '[data-slot="primary"]'),
            "Проверяем браузер…",
            "reattach reload: primary busy label",
        )
        report.ok(
            page.locator('[data-slot="primary"]').get_attribute("aria-busy") == "true"
            and page.locator('[data-slot="primary"]').get_attribute("aria-disabled") == "true",
            "reattach reload: primary busy and disabled",
        )
        report.ok(
            page.locator('[data-slot="secondary"]').is_hidden(),
            "reattach reload: secondary hidden",
        )
        flags = page.evaluate(
            "() => ({ skip: window.__skipSeenVisible, footer: window.__footerSeenActive })"
        )
        report.ok(
            not flags["skip"] and not flags["footer"],
            "reattach reload: skip/footer never active during reattach",
            flags,
        )
        page.evaluate("() => { window.__watchReattach = false; }")
        page.evaluate("() => window.__releaseDeferred('job_state')")
        page.wait_for_function(
            "() => { const skip = document.querySelector('[data-skip-browser]');"
            " const secondary = document.querySelector('[data-slot=\"secondary\"]');"
            " const progress = document.querySelector('[role=\"progressbar\"][aria-valuenow]');"
            " return Boolean(skip && skip.getClientRects().length === 0 && secondary &&"
            " secondary.textContent.includes('Отменить загрузку') && progress); }",
            timeout=6000,
        )
        report.equal(
            text(page, '[data-slot="primary"]'),
            "Скачиваем…",
            "reattach reload: final download primary restored",
        )

    run_scenario(
        browser,
        base,
        report,
        "download-reattach-window",
        handler,
        body,
        defer_commands=("job_state",),
        init_script=REATTACH_WATCH_JS,
    )


def scenario_found_browser_with_deps(browser: Any, base: str, report: Report) -> None:
    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd, done=False, step=4, provider="deepseek", auth=["deepseek"], ready=True
            )
        if cmd == "browser_status":
            return ok(cmd, {"available": True, "channel": "chrome", "version": "138.0"})
        if cmd == "browser_deps_check":
            return err(
                cmd,
                "browser_deps_failed",
                "browser_deps_check must not run when the browser is available",
            )
        if cmd == "settings_set":
            return ok(cmd, {"saved": True})
        if cmd == "job_state":
            return ok(cmd, {"running": False, "result": None})
        if cmd == "gateway_status":
            return gateway_ok(cmd, up=True)
        if cmd == "gateway_start":
            return ok(
                cmd,
                {"pid": 1, "origin": "http://127.0.0.1:8080", "action": "started"},
            )
        if cmd == "open_ui":
            return ok(cmd, {"url": "http://127.0.0.1:8080/ui/chat"})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        page.locator("h1").filter(has_text="Браузер для входа").wait_for(timeout=6000)
        wait_for_text(page, ".status-row__text", "Chrome найден.")
        report.equal(text(page, '[data-slot="primary"]'), "Дальше", "found browser primary")
        report.equal(
            text(page, '[data-slot="secondary"]'), "Проверить снова", "found browser secondary"
        )
        report.equal(
            [cmd for cmd, _ in calls if cmd == "browser_deps_check"],
            [],
            "found browser skips browser_deps_check on load",
        )
        warning = page.locator(".warning-region .inline-warning").filter(
            has_text="Chromium не запустится"
        )
        report.ok(warning.is_hidden(), "deps warning hidden for found browser")

        before = len([cmd for cmd, _ in calls if cmd == "browser_status"])
        page.locator('[data-slot="secondary"]').click()
        page.wait_for_function(
            "() => { const b = document.querySelector('[data-slot=\"primary\"]'); "
            "return b && !b.disabled && b.textContent.trim() === 'Дальше' && "
            "!document.querySelector('.status-pill[data-state=\"warn\"]'); }",
            timeout=5000,
        )
        wait_for_text(page, ".status-row__text", "Chrome найден.")
        after = len([cmd for cmd, _ in calls if cmd == "browser_status"])
        report.ok(after > before, "recheck refreshes browser_status")
        report.equal(
            [cmd for cmd, _ in calls if cmd == "browser_deps_check"],
            [],
            "recheck for found browser skips browser_deps_check",
        )
        report.ok(warning.is_hidden(), "deps warning stays hidden after recheck")

        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, "[data-top-step]", "Шаг 5 из 5")
        wait_for_text(page, "h1", "Готово! Шлюз работает")
        saved = [
            args
            for cmd, args in calls
            if cmd == "settings_set" and args.get("patch", {}).get("wizard_step") == 5
        ]
        report.equal(saved, [{"patch": {"wizard_step": 5}}], "found browser advances to step 5")
        report.equal(
            [cmd for cmd, _ in calls if cmd == "browser_deps_check"],
            [],
            "browser_deps_check never called for found browser",
        )

    run_scenario(
        browser,
        base,
        report,
        "found-browser-with-deps",
        handler,
        body,
        hang_commands=("browser_deps_check",),
    )


def scenario_download_success_skips_deps(browser: Any, base: str, report: Report) -> None:
    s: dict[str, Any] = {"polls": 0, "ready": False, "deps_checks": 0, "download_started": False}

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd, done=False, step=4, provider="deepseek", auth=["deepseek"], ready=s["ready"]
            )
        if cmd == "settings_set":
            return ok(cmd, {"saved": True})
        if cmd == "browser_status":
            return browser_ok(cmd, s["ready"])
        if cmd == "browser_deps_check":
            s["deps_checks"] += 1
            return ok(cmd, {"supported": True, "packages": [], "manual_command": None})
        if cmd == "job_state":
            if args.get("job") != "browser_download" or not s["download_started"]:
                return ok(cmd, {"running": False, "result": None})
            s["polls"] += 1
            if s["polls"] == 1:
                return ok(cmd, {"running": True, "result": None})
            s["ready"] = True
            return ok(
                cmd,
                {
                    "running": False,
                    "result": ok(
                        "browser download",
                        {"installed": True, "available": True, "channel": "chromium"},
                    ),
                },
            )
        if cmd == "browser_download_start":
            s["download_started"] = True
            s["polls"] = 0
            return ok(cmd, {"running": True})
        if cmd == "download_progress":
            data = {"kind": "browser", "state": "downloading"}
            data.update(downloaded_bytes=1024, total_bytes=4096)
            return ok(cmd, data)
        if cmd == "gateway_status":
            return gateway_ok(cmd, up=True)
        if cmd == "gateway_start":
            return ok(cmd, {"pid": 1, "origin": "http://127.0.0.1:8080", "action": "started"})
        if cmd == "open_ui":
            return ok(cmd, {"url": "http://127.0.0.1:8080/ui/chat"})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        page.locator("h1").filter(has_text="Браузер для входа").wait_for(timeout=6000)
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium")
        report.equal(s["deps_checks"], 1, "deps check runs once for missing browser")
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, ".status-row__text", "Chromium найден.", timeout=8000)
        wait_for_text(page, '[data-slot="primary"]', "Дальше")
        report.equal(s["deps_checks"], 1, "download success skips browser_deps_check")
        done_text = text(page, '[data-progress-slot="true"]')
        report.ok("Chromium сохранён в кэше Playwright." in done_text, "download cache message")
        warning = page.locator(".warning-region .inline-warning").filter(
            has_text="Chromium не запустится"
        )
        report.ok(warning.is_hidden(), "no deps warning after download success")
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, "[data-top-step]", "Шаг 5 из 5")
        wait_for_text(page, "h1", "Готово! Шлюз работает")
        report.equal(s["deps_checks"], 1, "no deps check after continuing to step 5")

    run_scenario(browser, base, report, "download-success-skips-deps", handler, body)


def scenario_download_browser_error_skips_deps(browser: Any, base: str, report: Report) -> None:
    s: dict[str, Any] = {
        "polls": 0,
        "ready": False,
        "deps_checks": 0,
        "download_started": False,
        "fail_browser": False,
    }

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd, done=False, step=4, provider="deepseek", auth=["deepseek"], ready=s["ready"]
            )
        if cmd == "settings_set":
            return ok(cmd, {"saved": True})
        if cmd == "browser_status":
            if s["fail_browser"]:
                return err(cmd, "backend_unavailable", "raw browser status failure")
            return browser_ok(cmd, s["ready"])
        if cmd == "browser_deps_check":
            s["deps_checks"] += 1
            return ok(cmd, {"supported": True, "packages": [], "manual_command": None})
        if cmd == "job_state":
            if args.get("job") != "browser_download" or not s["download_started"]:
                return ok(cmd, {"running": False, "result": None})
            s["polls"] += 1
            if s["polls"] == 1:
                return ok(cmd, {"running": True, "result": None})
            s["fail_browser"] = True
            return ok(
                cmd,
                {
                    "running": False,
                    "result": ok(
                        "browser download",
                        {"installed": True, "available": True, "channel": "chromium"},
                    ),
                },
            )
        if cmd == "browser_download_start":
            s["download_started"] = True
            s["polls"] = 0
            return ok(cmd, {"running": True})
        if cmd == "download_progress":
            data = {"kind": "browser", "state": "downloading"}
            data.update(downloaded_bytes=1024, total_bytes=4096)
            return ok(cmd, data)
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        page.locator("h1").filter(has_text="Браузер для входа").wait_for(timeout=6000)
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium")
        report.equal(s["deps_checks"], 1, "error scenario initial deps check")
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, ".status-row__text", "Не удалось проверить браузер.", timeout=8000)
        report.equal(s["deps_checks"], 1, "download browser error skips browser_deps_check")
        report.equal(text(page, ".status-pill"), "Ошибка", "download browser error pill")
        report.equal(
            text(page, '[data-slot="primary"]'),
            "Проверить снова",
            "download browser error primary",
        )
        report.ok(
            page.locator('[data-slot="secondary"]').is_hidden(),
            "download browser error hides secondary",
        )
        error_text = page.locator(".error-region").inner_text().strip()
        report.ok(
            "Проверьте приложение и повторите." in error_text,
            "download browser error detail",
            error_text,
        )
        report.ok(
            "Не удалось скачать Chromium" not in error_text,
            "download browser error does not claim download failure",
            error_text,
        )
        report.ok(
            page.locator(".warning-region .inline-warning").is_hidden(),
            "download browser error hides deps warning",
        )

        s["fail_browser"] = False
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium", timeout=6000)
        report.equal(s["deps_checks"], 2, "download browser error recovery rechecks deps")
        report.equal(
            page.locator(".error-region").inner_text().strip(),
            "",
            "download browser error cleared after recovery",
        )
        report.equal(
            text(page, ".status-pill"),
            "Не найден",
            "download browser error recovery status",
        )

    run_scenario(browser, base, report, "download-browser-error-skips-deps", handler, body)


def scenario_deps_manual_fallback(browser: Any, base: str, report: Report) -> None:
    s: dict[str, Any] = {
        "started": False,
        "polls": 0,
        "deps_checks": 0,
        "install_starts": 0,
    }

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd, done=False, step=4, provider="deepseek", auth=["deepseek"], ready=False
            )
        if cmd == "browser_status":
            return browser_ok(cmd, False)
        if cmd == "browser_deps_check":
            s["deps_checks"] += 1
            return ok(
                cmd,
                {
                    "supported": True,
                    "packages": ["libnss3"],
                    "manual_command": apt_manual_command(["libnss3"]),
                },
            )
        if cmd == "browser_deps_install_start":
            s["started"] = True
            s["install_starts"] += 1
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
                            "browser deps-install",
                            {
                                "supported": False,
                                "manual_command": PLAYWRIGHT_MANUAL_COMMAND,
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
            PLAYWRIGHT_MANUAL_COMMAND in text(page, ".warning-region"),
            "manual command shown",
        )
        report.ok(
            page.locator(".warning-region .copy-button").count() == 1,
            "manual command copy button",
        )
        report.equal(page.locator(".error-region").inner_text().strip(), "", "fallback error empty")
        report.equal(
            page.locator(".warning-region .inline-warning").count(),
            1,
            "single deps warning block",
        )
        report.equal(
            page.locator(".warning-region .deps-manual").count(),
            1,
            "single manual command block",
        )

        checks_before = s["deps_checks"]
        page.locator('[data-slot="secondary"]').click()
        page.locator(".warning-region .inline-warning").filter(
            has_text=PLAYWRIGHT_MANUAL_COMMAND
        ).wait_for(state="visible", timeout=6000)
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium")
        report.ok(s["deps_checks"] > checks_before, "recheck refreshes browser_deps_check")
        report.ok(
            page.locator(".warning-region .inline-warning")
            .filter(has_text=PLAYWRIGHT_MANUAL_COMMAND)
            .is_visible(),
            "manual command survives recheck",
        )
        report.equal(
            page.locator("[data-slot='primary']").inner_text().strip(),
            "Скачать Chromium",
            "manual fallback does not loop install after recheck",
        )
        report.equal(
            page.locator(".warning-region .inline-warning").count(),
            1,
            "recheck keeps one deps warning block",
        )
        report.equal(
            page.locator(".warning-region .deps-manual").count(),
            1,
            "recheck keeps one manual command block",
        )
        report.equal(s["install_starts"], 1, "recheck does not restart deps install")

        page.evaluate(
            """() => {
              const fail = () => { throw new DOMException("blocked", "SecurityError"); };
              Storage.prototype.getItem = fail;
              Storage.prototype.setItem = fail;
              Storage.prototype.removeItem = fail;
            }"""
        )
        checks_before = s["deps_checks"]
        page.locator('[data-slot="secondary"]').click()
        page.locator(".warning-region .inline-warning").filter(
            has_text=PLAYWRIGHT_MANUAL_COMMAND
        ).wait_for(state="visible", timeout=6000)
        report.ok(s["deps_checks"] > checks_before, "blocked-storage recheck refreshes deps")
        report.equal(
            page.locator("[data-slot='primary']").inner_text().strip(),
            "Скачать Chromium",
            "in-memory manual survives blocked sessionStorage",
        )
        report.ok(
            page.locator(".warning-region .inline-warning")
            .filter(has_text=PLAYWRIGHT_MANUAL_COMMAND)
            .is_visible(),
            "manual command stays visible when storage throws",
        )
        report.equal(s["install_starts"], 1, "blocked storage does not restart install")

        checks_before = s["deps_checks"]
        page.reload(wait_until="load")
        page.locator("h1").filter(has_text="Браузер для входа").wait_for(timeout=6000)
        page.locator(".warning-region .inline-warning").filter(
            has_text=PLAYWRIGHT_MANUAL_COMMAND
        ).wait_for(state="visible", timeout=6000)
        report.ok(s["deps_checks"] > checks_before, "step re-entry rechecks deps")
        report.equal(
            text(page, '[data-slot="primary"]'),
            "Скачать Chromium",
            "manual fallback restored after step re-entry",
        )
        report.ok(
            page.locator(".warning-region .inline-warning")
            .filter(has_text=PLAYWRIGHT_MANUAL_COMMAND)
            .is_visible(),
            "manual command restored from session storage",
        )
        report.equal(
            page.locator("[data-slot='primary']").inner_text().strip(),
            "Скачать Chromium",
            "step re-entry does not loop install",
        )
        report.equal(s["install_starts"], 1, "step re-entry does not start deps install")

        page.evaluate(
            """({ key, expiredMs }) => {
              const raw = sessionStorage.getItem(key);
              if (!raw) throw new Error("manual fallback missing from session storage");
              const data = JSON.parse(raw);
              data.savedAt = Date.now() - expiredMs;
              sessionStorage.setItem(key, JSON.stringify(data));
            }""",
            {"key": DEPS_MANUAL_STORAGE_KEY, "expiredMs": DEPS_MANUAL_EXPIRED_MS},
        )
        page.reload(wait_until="load")
        page.locator("h1").filter(has_text="Браузер для входа").wait_for(timeout=6000)
        wait_for_text(page, '[data-slot="primary"]', "Установить библиотеки", timeout=6000)
        report.ok(
            page.locator(".warning-region .inline-warning")
            .filter(has_text=PLAYWRIGHT_MANUAL_COMMAND)
            .is_hidden(),
            "expired manual command is dropped",
        )
        report.ok(
            page.locator(".warning-region .deps-manual").is_hidden(),
            "expired manual block hidden",
        )
        report.equal(
            page.evaluate("(key) => sessionStorage.getItem(key)", DEPS_MANUAL_STORAGE_KEY),
            None,
            "expired manual state removed from session storage",
        )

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
                    "manual_command": PLAYWRIGHT_MANUAL_COMMAND,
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
            PLAYWRIGHT_MANUAL_COMMAND in text(page, ".warning-region"),
            "manual check command shown",
        )
        report.equal(
            text(page, '[data-slot="primary"]'), "Скачать Chromium", "unsupported distro primary"
        )
        report.ok(
            page.locator(".warning-region .copy-button").count() == 1,
            "manual check copy button",
        )

    run_scenario(browser, base, report, "deps-check-manual-fallback", handler, body)


def scenario_deps_check_error_clears_manual(browser: Any, base: str, report: Report) -> None:
    s: dict[str, Any] = {"fail_deps": False}

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd, done=False, step=4, provider="deepseek", auth=["deepseek"], ready=False
            )
        if cmd == "browser_status":
            return browser_ok(cmd, False)
        if cmd == "browser_deps_check":
            if s["fail_deps"]:
                return err(cmd, "browser_deps_failed", "raw backend dependency failure")
            return ok(
                cmd,
                {
                    "supported": False,
                    "packages": [],
                    "manual_command": PLAYWRIGHT_MANUAL_COMMAND,
                },
            )
        if cmd == "job_state":
            return ok(cmd, {"running": False, "result": None})
        if cmd == "settings_set":
            return ok(cmd, {"saved": True})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        page.locator("h1").filter(has_text="Браузер для входа").wait_for(timeout=6000)
        warning = page.locator(".warning-region .inline-warning").filter(
            has_text="Chromium не запустится"
        )
        warning.filter(has_text=PLAYWRIGHT_MANUAL_COMMAND).wait_for(state="visible", timeout=6000)
        report.ok(
            PLAYWRIGHT_MANUAL_COMMAND in (page.locator(".warning-region").text_content() or ""),
            "manual command shown before deps error",
        )

        s["fail_deps"] = True
        page.locator('[data-slot="secondary"]').click()
        expected_error = "Не удалось проверить библиотеки. Проверьте приложение и повторите."
        wait_for_text(page, ".error-region", expected_error)
        report.equal(
            page.locator(".error-region").inner_text().strip(),
            expected_error,
            "deps check error full text",
        )
        report.ok(
            "raw backend dependency failure" not in page.locator("body").inner_text(),
            "raw deps error hidden",
        )
        report.ok(warning.is_hidden(), "deps warning hidden on deps check error")
        report.ok(
            PLAYWRIGHT_MANUAL_COMMAND not in (page.locator(".warning-region").text_content() or ""),
            "stale manual command removed on deps check error",
        )
        report.ok(
            page.locator(".warning-region .deps-manual").is_hidden(),
            "manual block hidden on deps check error",
        )
        report.equal(
            text(page, '[data-slot="primary"]'),
            "Скачать Chromium",
            "deps check error keeps download primary",
        )
        report.equal(
            page.evaluate("(key) => sessionStorage.getItem(key)", DEPS_MANUAL_STORAGE_KEY),
            None,
            "deps check error clears stored manual",
        )

        s["fail_deps"] = False
        page.locator('[data-slot="secondary"]').click()
        warning.filter(has_text=PLAYWRIGHT_MANUAL_COMMAND).wait_for(state="visible", timeout=6000)
        report.equal(
            page.locator(".error-region").inner_text().strip(),
            "",
            "deps check error cleared after recovery",
        )
        report.equal(
            page.locator(".warning-region .inline-warning").count(),
            1,
            "recovery shows one deps warning",
        )
        report.equal(
            page.locator(".warning-region .deps-manual").count(),
            1,
            "recovery shows one manual block",
        )

    run_scenario(browser, base, report, "deps-check-error-clears-manual", handler, body)


def scenario_browser_error_clears_manual(browser: Any, base: str, report: Report) -> None:
    s: dict[str, Any] = {"fail_browser": False, "deps_checks": 0}

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd, done=False, step=4, provider="deepseek", auth=["deepseek"], ready=False
            )
        if cmd == "browser_status":
            if s["fail_browser"]:
                return err(cmd, "backend_unavailable", "raw browser status failure")
            return browser_ok(cmd, False)
        if cmd == "browser_deps_check":
            s["deps_checks"] += 1
            return ok(
                cmd,
                {
                    "supported": False,
                    "packages": [],
                    "manual_command": PLAYWRIGHT_MANUAL_COMMAND,
                },
            )
        if cmd == "job_state":
            return ok(cmd, {"running": False, "result": None})
        if cmd == "settings_set":
            return ok(cmd, {"saved": True})
        return err(cmd, "unknown_error", f"unhandled {cmd}")

    def body(page: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
        page.locator("h1").filter(has_text="Браузер для входа").wait_for(timeout=6000)
        warning = page.locator(".warning-region .inline-warning").filter(
            has_text="Chromium не запустится"
        )
        warning.filter(has_text=PLAYWRIGHT_MANUAL_COMMAND).wait_for(state="visible", timeout=6000)

        checks_before = s["deps_checks"]
        s["fail_browser"] = True
        page.locator('[data-slot="secondary"]').click()
        wait_for_text(page, ".status-row__text", "Не удалось проверить браузер.")
        report.equal(s["deps_checks"], checks_before, "browser status error skips deps check")
        report.equal(text(page, ".status-pill"), "Ошибка", "browser status error pill")
        report.ok(warning.is_hidden(), "deps warning hidden on browser status error")
        report.ok(
            PLAYWRIGHT_MANUAL_COMMAND not in (page.locator(".warning-region").text_content() or ""),
            "stale manual command removed on browser status error",
        )
        report.ok(
            page.locator(".warning-region .deps-manual").is_hidden(),
            "manual block hidden on browser status error",
        )
        report.ok(
            "Проверьте приложение и повторите." in text(page, ".error-region"),
            "browser status error is shown",
        )
        report.equal(
            text(page, '[data-slot="primary"]'),
            "Проверить снова",
            "browser status error primary",
        )
        report.ok(
            page.locator('[data-slot="secondary"]').is_hidden(),
            "browser status error hides secondary",
        )
        report.equal(
            page.evaluate("(key) => sessionStorage.getItem(key)", DEPS_MANUAL_STORAGE_KEY),
            None,
            "browser status error clears stored manual",
        )

        s["fail_browser"] = False
        page.locator('[data-slot="primary"]').click()
        warning.filter(has_text=PLAYWRIGHT_MANUAL_COMMAND).wait_for(state="visible", timeout=6000)
        report.equal(
            page.locator(".error-region").inner_text().strip(),
            "",
            "browser error cleared after recovery",
        )
        report.equal(
            page.locator(".warning-region .inline-warning").count(),
            1,
            "browser error recovery shows one deps warning",
        )
        report.equal(
            page.locator(".warning-region .deps-manual").count(),
            1,
            "browser error recovery shows one manual block",
        )

    run_scenario(browser, base, report, "browser-error-clears-manual", handler, body)


def scenario_install_browser_found(browser: Any, base: str, report: Report) -> None:
    s: dict[str, Any] = {
        "started": False,
        "polls": 0,
        "ready": False,
        "deps_checks": 0,
        "install_starts": 0,
    }

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd, done=False, step=4, provider="deepseek", auth=["deepseek"], ready=s["ready"]
            )
        if cmd == "browser_status":
            return browser_ok(cmd, s["ready"])
        if cmd == "browser_deps_check":
            s["deps_checks"] += 1
            return ok(
                cmd,
                {
                    "supported": True,
                    "packages": ["libnss3"],
                    "manual_command": apt_manual_command(["libnss3"]),
                },
            )
        if cmd == "browser_deps_install_start":
            s["started"] = True
            s["polls"] = 0
            s["install_starts"] += 1
            return ok(cmd, {"running": True})
        if cmd == "job_state":
            if args.get("job") == "browser_deps" and s["started"]:
                s["polls"] += 1
                if s["polls"] == 1:
                    return ok(cmd, {"running": True, "result": None})
                s["ready"] = True
                return ok(
                    cmd,
                    {
                        "running": False,
                        "result": ok(
                            "browser deps-install",
                            {
                                "supported": False,
                                "manual_command": PLAYWRIGHT_MANUAL_COMMAND,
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
        report.equal(s["deps_checks"], 1, "install scenario initial deps check")
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, ".status-row__text", "Chromium найден.", timeout=8000)
        wait_for_text(page, '[data-slot="primary"]', "Дальше")
        report.equal(s["deps_checks"], 1, "browser found during install skips extra deps check")
        report.equal(s["install_starts"], 1, "deps install started once")
        warning = page.locator(".warning-region .inline-warning").filter(
            has_text="Chromium не запустится"
        )
        report.ok(warning.is_hidden(), "deps warning hidden after browser found during install")
        report.ok(
            PLAYWRIGHT_MANUAL_COMMAND not in (page.locator(".warning-region").text_content() or ""),
            "manual command cleared after browser found during install",
        )
        report.equal(
            page.locator("[data-slot='primary']").inner_text().strip(),
            "Дальше",
            "found browser during install enables continue",
        )
        live_text = page.locator("#live").inner_text()
        report.ok("недоступна" not in live_text, "live region does not claim manual fallback")
        report.ok("найден" in live_text, "live region reports found browser")
        report.equal(
            page.evaluate("(key) => sessionStorage.getItem(key)", DEPS_MANUAL_STORAGE_KEY),
            None,
            "found browser during install does not store manual command",
        )
        report.equal(
            page.locator(".error-region").inner_text().strip(),
            "",
            "no error after browser found during install",
        )

    run_scenario(browser, base, report, "install-browser-found", handler, body)


def scenario_install_packages_done(browser: Any, base: str, report: Report) -> None:
    s: dict[str, Any] = {
        "started": False,
        "done": False,
        "polls": 0,
        "deps_checks": 0,
        "install_starts": 0,
    }

    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(
                cmd, done=False, step=4, provider="deepseek", auth=["deepseek"], ready=False
            )
        if cmd == "browser_status":
            return browser_ok(cmd, False)
        if cmd == "browser_deps_check":
            s["deps_checks"] += 1
            if s["done"]:
                return ok(cmd, {"supported": True, "packages": [], "manual_command": None})
            return ok(
                cmd,
                {
                    "supported": True,
                    "packages": ["libnss3"],
                    "manual_command": apt_manual_command(["libnss3"]),
                },
            )
        if cmd == "browser_deps_install_start":
            s["started"] = True
            s["polls"] = 0
            s["install_starts"] += 1
            return ok(cmd, {"running": True})
        if cmd == "job_state":
            if args.get("job") == "browser_deps" and s["started"]:
                s["polls"] += 1
                if s["polls"] == 1:
                    return ok(cmd, {"running": True, "result": None})
                s["done"] = True
                return ok(
                    cmd,
                    {
                        "running": False,
                        "result": ok(
                            "browser deps-install",
                            {"supported": False, "manual_command": PLAYWRIGHT_MANUAL_COMMAND},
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
        report.equal(s["deps_checks"], 1, "packages-done initial deps check")
        page.locator('[data-slot="primary"]').click()
        wait_for_text(page, '[data-slot="primary"]', "Скачать Chromium", timeout=8000)
        report.equal(s["deps_checks"], 2, "install result refreshes deps check")
        report.equal(s["install_starts"], 1, "packages-done install started once")
        warning = page.locator(".warning-region .inline-warning").filter(
            has_text="Chromium не запустится"
        )
        report.ok(warning.is_hidden(), "empty packages hide deps warning")
        report.ok(
            PLAYWRIGHT_MANUAL_COMMAND not in (page.locator(".warning-region").text_content() or ""),
            "empty packages clear unsupported manual command",
        )
        report.equal(
            page.evaluate("(key) => sessionStorage.getItem(key)", DEPS_MANUAL_STORAGE_KEY),
            None,
            "empty packages store no manual fallback",
        )
        report.equal(
            page.locator(".error-region").inner_text().strip(),
            "",
            "packages-done error region empty",
        )

    run_scenario(browser, base, report, "install-packages-done", handler, body)


def scenario_layout(browser: Any, base: str, report: Report, width: int, height: int) -> None:
    def handler(cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "wizard_state":
            return wizard_ok(cmd, done=False, step=2, provider=None, auth=[], ready=True)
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
                scenario_clean_profile_without_browser(browser, base, report)
                scenario_step2_failed_back_reenables_primary(browser, base, report)
                scenario_step3_auth_clears_transition_error(browser, base, report)
                scenario_step3_configured_without_browser(browser, base, report)
                scenario_step4_failed_back_restores_state(browser, base, report)
                scenario_step4_transition_rerender_race(browser, base, report)
                scenario_step4_spin_timer_during_lock(browser, base, report)
                scenario_startup_and_gateway(browser, base, report)
                scenario_skip_browser(browser, base, report)
                scenario_skip_browser_errors(browser, base, report)
                scenario_download_busy_cancel(browser, base, report)
                scenario_download_busy_reload(browser, base, report)
                scenario_download_reattach_window(browser, base, report)
                scenario_found_browser_with_deps(browser, base, report)
                scenario_download_success_skips_deps(browser, base, report)
                scenario_download_browser_error_skips_deps(browser, base, report)
                scenario_deps_manual_fallback(browser, base, report)
                scenario_deps_check_manual_fallback(browser, base, report)
                scenario_deps_check_error_clears_manual(browser, base, report)
                scenario_browser_error_clears_manual(browser, base, report)
                scenario_install_browser_found(browser, base, report)
                scenario_install_packages_done(browser, base, report)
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
