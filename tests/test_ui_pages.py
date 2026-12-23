"""Page-level tests for the redesigned /ui shell and routes."""

from __future__ import annotations

import importlib.resources
import re

import httpx
import pytest

from .conftest import gateway, make_config, make_settings

ADMIN_KEY = "admin-key-0123456789abcdef"
CSRF_INPUT = re.compile(r'name="csrf_token" value="([^"]+)"')
CSRF_META = re.compile(r'name="csrf-token" content="([^"]+)"')


async def _no_upstream(request: httpx.Request) -> httpx.Response:
    raise AssertionError("no upstream call expected")


@pytest.mark.asyncio
async def test_settings_page_requires_auth_and_renders() -> None:
    async with gateway(make_settings(), make_config(), _no_upstream) as (_app, client):
        denied = await client.get("/ui/settings")
        assert denied.status_code == 303
        assert denied.headers["location"] == "/ui/login"

        page = await client.get("/ui")
        assert page.status_code == 200
        match = CSRF_INPUT.search(page.text)
        assert match is not None
        login = await client.post(
            "/ui/login",
            data={"admin_key": ADMIN_KEY, "csrf_token": match.group(1)},
        )
        assert login.status_code == 303
        dashboard = await client.get("/ui")
        assert dashboard.status_code == 200

        settings = await client.get("/ui/settings")
        assert settings.status_code == 200
        assert 'data-screen="settings"' in settings.text
        assert "<h1>Настройки</h1>" in settings.text
        assert "Тема" in settings.text
        assert "Диагностика" in settings.text
        assert "Данные входа" in settings.text
        assert "Проверка входа" in settings.text
        assert "data-theme-input" in settings.text
        assert "data-limit-input" in settings.text
        assert "data-settings-egress" in settings.text
        assert "data-verifications-body" in settings.text
        assert "uv run freeproxy-verify" in settings.text
        assert ADMIN_KEY not in settings.text
        meta = CSRF_META.search(settings.text)
        assert meta is not None

    async with gateway(make_settings(admin_api_key=""), make_config(), _no_upstream) as (
        _app,
        client,
    ):
        await client.get("/ui")
        settings = await client.get("/ui/settings")
        assert settings.status_code == 200
        assert 'data-screen="settings"' in settings.text


@pytest.mark.asyncio
async def test_auth_page_redirects_to_providers() -> None:
    async with gateway(make_settings(admin_api_key=""), make_config(), _no_upstream) as (
        _app,
        client,
    ):
        response = await client.get("/ui/auth")
        assert response.status_code == 303
        assert response.headers["location"] == "/ui/providers"

    async with gateway(make_settings(), make_config(), _no_upstream) as (_app, client):
        response = await client.get("/ui/auth")
        assert response.status_code == 303
        assert response.headers["location"] == "/ui/providers"


@pytest.mark.asyncio
async def test_chat_page_exposes_max_tokens_and_default_alias_data_attributes() -> None:
    settings = make_settings(admin_api_key="", max_output_tokens=500, default_max_tokens=256)
    async with gateway(settings, make_config(), _no_upstream) as (_app, client):
        await client.get("/ui")
        page = await client.get("/ui/playground")
    assert page.status_code == 200
    assert 'data-endpoint="/ui/api/test-chat"' in page.text
    assert 'data-max-tokens="500"' in page.text
    assert 'data-default-max-tokens="256"' in page.text
    assert 'data-default-alias="auto"' in page.text


@pytest.mark.asyncio
async def test_removed_auth_template_is_not_packaged() -> None:
    package = importlib.resources.files("freeproxy")
    template_dir = package / "templates" / "ui"
    names = {entry.name for entry in template_dir.iterdir() if entry.is_file()}
    assert "auth.html" not in names
    assert "settings.html" in names
    assert "icons.html" in names


def _static_ui(name: str) -> str:
    package = importlib.resources.files("freeproxy")
    return (package / "static" / "ui" / name).read_text(encoding="utf-8")


def _ui_template(name: str) -> str:
    package = importlib.resources.files("freeproxy")
    return (package / "templates" / "ui" / name).read_text(encoding="utf-8")


def test_ui_helpers_support_href_and_optional_dialog_focus_restore() -> None:
    ui = _static_ui("ui.js")
    assert "if (options.href !== undefined && options.href !== null) {" in ui
    assert 'node.setAttribute("href", String(options.href));' in ui
    assert "export function closeDialog(dialog, options = {}) {" in ui
    assert "if (options.restoreFocus === false) {" in ui
    assert "dialogSuppressFocus.add(dialog);" in ui
    assert "const suppress = dialogSuppressFocus.has(dialog);" in ui
    assert "if (suppress) {" in ui

    dashboard = _static_ui("dashboard.js")
    assert 'href: "/ui/providers", text: "Открыть сервисы"' in dashboard
    assert 'href: "/ui/playground", text: "Открыть чат"' in dashboard


def test_provider_script_health_recheck_giga_and_pending_commands() -> None:
    script = _static_ui("providers.js")
    assert (
        'const UNFINISHED = new Set(["needs_login", "expired", "pending", "giga_unconfigured"]);'
        in script
    )

    health = script[
        script.index("function healthInfo(health)") : script.index("function lastErrorInfo(")
    ]
    assert (
        "const hasStatus = health.status_code !== null && health.status_code !== undefined;"
        in health
    )
    assert (
        "const hasLatency = health.latency_ms !== null && health.latency_ms !== undefined;"
        in health
    )
    assert "const latencyPositive = hasLatency && Number(health.latency_ms) > 0;" in health
    assert "health.checked === true ||" in health
    assert "health.checked === undefined && (hasStatus || latencyPositive)" in health
    assert "if (!checked) {" in health
    assert 'return { text: "Не проверялось", detail: "" };' in health
    assert (
        'return { text: health.ok ? "Отвечает" : "Не отвечает", detail: parts.join(" · ") };'
        in health
    )
    assert "parts.push(`${Math.round(Number(health.latency_ms))} мс`);" in health

    last_error = script[
        script.index("function lastErrorInfo(provider)") : script.index(
            "export function initProviders()"
        )
    ]
    assert "const failedWithoutStatus =" in last_error
    assert "health.checked === true ||" in last_error
    assert "health.checked === undefined && Number(health.latency_ms) > 0" in last_error
    assert "if (failedWithoutStatus) {" in last_error
    assert 'return "Нет ответа";' in last_error

    assert "const openDetailsFor = (row, id) => {" in script
    assert "details.open = true;" in script
    check = script[script.index("const runCheck = async") : script.index("const runReset = async")]
    assert "openDetailsFor(row, id);" in check
    assert check.index("openDetailsFor(row, id);") < check.index("apiPostEmpty(")

    recheck = script[
        script.index("const runRecheck = async") : script.index('root.addEventListener("toggle"')
    ]
    assert "buttons.push(button);" in recheck
    assert "} finally {" in recheck
    assert "for (const item of buttons) {" in recheck
    assert "if (item.isConnected) {" in recheck
    assert "setBusy(item, false);" in recheck

    giga = script[
        script.index('if (status.kind === "giga_unconfigured") {') : script.index(
            "} else {", script.index('if (status.kind === "giga_unconfigured") {')
        )
    ]
    assert "GIGA_* в .env" in giga
    assert "Задайте GIGA_AUTH_KEY или GIGA_CLIENT_ID и GIGA_CLIENT_SECRET в .env" in giga
    assert "Вход через freeproxy-auth для GigaChat не используется." in giga
    assert "uv run freeproxy-auth login" not in giga
    assert "makeRecheckButton(id)" in giga

    assert 'const pending = status.kind === "pending";' in script
    assert "? `uv run freeproxy-verify --provider ${id}`" in script
    assert ": `uv run freeproxy-auth login ${id}`" in script
    assert '"Команда проверки"' in script
    assert '"Как настроить"' in script
    assert '"Команда входа"' in script


def test_models_script_lists_direct_models_only() -> None:
    script = _static_ui("models.js")
    assert "function isDirectModel(model) {" in script
    assert 'if (model.provider === "auto") {' in script
    assert (
        "Array.isArray(model.routing) ? model.routing.length > 0 : Boolean(model.routing)" in script
    )
    assert "models = incoming.filter(isDirectModel);" in script
    assert "countNode.textContent = `Показано ${filtered.length} из ${models.length}`;" in script
    assert "models.filter((model) => {" in script
    assert "buildModelRow(model)" in script


def test_settings_pause_script_clears_stale_error_and_resyncs() -> None:
    script = _static_ui("settings.js")
    assert "const syncPauseFromGateway = (options = {}) => {" in script
    assert "if (options.hideError && pauseError) {" in script
    assert "pauseError.hidden = true;" in script
    assert "syncPauseFromGateway({ hideError: true });" in script
    assert "syncPauseFromGateway();" in script
    assert "pauseInput.checked = Boolean(gatewayState.paused);" in script
    assert "pauseInput.checked = previous;" in script


def test_base_template_shows_noscript_notice_without_dead_auth_flag() -> None:
    base = _ui_template("base.html")
    assert "<noscript>" in base
    assert "Для действий в интерфейсе нужен JavaScript. Включите его в браузере." in base
    assert "data-authenticated" not in base


def test_opencode_copy_is_truthful_for_web_mode_and_has_no_dead_controls() -> None:
    template = _ui_template("opencode.html")
    script = _static_ui("opencode.js")
    for forbidden in (
        "Выбрать файл",
        "Откроется в отдельном окне терминала",
        "Версия не определилась",
        "data-pr3-opencode-install",
        "data-pr3-opencode-path",
        "reserved-slot",
    ):
        assert forbidden not in template, forbidden
        assert forbidden not in script, forbidden

    assert "OpenCode ищется в PATH." in template
    assert "добавьте его папку в PATH и перезапустите шлюз." in template
    assert "Версия не проверяется в веб-режиме" in script
    assert (
        "В веб-режиме терминал не открывается. Скопируйте команду и выполните её в терминале."
        in script
    )
    assert "В веб-режиме установка и запуск выполняются вручную в терминале." in script
    assert "data-opencode-status-region" in template
    assert "data-opencode-copy-config" in template
    assert "data-opencode-download" in template


def test_icons_template_contains_only_used_icons() -> None:
    icons = _ui_template("icons.html")
    assert re.findall(r'name == "([^"]+)"', icons) == [
        "menu",
        "x",
        "logout",
        "copy",
        "arrow-right",
        "stop",
    ]
    css = _static_ui("app.css")
    assert "reserved-slot" not in css
    for template_name in (
        "base.html",
        "dashboard.html",
        "error.html",
        "login.html",
        "logs.html",
        "models.html",
        "opencode.html",
        "playground.html",
        "providers.html",
        "settings.html",
    ):
        template = _ui_template(template_name)
        assert "reserved-slot" not in template, template_name
        assert "data-pr3-" not in template, template_name


def test_settings_diagnostics_browser_row_and_egress_counts() -> None:
    script = _static_ui("settings.js")
    assert "const browserLabel = () => {" in script
    assert "const browser = overview && overview.browser;" in script
    assert 'return channel ? `Найден (${channel})` : "Найден";' in script
    assert 'return "Не найден";' in script
    assert "const browserText = browserLabel();" in script
    assert '"Браузер",' in script
    assert "`Браузер: ${browserLabel()}`" in script
    assert "Скопировать диагностику" in _ui_template("settings.html")

    assert "function egressModeLabel(mode) {" in script
    assert 'return "только помеченные сервисы";' in script
    assert 'return "все запросы";' in script
    assert 'return "выключен";' in script
    assert "`Режим: ${egressModeLabel(egress.mode)}.`" in script
    assert "const cooldown = Number(egress.cooldown_count) || 0;" in script
    assert "const unchecked = Number(egress.unchecked_count) || 0;" in script
    assert "summary += `, cooldown ${formatNumber(cooldown)}`;" in script
    assert "summary += `, не проверено ${formatNumber(unchecked)}`;" in script


def test_logs_script_loads_latest_tail_and_catches_up_pages() -> None:
    script = _static_ui("logs.js")
    assert "const PAGE_LIMIT = 200;" in script
    assert "const MAX_ENTRIES = 500;" in script
    assert "const MAX_CATCHUP_PAGES = 5;" in script
    assert "const MAX_FORCE_PAGES = 50;" in script
    assert 'params.set("tail", "1");' in script
    assert 'params.set("limit", String(PAGE_LIMIT));' in script
    assert 'params.set("after", String(cursor));' in script
    assert 'if (filterErrors) {\n      params.set("level", "error");' in script
    assert "const maxPages = force ? MAX_FORCE_PAGES : MAX_CATCHUP_PAGES;" in script
    assert "const nextCursor = Number.isFinite(next) && next >= cursor ? next : cursor;" in script
    assert "if (pageEntries.length < PAGE_LIMIT) {" in script
    assert "after = cursor;" in script
    assert (
        "entries = Array.isArray(data.entries) ? data.entries.slice(-MAX_ENTRIES) : [];" in script
    )
    assert "const seen = new Set(entries.map((entry) => entry.seq));" in script
    assert "const unique = fresh.filter((entry) => !seen.has(entry.seq));" in script
    assert "const overflow = entries.length - MAX_ENTRIES;" in script
    assert "entries.splice(0, overflow);" in script
    assert "await copyText(buildCopyText(entries));" in script
    assert "Скопировано записей: ${entries.length}." in script
    assert "manualRefresh" in script
    assert "poll({ force: true });" in script
    assert (
        "if ((!force && inFlight) || (!auto && !force) || (document.hidden && !force)) {" in script
    )
    assert "let pollGeneration = 0;" in script
    assert "let activeController = null;" in script
    assert "let activePollPromise = null;" in script
    assert "const generation = ++pollGeneration;" in script
    assert "const controller = new AbortController();" in script
    assert "apiGet(buildPollUrl(cursor), { signal: controller.signal })" in script
    assert "generation !== pollGeneration ||" in script
    assert "controller.signal.aborted ||" in script
    assert "const invalidateActivePoll = () => {" in script
    assert "pollGeneration += 1;" in script
    assert "controller.abort();" in script
    assert "const waitForSettlement = (promise, timeoutMs) =>" in script
    assert "await waitForSettlement(running, 1500);" in script
    assert "if (!settled) {" in script
    assert (
        '"Не удалось обновить журнал: предыдущий запрос не завершился. Повторите попытку.",'
        in script
    )
    assert 'error && error.name === "AbortError"' in script
    assert "invalidateActivePoll();" in script
    # The cursor is committed only after the full catch-up loop finishes.
    poll_body = script[
        script.index("const poll = (options = {}) => {") : script.index("const waitForSettlement")
    ]
    assert poll_body.index("after = cursor;") > poll_body.index("while (pages < maxPages)")
    assert (
        "after = cursor;"
        not in poll_body[
            poll_body.index("while (pages < maxPages)") : poll_body.index("after = cursor;")
        ]
    )
    assert "loadInitial();" in script
    assert "window.setInterval(() => {" in script


def test_dashboard_script_uses_checked_unchecked_and_auth_configured() -> None:
    script = _static_ui("dashboard.js")
    assert "function providerCounts(overview) {" in script
    assert "if (providers.checked !== undefined && providers.checked !== null) {" in script
    assert "checked = Math.max(0, Number(providers.checked) || 0);" in script
    assert (
        "checked = Math.max(0, enabled - Math.max(0, Number(providers.unchecked) || 0));" in script
    )
    assert "checked = healthy > 0 ? enabled : 0;" in script
    assert "function authConfigured(overview) {" in script
    assert (
        "if (providers.auth_required !== undefined && providers.auth_required !== null) {" in script
    )
    assert "const authRequired = Math.max(0, Number(providers.auth_required) || 0);" in script
    assert "if (authRequired === 0) {\n      return true;\n    }" in script
    assert 'return configured > 0 || auth.giga === "SET";' in script
    assert 'if (checked === 0) {\n    return "Проверка не выполнялась";' in script
    assert "return `Готовы ${healthy} из ${enabled}`;" in script
    assert "return checked > 0 && healthy === 0;" in script
    assert 'text: "Открыть чат"' in script
    assert 'text: "Открыть сервисы"' in script


def test_provider_script_handles_auth_kind_none_without_login_command() -> None:
    script = _static_ui("providers.js")
    assert (
        'const authKind = provider.auth_kind || (provider.id === "giga" ? "giga" : "store");'
        in script
    )
    none_branch = script[
        script.index('if (authKind === "none") {') : script.index(
            "if (provider.verification && provider.verification.pending) {"
        )
    ]
    assert "if (health.checked !== true) {" in none_branch
    assert 'kind: "none_unchecked", label: "Не проверялось"' in none_branch
    assert "if (health.ok) {" in none_branch
    assert 'kind: "none_ready", label: "Готов"' in none_branch
    assert 'kind: "none_failed", label: "Не отвечает"' in none_branch
    assert "freeproxy-auth" not in none_branch
    assert "login" not in none_branch
    # auth_kind none wins over a pending verification marker: health only, no verify command.
    assert script.index('if (authKind === "none") {') < script.index(
        "if (provider.verification && provider.verification.pending) {"
    )
    assert 'if (kind === "ready" || kind === "none_ready") {' in script
    assert 'if (kind === "disabled" || kind === "none_unchecked") {' in script
    assert 'if (kind === "none_failed") {' in script
    # Non-auth providers are not in UNFINISHED, so their row action is a health check.
    assert (
        'const UNFINISHED = new Set(["needs_login", "expired", "pending", "giga_unconfigured"]);'
        in script
    )
