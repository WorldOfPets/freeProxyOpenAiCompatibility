import {
  isDesktopRuntime,
  call,
  asDesktopError,
  DESKTOP_ERROR_COPY,
} from "./desktop-ipc.js";
import { clear, el, qs } from "./ui.js";

const AUTH_KINDS = new Set(["needs_login", "expired", "pending"]);

const ACTION_LABELS = {
  needs_login: "Войти в браузере",
  expired: "Войти снова",
  pending: "Проверить",
};

const ERROR_NOT_FINISHED =
  "Вход пока не завершён. Пройдите проверку в браузере и нажмите «Проверить снова». Если окно закрылось, нажмите «Открыть браузер ещё раз».";

function pillParts(pill, label) {
  return { pill, label };
}

export function initDesktopProviders() {
  if (!isDesktopRuntime()) {
    return;
  }
  const screen = qs('[data-screen="providers"]');
  if (!screen) {
    return;
  }
  const root = qs("[data-providers-root]", screen);
  if (!root) {
    return;
  }

  const activeAuth = new Map();
  let enhancing = false;

  const findRow = (id) => {
    for (const row of root.querySelectorAll("[data-provider-row]")) {
      if (row.getAttribute("data-provider-row") === id) {
        return row;
      }
    }
    return null;
  };

  const updateAuthPanel = (state) => {
    const view = state.view;
    if (!view || !view.panel || !view.panel.isConnected) {
      return;
    }
    let pillState = "warn";
    let pillLabel = "Ожидание";
    let statusText = "Ждём, пока вы войдёте…";
    if (state.status === "cancelled") {
      pillState = "idle";
      pillLabel = "Отменено";
      statusText = "Вход отменён. Нажмите «Открыть браузер ещё раз», когда будете готовы.";
    } else if (state.status === "checking") {
      pillState = "checking";
      pillLabel = "Проверка…";
      statusText = "Проверяем вход…";
    } else if (state.status === "confirm") {
      statusText = "Подтвердите, что вы вошли в нужный аккаунт в браузере.";
    } else if (state.status === "success") {
      pillState = "ok";
      pillLabel = "Готово";
      statusText = "Вход выполнен.";
    } else if (state.status === "error") {
      pillState = "bad";
      pillLabel = "Ошибка";
      statusText = ERROR_NOT_FINISHED;
    } else if (state.status === "offline") {
      pillState = "bad";
      pillLabel = "Нет связи";
      statusText = "Нет связи с сервисом. Проверьте интернет и нажмите «Проверить снова».";
    } else if (state.status === "timeout") {
      pillState = "bad";
      pillLabel = "Ошибка";
      statusText = DESKTOP_ERROR_COPY.backend_timeout;
    }
    if (view.pill.dataset.state !== pillState) {
      view.pill.dataset.state = pillState;
    }
    if (view.pillLabel.textContent !== pillLabel) {
      view.pillLabel.textContent = pillLabel;
    }
    if (view.statusText.textContent !== statusText) {
      view.statusText.textContent = statusText;
    }
    const checkLabel = state.status === "confirm" ? "Я вошёл" : "Проверить снова";
    if (view.checkButton.textContent !== checkLabel) {
      view.checkButton.textContent = checkLabel;
    }
    const busy = Boolean(state.busy || state.pollBusy);
    if (busy) {
      if (view.openButton.getAttribute("aria-disabled") !== "true") {
        view.openButton.setAttribute("aria-disabled", "true");
      }
      if (view.checkButton.getAttribute("aria-busy") !== "true") {
        view.checkButton.setAttribute("aria-busy", "true");
      }
    } else {
      if (view.openButton.hasAttribute("aria-disabled")) {
        view.openButton.removeAttribute("aria-disabled");
      }
      if (view.checkButton.hasAttribute("aria-busy")) {
        view.checkButton.removeAttribute("aria-busy");
      }
    }
  };

  const renderPanelFor = (state) => {
    if (state.view && state.view.panel && state.view.panel.isConnected) {
      updateAuthPanel(state);
      return;
    }
    const row = findRow(state.id);
    if (row) {
      attachPanel(row, state);
    }
  };

  const attachPanel = (row, state) => {
    let panel = row.querySelector("[data-desktop-auth-panel]");
    if (panel && state.view && state.view.panel === panel) {
      updateAuthPanel(state);
      return;
    }
    panel = el("div", {
      className: "desktop-auth-panel",
      attrs: { "data-desktop-auth-panel": state.id },
    });
    const pillLabel = el("span", { className: "status-pill__label", text: "Ожидание" });
    const pill = el("span", { className: "status-pill", attrs: { "data-state": "warn" } }, [
      el("span", { className: "status-pill__dot", attrs: { "aria-hidden": "true" } }),
      pillLabel,
    ]);
    const statusText = el("p", {
      className: "desktop-auth-status",
      attrs: { role: "status", "aria-live": "polite" },
    });
    const openButton = el("button", {
      className: "button button--secondary",
      text: "Открыть браузер ещё раз",
      attrs: { type: "button", "data-desktop-auth-open": state.id },
    });
    const checkButton = el("button", {
      className: "button button--primary",
      text: "Проверить снова",
      attrs: { type: "button", "data-desktop-auth-check": state.id },
    });
    const actions = el("div", { className: "desktop-auth-actions" }, [openButton, checkButton]);
    const hint = el("p", {
      className: "field__hint",
      text: "Ключ подставится в программы автоматически. Ничего копировать не нужно.",
    });
    panel.append(
      el("div", { className: "desktop-auth-row" }, [pill, statusText]),
      actions,
      hint,
    );
    const details = row.querySelector(".provider-details");
    if (details && details.parentNode === row) {
      row.insertBefore(panel, details);
    } else {
      row.append(panel);
    }
    state.view = { panel, pill, pillLabel, statusText, openButton, checkButton };

    openButton.addEventListener("click", () => {
      if (openButton.getAttribute("aria-disabled") === "true") {
        return;
      }
      startAuth(state, true);
    });
    checkButton.addEventListener("click", () => {
      if (state.busy || state.pollBusy) {
        return;
      }
      const explicit = async () => {
        await checkAuthOnce(state, {
          explicit: true, checking: true, confirmed: state.status === "confirm",
        });
        if (state.status !== "success" && state.status !== "confirm") {
          startPolling(state);
        }
      };
      explicit();
    });
    updateAuthPanel(state);
  };

  const stopPolling = (state) => {
    state.pollGeneration = (state.pollGeneration || 0) + 1;
    if (state.pollTimer !== null && state.pollTimer !== undefined) {
      window.clearTimeout(state.pollTimer);
    }
    state.pollTimer = null;
  };

  const refreshRowAfterSuccess = (state) => {
    if (state.refreshed) {
      return;
    }
    state.refreshed = true;
    const row = findRow(state.id);
    const recheck = row ? row.querySelector("[data-provider-recheck]") : null;
    if (recheck && !recheck.disabled) {
      recheck.click();
    }
  };

  const checkAuthOnce = async (state, options = {}) => {
    if (state.busy || state.pollBusy) {
      return;
    }
    state.pollBusy = true;
    if (options.checking) {
      state.status = "checking";
      renderPanelFor(state);
    }
    try {
      let job = null;
      try {
        job = await call("job_state", { job: "auth" });
      } catch (error) {
        if (state.startedAt) {
          throw error;
        }
      }
      const running = Boolean(job && job.running);
      if (running) {
        state.sawRunning = true;
      }
      // A readiness check may use a saved session. A new login must also
      // complete for this provider before an existing session counts.
      if (state.startedAt) {
        if (state.accepted && running) {
          state.status = "waiting";
          return;
        }
        const result = job?.result;
        if (!state.accepted || job?.running !== false || result?.ok !== true ||
            !Array.isArray(result.data?.providers) ||
            !result.data.providers.some((entry) => entry?.provider === state.id)) {
          state.status = "error";
          stopPolling(state);
          return;
        }
      }
      const wizard = await call("wizard_state");
      const configured =
        wizard &&
        Array.isArray(wizard.auth_configured) &&
        wizard.auth_configured.map((item) => String(item)).includes(state.id);
      if (configured) {
        if (state.requiresConfirmation && !options.confirmed) {
          state.status = "confirm";
          stopPolling(state);
          return;
        }
        state.status = "success";
        state.busy = false;
        state.pollBusy = false;
        stopPolling(state);
        renderPanelFor(state);
        refreshRowAfterSuccess(state);
        return;
      }
      if (running) {
        state.status = "waiting";
      } else if (state.sawRunning) {
        state.status = "error";
        stopPolling(state);
      } else if (options.explicit) {
        state.status = "error";
      } else if (state.startedAt && Date.now() - state.startedAt > 2000) {
        state.status = "error";
        stopPolling(state);
      }
    } catch (error) {
      const failure = asDesktopError(error);
      if (failure.code === "backend_unavailable") {
        state.status = "offline";
        stopPolling(state);
      } else if (failure.code === "backend_timeout") {
        state.status = "timeout";
        stopPolling(state);
      } else {
        state.status = "error";
      }
    } finally {
      state.pollBusy = false;
      state.busy = false;
      renderPanelFor(state);
    }
  };

  const startPolling = (state) => {
    stopPolling(state);
    const generation = (state.pollGeneration || 0) + 1;
    state.pollGeneration = generation;
    const schedule = (delay) => {
      state.pollTimer = window.setTimeout(async () => {
        if (generation !== state.pollGeneration) {
          return;
        }
        state.pollTimer = null;
        await checkAuthOnce(state, {});
        if (generation !== state.pollGeneration) {
          return;
        }
        if (
          state.status === "success" ||
          state.status === "error" ||
          state.status === "offline" ||
          state.status === "timeout"
        ) {
          return;
        }
        schedule(1200);
      }, delay);
    };
    schedule(700);
  };

  const startAuth = async (state, restart) => {
    if (state.busy || state.pollBusy) {
      return;
    }
    stopPolling(state);
    state.accepted = false;
    state.requiresConfirmation = Boolean(restart);
    state.busy = true;
    state.sawRunning = false;
    state.startedAt = Date.now();
    state.refreshed = false;
    state.status = "waiting";
    renderPanelFor(state);
    try {
      const job = await call("auth_login_start", {
        request: { provider: state.id, restart: Boolean(restart) },
      });
      state.busy = false;
      state.accepted = job?.running === true && job.provider === state.id;
      if (!state.accepted) {
        state.status = "error";
        renderPanelFor(state);
        return;
      }
      renderPanelFor(state);
      startPolling(state);
    } catch (error) {
      state.busy = false;
      const failure = asDesktopError(error);
      if (failure.code === "user_cancelled") {
        state.status = "cancelled";
        state.startedAt = 0;
      } else if (failure.code === "backend_unavailable") {
        state.status = "offline";
      } else if (failure.code === "backend_timeout") {
        state.status = "timeout";
      } else {
        state.status = "error";
      }
      renderPanelFor(state);
    }
  };

  const activateProvider = (id, kind) => {
    let state = activeAuth.get(id);
    if (!state) {
      state = {
        id,
        kind,
        status: kind === "pending" ? "checking" : "waiting",
        busy: false,
        pollBusy: false,
        pollTimer: null,
        pollGeneration: 0,
        sawRunning: false,
        startedAt: 0,
        accepted: false,
        requiresConfirmation: false,
        refreshed: false,
        view: null,
      };
      activeAuth.set(id, state);
    }
    const row = findRow(id);
    if (row) {
      attachPanel(row, state);
    }
    if (kind === "pending") {
      checkAuthOnce(state, { explicit: true, checking: true });
      return;
    }
    if (!state.startedAt) {
      startAuth(state, kind === "expired");
    }
  };

  const enhanceRow = (row) => {
    const id = row.getAttribute("data-provider-row") || "";
    const action = row.querySelector('[data-provider-action="open"]');
    if (action) {
      const kind = action.getAttribute("data-provider-open") || "";
      if (AUTH_KINDS.has(kind)) {
        const label = ACTION_LABELS[kind];
        const span = action.querySelector("span:not(.button__spinner)");
        if (span && span.textContent !== label) {
          span.textContent = label;
        }
        action.dataset.desktopAuthKind = kind;
      }
    }
    const state = activeAuth.get(id);
    if (state) {
      attachPanel(row, state);
    }
  };

  const enhanceAll = () => {
    for (const row of root.querySelectorAll("[data-provider-row]")) {
      enhanceRow(row);
    }
  };

  let scheduled = false;
  const observer = new MutationObserver(() => {
    if (enhancing) {
      return;
    }
    scheduleEnhance();
  });
  const runEnhance = () => {
    if (enhancing) {
      return;
    }
    enhancing = true;
    observer.disconnect();
    try {
      enhanceAll();
    } finally {
      enhancing = false;
      observer.observe(root, { childList: true, subtree: true });
    }
  };
  const scheduleEnhance = () => {
    if (scheduled || enhancing) {
      return;
    }
    scheduled = true;
    window.setTimeout(() => {
      scheduled = false;
      runEnhance();
    }, 0);
  };

  root.addEventListener(
    "click",
    (event) => {
      const target = event.target instanceof Element ? event.target.closest("[data-provider-action='open']") : null;
      if (!target || target.disabled) {
        return;
      }
      const kind = target.getAttribute("data-provider-open") || "";
      if (!AUTH_KINDS.has(kind)) {
        return;
      }
      event.preventDefault();
      event.stopPropagation();
      const id = target.getAttribute("data-provider-id") || "";
      activateProvider(id, kind);
    },
    true,
  );

  runEnhance();
}
