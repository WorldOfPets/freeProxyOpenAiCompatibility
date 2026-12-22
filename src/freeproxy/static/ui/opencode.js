import { apiGet } from "./api.js";
import {
  clear,
  copyText,
  createCopyControl,
  el,
  makeButton,
  qs,
  setBusy,
} from "./ui.js";

function statusPill(state, label) {
  return el("span", { className: "status-pill", attrs: { "data-state": state } }, [
    el("span", { className: "status-pill__dot", attrs: { "aria-hidden": "true" } }),
    el("span", { className: "status-pill__label", text: label }),
  ]);
}

function factRow(label, valueNode) {
  return el("div", { className: "facts__row" }, [
    el("dt", { text: label }),
    el("dd", {}, valueNode),
  ]);
}

export function initOpencode() {
  const screen = qs('[data-screen="opencode"]');
  if (!screen) {
    return;
  }
  const primary = qs("[data-opencode-primary]", screen);
  const statusRegion = qs("[data-opencode-status-region]", screen);
  const configBody = qs("[data-opencode-config-body]", screen);
  const configFilename = qs("[data-opencode-filename]", screen);
  const copyConfig = qs("[data-opencode-copy-config]", screen);
  const downloadConfig = qs("[data-opencode-download]", screen);
  const configStatus = qs("[data-opencode-config-status]", screen);
  const configError = qs("[data-opencode-config-error]", screen);
  const command = "uv run freeproxy-opencode";

  let statusData = null;
  let statusLoading = true;
  let statusFailed = false;
  let configData = null;
  let configStatusTimer = null;
  let commandStatusTimer = null;

  const setInlineStatus = (node, text, timerKey) => {
    if (!node) {
      return;
    }
    node.textContent = text;
    const current = timerKey === "config" ? configStatusTimer : commandStatusTimer;
    if (current) {
      window.clearTimeout(current);
    }
    const timer = window.setTimeout(() => {
      if (node.textContent === text) {
        node.textContent = "";
      }
    }, 2000);
    if (timerKey === "config") {
      configStatusTimer = timer;
    } else {
      commandStatusTimer = timer;
    }
  };

  const copyCommand = async () => {
    const statuses = screen.querySelectorAll("[data-opencode-command-status]");
    try {
      await copyText(command);
      for (const node of statuses) {
        setInlineStatus(node, "Скопировано", "command");
      }
    } catch (error) {
      for (const node of statuses) {
        setInlineStatus(node, "Не удалось скопировать. Выделите текст вручную.", "command");
      }
    }
  };

  const renderStatusSkeleton = () => {
    statusLoading = true;
    statusFailed = false;
    statusRegion.setAttribute("aria-busy", "true");
    clear(statusRegion);
    statusRegion.append(
      el("span", { className: "visually-hidden", text: "Загрузка…" }),
      el("div", { className: "skeleton skeleton--block-240", attrs: { "aria-hidden": "true" } }),
    );
    renderPrimary();
  };

  const renderPrimary = () => {
    if (!primary) {
      return;
    }
    clear(primary);
    if (statusLoading) {
      primary.append(
        el("span", { className: "skeleton skeleton--button", attrs: { "aria-hidden": "true" } }),
      );
      return;
    }
    if (statusFailed || !statusData || !statusData.found) {
      const check = makeButton({
        label: "Проверить снова",
        className: "button button--primary",
        spinner: true,
      });
      check.addEventListener("click", () => loadStatus());
      primary.append(check);
      return;
    }
    const copy = makeButton({
      label: "Скопировать команду запуска",
      className: "button button--primary",
      icon: "copy",
    });
    copy.addEventListener("click", copyCommand);
    primary.append(copy);
  };

  const renderStatusError = () => {
    statusLoading = false;
    statusFailed = true;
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
    retry.addEventListener("click", () => loadStatus());
    box.append(retry);
    statusRegion.append(box);
    renderPrimary();
  };

  const renderStatus = () => {
    statusLoading = false;
    statusFailed = false;
    statusRegion.setAttribute("aria-busy", "false");
    clear(statusRegion);
    renderPrimary();
    if (!statusData || !statusData.found) {
      const stateRow = el("div", { className: "opencode-state" }, [
        statusPill("warn", "Не найден"),
      ]);
      const note = el("p", {
        className: "opencode-note",
        text: "OpenCode не найден. Установите его отдельно и нажмите Проверить снова.",
      });
      statusRegion.append(stateRow, note);
      const webNote = el("p", {
        className: "opencode-note",
        text: "В веб-режиме установка и запуск выполняются вручную в терминале.",
      });
      statusRegion.append(webNote);
      return;
    }
    const versionText = "Версия не проверяется в веб-режиме";
    const stateRow = el("div", { className: "opencode-state" }, [
      statusPill("ok", "Найден"),
      el("span", { className: "opencode-version", text: versionText }),
    ]);
    const webNote = el("p", {
      className: "opencode-note",
      text: "В веб-режиме терминал не открывается. Скопируйте команду и выполните её в терминале.",
    });
    const commandCopy = createCopyControl(command, "Скопировать команду запуска");
    const commandRow = el("div", { className: "opencode-command" }, [
      el("code", { text: command }),
      commandCopy.wrapper,
      el("span", {
        className: "inline-status",
        attrs: { role: "status", "data-opencode-command-status": true },
      }),
    ]);

    const configInfo = statusData.config || {};
    const pluginInfo = statusData.plugin || {};
    const facts = el("dl", { className: "facts opencode-facts" }, [
      factRow(
        "Настройки",
        el("span", { className: "opencode-path" }, [
          el("code", { text: String(configInfo.path || "opencode.jsonc") }),
          ` · ${configInfo.exists ? "есть" : "нет"}`,
        ]),
      ),
      factRow(
        "Плагин",
        el("span", { className: "opencode-path" }, [
          el("code", { text: String(pluginInfo.path || "—") }),
          ` · ${pluginInfo.exists ? "есть" : "нет"}`,
        ]),
      ),
      factRow(
        "Адрес шлюза",
        statusData.base_url
          ? el("code", { text: String(statusData.base_url) })
          : el("span", { className: "muted", text: "Нет данных" }),
      ),
      factRow(
        "Ключ клиента",
        statusData.client_key_configured
          ? el("span", { text: "настроен" })
          : statusData.anonymous
            ? el("span", { text: "анонимный режим" })
            : el("span", { className: "muted", text: "не настроен" }),
      ),
    ]);

    const actions = el("div", { className: "opencode-actions" });
    const recheck = makeButton({
      label: "Проверить снова",
      className: "button button--secondary",
      spinner: true,
    });
    recheck.addEventListener("click", () => loadStatus());
    actions.append(recheck);

    statusRegion.append(stateRow, webNote, commandRow);
    if (statusData.settings_error) {
      statusRegion.append(
        el("div", { className: "inline-error", attrs: { role: "alert" } }, [
          el("p", { text: "Не удалось прочитать настройки шлюза для OpenCode." }),
        ]),
      );
    }
    statusRegion.append(facts, actions);
  };

  const loadStatus = async () => {
    renderStatusSkeleton();
    try {
      const data = await apiGet("/ui/api/opencode/status");
      statusData = data;
      renderStatus();
    } catch (error) {
      renderStatusError();
    }
  };

  const renderConfigSkeleton = () => {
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
    configBody.setAttribute("aria-busy", "false");
    clear(configBody);
    if (configError) {
      clear(configError);
      configError.append(
        el("p", { text: "Не удалось загрузить конфиг OpenCode." }),
      );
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
    configBody.setAttribute("aria-busy", "false");
    clear(configBody);
    const filename = configData && configData.filename ? String(configData.filename) : "opencode.jsonc";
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
        setInlineStatus(configStatus, "Скопировано", "config");
      } catch (error) {
        setInlineStatus(
          configStatus,
          "Не удалось скопировать. Выделите текст вручную.",
          "config",
        );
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
      setInlineStatus(configStatus, "Файл скачан", "config");
      setBusy(downloadConfig, false);
    });
  }

  loadStatus();
  loadConfig();
}
