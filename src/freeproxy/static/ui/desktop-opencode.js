import { apiGet } from "./api.js";
import {
  isDesktopRuntime,
  call,
  asDesktopError,
  formatVersion,
  formatBytes,
  DESKTOP_ERROR_COPY,
} from "./desktop-ipc.js";
import { createProgressSlot } from "./desktop-progress.js";
import {
  clear,
  closeDialog,
  copyText,
  createCopyControl,
  el,
  makeButton,
  openDialog,
  qs,
  setBusy,
} from "./ui.js";

const OPENCODE_JOB = "opencode_install";

const COPY = {
  notFoundWithSource:
    "OpenCode не найден на этом компьютере. Это программа для работы с моделями в терминале. Её можно скачать с сайта проекта и установить в папку пользователя.",
  notFoundNoSource:
    "OpenCode не найден на этом компьютере. Автоматическая загрузка OpenCode пока не настроена. Скачайте его с сайта проекта и укажите путь к файлу вручную.",
  downloadFailedHeading: "Не удалось скачать OpenCode",
  downloadFailedText:
    "Проверьте интернет и повторите. Если не получится, укажите путь вручную.",
  checksumHeading: "Файл не прошёл проверку",
  checksumText:
    "Контрольная сумма не совпала. Файл удалён, OpenCode не установлен. Попробуйте скачать ещё раз или укажите путь вручную.",
  installFailedHeading: "Не удалось установить OpenCode",
  installFailedText:
    "Не удалось установить OpenCode в папку пользователя. Проверьте свободное место и повторите или укажите путь вручную.",
  configFailed:
    "Не удалось записать настройки. Проверьте доступ к папке и повторите.",
  launchHeading: "Не удалось открыть терминал",
  launchText:
    "Терминал не открылся. Скопируйте команду и выполните её в терминале вручную.",
  launchNoCommandText: "Терминал не открылся. Запустите OpenCode в терминале вручную.",
};

function hasDownloadSource(info) {
  if (!info || typeof info !== "object") {
    return false;
  }
  return Boolean(
    typeof info.version === "string" &&
      info.version.trim() &&
      Number.isSafeInteger(info.size) && info.size > 0 &&
      typeof info.url === "string" &&
      info.url.trim() &&
      typeof info.sha256 === "string" &&
      info.sha256.trim() &&
      typeof info.asset === "string" &&
      info.asset.trim() &&
      typeof info.install_dir === "string" &&
      info.install_dir.trim(),
  );
}

function isConfigured(status) {
  if (!status || !status.found) {
    return false;
  }
  const config = status.config || {};
  const plugin = status.plugin || {};
  return Boolean(config.exists && plugin.exists);
}

function statusPill(state, label) {
  const labelNode = el("span", { className: "status-pill__label", text: label });
  const pill = el("span", { className: "status-pill", attrs: { "data-state": state } }, [
    el("span", { className: "status-pill__dot", attrs: { "aria-hidden": "true" } }),
    labelNode,
  ]);
  return { pill, labelNode };
}

function factRow(label, valueNode) {
  return el("div", { className: "facts__row" }, [
    el("dt", { text: label }),
    el("dd", {}, valueNode),
  ]);
}

export function initDesktopOpencode() {
  if (!isDesktopRuntime()) {
    return;
  }
  const screen = qs('[data-screen="opencode"]');
  if (!screen) {
    return;
  }
  const primaryBox = qs("[data-opencode-primary]", screen);
  const statusRegion = qs("[data-opencode-status-region]", screen);
  const lead = qs(".page-head .lead", screen);
  const configBody = qs("[data-opencode-config-body]", screen);
  const configFilename = qs("[data-opencode-filename]", screen);
  const copyConfig = qs("[data-opencode-copy-config]", screen);
  const downloadConfig = qs("[data-opencode-download]", screen);
  const configStatus = qs("[data-opencode-config-status]", screen);
  const configError = qs("[data-opencode-config-error]", screen);
  const manualSection = qs(".opencode-manual", screen);
  if (!primaryBox || !statusRegion) {
    return;
  }
  if (lead) {
    lead.textContent =
      "Терминальная программа для работы с моделями. Приложение откроет её в системном терминале и само передаст ключ.";
  }
  primaryBox.classList.add("opencode-primary-box");
  statusRegion.classList.add("opencode-desktop-status");

  const view = {
    loading: true,
    loadError: false,
    status: null,
    release: null,
    downloading: false,
    configuring: false,
    download: null,
    cancelBusy: false,
    installError: null,
    configureError: "",
    statusMessage: "",
    launchNote: "",
    actionBusy: null,
    fallbackCommand: "",
    launchFailed: false,
    installJustFinished: false,
  };

  let structureBuilt = false;
  let pill = null;
  let pillLabel = null;
  let versionNode = null;
  let noteNode = null;
  let actionsNode = null;
  let progress = null;
  let statusLineNode = null;
  let errorNode = null;
  let fallbackNode = null;
  let factsNode = null;
  let installTimer = null;
  let installGeneration = 0;
  let dialogNode = null;
  let manualPathLoaded = false;
  let manualBusy = false;
  let configData = null;
  let configStatusTimer = null;

  const spinTimers = new WeakMap();

  const setButtonBusy = (button, busy) => {
    const existing = spinTimers.get(button);
    if (existing) {
      window.clearTimeout(existing);
      spinTimers.delete(button);
    }
    if (busy) {
      button.dataset.busy = "true";
      button.setAttribute("aria-busy", "true");
      button.setAttribute("aria-disabled", "true");
      const timer = window.setTimeout(() => {
        spinTimers.delete(button);
        if (button.dataset.busy === "true") {
          button.dataset.spin = "true";
        }
      }, 400);
      spinTimers.set(button, timer);
    } else {
      delete button.dataset.busy;
      delete button.dataset.spin;
      button.removeAttribute("aria-busy");
      button.removeAttribute("aria-disabled");
    }
  };

  const makeActionButton = (options) => {
    const button = makeButton({
      label: options.label,
      className: options.className || "button button--secondary",
      spinner: true,
    });
    if (options.busy) {
      setButtonBusy(button, true);
    }
    if (options.onClick) {
      button.addEventListener("click", (event) => {
        if (button.getAttribute("aria-disabled") === "true" || button.disabled) {
          event.preventDefault();
          return;
        }
        options.onClick(event);
      });
    }
    return button;
  };

  // Manual path panel
  const manualInput = el("input", {
    className: "input",
    attrs: {
      id: "desktop-opencode-path",
      type: "text",
      readonly: true,
      placeholder: "Файл не выбран",
      "data-desktop-opencode-path-input": true,
    },
  });
  if (manualSection) {
    clear(manualSection);
    const pickButton = makeButton({
      label: "Выбрать файл",
      className: "button button--secondary",
      spinner: true,
      attrs: { "data-desktop-opencode-pick": true },
    });
    const clearButton = makeButton({
      label: "Сбросить путь",
      className: "button button--secondary",
      attrs: { "data-desktop-opencode-clear": true },
    });
    clearButton.hidden = true;
    const manualStatus = el("p", {
      className: "inline-status",
      attrs: { role: "status", "data-desktop-opencode-path-status": true },
    });
    const manualError = el("div", {
      className: "inline-error",
      attrs: { role: "alert", "data-desktop-opencode-path-error": true },
    });
    manualError.hidden = true;
    const fieldLabel = el("label", {
      className: "field__label",
      text: "Путь к OpenCode",
      attrs: { for: "desktop-opencode-path" },
    });
    manualSection.append(
      el("h2", { text: "Если OpenCode установлен в другое место", attrs: { id: "opencode-manual-title" } }),
      el("p", { className: "opencode-manual__lead", text: "Выберите исполняемый файл OpenCode, а не папку." }),
      el("div", { className: "desktop-manual-row" }, [
        el("div", { className: "desktop-manual-field" }, [fieldLabel, manualInput]),
        el("div", { className: "desktop-manual-buttons" }, [pickButton, clearButton]),
      ]),
      manualStatus,
      manualError,
    );

    const clearManualError = () => {
      clear(manualError);
      manualError.hidden = true;
    };
    const showManualError = (text) => {
      clear(manualError);
      manualError.append(el("p", { text }));
      manualError.hidden = false;
    };
    const setManualStatus = (text) => {
      manualStatus.textContent = text;
    };

    const savePath = async (path) => {
      try {
        const data = await call("opencode_set_path", { path });
        view.status = data && typeof data === "object" && "found" in data ? data : await call("opencode_status");
        view.loading = false;
        view.loadError = false;
        view.installError = null;
        view.configureError = "";
        view.statusMessage = "";
        view.fallbackCommand = "";
        view.launchFailed = false;
        view.launchNote = "";
        manualInput.value = "";
        manualInput.placeholder = "Путь сохранён в приложении";
        clearButton.hidden = !(view.status && view.status.source === "manual");
        clearManualError();
        setManualStatus("Путь сохранён. OpenCode найден.");
        if (view.status && view.status.found) {
          view.release = null;
        }
        renderAll();
      } catch (error) {
        const failure = asDesktopError(error);
        if (failure.code === "user_cancelled") {
          setManualStatus("Действие отменено.");
        } else if (failure.code === "opencode_invalid_binary") {
          showManualError("Этот файл не запускается. Выберите исполняемый файл OpenCode.");
        } else if (failure.code === "backend_unavailable") {
          showManualError("Нет связи с приложением. Перезапустите окно.");
        } else if (failure.code === "backend_timeout" || failure.code === "init_failed") {
          showManualError(DESKTOP_ERROR_COPY[failure.code]);
        } else {
          showManualError("Не удалось сохранить путь. Попробуйте ещё раз.");
        }
      }
    };

    pickButton.addEventListener("click", async () => {
      if (manualBusy) {
        return;
      }
      manualBusy = true;
      clearManualError();
      setManualStatus("");
      setBusy(pickButton, true);
      try {
        const picked = await call("pick_executable");
        const selectedPath = picked && typeof picked.path === "string" ? picked.path : "";
        if (!selectedPath) {
          return;
        }
        await savePath(selectedPath);
      } catch (error) {
        const failure = asDesktopError(error);
        if (failure.code === "dialog_failed") {
          showManualError("Не удалось открыть выбор файла. Повторите попытку.");
        } else if (failure.code === "backend_unavailable") {
          showManualError("Нет связи с приложением. Перезапустите окно.");
        } else if (failure.code === "backend_timeout" || failure.code === "init_failed") {
          showManualError(DESKTOP_ERROR_COPY[failure.code]);
        } else if (failure.code === "opencode_invalid_binary") {
          showManualError("Этот файл не запускается. Выберите исполняемый файл OpenCode.");
        } else {
          showManualError("Не удалось сохранить путь. Попробуйте ещё раз.");
        }
      } finally {
        manualBusy = false;
        if (pickButton.isConnected) {
          setBusy(pickButton, false);
        }
      }
    });

    clearButton.addEventListener("click", async () => {
      if (manualBusy) {
        return;
      }
      manualBusy = true;
      clearManualError();
      setManualStatus("");
      setBusy(clearButton, true);
      try {
        await call("opencode_clear_path");
        manualInput.value = "";
        manualInput.placeholder = "Файл не выбран";
        clearButton.hidden = true;
        setManualStatus("Путь сброшен.");
        await refreshStatus({ silent: true, skipResume: true });
      } catch (error) {
        const failure = asDesktopError(error);
        if (failure.code === "user_cancelled") {
          setManualStatus("Действие отменено.");
        } else if (failure.code === "backend_unavailable") {
          showManualError("Нет связи с приложением. Перезапустите окно.");
        } else if (failure.code === "backend_timeout" || failure.code === "init_failed") {
          showManualError(DESKTOP_ERROR_COPY[failure.code]);
        } else {
          showManualError("Не удалось сбросить путь. Попробуйте ещё раз.");
        }
      } finally {
        manualBusy = false;
        if (clearButton.isConnected) {
          setBusy(clearButton, false);
        }
      }
    });

    manualSection._desktop = {
      manualInput,
      pickButton,
      clearButton,
      manualStatus,
      manualError,
      clearManualError,
      showManualError,
      setManualStatus,
    };
  }
  const manualApi = manualSection ? manualSection._desktop : null;

  const focusManual = () => {
    if (!manualSection) {
      return;
    }
    manualSection.scrollIntoView({ block: "nearest" });
    if (manualApi && manualApi.pickButton) {
      manualApi.pickButton.focus();
    }
  };

  // Status region structure
  const ensureStructure = () => {
    if (structureBuilt) {
      return;
    }
    clear(statusRegion);
    statusRegion.setAttribute("aria-busy", "false");
    const pillParts = statusPill("warn", "Не найден");
    pill = pillParts.pill;
    pillLabel = pillParts.labelNode;
    pill.setAttribute("data-opencode-desktop-pill", "true");
    versionNode = el("span", { className: "opencode-version" });
    const stateRow = el("div", { className: "opencode-state" }, [pill, versionNode]);
    noteNode = el("p", { className: "opencode-note" });
    actionsNode = el("div", { className: "opencode-actions" });
    progress = createProgressSlot();
    statusLineNode = el("p", {
      className: "inline-status opencode-desktop-status-line",
      attrs: { role: "status" },
    });
    errorNode = el("div", {
      className: "inline-error",
      attrs: { role: "alert", "data-desktop-opencode-error": true },
    });
    errorNode.hidden = true;
    fallbackNode = el("div", {
      className: "desktop-opencode-fallback",
      attrs: { "data-desktop-opencode-fallback": true },
    });
    fallbackNode.hidden = true;
    factsNode = el("dl", { className: "facts opencode-facts" });
    statusRegion.append(
      stateRow,
      noteNode,
      actionsNode,
      statusLineNode,
      progress.el,
      errorNode,
      fallbackNode,
      factsNode,
    );
    structureBuilt = true;
  };

  const renderRegionLoading = () => {
    structureBuilt = false;
    statusRegion.classList.add("opencode-desktop-status");
    statusRegion.setAttribute("aria-busy", "true");
    clear(statusRegion);
    statusRegion.append(
      el("span", { className: "visually-hidden", text: "Загрузка…" }),
      el("div", { className: "skeleton skeleton--block-240", attrs: { "aria-hidden": "true" } }),
    );
  };

  const renderLoadError = () => {
    structureBuilt = false;
    statusRegion.setAttribute("aria-busy", "false");
    clear(statusRegion);
    const box = el("div", { className: "inline-error", attrs: { role: "alert" } }, [
      el("strong", { text: "Не удалось проверить OpenCode." }),
      el("p", { text: "Проверьте, что он установлен, и повторите." }),
    ]);
    const retry = makeButton({
      label: "Проверить снова",
      className: "button button--secondary button--sm",
      spinner: true,
    });
    retry.addEventListener("click", () => refreshStatus({ initial: true }));
    box.append(retry);
    statusRegion.append(box);
  };

  const renderPrimary = () => {
    clear(primaryBox);
    if (view.loading) {
      primaryBox.append(
        el("span", {
          className: "skeleton skeleton--button opencode-primary-skeleton",
          attrs: { "aria-hidden": "true" },
        }),
      );
      return;
    }
    if (view.loadError) {
      primaryBox.append(
        makeActionButton({
          label: "Проверить снова",
          className: "button button--primary",
          onClick: () => refreshStatus({ initial: true }),
        }),
      );
      return;
    }
    if (view.downloading) {
      primaryBox.append(
        makeActionButton({
          label: "Скачиваем…",
          className: "button button--primary",
          busy: true,
        }),
      );
      return;
    }
    if (view.configuring) {
      primaryBox.append(
        makeActionButton({
          label: "Настраиваем OpenCode…",
          className: "button button--primary",
          busy: true,
        }),
      );
      return;
    }
    const status = view.status;
    if (!status || !status.found) {
      if (hasDownloadSource(view.release)) {
        primaryBox.append(
          makeActionButton({
            label: "Скачать OpenCode",
            className: "button button--primary",
            onClick: openConfirmDialog,
          }),
        );
      } else {
        primaryBox.append(
          makeActionButton({
            label: "Указать путь вручную",
            className: "button button--primary",
            onClick: focusManual,
          }),
        );
      }
      return;
    }
    if (!isConfigured(status)) {
      primaryBox.append(
        makeActionButton({
          label: "Настроить",
          className: "button button--primary",
          onClick: () => configure(false),
        }),
      );
      return;
    }
    primaryBox.append(
      makeActionButton({
        label: "Открыть в терминале",
        className: "button button--primary",
        busy: view.actionBusy === "launch",
        onClick: launch,
      }),
    );
  };

  const renderActions = () => {
    clear(actionsNode);
    if (view.downloading || view.configuring) {
      return;
    }
    const status = view.status;
    const found = Boolean(status && status.found);
    const addSecondary = (label, onClick, attrs) => {
      const button = makeActionButton({
        label,
        className: "button button--secondary",
        onClick,
      });
      if (attrs) {
        for (const [name, value] of Object.entries(attrs)) {
          button.setAttribute(name, value);
        }
      }
      actionsNode.append(button);
    };
    if (!found) {
      if (hasDownloadSource(view.release)) {
        addSecondary("Указать путь вручную", focusManual);
      }
      addSecondary("Проверить снова", (event) => refreshWithBusy(event.currentTarget));
      return;
    }
    addSecondary("Проверить снова", (event) => refreshWithBusy(event.currentTarget));
    if (isConfigured(status)) {
      addSecondary("Настроить заново", () => configure(true));
    }
  };

  const renderError = () => {
    clear(errorNode);
    const installError = view.installError;
    if (installError) {
      errorNode.append(
        el("strong", { text: installError.heading }),
        el("p", { text: installError.text }),
      );
      const retry = makeButton({
        label: installError.retryLabel,
        className: "button button--secondary button--sm",
        spinner: true,
      });
      retry.addEventListener("click", () => {
        if (installError.refreshRelease) {
          refreshStatus();
        } else {
          openConfirmDialog();
        }
      });
      const manual = makeButton({
        label: "Указать путь вручную",
        className: "button button--secondary button--sm",
      });
      manual.addEventListener("click", focusManual);
      errorNode.append(el("div", { className: "actions-row desktop-error-actions" }, [retry, manual]));
      errorNode.hidden = false;
      return;
    }
    if (view.configureError) {
      errorNode.append(el("p", { text: view.configureError }));
      errorNode.hidden = false;
      return;
    }
    errorNode.hidden = true;
  };

  const renderFallback = () => {
    clear(fallbackNode);
    if (!view.launchFailed && !view.fallbackCommand) {
      fallbackNode.hidden = true;
      return;
    }
    fallbackNode.hidden = false;
    fallbackNode.append(
      el("h3", { text: COPY.launchHeading }),
      el("p", { text: view.fallbackCommand ? COPY.launchText : COPY.launchNoCommandText }),
    );
    if (view.fallbackCommand) {
      fallbackNode.append(
        el("p", { className: "field__label desktop-fallback-label", text: "Команда для запуска вручную" }),
      );
      const copy = createCopyControl(
        view.fallbackCommand,
        "Скопировать команду запуска OpenCode",
      );
      fallbackNode.append(
        el("div", { className: "desktop-fallback-command" }, [
          el("code", { text: view.fallbackCommand }),
          copy.wrapper,
        ]),
      );
    }
  };

  const renderFacts = () => {
    clear(factsNode);
    const status = view.status;
    if (!status || !status.found) {
      factsNode.hidden = true;
      return;
    }
    factsNode.hidden = false;
    const config = status.config || {};
    const plugin = status.plugin || {};
    let keyText = "не настроен";
    let keyClass = "muted";
    if (status.client_key_configured) {
      keyText = "передаётся автоматически";
      keyClass = "";
    } else if (status.anonymous) {
      keyText = "анонимный режим";
      keyClass = "";
    }
    factsNode.append(
      factRow(
        "Настройки",
        el("span", { className: "opencode-path" }, [
          el("code", { text: String(config.path || "opencode.jsonc") }),
          ` · ${config.exists ? "есть" : "нет"}`,
        ]),
      ),
      factRow(
        "Плагин",
        el("span", { className: "opencode-path" }, [
          el("code", { text: String(plugin.path || "—") }),
          ` · ${plugin.exists ? "есть" : "нет"}`,
        ]),
      ),
      factRow(
        "Адрес шлюза",
        status.base_url
          ? el("code", { text: String(status.base_url) })
          : el("span", { className: "muted", text: "Нет данных" }),
      ),
      factRow(
        "Ключ клиента",
        el("span", { className: keyClass, text: keyText }),
      ),
    );
  };

  const renderProgressArea = () => {
    if (!progress) {
      return;
    }
    if (view.downloading) {
      const data = view.download;
      const relevant = data && data.kind === "opencode" ? data : null;
      const state = relevant ? relevant.state : null;
      const cancel = {
        cancelLabel: "Отменить загрузку",
        onCancel: cancelDownload,
        cancelDisabled: view.cancelBusy,
      };
      if (state === "verifying" || state === "installing") {
        progress.show({
          label: "Проверяем файл и устанавливаем…",
          busy: true,
          ...cancel,
        });
      } else {
        progress.show({
          label: "Скачиваем OpenCode…",
          downloaded: relevant ? relevant.downloaded_bytes : null,
          total: relevant ? relevant.total_bytes : null,
          busy: true,
          ...cancel,
        });
      }
    } else {
      progress.hide();
    }
  };

  const renderStatusContent = () => {
    const status = view.status || {};
    const found = Boolean(status.found);
    let pillState = "warn";
    let pillText = "Не найден";
    if (view.downloading) {
      pillState = "warn";
      pillText = "Скачиваем…";
    } else if (found) {
      pillState = "ok";
      pillText = "Найден";
    }
    pill.dataset.state = pillState;
    pillLabel.textContent = pillText;
    versionNode.hidden = !found;
    if (found) {
      versionNode.textContent = formatVersion(status.version);
    } else {
      versionNode.textContent = "";
    }

    if (view.launchNote) {
      noteNode.textContent = view.launchNote;
    } else if (!view.downloading && !view.configuring && !found) {
      noteNode.textContent = hasDownloadSource(view.release)
        ? COPY.notFoundWithSource
        : COPY.notFoundNoSource;
    } else {
      noteNode.textContent = "";
    }

    renderActions();
    renderProgressArea();
    statusLineNode.textContent = view.statusMessage || "";
    renderError();
    renderFallback();
    renderFacts();
  };

  const renderAll = () => {
    if (view.loading) {
      renderRegionLoading();
      renderPrimary();
      return;
    }
    if (view.loadError) {
      renderLoadError();
      renderPrimary();
      return;
    }
    ensureStructure();
    renderPrimary();
    renderStatusContent();
  };

  // Config preview (same endpoints and copy as the web page)
  const setConfigInlineStatus = (text) => {
    if (!configStatus) {
      return;
    }
    configStatus.textContent = text;
    if (configStatusTimer) {
      window.clearTimeout(configStatusTimer);
    }
    configStatusTimer = window.setTimeout(() => {
      if (configStatus && configStatus.textContent === text) {
        configStatus.textContent = "";
      }
    }, 2000);
  };

  const renderConfigSkeleton = () => {
    if (!configBody) {
      return;
    }
    configBody.setAttribute("aria-busy", "true");
    clear(configBody);
    configBody.append(
      el("span", { className: "visually-hidden", text: "Загрузка…" }),
      el("div", { className: "skeleton skeleton--block-200", attrs: { "aria-hidden": "true" } }),
    );
    if (copyConfig) {
      copyConfig.disabled = true;
    }
    if (downloadConfig) {
      downloadConfig.disabled = true;
    }
    if (configError) {
      configError.hidden = true;
      clear(configError);
    }
  };

  const renderConfigError = () => {
    if (!configBody) {
      return;
    }
    configBody.setAttribute("aria-busy", "false");
    clear(configBody);
    if (configError) {
      clear(configError);
      configError.append(el("p", { text: "Не удалось загрузить конфиг OpenCode." }));
      const retry = makeButton({
        label: "Повторить",
        className: "button button--secondary button--sm",
        spinner: true,
      });
      retry.addEventListener("click", () => loadConfig());
      configError.append(retry);
      configError.hidden = false;
    }
    if (copyConfig) {
      copyConfig.disabled = true;
    }
    if (downloadConfig) {
      downloadConfig.disabled = true;
    }
  };

  const renderConfig = () => {
    if (!configBody) {
      return;
    }
    configBody.setAttribute("aria-busy", "false");
    clear(configBody);
    const filename =
      configData && configData.filename ? String(configData.filename) : "opencode.jsonc";
    if (configFilename) {
      configFilename.textContent = filename;
    }
    if (copyConfig) {
      const span = copyConfig.querySelector("span:not(.button__spinner)");
      if (span) {
        span.textContent = `Скопировать ${filename}`;
      }
      copyConfig.disabled = false;
    }
    if (downloadConfig) {
      const span = downloadConfig.querySelector("span:not(.button__spinner)");
      if (span) {
        span.textContent = `Скачать ${filename}`;
      }
      downloadConfig.disabled = false;
    }
    const pre = el("pre", { className: "code-block", attrs: { "aria-label": `Конфиг ${filename}` } });
    const code = document.createElement("code");
    code.textContent = configData && configData.content ? String(configData.content) : "";
    pre.append(code);
    configBody.append(pre);
  };

  const loadConfig = async () => {
    renderConfigSkeleton();
    try {
      const data = await apiGet("/ui/api/opencode-config");
      configData = data || {};
      renderConfig();
    } catch (error) {
      configData = null;
      renderConfigError();
    }
  };

  if (copyConfig) {
    copyConfig.addEventListener("click", async () => {
      if (!configData || copyConfig.disabled) {
        return;
      }
      try {
        await copyText(configData.content || "");
        setConfigInlineStatus("Скопировано");
      } catch (error) {
        setConfigInlineStatus("Не удалось скопировать. Выделите текст вручную.");
      }
    });
  }
  if (downloadConfig) {
    downloadConfig.addEventListener("click", () => {
      if (!configData || downloadConfig.disabled) {
        return;
      }
      setBusy(downloadConfig, true);
      const filename = configData.filename || "opencode.jsonc";
      const blob = new Blob([configData.content || ""], {
        type: "application/json;charset=utf-8",
      });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename;
      document.body.append(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
      setConfigInlineStatus("Файл скачан");
      setBusy(downloadConfig, false);
    });
  }

  // Confirmation dialog
  const closeDialogNode = () => {
    if (dialogNode) {
      const node = dialogNode;
      dialogNode = null;
      if (node.open) {
        closeDialog(node, { restoreFocus: false });
      }
      node.remove();
    }
  };

  function openConfirmDialog() {
    const info = view.release;
    if (!hasDownloadSource(info)) {
      return;
    }
    closeDialogNode();
    const trigger = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const dialog = el("dialog", {
      className: "dialog desktop-opencode-dialog",
      attrs: { "aria-labelledby": "desktop-opencode-dialog-title" },
    });
    dialog.append(
      el("h2", { text: "Скачать OpenCode?", attrs: { id: "desktop-opencode-dialog-title" } }),
      el("p", {
        text: `OpenCode будет скачан с ${String(info.url)} и установлен в папку пользователя.`,
      }),
      el("dl", { className: "facts desktop-dialog-facts" }, [
        factRow("Версия", el("code", { text: String(info.version) })),
        factRow("Размер", el("code", { text: formatBytes(info.size) })),
        factRow("Источник", el("code", { text: String(info.url) })),
        factRow("Файл", el("code", { text: String(info.asset) })),
        factRow("Контрольная сумма SHA-256", el("code", { text: String(info.sha256) })),
        factRow("Куда установим", el("code", { text: String(info.install_dir) })),
      ]),
      el("p", { className: "desktop-dialog-note", text: "Контрольная сумма проверится до установки." }),
      el("p", {
        className: "desktop-dialog-note",
        text: "Ключ доступа в файл не записывается — он передаётся автоматически.",
      }),
    );
    const cancelButton = makeButton({
      label: "Отмена",
      className: "button button--secondary",
      attrs: { "data-desktop-opencode-dialog-cancel": true },
    });
    const confirmButton = makeActionButton({
      label: "Скачать и установить",
      className: "button button--primary dialog__confirm",
    });
    dialog.append(el("div", { className: "dialog__actions" }, [cancelButton, confirmButton]));
    screen.append(dialog);
    dialogNode = dialog;

    const cleanup = () => {
      if (dialogNode === dialog) {
        dialogNode = null;
      }
      dialog.remove();
    };
    cancelButton.addEventListener("click", () => {
      closeDialog(dialog);
      cleanup();
    });
    confirmButton.addEventListener("click", () => {
      closeDialog(dialog);
      cleanup();
      startInstall({
        version: String(info.version),
        sha256: String(info.sha256),
        url: String(info.url),
        asset: String(info.asset),
        size: info.size,
      });
    });
    dialog.addEventListener("cancel", (event) => {
      event.preventDefault();
      closeDialog(dialog);
      cleanup();
    });
    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) {
        closeDialog(dialog);
        cleanup();
      }
    });
    dialog.addEventListener("close", cleanup, { once: true });
    openDialog(dialog, trigger || undefined);
    cancelButton.focus();
  }

  // Download/install job
  const stopInstallPolling = () => {
    installGeneration += 1;
    if (installTimer !== null) {
      window.clearTimeout(installTimer);
      installTimer = null;
    }
  };

  const handleInstallResult = async (result) => {
    const envelope = result && typeof result === "object" ? result : {};
    if (envelope.ok === false) {
      const error = envelope.error && typeof envelope.error === "object" ? envelope.error : {};
      const code = String(error.code || "");
      view.downloading = false;
      view.cancelBusy = false;
      view.download = null;
      view.statusMessage = "";
      if (code === "download_cancelled") {
        view.installError = null;
        view.statusMessage = "Загрузка отменена. Ничего не установлено.";
      } else if (code === "opencode_release_changed") {
        view.release = null;
        view.installError = {
          heading: "Релиз OpenCode изменился",
          text: "Обновите сведения о релизе и подтвердите новую загрузку.",
          retryLabel: "Обновить сведения",
          refreshRelease: true,
        };
      } else if (code === "opencode_checksum_failed") {
        view.installError = {
          heading: COPY.checksumHeading,
          text: COPY.checksumText,
          retryLabel: "Скачать ещё раз",
        };
      } else if (code === "opencode_install_failed") {
        view.installError = {
          heading: COPY.installFailedHeading,
          text: COPY.installFailedText,
          retryLabel: "Повторить",
        };
      } else if (code === "backend_timeout" || code === "init_failed") {
        view.installError = {
          heading: COPY.downloadFailedHeading,
          text: DESKTOP_ERROR_COPY[code],
          retryLabel: "Повторить",
        };
      } else {
        view.installError = {
          heading: COPY.downloadFailedHeading,
          text: COPY.downloadFailedText,
          retryLabel: "Повторить",
        };
      }
      renderAll();
      return;
    }
    view.downloading = false;
    view.cancelBusy = false;
    view.download = null;
    view.installError = null;
    view.installJustFinished = true;
    const current = view.status && typeof view.status === "object" ? view.status : {};
    const releaseVersion =
      view.release && view.release.version ? String(view.release.version) : current.version;
    view.status = {
      ...current,
      found: true,
      source: current.source || "managed",
      version: current.version || releaseVersion || null,
      config: current.config || { path: "opencode.jsonc", exists: false },
      plugin: current.plugin || { path: ".opencode/plugins/freeproxy-sticky/index.ts", exists: false },
    };
    view.statusMessage = "OpenCode установлен. Нажмите «Настроить».";
    renderAll();
  };

  const startInstallPolling = (resumed = false) => {
    stopInstallPolling();
    const generation = installGeneration;
    const startedAt = Date.now();
    let sawRunning = Boolean(resumed);
    let handled = false;
    const tick = async () => {
      if (generation !== installGeneration) {
        return;
      }
      let progressData = null;
      let jobData = null;
      try {
        const results = await Promise.all([
          call("download_progress").catch(() => null),
          call("job_state", { job: OPENCODE_JOB }).catch(() => null),
        ]);
        progressData = results[0];
        jobData = results[1];
      } catch (error) {
        progressData = null;
        jobData = null;
      }
      if (generation !== installGeneration) {
        return;
      }
      if (progressData && progressData.kind === "opencode") {
        view.download = progressData;
        renderProgressArea();
      }
      if (jobData && !handled) {
        if (jobData.running) {
          sawRunning = true;
        } else if (
          jobData.result &&
          (sawRunning || Date.now() - startedAt > 2500)
        ) {
          handled = true;
          stopInstallPolling();
          await handleInstallResult(jobData.result);
          return;
        }
      }
      if (generation !== installGeneration) {
        return;
      }
      installTimer = window.setTimeout(tick, 500);
    };
    installTimer = window.setTimeout(tick, 0);
  };

  async function startInstall(confirmation) {
    if (view.downloading || view.configuring) {
      return;
    }
    view.installError = null;
    view.configureError = "";
    view.statusMessage = "";
    view.download = null;
    view.cancelBusy = false;
    view.downloading = true;
    view.launchFailed = false;
    view.fallbackCommand = "";
    view.launchNote = "";
    renderAll();
    try {
      await call("opencode_install_start", { confirmation });
    } catch (error) {
      const failure = asDesktopError(error);
      view.downloading = false;
      if (failure.code === "user_cancelled") {
        view.statusMessage = "Действие отменено.";
      } else if (failure.code === "opencode_release_changed") {
        view.release = null;
        view.installError = {
          heading: "Релиз OpenCode изменился",
          text: "Обновите сведения о релизе и подтвердите новую загрузку.",
          retryLabel: "Обновить сведения",
          refreshRelease: true,
        };
      } else if (failure.code === "download_busy") {
        view.installError = {
          heading: COPY.downloadFailedHeading,
          text: "Другая загрузка уже идёт. Дождитесь её окончания и повторите.",
          retryLabel: "Повторить",
        };
      } else if (failure.code === "backend_unavailable") {
        view.installError = {
          heading: COPY.downloadFailedHeading,
          text: "Нет связи с приложением. Перезапустите окно.",
          retryLabel: "Повторить",
        };
      } else if (failure.code === "backend_timeout" || failure.code === "init_failed") {
        view.installError = {
          heading: COPY.downloadFailedHeading,
          text: DESKTOP_ERROR_COPY[failure.code],
          retryLabel: "Повторить",
        };
      } else {
        view.installError = {
          heading: COPY.downloadFailedHeading,
          text: COPY.downloadFailedText,
          retryLabel: "Повторить",
        };
      }
      renderAll();
      return;
    }
    startInstallPolling(false);
  }

  async function cancelDownload() {
    if (!view.downloading || view.cancelBusy) {
      return;
    }
    view.cancelBusy = true;
    renderProgressArea();
    try {
      await call("download_cancel");
    } catch (error) {
      const failure = asDesktopError(error);
      if (failure.code === "user_cancelled") {
        view.statusMessage = "Действие отменено.";
        renderStatusContent();
      } else if (failure.code === "backend_unavailable") {
        view.statusMessage = "Нет связи с приложением. Перезапустите окно.";
        renderStatusContent();
      } else if (failure.code === "backend_timeout" || failure.code === "init_failed") {
        view.statusMessage = DESKTOP_ERROR_COPY[failure.code];
        renderStatusContent();
      }
    } finally {
      view.cancelBusy = false;
      if (view.downloading) {
        renderProgressArea();
      }
    }
  }

  async function configure(force) {
    if (view.configuring || view.downloading) {
      return;
    }
    view.configuring = true;
    view.configureError = "";
    view.installError = null;
    view.statusMessage = "";
    view.launchFailed = false;
    view.fallbackCommand = "";
    view.launchNote = "";
    renderAll();
    try {
      await call("opencode_configure", force ? { options: { force: true } } : undefined);
    } catch (error) {
      const failure = asDesktopError(error);
      view.configuring = false;
      if (failure.code === "user_cancelled") {
        view.statusMessage = "Действие отменено.";
        renderAll();
        return;
      }
      view.installJustFinished = false;
      view.configureError =
        failure.code === "backend_timeout" || failure.code === "init_failed"
          ? DESKTOP_ERROR_COPY[failure.code]
          : COPY.configFailed;
      renderAll();
      return;
    }
    let nextStatus = null;
    try {
      nextStatus = await call("opencode_status");
    } catch (error) {
      nextStatus = null;
    }
    view.configuring = false;
    if (nextStatus && typeof nextStatus === "object") {
      view.status = nextStatus;
    } else if (view.status) {
      view.status = {
        ...view.status,
        config: { ...(view.status.config || {}), exists: true },
        plugin: { ...(view.status.plugin || {}), exists: true },
      };
    }
    view.statusMessage = view.installJustFinished
      ? "OpenCode установлен, настройки записаны. Ключ передаётся автоматически."
      : "Настройки записаны.";
    view.installJustFinished = false;
    renderAll();
  }

  async function launch() {
    if (view.actionBusy === "launch" || view.downloading || view.configuring) {
      return;
    }
    view.actionBusy = "launch";
    view.launchNote = "";
    view.statusMessage = "";
    view.fallbackCommand = "";
    view.launchFailed = false;
    renderAll();
    try {
      const data = await call("opencode_launch");
      view.actionBusy = null;
      if (data && data.opened === false) {
        view.fallbackCommand =
          typeof data.fallback_command === "string" ? data.fallback_command : "";
        view.launchFailed = true;
      } else {
        view.statusMessage = "Терминал открыт.";
        view.launchNote = "OpenCode запущен в системном терминале. Это окно можно закрыть.";
        view.fallbackCommand = "";
        view.launchFailed = false;
      }
      renderAll();
    } catch (error) {
      view.actionBusy = null;
      const failure = asDesktopError(error);
      if (failure.code === "user_cancelled") {
        view.statusMessage = "Действие отменено.";
        renderAll();
        return;
      }
      if (failure.code === "backend_timeout" || failure.code === "init_failed") {
        view.fallbackCommand = "";
        view.launchFailed = false;
        view.launchNote = "";
        view.statusMessage = DESKTOP_ERROR_COPY[failure.code];
        renderAll();
        return;
      }
      const details = failure.details || {};
      let command = "";
      if (typeof details.fallback_command === "string") {
        command = details.fallback_command;
      } else if (typeof details.command === "string") {
        command = details.command;
      }
      view.fallbackCommand = command;
      view.launchFailed = true;
      view.launchNote = "";
      view.statusMessage = "";
      renderAll();
    }
  }

  async function refreshStatus(options = {}) {
    const silent = Boolean(options.silent);
    if (options.initial) {
      view.loading = true;
      view.loadError = false;
      structureBuilt = false;
      renderAll();
    }
    try {
      const status = await call("opencode_status", options.probe ? { probe: true } : undefined);
      view.status = status && typeof status === "object" ? status : {};
      view.loading = false;
      view.loadError = false;
      if (!view.status.found) {
        try {
          const release = await call("opencode_release_info");
          view.release = release && typeof release === "object" ? release : null;
        } catch (error) {
          view.release = null;
        }
      } else {
        view.release = null;
      }
      if (!silent) {
        view.installError = null;
        view.configureError = "";
        view.statusMessage = "";
        view.launchNote = "";
        view.fallbackCommand = "";
        view.launchFailed = false;
      }
      renderAll();
      if (
        view.status.found &&
        view.status.source === "manual" &&
        !manualPathLoaded &&
        manualApi
      ) {
        manualPathLoaded = true;
        // The HTTP renderer must not receive the private absolute path.
        // The status already tells us that a manually selected file is in use.
        manualApi.manualInput.value = "";
        manualApi.manualInput.placeholder = "Путь сохранён в приложении";
        manualApi.clearButton.hidden = false;
      }
      if (!options.skipResume && !view.downloading && !view.configuring) {
        resumeInstallIfRunning();
      }
    } catch (error) {
      view.loading = false;
      if (asDesktopError(error).code === "user_cancelled") {
        view.statusMessage = "Действие отменено.";
        renderAll();
        return;
      }
      view.loadError = true;
      structureBuilt = false;
      renderAll();
    }
  }

  async function refreshWithBusy(button) {
    if (button) {
      setBusy(button, true);
    }
    // Only the explicit check button can request a native version probe.
    await refreshStatus({ probe: Boolean(view.status && view.status.found) });
    if (button && button.isConnected) {
      setBusy(button, false);
    }
  }

  async function resumeInstallIfRunning() {
    try {
      const data = await call("job_state", { job: OPENCODE_JOB });
      if (data && data.running && !view.downloading && !view.configuring) {
        view.downloading = true;
        view.installError = null;
        view.statusMessage = "";
        view.download = null;
        renderAll();
        startInstallPolling(true);
      }
    } catch (error) {
      // A missing bridge is already shown by the status call.
    }
  }

  renderAll();
  loadConfig();
  refreshStatus({ initial: false, skipResume: true }).then(() => {
    if (!view.loadError && !view.downloading && !view.configuring) {
      resumeInstallIfRunning();
    }
  });
}
