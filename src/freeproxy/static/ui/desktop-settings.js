import {
  isDesktopRuntime,
  call,
  asDesktopError,
  DESKTOP_ERROR_COPY,
} from "./desktop-ipc.js";
import { createProgressSlot } from "./desktop-progress.js";
import { refreshDiagnostics, setDiagnosticsExtension } from "./settings.js";
import { subscribeGateway } from "./state.js";
import {
  clear,
  copyWithFeedback,
  createCopyControl,
  el,
  makeButton,
  makeCopyButton,
  qs,
} from "./ui.js";

const BROWSER_DOWNLOAD_JOB = "browser_download";
const BROWSER_DEPS_JOB = "browser_deps";
const DEPS_MANUAL_STORAGE_KEY = "freeproxy.desktop.browserDepsManual";
const DEPS_MANUAL_TTL_MS = 10 * 60 * 1000;
const MAX_DEPS_MANUAL_CHARS = 32768;

function clearStoredDepsManual() {
  try {
    window.sessionStorage.removeItem(DEPS_MANUAL_STORAGE_KEY);
  } catch (error) {
    // Storage can be unavailable; the current panel still works.
  }
}

function readStoredDepsManual() {
  let raw = null;
  try {
    raw = window.sessionStorage.getItem(DEPS_MANUAL_STORAGE_KEY);
  } catch (error) {
    // Storage is unavailable: return null so callers keep the in-memory fallback.
    return null;
  }
  if (!raw) {
    return "";
  }
  try {
    const parsed = JSON.parse(raw);
    const command = parsed && typeof parsed.command === "string" ? parsed.command.trim() : "";
    const savedAt = parsed && typeof parsed.savedAt === "number" ? parsed.savedAt : NaN;
    const now = Date.now();
    if (
      command &&
      command.length <= MAX_DEPS_MANUAL_CHARS &&
      Number.isFinite(savedAt) &&
      savedAt <= now + 60000 &&
      now - savedAt <= DEPS_MANUAL_TTL_MS
    ) {
      return command;
    }
  } catch (error) {
    // Fall through and drop malformed state.
  }
  clearStoredDepsManual();
  return "";
}

function storeDepsManual(command) {
  const text = typeof command === "string" ? command.trim() : "";
  if (!text || text.length > MAX_DEPS_MANUAL_CHARS) {
    clearStoredDepsManual();
    return;
  }
  try {
    window.sessionStorage.setItem(
      DEPS_MANUAL_STORAGE_KEY,
      JSON.stringify({ command: text, savedAt: Date.now() }),
    );
  } catch (error) {
    // Cross-render persistence is optional; keep the in-memory fallback.
  }
}

function channelLabel(channel) {
  const value = channel === null || channel === undefined ? "" : String(channel).toLowerCase();
  if (value === "chrome") {
    return "Chrome";
  }
  if (value === "chromium" || value === "bundled" || value === "playwright") {
    return "Chromium";
  }
  return channel ? String(channel) : "";
}

export function initDesktopSettings() {
  if (!isDesktopRuntime()) {
    return;
  }
  const screen = qs('[data-screen="settings"]');
  if (!screen) {
    return;
  }
  const diagnosticsSection = qs("[data-settings-diagnostics]", screen);
  if (!diagnosticsSection || !diagnosticsSection.parentNode) {
    return;
  }

  // Diagnostics extension state
  let appInfo = null;
  let appInfoFailed = false;
  let opencodeStatus = null;
  let opencodeFailed = false;
  let gatewayLabel = "Проверка…";

  const appVersionLabel = () => {
    if (appInfo && appInfo.version) {
      return String(appInfo.version);
    }
    return appInfoFailed ? "Нет данных" : "Проверка…";
  };

  const fpHome = () => (appInfo && appInfo.fp_home ? String(appInfo.fp_home) : "");

  const opencodeLabel = () => {
    if (opencodeStatus && typeof opencodeStatus === "object") {
      if (!opencodeStatus.found) {
        return "Не найден";
      }
      const version = opencodeStatus.version ? ` · Версия ${String(opencodeStatus.version)}` : "";
      return `Найден${version}`;
    }
    return opencodeFailed ? "Нет данных" : "Проверка…";
  };

  setDiagnosticsExtension({
    rows() {
      return [
        {
          label: "Приложение",
          valueNode: el("span", { text: appVersionLabel() }),
        },
        {
          label: "Шлюз",
          valueNode: el("span", { text: gatewayLabel }),
        },
        {
          label: "OpenCode",
          valueNode: el("span", { text: opencodeLabel() }),
        },
        {
          label: "Расположение данных",
          valueNode: fpHome()
            ? el("code", { text: fpHome() })
            : el("span", { className: "muted", text: "Нет данных" }),
        },
      ];
    },
    copyLines() {
      return [
        `Приложение: ${appVersionLabel()}`,
        `Шлюз: ${gatewayLabel}`,
        `OpenCode: ${opencodeLabel()}`,
        `Расположение данных: ${fpHome() || "Нет данных"}`,
      ];
    },
  });

  subscribeGateway((snapshot) => {
    let label = snapshot && snapshot.pillLabel ? String(snapshot.pillLabel) : "";
    if (!label) {
      if (snapshot && snapshot.status === "offline") {
        label = "Нет связи";
      } else if (snapshot && snapshot.status === "paused") {
        label = "На паузе";
      } else if (snapshot && snapshot.status === "ok") {
        label = "Работает";
      } else {
        label = "Проверка…";
      }
    }
    if (label !== gatewayLabel) {
      gatewayLabel = label;
      refreshDiagnostics();
    }
  });

  // Browser panel
  const browserPanel = el("section", {
    className: "panel desktop-browser-panel",
    attrs: {
      "aria-labelledby": "settings-browser-title",
      "data-desktop-browser": true,
    },
  });
  const browserStatusRow = el("div", { className: "desktop-browser-status" });
  const browserStatusText = el("span", { className: "desktop-browser-channel" });
  browserStatusRow.append(
    el("span", {
      className: "skeleton skeleton--row-32 desktop-browser-skeleton",
      attrs: { "aria-hidden": "true" },
    }),
  );
  const browserHint = el("p", {
    className: "field__hint",
    text: "Chromium скачивается в кэш Playwright.",
  });
  const browserProgress = createProgressSlot();
  const browserActions = el("div", { className: "actions-row" });
  const browserDownloadButton = makeButton({
    label: "Скачать Chromium",
    className: "button button--primary",
    spinner: true,
  });
  const browserRecheckButton = makeButton({
    label: "Проверить снова",
    className: "button button--secondary",
    spinner: true,
  });
  browserActions.append(browserDownloadButton, browserRecheckButton);
  const browserMessage = el("p", {
    className: "inline-status",
    attrs: { role: "status", "data-desktop-browser-message": true },
  });
  const browserLibsWarning = el("div", {
    className: "inline-warning desktop-browser-libs",
    attrs: { role: "note", "data-desktop-browser-libs": true },
  });
  browserLibsWarning.hidden = true;
  const browserError = el("div", {
    className: "inline-error",
    attrs: { role: "alert", "data-desktop-browser-error": true },
  });
  browserError.hidden = true;
  browserPanel.append(
    el("h2", { text: "Браузер", attrs: { id: "settings-browser-title" } }),
    browserStatusRow,
    browserHint,
    browserProgress.el,
    browserActions,
    browserMessage,
    browserLibsWarning,
    browserError,
  );

  // App data panel
  const appDataPanel = el("section", {
    className: "panel desktop-appdata-panel",
    attrs: {
      "aria-labelledby": "settings-appdata-title",
      "data-desktop-appdata": true,
    },
  });
  const appDataPath = el("code", {
    className: "desktop-appdata-path",
    text: "Загрузка…",
    attrs: { "data-desktop-appdata-path": true },
  });
  const appDataCopyStatus = el("span", {
    className: "inline-status copy-status",
    attrs: { role: "status", "data-copy-status": true },
  });
  const appDataCopyButton = makeCopyButton("Скопировать путь к данным приложения");
  appDataCopyButton.disabled = true;
  appDataCopyButton.addEventListener("click", async () => {
    const path = fpHome();
    if (!path || appDataCopyButton.disabled) {
      return;
    }
    await copyWithFeedback(appDataCopyButton, path);
  });
  appDataPanel.append(
    el("h2", { text: "Данные приложения", attrs: { id: "settings-appdata-title" } }),
    el("p", {
      text: "Настройки, журналы и данные входа лежат в этой папке. Не пересылайте её другим: внутри есть токены входа.",
    }),
    el("div", { className: "desktop-appdata-row" }, [
      appDataPath,
      el("span", { className: "copy-control" }, [appDataCopyButton, appDataCopyStatus]),
    ]),
  );

  diagnosticsSection.parentNode.insertBefore(browserPanel, diagnosticsSection);
  diagnosticsSection.parentNode.insertBefore(appDataPanel, diagnosticsSection);

  // Browser state
  const browserState = {
    loading: true,
    available: null,
    channel: null,
    version: null,
    failed: false,
    downloading: false,
    download: null,
    cancelBusy: false,
    depsInstalling: false,
    depsCancelBusy: false,
    deps: null,
    depsManual: "",
  };
  let browserSpinTimers = new WeakMap();
  let browserDownloadTimer = null;
  let browserDownloadGeneration = 0;
  let browserDepsTimer = null;
  let browserDepsGeneration = 0;
  let browserStatusGen = 0;
  let lastDepsKey = "";

  const clearDepsManual = () => {
    browserState.depsManual = "";
    clearStoredDepsManual();
  };

  const rememberDepsManual = (value) => {
    const text = typeof value === "string" ? value.trim() : "";
    if (!text) {
      clearDepsManual();
      return;
    }
    browserState.depsManual = text;
    storeDepsManual(text);
  };

  const setButtonBusy = (button, busy) => {
    if (!button) {
      return;
    }
    const existing = browserSpinTimers.get(button);
    if (existing) {
      window.clearTimeout(existing);
      browserSpinTimers.delete(button);
    }
    if (busy) {
      button.dataset.busy = "true";
      button.setAttribute("aria-busy", "true");
      button.setAttribute("aria-disabled", "true");
      const timer = window.setTimeout(() => {
        browserSpinTimers.delete(button);
        if (button.dataset.busy === "true") {
          button.dataset.spin = "true";
        }
      }, 400);
      browserSpinTimers.set(button, timer);
    } else {
      delete button.dataset.busy;
      delete button.dataset.spin;
      button.removeAttribute("aria-busy");
      button.removeAttribute("aria-disabled");
    }
  };

  const browserPillParts = (() => {
    const label = el("span", { className: "status-pill__label", text: "Найден" });
    const pill = el("span", { className: "status-pill", attrs: { "data-state": "ok" } }, [
      el("span", { className: "status-pill__dot", attrs: { "aria-hidden": "true" } }),
      label,
    ]);
    return { pill, label };
  })();

  const renderBrowserStatus = () => {
    clear(browserStatusRow);
    if (browserState.loading) {
      browserStatusRow.append(
        el("span", {
          className: "skeleton skeleton--row-32 desktop-browser-skeleton",
          attrs: { "aria-hidden": "true" },
        }),
      );
      return;
    }
    const failed = browserState.failed === true;
    const available = !failed && browserState.available === true;
    browserPillParts.pill.dataset.state = failed ? "bad" : available ? "ok" : "warn";
    browserPillParts.label.textContent = failed ? "Ошибка" : available ? "Найден" : "Не найден";
    let detail = "";
    if (available) {
      const name = channelLabel(browserState.channel) || "Chrome";
      detail = browserState.version ? `${name} · версия ${String(browserState.version)}` : name;
    }
    browserStatusText.textContent = detail;
    browserStatusText.hidden = !detail;
    browserStatusRow.append(browserPillParts.pill, browserStatusText);
  };

  const renderBrowserProgress = () => {
    if (browserState.downloading) {
      const data = browserState.download;
      const relevant = data && data.kind === "browser" ? data : null;
      browserProgress.show({
        label: "Скачиваем Chromium…",
        downloaded: relevant ? relevant.downloaded_bytes : null,
        total: relevant ? relevant.total_bytes : null,
        busy: true,
        cancelLabel: "Отменить загрузку",
        onCancel: cancelBrowserDownload,
        cancelDisabled: browserState.cancelBusy,
      });
    } else if (browserState.depsInstalling) {
      browserProgress.show({
        label: "Ожидаем ввод пароля в системном окне…",
        busy: true,
      });
    } else {
      browserProgress.hide();
    }
  };

  const renderBrowserActions = () => {
    const busy = browserState.downloading || browserState.depsInstalling;
    browserDownloadButton.textContent = "";
    browserDownloadButton.append(
      el("span", { className: "button__spinner", attrs: { "aria-hidden": "true" } }),
      el("span", { text: browserState.downloading ? "Скачиваем…" : "Скачать Chromium" }),
    );
    setButtonBusy(browserDownloadButton, browserState.downloading);
    if (!browserState.downloading) {
      if (browserState.depsInstalling) {
        browserDownloadButton.setAttribute("aria-disabled", "true");
      } else {
        browserDownloadButton.removeAttribute("aria-disabled");
      }
    }
    browserDownloadButton.disabled = false;
    browserRecheckButton.disabled = busy;
  };

  const renderBrowserError = () => {
    clear(browserError);
    if (!browserState.error) {
      browserError.hidden = true;
      return;
    }
    browserError.append(
      el("strong", { text: browserState.error.heading }),
      el("p", { text: browserState.error.text }),
    );
    browserError.hidden = false;
  };

  const renderBrowserLibs = () => {
    clear(browserLibsWarning);
    const deps = browserState.deps;
    const packages = deps && Array.isArray(deps.packages) ? deps.packages : [];
    const manual = browserState.depsManual || "";
    if (!packages.length && !manual) {
      browserLibsWarning.hidden = true;
      return;
    }
    browserLibsWarning.hidden = false;
    browserLibsWarning.append(
      el("p", {
        text: manual
          ? "Chromium не запустится: в системе не хватает компонентов, а автоматическая установка библиотек недоступна. Выполните команду в терминале и нажмите «Проверить снова»:"
          : "Chromium не запустится: в системе не хватает компонентов. Нажмите «Установить библиотеки». Система запросит пароль администратора в своём окне — в приложении он не вводится и не сохраняется.",
      }),
    );
    if (manual) {
      const copy = createCopyControl(manual, "Скопировать команду установки библиотек");
      browserLibsWarning.append(
        el("div", { className: "desktop-fallback-command desktop-libs-manual" }, [
          el("code", { text: manual }),
          copy.wrapper,
        ]),
      );
    }
    if (packages.length) {
      const details = el("details", { className: "desktop-libs-details" }, [
        el("summary", { text: "Каких библиотек не хватает" }),
        el("ul", { className: "desktop-libs-list", attrs: { role: "list" } }),
      ]);
      const list = qs("ul", details);
      for (const name of packages) {
        list.append(el("li", {}, [el("code", { text: String(name) })]));
      }
      browserLibsWarning.append(details);
    }
    if (!manual) {
      const installButton = makeButton({
        label: browserState.depsInstalling ? "Устанавливаем…" : "Установить библиотеки",
        className: "button button--primary",
        spinner: true,
      });
      if (browserState.depsInstalling) {
        setButtonBusy(installButton, true);
      } else if (browserState.depsCancelBusy) {
        installButton.setAttribute("aria-disabled", "true");
      }
      installButton.addEventListener("click", () => {
        if (
          browserState.depsInstalling ||
          installButton.getAttribute("aria-disabled") === "true"
        ) {
          return;
        }
        startDepsInstall();
      });
      const row = el("div", { className: "actions-row desktop-libs-actions" }, [installButton]);
      if (browserState.depsInstalling) {
        row.append(
          el("p", {
            className: "inline-status",
            text: "Ожидаем ввод пароля в системном окне…",
          }),
        );
        const cancelButton = makeButton({
          label: "Отменить установку",
          className: "button button--secondary",
          spinner: true,
        });
        if (browserState.depsCancelBusy) {
          setButtonBusy(cancelButton, true);
        }
        cancelButton.addEventListener("click", () => {
          if (cancelButton.getAttribute("aria-disabled") === "true") {
            return;
          }
          cancelDepsInstall();
        });
        row.append(cancelButton);
      }
      browserLibsWarning.append(row);
    }
  };

  const renderBrowserPanel = () => {
    renderBrowserStatus();
    renderBrowserProgress();
    renderBrowserActions();
    renderBrowserError();
    renderBrowserLibs();
    browserMessage.textContent = browserState.message || "";
  };

  // Browser download job
  const stopBrowserDownloadPolling = () => {
    browserDownloadGeneration += 1;
    if (browserDownloadTimer !== null) {
      window.clearTimeout(browserDownloadTimer);
      browserDownloadTimer = null;
    }
  };

  const handleBrowserDownloadResult = async (result) => {
    const envelope = result && typeof result === "object" ? result : {};
    browserState.downloading = false;
    browserState.cancelBusy = false;
    browserState.download = null;
    if (envelope.ok === false) {
      const error = envelope.error && typeof envelope.error === "object" ? envelope.error : {};
      const code = String(error.code || "");
      if (code === "download_cancelled") {
        browserState.error = null;
        browserState.message = "Загрузка отменена. Можно скачать заново.";
      } else if (code === "backend_timeout" || code === "init_failed") {
        browserState.error = {
          heading: "Не удалось скачать Chromium",
          text: DESKTOP_ERROR_COPY[code],
        };
        browserState.message = "";
      } else {
        browserState.error = {
          heading: "Не удалось скачать Chromium",
          text: "Проверьте интернет и попробуйте снова.",
        };
        browserState.message = "";
      }
      renderBrowserPanel();
      return;
    }
    browserState.error = null;
    browserState.message = "Chromium сохранён в кэше Playwright.";
    await loadBrowserStatus({ silent: true });
    renderBrowserPanel();
  };

  const startBrowserDownloadPolling = (resumed = false) => {
    stopBrowserDownloadPolling();
    const generation = browserDownloadGeneration;
    const startedAt = Date.now();
    let sawRunning = Boolean(resumed);
    let handled = false;
    const tick = async () => {
      if (generation !== browserDownloadGeneration) {
        return;
      }
      let progressData = null;
      let jobData = null;
      try {
        const results = await Promise.all([
          call("download_progress").catch(() => null),
          call("job_state", { job: BROWSER_DOWNLOAD_JOB }).catch(() => null),
        ]);
        progressData = results[0];
        jobData = results[1];
      } catch (error) {
        progressData = null;
        jobData = null;
      }
      if (generation !== browserDownloadGeneration) {
        return;
      }
      if (progressData && progressData.kind === "browser") {
        browserState.download = progressData;
        renderBrowserProgress();
      }
      if (jobData && !handled) {
        if (jobData.running) {
          sawRunning = true;
        } else if (jobData.result && (sawRunning || Date.now() - startedAt > 2500)) {
          handled = true;
          stopBrowserDownloadPolling();
          await handleBrowserDownloadResult(jobData.result);
          return;
        }
      }
      if (generation !== browserDownloadGeneration) {
        return;
      }
      browserDownloadTimer = window.setTimeout(tick, 500);
    };
    browserDownloadTimer = window.setTimeout(tick, 0);
  };

  const startBrowserDownload = async () => {
    if (browserState.downloading || browserState.depsInstalling) {
      return;
    }
    browserState.error = null;
    browserState.message = "";
    browserState.download = null;
    browserState.cancelBusy = false;
    browserState.downloading = true;
    renderBrowserPanel();
    try {
      await call("browser_download_start");
    } catch (error) {
      const failure = asDesktopError(error);
      browserState.downloading = false;
      if (failure.code === "user_cancelled") {
        browserState.message = "Действие отменено.";
      } else if (failure.code === "download_busy") {
        browserState.error = {
          heading: "Не удалось скачать Chromium",
          text: "Другая загрузка уже идёт. Дождитесь её окончания и повторите.",
        };
      } else if (failure.code === "backend_timeout" || failure.code === "init_failed") {
        browserState.error = {
          heading: "Не удалось скачать Chromium",
          text: DESKTOP_ERROR_COPY[failure.code],
        };
      } else {
        browserState.error = {
          heading: "Не удалось скачать Chromium",
          text: "Проверьте интернет и попробуйте снова.",
        };
      }
      renderBrowserPanel();
      return;
    }
    startBrowserDownloadPolling(false);
  };

  async function cancelBrowserDownload() {
    if (!browserState.downloading || browserState.cancelBusy) {
      return;
    }
    browserState.cancelBusy = true;
    renderBrowserProgress();
    try {
      await call("download_cancel");
    } catch (error) {
      browserState.message = asDesktopError(error).code === "user_cancelled"
        ? "Действие отменено."
        : "Не удалось отменить загрузку. Попробуйте ещё раз.";
      renderBrowserPanel();
    } finally {
      browserState.cancelBusy = false;
      if (browserState.downloading) {
        renderBrowserProgress();
      }
    }
  }

  // Browser dependencies job
  const stopBrowserDepsPolling = () => {
    browserDepsGeneration += 1;
    if (browserDepsTimer !== null) {
      window.clearTimeout(browserDepsTimer);
      browserDepsTimer = null;
    }
  };

  const startBrowserDepsPolling = () => {
    stopBrowserDepsPolling();
    const generation = browserDepsGeneration;
    let handled = false;
    const tick = async () => {
      if (generation !== browserDepsGeneration) {
        return;
      }
      let jobData = null;
      try {
        jobData = await call("job_state", { job: BROWSER_DEPS_JOB });
      } catch (error) {
        jobData = null;
      }
      if (generation !== browserDepsGeneration) {
        return;
      }
      if (jobData && !handled && !jobData.running && jobData.result) {
        handled = true;
        stopBrowserDepsPolling();
        const envelope = jobData.result && typeof jobData.result === "object" ? jobData.result : {};
        browserState.depsInstalling = false;
        browserState.depsCancelBusy = false;
        if (envelope.ok === false) {
          const error = envelope.error && typeof envelope.error === "object" ? envelope.error : {};
          const code = String(error.code || "");
          if (code === "browser_deps_cancelled") {
            browserState.message = "Установка отменена. Без библиотек Chromium не запустится.";
            browserState.error = null;
          } else if (code === "backend_timeout" || code === "init_failed") {
            browserState.error = {
              heading: "Не удалось установить библиотеки",
              text: DESKTOP_ERROR_COPY[code],
            };
            browserState.message = "";
          } else {
            browserState.error = {
              heading: "Не удалось установить библиотеки",
              text: "Проверьте подключение и повторите попытку.",
            };
            browserState.message = "";
          }
          renderBrowserPanel();
        } else {
          browserState.error = null;
          browserState.message = "";
          const resultData =
            envelope.data && typeof envelope.data === "object" ? envelope.data : {};
          const manual =
            resultData.supported === false && typeof resultData.manual_command === "string"
              ? resultData.manual_command.trim()
              : "";
          await loadBrowserStatus({ silent: true, forceDeps: true });
          const packagesEmpty = Boolean(
            browserState.deps &&
            browserState.deps.supported === true &&
            Array.isArray(browserState.deps.packages) &&
            !browserState.deps.packages.length
          );
          if (manual && !browserState.available && !browserState.error && !packagesEmpty) {
            rememberDepsManual(manual);
          }
          renderBrowserPanel();
        }
        return;
      }
      browserDepsTimer = window.setTimeout(tick, 500);
    };
    browserDepsTimer = window.setTimeout(tick, 0);
  };

  const startDepsInstall = async () => {
    if (browserState.depsInstalling || browserState.downloading) {
      return;
    }
    browserState.error = null;
    browserState.message = "";
    browserState.depsInstalling = true;
    browserState.depsCancelBusy = false;
    renderBrowserPanel();
    try {
      await call("browser_deps_install_start");
    } catch (error) {
      const failure = asDesktopError(error);
      browserState.depsInstalling = false;
      if (failure.code === "user_cancelled") {
        browserState.message = "Действие отменено.";
        renderBrowserPanel();
        return;
      }
      browserState.error = {
        heading: "Не удалось установить библиотеки",
        text:
          failure.code === "backend_timeout" || failure.code === "init_failed"
            ? DESKTOP_ERROR_COPY[failure.code]
            : "Проверьте подключение и повторите попытку.",
      };
      renderBrowserPanel();
      return;
    }
    startBrowserDepsPolling();
  };

  const cancelDepsInstall = async () => {
    if (!browserState.depsInstalling || browserState.depsCancelBusy) {
      return;
    }
    browserState.depsCancelBusy = true;
    renderBrowserLibs();
    try {
      await call("browser_deps_cancel");
    } catch (error) {
      const failure = asDesktopError(error);
      browserState.depsCancelBusy = false;
      if (failure.code === "user_cancelled") {
        browserState.message = "Действие отменено.";
        renderBrowserPanel();
        return;
      }
      browserState.error = {
        heading: "Не удалось установить библиотеки",
        text:
          failure.code === "backend_timeout" || failure.code === "init_failed"
            ? DESKTOP_ERROR_COPY[failure.code]
            : "Проверьте подключение и повторите попытку.",
      };
      renderBrowserPanel();
    }
  };

  async function checkBrowserDeps(generation) {
    const key = `${browserState.available}|${browserState.channel}|${browserState.version}`;
    if (browserState.available) {
      browserState.deps = null;
      clearDepsManual();
      lastDepsKey = "";
      return true;
    }
    try {
      const data = await call("browser_deps_check");
      if (generation !== browserStatusGen) {
        return false;
      }
      if (!data || typeof data !== "object") {
        throw new Error("malformed browser deps response");
      }
      if (data.supported === false) {
        const manual = typeof data.manual_command === "string" ? data.manual_command.trim() : "";
        browserState.deps = null;
        rememberDepsManual(manual);
      } else if (data.supported === true && Array.isArray(data.packages)) {
        browserState.deps = data;
        if (!data.packages.length) {
          clearDepsManual();
        }
      } else {
        throw new Error("malformed browser deps response");
      }
      browserState.error = null;
      lastDepsKey = key;
      return true;
    } catch (error) {
      if (generation !== browserStatusGen) {
        return false;
      }
      browserState.deps = null;
      clearDepsManual();
      const failure = asDesktopError(error);
      browserState.error = {
        heading: "Не удалось проверить библиотеки",
        text:
          failure.code === "backend_timeout" || failure.code === "init_failed"
            ? DESKTOP_ERROR_COPY[failure.code]
            : "Проверьте связь с приложением и повторите.",
      };
      lastDepsKey = "";
      return false;
    }
  }

  async function loadBrowserStatus(options = {}) {
    const silent = Boolean(options.silent);
    const forceDeps = Boolean(options.forceDeps);
    const generation = ++browserStatusGen;
    if (!silent) {
      browserState.loading = true;
      renderBrowserPanel();
    }
    try {
      const data = await call("browser_status");
      if (generation !== browserStatusGen) {
        return;
      }
      browserState.available = Boolean(data && data.available);
      browserState.channel = data && data.channel !== undefined ? data.channel : null;
      browserState.version = data && data.version !== undefined ? data.version : null;
      browserState.loading = false;
      browserState.failed = false;
      browserState.error = null;
      if (browserState.available) {
        browserState.deps = null;
        clearDepsManual();
        lastDepsKey = "";
      } else if (!browserState.depsInstalling) {
        const storedManual = readStoredDepsManual();
        if (storedManual !== null) {
          browserState.depsManual = storedManual;
        }
        const key = `${browserState.available}|${browserState.channel}|${browserState.version}`;
        if (forceDeps || key !== lastDepsKey) {
          await checkBrowserDeps(generation);
        }
      }
    } catch (error) {
      if (generation !== browserStatusGen) {
        return;
      }
      const failure = asDesktopError(error);
      browserState.loading = false;
      browserState.failed = true;
      browserState.available = false;
      browserState.channel = null;
      browserState.version = null;
      browserState.deps = null;
      browserState.message = "";
      clearDepsManual();
      lastDepsKey = "";
      browserState.error = {
        heading: "Не удалось проверить браузер",
        text:
          failure.code === "backend_timeout" || failure.code === "init_failed"
            ? DESKTOP_ERROR_COPY[failure.code]
            : "Проверьте связь с приложением и повторите.",
      };
    }
    if (generation !== browserStatusGen) {
      return;
    }
    renderBrowserPanel();
  }

  browserDownloadButton.addEventListener("click", () => {
    if (browserDownloadButton.getAttribute("aria-disabled") === "true") {
      return;
    }
    startBrowserDownload();
  });
  browserRecheckButton.addEventListener("click", async () => {
    if (browserRecheckButton.disabled) {
      return;
    }
    browserState.error = null;
    browserState.message = "";
    browserRecheckButton.setAttribute("aria-busy", "true");
    browserRecheckButton.dataset.busy = "true";
    const timer = window.setTimeout(() => {
      if (browserRecheckButton.dataset.busy === "true") {
        browserRecheckButton.dataset.spin = "true";
      }
    }, 400);
    try {
      await loadBrowserStatus({ forceDeps: true });
    } finally {
      window.clearTimeout(timer);
      delete browserRecheckButton.dataset.busy;
      delete browserRecheckButton.dataset.spin;
      browserRecheckButton.removeAttribute("aria-busy");
    }
  });

  // App info + OpenCode diagnostics
  const loadAppInfo = async () => {
    try {
      const data = await call("app_info");
      appInfo = data && typeof data === "object" ? data : null;
      appInfoFailed = !appInfo;
    } catch (error) {
      appInfo = null;
      appInfoFailed = true;
    }
    if (appInfo && appInfo.fp_home) {
      appDataPath.textContent = String(appInfo.fp_home);
      appDataCopyButton.disabled = false;
    } else {
      appDataPath.textContent = "Нет данных";
      appDataCopyButton.disabled = true;
    }
    refreshDiagnostics();
  };

  const loadOpencodeForDiagnostics = async () => {
    try {
      const data = await call("opencode_status");
      opencodeStatus = data && typeof data === "object" ? data : null;
      opencodeFailed = !opencodeStatus;
    } catch (error) {
      opencodeStatus = null;
      opencodeFailed = true;
    }
    refreshDiagnostics();
  };

  const resumeJobs = async () => {
    try {
      const download = await call("job_state", { job: BROWSER_DOWNLOAD_JOB });
      if (download && download.running && !browserState.downloading) {
        browserState.downloading = true;
        browserState.error = null;
        browserState.message = "";
        renderBrowserPanel();
        startBrowserDownloadPolling(true);
      }
    } catch (error) {
      // Ignore: the status panel already surfaces bridge errors.
    }
    try {
      const deps = await call("job_state", { job: BROWSER_DEPS_JOB });
      if (deps && deps.running && !browserState.depsInstalling) {
        browserState.depsInstalling = true;
        renderBrowserPanel();
        startBrowserDepsPolling();
      }
    } catch (error) {
      // Ignore: the status panel already surfaces bridge errors.
    }
  };

  renderBrowserPanel();
  loadAppInfo();
  loadBrowserStatus();
  loadOpencodeForDiagnostics();
  resumeJobs();
}
