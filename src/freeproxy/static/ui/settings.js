import { apiGet, apiPost, apiPostEmpty } from "./api.js";
import { gatewayState, subscribeGateway, updateGateway } from "./state.js";
import { writeTheme } from "./storage.js";
import {
  clear,
  closeDialog,
  copyText,
  createCopyControl,
  el,
  formatDuration,
  formatNumber,
  makeButton,
  openDialog,
  qs,
  qsa,
  setBusy,
} from "./ui.js";

let diagnosticsExtension = null;
let activeDiagnosticsRefresh = null;

export function setDiagnosticsExtension(extension) {
  diagnosticsExtension = extension || null;
}

export function refreshDiagnostics() {
  if (typeof activeDiagnosticsRefresh === "function") {
    activeDiagnosticsRefresh();
  }
}

function factRow(label, valueNode) {
  return el("div", { className: "facts__row" }, [
    el("dt", { text: label }),
    el("dd", {}, valueNode),
  ]);
}

function skeletonLines(count, heightClass) {
  const list = el("div", { className: "skeleton-list", attrs: { "aria-hidden": "true" } });
  for (let index = 0; index < count; index += 1) {
    list.append(el("div", { className: `skeleton ${heightClass}` }));
  }
  return list;
}

function formatLimit(value) {
  if (value === null || value === undefined) {
    return "∞";
  }
  const number = Number(value);
  if (!Number.isFinite(number)) {
    return "∞";
  }
  if (number === 0) {
    return "∞";
  }
  return formatNumber(number);
}

function egressModeLabel(mode) {
  switch (String(mode || "").toLowerCase()) {
    case "off":
      return "выключен";
    case "egress":
      return "только помеченные сервисы";
    case "all":
      return "все запросы";
    default:
      return mode ? String(mode) : "нет данных";
  }
}

function verificationReason(reason) {
  switch (reason) {
    case "captcha":
      return "капча";
    case "waf":
      return "WAF";
    case "auth":
      return "вход";
    case "waf_ip":
      return "WAF по IP";
    default:
      return "проверка";
  }
}

function verificationAction(action) {
  switch (action) {
    case "browser_captcha":
      return "проверка в браузере";
    case "browser_login":
      return "вход в браузере";
    case "env_config":
      return "настройки окружения";
    case "wait":
      return "подождать";
    case "none":
      return "нет действия";
    default:
      return "действие";
  }
}

function verificationStatus(status) {
  switch (status) {
    case "pending":
      return "ожидает";
    case "awaiting_human":
      return "ждёт человека";
    case "verifying":
      return "проверяется";
    default:
      return status || "—";
  }
}

export function initSettings() {
  const screen = qs('[data-screen="settings"]');
  if (!screen) {
    return;
  }
  const themeInputs = qsa("[data-theme-input]", screen);
  const themeStatus = qs("[data-theme-status]", screen);
  const overviewError = qs("[data-settings-overview-error]", screen);
  const overviewRetries = qsa("[data-settings-overview-retry]", screen);
  const diagnosticsBody = qs("[data-diagnostics-body]", screen);
  const diagnosticsError = qs("[data-diagnostics-error]", screen);
  const diagnosticsRetry = qs("[data-diagnostics-retry]", screen);
  const diagnosticsCopy = qs("[data-diagnostics-copy]", screen);
  const diagnosticsStatus = qs("[data-diagnostics-status]", screen);
  const authExportOpen = qs("[data-auth-export-open]", screen);
  const authExportStatus = qs("[data-auth-export-status]", screen);
  const authExportError = qs("[data-auth-export-error]", screen);
  const authExportDialog = qs("[data-auth-export-dialog]", screen);
  const authExportCancel = qs("[data-auth-export-cancel]", screen);
  const authExportConfirm = qs("[data-auth-export-confirm]", screen);
  const authExportConfirmLabel = qs("[data-auth-export-confirm-label]", screen);
  const pauseInput = qs("[data-settings-pause-input]", screen);
  const pauseState = qs("[data-settings-pause-state]", screen);
  const pauseError = qs("[data-settings-pause-error]", screen);
  const limitInputs = qsa("[data-limit-input]", screen);
  const limitFacts = qs("[data-limit-facts]", screen);
  const limitWarning = qs("[data-limit-warning]", screen);
  const limitError = qs("[data-limit-error]", screen);
  const egressBody = qs("[data-egress-body]", screen);
  const egressError = qs("[data-egress-error]", screen);
  const verificationsBody = qs("[data-verifications-body]", screen);
  const verificationsError = qs("[data-verifications-error]", screen);
  const verificationsRetry = qs("[data-verifications-retry]", screen);

  let overview = null;
  let overviewLoading = true;
  let overviewFailed = false;
  let activeProfile = "balanced";
  let savingPause = false;
  let savingLimits = false;
  let exporting = false;
  let diagnosticsTimer = null;

  const accessModeLabel = () =>
    document.body.dataset.adminKey === "true" ? "Защищённый доступ" : "Локальный доступ";

  const syncThemeInputs = (theme) => {
    for (const input of themeInputs) {
      input.checked = input.value === theme;
    }
  };
  const initialTheme = document.documentElement.dataset.theme === "light" ? "light" : "dark";
  syncThemeInputs(initialTheme);
  for (const input of themeInputs) {
    input.addEventListener("change", () => {
      if (!input.checked) {
        return;
      }
      const theme = input.value === "light" ? "light" : "dark";
      document.documentElement.dataset.theme = theme;
      syncThemeInputs(theme);
      const saved = writeTheme(theme);
      if (themeStatus) {
        themeStatus.textContent = saved ? "Тема сохранена." : "Тема применена до перезагрузки.";
      }
    });
  }

  const renderDiagnosticsLoading = () => {
    diagnosticsBody.setAttribute("aria-busy", "true");
    clear(diagnosticsBody);
    diagnosticsBody.append(
      el("span", { className: "visually-hidden", text: "Загрузка…" }),
      skeletonLines(6, "skeleton--row-32"),
    );
    if (diagnosticsCopy) {
      diagnosticsCopy.disabled = true;
    }
    if (diagnosticsError) {
      diagnosticsError.hidden = true;
    }
  };

  const browserLabel = () => {
    const browser = overview && overview.browser;
    if (!browser || typeof browser.available !== "boolean") {
      return "Нет данных";
    }
    if (!browser.available) {
      return "Не найден";
    }
    const channel = browser.channel ? String(browser.channel) : "";
    return channel ? `Найден (${channel})` : "Найден";
  };

  const diagnosticsCopyText = () => {
    if (!overview) {
      return "";
    }
    const lines = [
      `Сервис: ${overview.service || "Нет данных"}`,
      `Версия: ${overview.version || "Нет данных"}`,
      `Среда: ${overview.environment || "Нет данных"}`,
      `Работает: ${formatDuration(overview.uptime_seconds)}`,
      `Режим доступа: ${accessModeLabel()}`,
      `Браузер: ${browserLabel()}`,
    ];
    if (diagnosticsExtension && typeof diagnosticsExtension.copyLines === "function") {
      for (const line of diagnosticsExtension.copyLines()) {
        if (line) {
          lines.push(String(line));
        }
      }
    }
    return lines.join("\n");
  };

  const renderDiagnostics = () => {
    diagnosticsBody.setAttribute("aria-busy", "false");
    clear(diagnosticsBody);
    if (diagnosticsError) {
      diagnosticsError.hidden = true;
    }
    const browserText = browserLabel();
    const facts = el("dl", { className: "facts" }, [
      factRow("Сервис", overview.service ? el("span", { text: String(overview.service) }) : el("span", { className: "muted", text: "Нет данных" })),
      factRow("Версия", overview.version ? el("span", { text: String(overview.version) }) : el("span", { className: "muted", text: "Нет данных" })),
      factRow("Среда", overview.environment ? el("code", { text: String(overview.environment) }) : el("span", { className: "muted", text: "Нет данных" })),
      factRow(
        "Работает",
        overview.uptime_seconds !== undefined && overview.uptime_seconds !== null
          ? el("span", { className: "num", text: formatDuration(overview.uptime_seconds) })
          : el("span", { className: "muted", text: "Нет данных" }),
      ),
      factRow("Режим доступа", el("span", { text: accessModeLabel() })),
      factRow(
        "Браузер",
        browserText === "Нет данных"
          ? el("span", { className: "muted", text: browserText })
          : el("span", { text: browserText }),
      ),
    ]);
    if (diagnosticsExtension && typeof diagnosticsExtension.rows === "function") {
      for (const row of diagnosticsExtension.rows()) {
        if (row && row.label) {
          facts.append(factRow(row.label, row.valueNode || el("span", { text: row.value || "Нет данных" })));
        }
      }
    }
    diagnosticsBody.append(facts);
    if (diagnosticsCopy) {
      diagnosticsCopy.disabled = false;
    }
  };

  const renderDiagnosticsError = () => {
    diagnosticsBody.setAttribute("aria-busy", "false");
    clear(diagnosticsBody);
    diagnosticsBody.append(el("p", { className: "muted", text: "Нет данных" }));
    if (diagnosticsError) {
      diagnosticsError.hidden = false;
    }
    if (diagnosticsCopy) {
      diagnosticsCopy.disabled = true;
    }
  };

  if (diagnosticsCopy) {
    diagnosticsCopy.addEventListener("click", async () => {
      const text = diagnosticsCopyText();
      if (!text) {
        return;
      }
      try {
        await copyText(text);
        if (diagnosticsStatus) {
          diagnosticsStatus.textContent = "Скопировано.";
        }
        if (diagnosticsTimer) {
          window.clearTimeout(diagnosticsTimer);
        }
        diagnosticsTimer = window.setTimeout(() => {
          if (diagnosticsStatus && diagnosticsStatus.textContent === "Скопировано.") {
            diagnosticsStatus.textContent = "";
          }
        }, 2000);
      } catch (error) {
        if (diagnosticsStatus) {
          diagnosticsStatus.textContent = "Не удалось скопировать. Выделите текст вручную.";
        }
      }
    });
  }

  const renderLimitsLoading = () => {
    for (const input of limitInputs) {
      input.disabled = true;
    }
    if (limitFacts) {
      limitFacts.setAttribute("aria-busy", "true");
      clear(limitFacts);
      limitFacts.append(
        el("span", { className: "visually-hidden", text: "Загрузка…" }),
        skeletonLines(1, "skeleton--row-44"),
      );
    }
    if (limitWarning) {
      limitWarning.hidden = true;
    }
    if (limitError) {
      limitError.hidden = true;
    }
  };

  const renderLimitsFacts = (limits) => {
    clear(limitFacts);
    const facts = el("dl", { className: "facts" }, [
      factRow("Запросов в минуту", el("span", { className: "num", text: formatLimit(limits.rpm) })),
      factRow("Суточная квота", el("span", { className: "num", text: formatLimit(limits.daily_requests) })),
      factRow("Общий лимит в минуту", el("span", { className: "num", text: formatLimit(limits.global_rpm) })),
      factRow("Потоков на клиента", el("span", { className: "num", text: formatLimit(limits.client_max_concurrency) })),
      factRow("Общий поток", el("span", { className: "num", text: formatLimit(limits.global_max_concurrency) })),
    ]);
    limitFacts.append(facts);
  };

  const renderLimits = () => {
    if (!limitFacts) {
      return;
    }
    limitFacts.setAttribute("aria-busy", "false");
    if (!overview || !overview.rate_limit) {
      clear(limitFacts);
      limitFacts.append(el("p", { className: "muted", text: "Нет данных" }));
      for (const input of limitInputs) {
        input.disabled = true;
      }
      if (limitWarning) {
        limitWarning.hidden = true;
      }
      return;
    }
    const rate = overview.rate_limit;
    const candidate = rate.desired || rate.profile || "balanced";
    activeProfile = ["safe", "balanced", "max"].includes(candidate) ? candidate : "balanced";
    for (const input of limitInputs) {
      input.disabled = savingLimits;
      input.checked = input.value === activeProfile;
    }
    renderLimitsFacts(rate.limits || {});
    const showWarning = activeProfile === "max" || rate.profile === "max";
    if (limitWarning) {
      limitWarning.hidden = !showWarning;
    }
  };

  for (const input of limitInputs) {
    input.addEventListener("change", async () => {
      if (!input.checked || savingLimits) {
        return;
      }
      const target = input.value;
      savingLimits = true;
      for (const item of limitInputs) {
        item.disabled = true;
      }
      if (limitError) {
        limitError.hidden = true;
      }
      try {
        const body = await apiPost("/ui/api/rate-limit", { profile: target });
        const nextProfile = body && (body.profile_desired || body.profile) ? String(body.profile_desired || body.profile) : target;
        activeProfile = ["safe", "balanced", "max"].includes(nextProfile) ? nextProfile : target;
        for (const item of limitInputs) {
          item.checked = item.value === activeProfile;
        }
        if (body && body.client_limits) {
          renderLimitsFacts(body.client_limits);
        }
        if (limitWarning) {
          limitWarning.hidden = activeProfile !== "max";
        }
      } catch (error) {
        for (const item of limitInputs) {
          item.checked = item.value === activeProfile;
        }
        if (limitError) {
          limitError.hidden = false;
        }
      } finally {
        savingLimits = false;
        for (const item of limitInputs) {
          item.disabled = !overview || overviewFailed;
        }
      }
    });
  }

  const showOverviewError = () => {
    if (overviewError) {
      overviewError.hidden = false;
    }
  };

  const hideOverviewError = () => {
    if (overviewError) {
      overviewError.hidden = true;
    }
  };

  const loadOverview = async () => {
    overviewLoading = true;
    overviewFailed = false;
    hideOverviewError();
    renderDiagnosticsLoading();
    renderLimitsLoading();
    if (pauseInput) {
      pauseInput.disabled = true;
    }
    if (pauseState) {
      pauseState.textContent = "Проверка…";
    }
    try {
      const data = await apiGet("/ui/api/overview");
      overview = data;
      overviewLoading = false;
      const paused = Boolean(data && data.gateway_paused);
      updateGateway({
        online: true,
        paused,
        status: paused ? "paused" : "ok",
        overview: data,
      });
      renderDiagnostics();
      renderLimits();
      syncPauseFromGateway({ hideError: true });
    } catch (error) {
      overview = null;
      overviewLoading = false;
      overviewFailed = true;
      renderDiagnosticsError();
      renderLimits();
      if (pauseInput) {
        pauseInput.disabled = true;
      }
      if (pauseState) {
        pauseState.textContent = "Нет данных";
      }
      showOverviewError();
    }
  };

  const syncPauseFromGateway = (options = {}) => {
    if (!pauseInput || !pauseState) {
      return;
    }
    if (savingPause) {
      return;
    }
    if (overviewLoading) {
      pauseInput.disabled = true;
      pauseState.textContent = "Проверка…";
      return;
    }
    const online = gatewayState.status === "ok" || gatewayState.status === "paused";
    if (!overview || !online) {
      pauseInput.disabled = true;
      pauseInput.checked = Boolean(gatewayState.paused);
      pauseState.textContent = "Нет данных";
      return;
    }
    if (options.hideError && pauseError) {
      pauseError.hidden = true;
    }
    pauseInput.disabled = false;
    pauseInput.checked = Boolean(gatewayState.paused);
    pauseState.textContent = gatewayState.paused
      ? "Приём запросов приостановлен"
      : "Приём запросов работает";
  };

  if (pauseInput) {
    pauseInput.addEventListener("change", async () => {
      if (savingPause) {
        return;
      }
      const previous = Boolean(gatewayState.paused);
      const target = pauseInput.checked;
      savingPause = true;
      pauseInput.disabled = true;
      pauseInput.setAttribute("aria-busy", "true");
      if (pauseError) {
        pauseError.hidden = true;
      }
      try {
        const result = await apiPost("/ui/api/gateway-pause", { paused: target });
        const paused = Boolean(result && result.paused);
        updateGateway({
          online: true,
          paused,
          status: paused ? "paused" : "ok",
          overview,
        });
        pauseInput.checked = paused;
        if (pauseState) {
          pauseState.textContent = paused
            ? "Приём запросов приостановлен"
            : "Приём запросов работает";
        }
      } catch (error) {
        pauseInput.checked = previous;
        if (pauseError) {
          pauseError.hidden = false;
        }
      } finally {
        savingPause = false;
        pauseInput.removeAttribute("aria-busy");
        syncPauseFromGateway();
      }
    });
  }

  const renderEgressLoading = () => {
    if (!egressBody) {
      return;
    }
    egressBody.setAttribute("aria-busy", "true");
    clear(egressBody);
    egressBody.append(
      el("span", { className: "visually-hidden", text: "Загрузка…" }),
      skeletonLines(1, "skeleton--row-44"),
    );
    if (egressError) {
      egressError.hidden = true;
    }
  };

  const renderEgress = (egress) => {
    if (!egressBody) {
      return;
    }
    egressBody.setAttribute("aria-busy", "false");
    clear(egressBody);
    if (egressError) {
      egressError.hidden = true;
    }
    if (!egress || typeof egress !== "object") {
      egressBody.append(el("p", { className: "muted", text: "Нет данных" }));
      return;
    }
    const enabled = Boolean(egress.enabled);
    const count = Number(egress.endpoints_count) || 0;
    const healthy = Number(egress.healthy_count) || 0;
    let statusText = "Не настроен";
    if (!enabled) {
      statusText = "Выключен";
    } else if (count > 0) {
      let summary = `Включён: ${formatNumber(count)} адресов, здоровых ${formatNumber(healthy)}`;
      const cooldown = Number(egress.cooldown_count) || 0;
      const unchecked = Number(egress.unchecked_count) || 0;
      if (cooldown > 0) {
        summary += `, cooldown ${formatNumber(cooldown)}`;
      }
      if (unchecked > 0) {
        summary += `, не проверено ${formatNumber(unchecked)}`;
      }
      statusText = summary;
    }
    egressBody.append(
      el("p", { className: "provider-detail-value", text: statusText }),
      el("p", { className: "field__hint", text: `Режим: ${egressModeLabel(egress.mode)}.` }),
    );
    if (!enabled) {
      egressBody.append(el("p", { className: "field__hint", text: "Запросы идут к сервисам напрямую." }));
      return;
    }
    const endpoints = Array.isArray(egress.endpoints) ? egress.endpoints : [];
    if (!endpoints.length) {
      egressBody.append(el("p", { className: "field__hint", text: "Адресов нет." }));
      return;
    }
    const list = el("ul", { className: "sheet-list", attrs: { role: "list" } });
    for (const endpoint of endpoints) {
      const tags = el("div", { className: "provider-detail-row" });
      if (endpoint.scheme) {
        tags.append(el("span", { className: "tag", text: String(endpoint.scheme) }));
      }
      if (endpoint.region) {
        tags.append(el("span", { className: "tag", text: String(endpoint.region) }));
      }
      let healthText = "не проверен";
      let healthClass = "tag";
      if (endpoint.healthy === true) {
        healthText = "здоров";
        healthClass = "tag tag--ok";
      } else if (endpoint.healthy === false && endpoint.cooldown_remaining) {
        healthText = `cooldown ${Math.round(Number(endpoint.cooldown_remaining))} с`;
        healthClass = "tag tag--warn";
      } else if (endpoint.healthy === false) {
        healthText = "не отвечает";
        healthClass = "tag tag--bad";
      }
      tags.append(el("span", { className: healthClass, text: healthText }));
      const metaParts = [];
      if (endpoint.latency_ms !== null && endpoint.latency_ms !== undefined) {
        metaParts.push(`задержка ${Math.round(Number(endpoint.latency_ms))} мс`);
      }
      if (endpoint.failures !== undefined) {
        metaParts.push(`ошибок: ${formatNumber(endpoint.failures)}`);
      }
      const children = [
        el("code", { text: String(endpoint.safe_url || "—") }),
        tags,
      ];
      if (metaParts.length) {
        children.push(el("p", { className: "field__hint", text: metaParts.join(" · ") }));
      }
      if (endpoint.last_error) {
        children.push(el("p", { className: "field__hint", text: String(endpoint.last_error) }));
      }
      list.append(el("li", { className: "sheet-row" }, children));
    }
    egressBody.append(list);
  };

  const loadEgress = async () => {
    renderEgressLoading();
    try {
      const data = await apiGet("/ui/api/providers");
      renderEgress(data && data.egress ? data.egress : null);
    } catch (error) {
      if (egressBody) {
        egressBody.setAttribute("aria-busy", "false");
        clear(egressBody);
        egressBody.append(el("p", { className: "muted", text: "Нет данных" }));
      }
      if (egressError) {
        egressError.hidden = false;
      }
    }
  };

  const renderVerificationsLoading = () => {
    if (!verificationsBody) {
      return;
    }
    verificationsBody.setAttribute("aria-busy", "true");
    clear(verificationsBody);
    verificationsBody.append(
      el("span", { className: "visually-hidden", text: "Загрузка…" }),
      skeletonLines(1, "skeleton--row-44"),
    );
    if (verificationsError) {
      verificationsError.hidden = true;
    }
  };

  const renderVerifications = (sessions) => {
    if (!verificationsBody) {
      return;
    }
    verificationsBody.setAttribute("aria-busy", "false");
    clear(verificationsBody);
    if (verificationsError) {
      verificationsError.hidden = true;
    }
    const all = Array.isArray(sessions) ? sessions : [];
    const active = all.filter((item) =>
      item && ["pending", "awaiting_human", "verifying"].includes(item.status),
    );
    if (!active.length) {
      verificationsBody.append(el("p", { className: "field__hint", text: "Активных проверок нет" }));
      return;
    }
    verificationsBody.append(
      el("p", { className: "provider-detail-value", text: `Ждут человека: ${formatNumber(active.length)}` }),
    );
    const list = el("ul", { className: "sheet-list", attrs: { role: "list" } });
    for (const session of active) {
      const rowChildren = [];
      const titleRow = el("div", { className: "provider-detail-row" }, [
        el("code", { text: String(session.provider || "—") }),
        el("span", { className: "tag", text: verificationReason(session.reason) }),
        el("span", { className: "tag", text: verificationStatus(session.status) }),
      ]);
      rowChildren.push(titleRow);
      if (session.action) {
        rowChildren.push(
          el("p", { className: "field__hint", text: `Действие: ${verificationAction(session.action)}.` }),
        );
      }
      if (session.instruction) {
        rowChildren.push(el("p", { className: "field__hint", text: String(session.instruction) }));
      }
      if (session.command) {
        const copy = createCopyControl(
          String(session.command),
          `Скопировать команду проверки для ${session.provider || "сервиса"}`,
        );
        rowChildren.push(
          el("div", { className: "command" }, [
            el("code", { text: String(session.command) }),
            copy.wrapper,
          ]),
        );
      }
      list.append(el("li", { className: "sheet-row" }, rowChildren));
    }
    verificationsBody.append(list);
  };

  const loadVerifications = async () => {
    renderVerificationsLoading();
    try {
      const data = await apiGet("/ui/api/verifications");
      renderVerifications(data && data.sessions ? data.sessions : []);
    } catch (error) {
      if (verificationsBody) {
        verificationsBody.setAttribute("aria-busy", "false");
        clear(verificationsBody);
        verificationsBody.append(el("p", { className: "muted", text: "Нет данных" }));
      }
      if (verificationsError) {
        verificationsError.hidden = false;
      }
    }
  };

  const loadAll = async () => {
    await Promise.all([loadOverview(), loadEgress(), loadVerifications()]);
  };

  for (const button of overviewRetries) {
    button.addEventListener("click", async () => {
      setBusy(button, true);
      try {
        await loadAll();
      } finally {
        setBusy(button, false);
      }
    });
  }

  if (diagnosticsRetry) {
    diagnosticsRetry.addEventListener("click", async () => {
      setBusy(diagnosticsRetry, true);
      try {
        await loadOverview();
      } finally {
        setBusy(diagnosticsRetry, false);
      }
    });
  }

  if (verificationsRetry) {
    verificationsRetry.addEventListener("click", async () => {
      setBusy(verificationsRetry, true);
      try {
        await loadVerifications();
      } finally {
        setBusy(verificationsRetry, false);
      }
    });
  }

  if (authExportOpen) {
    authExportOpen.addEventListener("click", () => {
      if (authExportError) {
        authExportError.hidden = true;
      }
      if (authExportDialog) {
        openDialog(authExportDialog, authExportOpen);
      }
    });
  }

  if (authExportCancel) {
    authExportCancel.addEventListener("click", () => {
      if (exporting) {
        return;
      }
      if (authExportDialog) {
        closeDialog(authExportDialog);
      }
    });
  }

  if (authExportDialog) {
    authExportDialog.addEventListener("cancel", (event) => {
      if (exporting) {
        event.preventDefault();
      }
    });
  }

  if (authExportConfirm) {
    authExportConfirm.addEventListener("click", async () => {
      if (exporting) {
        return;
      }
      exporting = true;
      setBusy(authExportConfirm, true);
      if (authExportConfirmLabel) {
        authExportConfirmLabel.textContent = "Экспортируем…";
      }
      if (authExportCancel) {
        authExportCancel.disabled = true;
      }
      if (authExportStatus) {
        authExportStatus.textContent = "";
      }
      if (authExportError) {
        authExportError.hidden = true;
      }
      let failed = false;
      try {
        await apiPostEmpty("/ui/api/auth/export");
      } catch (error) {
        failed = true;
      }
      if (authExportDialog) {
        closeDialog(authExportDialog);
      }
      if (failed) {
        if (authExportError) {
          authExportError.hidden = false;
        }
      } else if (authExportStatus) {
        authExportStatus.textContent = "Файлы входа экспортированы. Значения не показываются.";
      }
      exporting = false;
      setBusy(authExportConfirm, false);
      if (authExportConfirmLabel) {
        authExportConfirmLabel.textContent = "Экспортировать";
      }
      if (authExportCancel) {
        authExportCancel.disabled = false;
      }
    });
  }

  subscribeGateway(() => {
    syncPauseFromGateway({ hideError: true });
  });

  activeDiagnosticsRefresh = () => {
    if (overview && !overviewLoading && !overviewFailed) {
      renderDiagnostics();
    }
  };

  loadAll();
}
