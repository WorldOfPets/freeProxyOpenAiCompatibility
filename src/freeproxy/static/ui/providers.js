import { apiGet, apiPostEmpty } from "./api.js";
import {
  clear,
  createCopyControl,
  el,
  makeButton,
  qs,
  setBusy,
} from "./ui.js";

const UNFINISHED = new Set(["needs_login", "expired", "pending", "giga_unconfigured"]);

function statusPill(state, label) {
  return el("span", { className: "status-pill", attrs: { "data-state": state } }, [
    el("span", { className: "status-pill__dot", attrs: { "aria-hidden": "true" } }),
    el("span", { className: "status-pill__label", text: label }),
  ]);
}

function skeletonMarkup() {
  return el("div", {}, [
    el("span", { className: "visually-hidden", text: "Загрузка…" }),
    el("div", { className: "skeleton-list", attrs: { "aria-hidden": "true" } }, [
      el("div", { className: "skeleton skeleton--row-88" }),
      el("div", { className: "skeleton skeleton--row-88" }),
      el("div", { className: "skeleton skeleton--row-88" }),
      el("div", { className: "skeleton skeleton--row-88" }),
    ]),
  ]);
}

function healthInfo(health) {
  if (!health) {
    return { text: "Не проверялось", detail: "" };
  }
  const hasStatus = health.status_code !== null && health.status_code !== undefined;
  const hasLatency = health.latency_ms !== null && health.latency_ms !== undefined;
  const latencyPositive = hasLatency && Number(health.latency_ms) > 0;
  const checked =
    health.checked === true ||
    (health.checked === undefined && (hasStatus || latencyPositive));
  if (!checked) {
    return { text: "Не проверялось", detail: "" };
  }
  const parts = [];
  if (hasStatus) {
    parts.push(`HTTP ${health.status_code}`);
  }
  if (hasLatency) {
    parts.push(`${Math.round(Number(health.latency_ms))} мс`);
  }
  return { text: health.ok ? "Отвечает" : "Не отвечает", detail: parts.join(" · ") };
}

function lastErrorInfo(provider) {
  const breaker = provider.breaker || {};
  const health = provider.health || {};
  if (breaker.open) {
    const status = breaker.last_status || health.status_code;
    return status ? `HTTP ${status}` : "Нет ответа";
  }
  if (health.status_code && health.status_code !== 200 && !health.ok) {
    return `HTTP ${health.status_code}`;
  }
  const failedWithoutStatus =
    !health.ok &&
    (health.status_code === null || health.status_code === undefined) &&
    (health.checked === true ||
      (health.checked === undefined && Number(health.latency_ms) > 0));
  if (failedWithoutStatus) {
    return "Нет ответа";
  }
  return "Ошибок нет";
}

export function initProviders() {
  const screen = qs('[data-screen="providers"]');
  if (!screen) {
    return;
  }
  const root = qs("[data-providers-root]", screen);
  let providers = [];
  let auth = { providers: [], error: null, giga: { credentials: "MISSING" } };
  const openIds = new Set();

  const renderSkeleton = () => {
    root.setAttribute("aria-busy", "true");
    clear(root);
    root.append(skeletonMarkup());
  };

  const renderLoadError = () => {
    root.setAttribute("aria-busy", "false");
    clear(root);
    const box = el("div", { className: "inline-error", attrs: { role: "alert" } }, [
      el("strong", { text: "Не удалось загрузить сервисы." }),
      el("p", { text: "Проверьте соединение со шлюзом." }),
    ]);
    const retry = makeButton({ label: "Повторить", spinner: true });
    retry.addEventListener("click", () => load());
    box.append(retry);
    root.append(box);
  };

  const renderEmpty = () => {
    root.setAttribute("aria-busy", "false");
    clear(root);
    const retry = makeButton({ label: "Повторить", spinner: true });
    retry.addEventListener("click", () => load());
    root.append(
      el("section", { className: "empty-state" }, [
        el("h2", { text: "Сервисов пока нет" }),
        el("p", { text: "Проверьте настройки шлюза." }),
        retry,
      ]),
    );
  };

  const authFor = (id) => {
    const list = Array.isArray(auth.providers) ? auth.providers : [];
    return list.find((item) => item && item.provider === id) || null;
  };

  const providerStatus = (provider) => {
    if (!provider.enabled) {
      return { kind: "disabled", label: "Выключен", detail: "Выключен в настройках шлюза." };
    }
    const authKind = provider.auth_kind || (provider.id === "giga" ? "giga" : "store");
    if (authKind === "none") {
      const health = provider.health || {};
      if (health.checked !== true) {
        return { kind: "none_unchecked", label: "Не проверялось", detail: "Проверьте связь." };
      }
      if (health.ok) {
        return { kind: "none_ready", label: "Готов", detail: "Отвечает." };
      }
      return { kind: "none_failed", label: "Не отвечает", detail: "Проверьте связь и настройки." };
    }
    if (provider.verification && provider.verification.pending) {
      return {
        kind: "pending",
        label: "Не завершён",
        detail: "Вход не завершён. Пройдите проверку в браузере ещё раз.",
      };
    }
    if (authKind === "giga") {
      const giga = auth.giga || {};
      if (giga.credentials === "SET") {
        return { kind: "ready", label: "Готов", detail: "GigaChat настроен." };
      }
      const incomplete = giga.credentials === "INCOMPLETE";
      return {
        kind: "giga_unconfigured",
        label: "Не настроен",
        detail: incomplete ? "Заполните GIGA_* в .env полностью." : "Настройте GIGA_* в .env.",
      };
    }
    const item = authFor(provider.id);
    if (item) {
      if (item.expired) {
        return { kind: "expired", label: "Нужен вход", detail: "Срок входа истёк. Войдите снова." };
      }
      if (!item.configured) {
        return {
          kind: "needs_login",
          label: "Нужен вход",
          detail: "Вход не выполнен.",
        };
      }
      return { kind: "ready", label: "Готов", detail: "Вход выполнен." };
    }
    if (provider.health && provider.health.ok) {
      return { kind: "ready", label: "Готов", detail: "Вход выполнен." };
    }
    return {
      kind: "needs_login",
      label: "Нужен вход",
      detail: "Вход не выполнен.",
    };
  };

  const pillStateFor = (kind) => {
    if (kind === "ready" || kind === "none_ready") {
      return "ok";
    }
    if (kind === "disabled" || kind === "none_unchecked") {
      return "checking";
    }
    if (kind === "none_failed") {
      return "bad";
    }
    return "warn";
  };

  const buildRow = (provider, firstUnfinishedId) => {
    const id = String(provider.id || "");
    const status = providerStatus(provider);
    const unfinished = UNFINISHED.has(status.kind);
    const isFirst = unfinished && id === firstUnfinishedId;
    const health = healthInfo(provider.health);
    const actionLabel =
      status.kind === "pending"
        ? "Команда проверки"
        : status.kind === "giga_unconfigured"
          ? "Как настроить"
          : "Команда входа";
    const action = unfinished
      ? makeButton({
          label: actionLabel,
          className: isFirst ? "button button--primary" : "button button--secondary",
        })
      : makeButton({
          label: "Проверить связь",
          className: "button button--secondary",
          spinner: true,
        });
    action.dataset.providerAction = unfinished ? "open" : "check";
    action.dataset.providerOpen = status.kind;
    action.dataset.providerId = id;
    if (!unfinished && !provider.enabled) {
      action.disabled = true;
      action.setAttribute("title", "Сервис выключен в настройках шлюза.");
    }

    const metaText = `моделей: ${Number(provider.models_count) || 0}${provider.chat_reuse ? " · продолжение диалога" : ""} · ${status.detail}`;
    const main = el("div", { className: "provider-row__main" }, [
      el("div", { className: "provider-row__info" }, [
        el("h2", { className: "provider-row__title", text: provider.name || id }),
        el("p", { className: "provider-row__meta" }, [
          el("code", { text: id }),
          ` · ${metaText}`,
        ]),
      ]),
      el("div", { className: "provider-row__pill" }, [
        statusPill(pillStateFor(status.kind), status.label),
      ]),
      el("div", { className: "provider-row__action" }, [action]),
    ]);

    const detailsBody = el("div", { className: "provider-details__body" });

    if (unfinished) {
      const loginStatus = el("span", {
        className: "inline-status",
        attrs: { role: "status", "data-provider-login-status": true },
      });
      if (status.kind === "giga_unconfigured") {
        detailsBody.append(
          el("div", { className: "provider-detail-row" }, [
            el("span", { className: "provider-detail-label", text: "Настройка" }),
            el("span", { className: "provider-detail-value", text: "GIGA_* в .env" }),
          ]),
          el("p", {
            className: "field__hint",
            text: "Задайте GIGA_AUTH_KEY или GIGA_CLIENT_ID и GIGA_CLIENT_SECRET в .env и перезапустите шлюз. Вход через freeproxy-auth для GigaChat не используется.",
          }),
          el("div", { className: "provider-detail-row" }, [
            makeRecheckButton(id),
            loginStatus,
          ]),
        );
      } else {
        const pending = status.kind === "pending";
        const command = pending
          ? `uv run freeproxy-verify --provider ${id}`
          : `uv run freeproxy-auth login ${id}`;
        const commandLabel = pending ? "Команда проверки" : "Команда входа";
        const hint = pending
          ? "Проверка входа выполняется вручную в терминале. Капча не обходится."
          : "Вход открывает браузер на этом компьютере. Капчу и WAF пройдите вручную.";
        const commandCopy = createCopyControl(
          command,
          `Скопировать команду ${pending ? "проверки" : "входа"} для ${id}`,
        );
        detailsBody.append(
          el("div", { className: "provider-detail-row" }, [
            el("span", { className: "provider-detail-label", text: commandLabel }),
            el("div", { className: "command" }, [
              el("code", { text: command }),
              commandCopy.wrapper,
            ]),
          ]),
          el("p", { className: "field__hint", text: hint }),
          el("div", { className: "provider-detail-row" }, [
            makeRecheckButton(id),
            loginStatus,
          ]),
        );
      }
    }

    const healthValue = el("span", {
      className: "provider-detail-value",
      attrs: { "data-provider-health": true },
    }, [
      el("span", { text: `${health.text}${health.detail ? " · " : ""}` }),
      health.detail ? el("span", { className: "muted", text: health.detail }) : null,
    ]);
    const checkStatus = el("span", {
      className: "inline-status",
      attrs: { role: "status", "data-provider-check-status": true },
    });
    const checkButton = makeButton({
      label: "Проверить связь",
      className: "button button--secondary button--sm",
      spinner: true,
      attrs: { "data-provider-check": id },
    });
    if (!provider.enabled) {
      checkButton.disabled = true;
      checkButton.setAttribute("title", "Сервис выключен в настройках шлюза.");
    }
    detailsBody.append(
      el("div", { className: "provider-detail-row" }, [
        el("span", { className: "provider-detail-label", text: "Проверка связи" }),
        healthValue,
      ]),
      el("div", { className: "provider-detail-row" }, [checkButton, checkStatus]),
    );

    const lastError = el("span", {
      className: "provider-detail-value",
      attrs: { "data-provider-last-error": true },
      text: lastErrorInfo(provider),
    });
    const resetStatus = el("span", {
      className: "inline-status",
      attrs: { role: "status", "data-provider-reset-status": true },
    });
    const resetButton = makeButton({
      label: "Сбросить счётчики",
      className: "button button--secondary button--sm",
      spinner: true,
      attrs: { "data-provider-reset": id },
    });
    if (!provider.enabled) {
      resetButton.disabled = true;
    }
    detailsBody.append(
      el("div", { className: "provider-detail-row" }, [
        el("span", { className: "provider-detail-label", text: "Последняя ошибка" }),
        lastError,
      ]),
      el("div", { className: "provider-detail-row" }, [resetButton, resetStatus]),
      el("p", {
        className: "field__hint",
        text: "Сброс очищает breaker, RPM и суточный счётчик. Модели, авторизацию и настройки он не меняет.",
      }),
    );

    const details = el("details", {
      className: "provider-details",
      attrs: { "data-provider-details": id },
    }, [
      el("summary", { text: "Подробнее" }),
      detailsBody,
    ]);
    if (openIds.has(id)) {
      details.open = true;
    }

    const errorBox = el("div", {
      className: "inline-error provider-error",
      attrs: { role: "alert", "data-provider-error": true },
    });
    errorBox.hidden = true;

    return el("li", {
      className: "provider-row",
      attrs: { "data-provider-row": id },
    }, [main, details, errorBox]);
  };

  const makeRecheckButton = (id) =>
    makeButton({
      label: "Проверить снова",
      className: "button button--secondary button--sm",
      spinner: true,
      attrs: { "data-provider-recheck": id },
    });

  const computeFirstUnfinishedId = () => {
    const unfinished = providers.find((provider) => UNFINISHED.has(providerStatus(provider).kind));
    return unfinished ? String(unfinished.id) : "";
  };

  const renderList = () => {
    root.setAttribute("aria-busy", "false");
    clear(root);
    if (!providers.length) {
      renderEmpty();
      return;
    }
    const firstUnfinishedId = computeFirstUnfinishedId();
    const list = el("ul", { className: "providers-list", attrs: { role: "list" } });
    for (const provider of providers) {
      list.append(buildRow(provider, firstUnfinishedId));
    }
    const wrapper = el("div");
    if (auth.error) {
      wrapper.append(
        el("div", { className: "inline-error", attrs: { role: "alert" } }, [
          el("strong", { text: "Не удалось прочитать файл авторизации." }),
          el("p", { text: "Статус входа может быть неполным." }),
        ]),
      );
    }
    wrapper.append(list);
    root.append(wrapper);
  };

  const load = async (options = {}) => {
    if (!options.silent) {
      renderSkeleton();
    }
    try {
      const [providersData, authData] = await Promise.all([
        apiGet("/ui/api/providers"),
        apiGet("/ui/api/auth"),
      ]);
      providers = Array.isArray(providersData.providers) ? providersData.providers : [];
      auth = authData || { providers: [], error: null, giga: { credentials: "MISSING" } };
      renderList();
    } catch (error) {
      if (options.silent) {
        return false;
      }
      renderLoadError();
      return false;
    }
    return true;
  };

  const rowFor = (node) => {
    const row = node instanceof Element ? node.closest("[data-provider-row]") : null;
    return row;
  };

  const showRowError = (row, message) => {
    const box = row ? row.querySelector("[data-provider-error]") : null;
    if (!box) {
      return;
    }
    clear(box);
    box.append(el("p", { text: message || "Не удалось выполнить действие. Повторите попытку." }));
    box.hidden = false;
  };

  const hideRowError = (row) => {
    const box = row ? row.querySelector("[data-provider-error]") : null;
    if (box) {
      box.hidden = true;
      clear(box);
    }
  };

  const updateProviderHealthDom = (row, provider) => {
    const health = healthInfo(provider.health);
    const healthValue = row.querySelector("[data-provider-health]");
    if (healthValue) {
      clear(healthValue);
      healthValue.append(
        el("span", { text: `${health.text}${health.detail ? " · " : ""}` }),
        health.detail ? el("span", { className: "muted", text: health.detail }) : "",
      );
    }
    const lastError = row.querySelector("[data-provider-last-error]");
    if (lastError) {
      lastError.textContent = lastErrorInfo(provider);
    }
  };

  const openDetailsFor = (row, id) => {
    const details = row ? row.querySelector("[data-provider-details]") : null;
    if (details && !details.open) {
      details.open = true;
    }
    if (details) {
      openIds.add(id);
    }
  };

  const runCheck = async (button, id) => {
    const row = rowFor(button);
    if (!row) {
      return;
    }
    hideRowError(row);
    openDetailsFor(row, id);
    const rowButtons = Array.from(row.querySelectorAll("[data-provider-check], [data-provider-action='check']"));
    if (button && !rowButtons.includes(button)) {
      rowButtons.push(button);
    }
    for (const item of rowButtons) {
      setBusy(item, true);
    }
    const status = row.querySelector("[data-provider-check-status]");
    if (status) {
      status.textContent = "";
    }
    try {
      const result = await apiPostEmpty(`/ui/api/providers/${encodeURIComponent(id)}/check`);
      let activeRow = row;
      const provider = providers.find((item) => String(item.id) === id);
      if (result && result.health && provider) {
        const before = providerStatus(provider);
        provider.health = result.health;
        const after = providerStatus(provider);
        const changed =
          before.kind !== after.kind ||
          before.label !== after.label ||
          before.detail !== after.detail;
        if (changed) {
          openDetailsFor(row, id);
          const replacement = buildRow(provider, computeFirstUnfinishedId());
          row.replaceWith(replacement);
          activeRow = replacement;
          const checkSelector = button.hasAttribute("data-provider-check")
            ? "[data-provider-check]"
            : "[data-provider-action='check']";
          const focusTarget =
            replacement.querySelector(checkSelector) ||
            replacement.querySelector("[data-provider-check], [data-provider-action='check']");
          if (focusTarget) {
            focusTarget.focus();
          }
        } else {
          updateProviderHealthDom(row, provider);
        }
      }
      const activeStatus = activeRow.querySelector("[data-provider-check-status]");
      if (activeStatus) {
        activeStatus.textContent = "Проверка выполнена.";
      }
      if (status && activeRow === row) {
        status.textContent = "Проверка выполнена.";
      }
    } catch (error) {
      showRowError(row, error && error.message ? error.message : "Не удалось проверить связь. Повторите попытку.");
      if (status) {
        status.textContent = "Не удалось проверить связь.";
      }
    } finally {
      for (const item of rowButtons) {
        if (item.isConnected) {
          setBusy(item, false);
        }
      }
    }
  };

  const runReset = async (button, id) => {
    const row = rowFor(button);
    if (!row) {
      return;
    }
    hideRowError(row);
    setBusy(button, true);
    const status = row.querySelector("[data-provider-reset-status]");
    if (status) {
      status.textContent = "";
    }
    try {
      await apiPostEmpty(`/ui/api/providers/${encodeURIComponent(id)}/reset`);
      const provider = providers.find((item) => String(item.id) === id);
      if (provider) {
        provider.breaker = { ...(provider.breaker || {}), open: false, consecutive_failures: 0, open_for: null, last_status: null };
        if (provider.rpm) {
          provider.rpm.used = 0;
        }
        if (provider.daily) {
          provider.daily.used = 0;
        }
        updateProviderHealthDom(row, provider);
      }
      if (status) {
        status.textContent = "Счётчики сброшены.";
      }
    } catch (error) {
      showRowError(row, error && error.message ? error.message : "Не удалось сбросить счётчики. Повторите попытку.");
    } finally {
      setBusy(button, false);
    }
  };

  const runRecheck = async (button, id) => {
    const row = rowFor(button);
    if (!row) {
      return;
    }
    hideRowError(row);
    const buttons = Array.from(row.querySelectorAll("[data-provider-recheck]"));
    if (button && !buttons.includes(button)) {
      buttons.push(button);
    }
    for (const item of buttons) {
      setBusy(item, true);
    }
    try {
      const ok = await load({ silent: true });
      const newRow = root.querySelector(`[data-provider-row="${id}"]`);
      if (!ok) {
        const targetRow = newRow || row;
        if (targetRow && targetRow.isConnected) {
          showRowError(targetRow, "Не удалось проверить статус. Проверьте связь со шлюзом и повторите.");
        }
        return;
      }
      if (newRow) {
        const status = newRow.querySelector("[data-provider-login-status]");
        if (status) {
          status.textContent = "Статус обновлён.";
        }
        const focusTarget =
          newRow.querySelector("[data-provider-recheck]") ||
          newRow.querySelector("[data-provider-check]");
        if (focusTarget) {
          focusTarget.focus();
        }
      }
    } finally {
      for (const item of buttons) {
        if (item.isConnected) {
          setBusy(item, false);
        }
      }
    }
  };

  root.addEventListener("toggle", (event) => {
    const details = event.target;
    if (!(details instanceof HTMLDetailsElement)) {
      return;
    }
    const id = details.getAttribute("data-provider-details");
    if (!id) {
      return;
    }
    if (details.open) {
      openIds.add(id);
    } else {
      openIds.delete(id);
    }
  }, true);

  root.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target : null;
    if (!target) {
      return;
    }
    const action = target.closest("[data-provider-action]");
    if (action && !action.disabled) {
      const id = action.getAttribute("data-provider-id") || "";
      const row = rowFor(action);
      if (!row) {
        return;
      }
      if (action.getAttribute("data-provider-action") === "open") {
        const statusKind = action.getAttribute("data-provider-open") || "";
        openDetailsFor(row, id);
        const status = row.querySelector("[data-provider-login-status]");
        if (status) {
          if (statusKind === "pending") {
            status.textContent = "Скопируйте команду проверки и выполните её в терминале.";
          } else if (statusKind === "giga_unconfigured") {
            status.textContent = "Настройте GIGA_* в .env и перезапустите шлюз.";
          } else {
            status.textContent = "Скопируйте команду входа и выполните её в терминале.";
          }
        }
        const copy = row.querySelector(".provider-details .copy-button");
        if (copy) {
          copy.focus();
        }
      } else if (action.getAttribute("data-provider-action") === "check") {
        runCheck(action, id);
      }
      return;
    }
    const check = target.closest("[data-provider-check]");
    if (check && !check.disabled) {
      runCheck(check, check.getAttribute("data-provider-check") || "");
      return;
    }
    const reset = target.closest("[data-provider-reset]");
    if (reset && !reset.disabled) {
      runReset(reset, reset.getAttribute("data-provider-reset") || "");
      return;
    }
    const recheck = target.closest("[data-provider-recheck]");
    if (recheck && !recheck.disabled) {
      runRecheck(recheck, recheck.getAttribute("data-provider-recheck") || "");
    }
  });

  load();
}
