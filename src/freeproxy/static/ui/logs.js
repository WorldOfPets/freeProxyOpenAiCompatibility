import { apiGet } from "./api.js";
import {
  clear,
  copyText,
  el,
  formatUtc,
  makeButton,
  qs,
  setBusy,
} from "./ui.js";

const POLL_MS = 2000;
const MAX_ENTRIES = 500;

function levelInfo(level) {
  const value = String(level || "").toLowerCase();
  if (value === "error" || value === "critical") {
    return { label: "ошибка", className: "log-row__level--error" };
  }
  if (value === "warning") {
    return { label: "предупреждение", className: "log-row__level--warning" };
  }
  if (value === "info") {
    return { label: "инфо", className: "log-row__level--info" };
  }
  if (value === "debug") {
    return { label: "отладка", className: "log-row__level--info" };
  }
  return { label: value || "событие", className: "log-row__level--info" };
}

function buildRow(entry) {
  const level = levelInfo(entry.level);
  const tags = el("span", { className: "log-row__tags" });
  if (entry.provider) {
    tags.append(el("span", { className: "tag", text: String(entry.provider) }));
  }
  if (entry.status_code) {
    tags.append(el("span", { className: "tag", text: String(entry.status_code) }));
  }
  if (entry.exception_type) {
    tags.append(el("span", { className: "tag tag--bad", text: String(entry.exception_type) }));
  }
  const time = el("time", {
    className: "log-row__time",
    text: formatUtc(entry.ts),
    attrs: { datetime: String(entry.ts || ""), title: String(entry.ts || "") },
  });
  return el("li", { className: "log-row" }, [
    time,
    el("span", { className: `log-row__level ${level.className}`, text: level.label }),
    el("div", { className: "log-row__message" }, [
      el("span", { text: String(entry.message || "") }),
      tags,
    ]),
  ]);
}

function buildCopyText(entries) {
  return entries
    .map((entry) => {
      const parts = [];
      if (entry.provider) {
        parts.push(`provider=${entry.provider}`);
      }
      if (entry.status_code) {
        parts.push(`status=${entry.status_code}`);
      }
      if (entry.exception_type) {
        parts.push(`exception=${entry.exception_type}`);
      }
      const suffix = parts.length ? ` ${parts.join(" ")}` : "";
      return `[${entry.ts}] ${String(entry.level || "").toUpperCase()} ${entry.message}${suffix}`;
    })
    .join("\n");
}

export function initLogs() {
  const screen = qs('[data-screen="logs"]');
  if (!screen) {
    return;
  }
  const root = qs("[data-logs-list]", screen);
  const errorsInput = qs("[data-logs-errors]", screen);
  const autoInput = qs("[data-logs-auto]", screen);
  const refreshButton = qs("[data-logs-refresh]", screen);
  const copyButton = qs("[data-logs-copy]", screen);
  const statusNode = qs("[data-logs-status]", screen);
  const copyStatus = qs("[data-logs-copy-status]", screen);
  const errorBox = qs("[data-logs-error]", screen);
  const errorText = qs("[data-logs-error-text]", screen);
  const retryButton = qs("[data-logs-retry]", screen);

  let entries = [];
  let after = 0;
  let filterErrors = false;
  let auto = autoInput ? autoInput.checked : true;
  let inFlight = false;
  let token = 0;
  let listElement = null;

  const updateStatus = () => {
    if (statusNode) {
      statusNode.textContent = auto ? "Обновляется" : "Автообновление выключено";
    }
  };

  const showError = (message) => {
    if (!errorBox) {
      return;
    }
    if (errorText) {
      errorText.textContent = message || "Не удалось загрузить журнал. Проверьте связь со шлюзом.";
    }
    errorBox.hidden = false;
  };

  const hideError = () => {
    if (errorBox) {
      errorBox.hidden = true;
    }
  };

  const updateCopyButton = () => {
    if (copyButton) {
      copyButton.disabled = entries.length === 0;
    }
  };

  const renderSkeleton = () => {
    root.setAttribute("aria-busy", "true");
    clear(root);
    listElement = null;
    root.append(
      el("span", { className: "visually-hidden", text: "Загрузка…" }),
      el("div", { className: "skeleton-list", attrs: { "aria-hidden": "true" } }, [
        el("div", { className: "skeleton skeleton--row-40" }),
        el("div", { className: "skeleton skeleton--row-40" }),
        el("div", { className: "skeleton skeleton--row-40" }),
        el("div", { className: "skeleton skeleton--row-40" }),
        el("div", { className: "skeleton skeleton--row-40" }),
        el("div", { className: "skeleton skeleton--row-40" }),
        el("div", { className: "skeleton skeleton--row-40" }),
        el("div", { className: "skeleton skeleton--row-40" }),
      ]),
    );
    updateCopyButton();
  };

  const renderEmptyState = () => {
    if (!listElement) {
      return;
    }
    if (entries.length > 0) {
      return;
    }
    const existing = root.querySelector(".logs-empty");
    if (existing) {
      existing.remove();
    }
    if (filterErrors) {
      const showAll = makeButton({
        label: "Показать все",
        className: "button button--secondary",
      });
      showAll.addEventListener("click", () => {
        filterErrors = false;
        if (errorsInput) {
          errorsInput.checked = false;
        }
        loadInitial();
      });
      root.append(
        el("div", { className: "empty-state logs-empty" }, [
          el("h2", { text: "Ошибок пока нет" }),
          el("p", { text: "Выключите фильтр, чтобы увидеть все записи." }),
          showAll,
        ]),
      );
    } else {
      root.append(
        el("div", { className: "empty-state logs-empty" }, [
          el("h2", { text: "Записей пока нет" }),
          el("p", { text: "Новые события появятся здесь автоматически." }),
        ]),
      );
    }
  };

  const renderAll = () => {
    root.setAttribute("aria-busy", "false");
    clear(root);
    root.querySelectorAll(".logs-empty").forEach((node) => node.remove());
    listElement = el("ul", { className: "log-list", attrs: { role: "list" } });
    for (const entry of entries) {
      listElement.append(buildRow(entry));
    }
    root.append(listElement);
    if (entries.length === 0) {
      renderEmptyState();
    }
    updateCopyButton();
  };

  const appendEntries = (fresh) => {
    if (!fresh.length) {
      return;
    }
    if (!listElement || !listElement.isConnected) {
      renderAll();
      return;
    }
    const empty = root.querySelector(".logs-empty");
    if (empty) {
      empty.remove();
    }
    for (const entry of fresh) {
      listElement.append(buildRow(entry));
    }
    while (entries.length > MAX_ENTRIES) {
      entries.shift();
      if (listElement.firstElementChild) {
        listElement.firstElementChild.remove();
      }
    }
    updateCopyButton();
  };

  const buildUrl = () => {
    const params = new URLSearchParams();
    params.set("after", String(after));
    params.set("limit", "200");
    if (filterErrors) {
      params.set("level", "error");
    }
    return `/ui/api/logs?${params.toString()}`;
  };

  const loadInitial = async () => {
    token += 1;
    const current = token;
    filterErrors = Boolean(errorsInput && errorsInput.checked);
    hideError();
    entries = [];
    after = 0;
    renderSkeleton();
    try {
      const data = await apiGet(buildUrl());
      if (current !== token) {
        return;
      }
      entries = Array.isArray(data.entries) ? data.entries.slice(-MAX_ENTRIES) : [];
      after = Number(data.next_after) || 0;
      renderAll();
    } catch (error) {
      if (current !== token) {
        return;
      }
      root.setAttribute("aria-busy", "false");
      clear(root);
      listElement = null;
      showError("Не удалось загрузить журнал. Проверьте связь со шлюзом.");
      updateCopyButton();
    }
  };

  const poll = async (options = {}) => {
    const force = Boolean(options && options.force);
    if (inFlight || (!auto && !force) || (document.hidden && !force)) {
      return;
    }
    if (!listElement) {
      return;
    }
    inFlight = true;
    const current = token;
    try {
      const data = await apiGet(buildUrl());
      if (current !== token) {
        return;
      }
      const fresh = Array.isArray(data.entries) ? data.entries : [];
      if (fresh.length) {
        const seen = new Set(entries.map((entry) => entry.seq));
        const unique = fresh.filter((entry) => !seen.has(entry.seq));
        entries.push(...unique);
        const overflow = entries.length - MAX_ENTRIES;
        if (overflow > 0) {
          entries.splice(0, overflow);
        }
        if (listElement) {
          if (overflow > 0) {
            for (let index = 0; index < overflow; index += 1) {
              if (listElement.firstElementChild) {
                listElement.firstElementChild.remove();
              }
            }
          }
          appendEntries(unique);
        }
      }
      after = Number(data.next_after) || after;
      hideError();
      updateCopyButton();
    } catch (error) {
      showError("Не удалось загрузить журнал. Проверьте связь со шлюзом.");
    } finally {
      inFlight = false;
    }
  };

  const manualRefresh = async () => {
    if (!listElement) {
      await loadInitial();
      return;
    }
    hideError();
    inFlight = false;
    await poll({ force: true });
  };

  if (errorsInput) {
    errorsInput.addEventListener("change", () => {
      filterErrors = errorsInput.checked;
      loadInitial();
    });
  }

  if (autoInput) {
    autoInput.addEventListener("change", () => {
      auto = autoInput.checked;
      updateStatus();
      if (auto) {
        poll();
      }
    });
  }

  if (refreshButton) {
    refreshButton.addEventListener("click", async () => {
      setBusy(refreshButton, true);
      try {
        await manualRefresh();
      } finally {
        setBusy(refreshButton, false);
      }
    });
  }

  if (retryButton) {
    retryButton.addEventListener("click", async () => {
      setBusy(retryButton, true);
      try {
        await manualRefresh();
      } finally {
        setBusy(retryButton, false);
      }
    });
  }

  if (copyButton) {
    copyButton.addEventListener("click", async () => {
      if (!entries.length) {
        return;
      }
      try {
        await copyText(buildCopyText(entries));
        if (copyStatus) {
          copyStatus.textContent = `Скопировано записей: ${entries.length}.`;
        }
      } catch (error) {
        if (copyStatus) {
          copyStatus.textContent = "Не удалось скопировать. Выделите текст вручную.";
        }
      }
    });
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && auto) {
      poll();
    }
  });

  updateStatus();
  loadInitial();
  window.setInterval(() => {
    poll();
  }, POLL_MS);
}
