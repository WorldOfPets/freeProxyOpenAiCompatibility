import {
  isDesktopRuntime,
  call,
  asDesktopError,
  DESKTOP_ERROR_COPY,
} from "./desktop-ipc.js";
import { updateGateway } from "./state.js";
import { clear, el, qs } from "./ui.js";

const POLL_MS = 4000;
const TRANSIENT_MS = 4000;

const PILLS = {
  checking: { state: "checking", label: "Проверка…" },
  stopped: { state: "idle", label: "Остановлен" },
  starting: { state: "warn", label: "Запускается…" },
  running: { state: "ok", label: "Работает" },
  stopping: { state: "warn", label: "Останавливается…" },
  restarting: { state: "warn", label: "Перезапускается…" },
  error: { state: "bad", label: "Ошибка запуска" },
  port_busy: { state: "bad", label: "Порт занят" },
  missing: { state: "bad", label: "Не найден" },
  backend_unreachable: { state: "bad", label: "Нет связи" },
};

const DETAILS = {
  checking: "Проверяем состояние шлюза…",
  stopped: "Шлюз выключен. Нажмите «Запустить».",
  starting: "Запускаем шлюз. Это может занять до минуты.",
  running: "Работает в фоне. Окно можно закрыть.",
  stopping: "Останавливаем шлюз…",
  restarting: "Перезапускаем шлюз…",
  error: "Шлюз не запустился. Повторите или откройте Журнал.",
  timeout: "Шлюз не ответил вовремя. Нажмите «Запустить» ещё раз.",
  stop_failed: "Не удалось остановить шлюз. Откройте Журнал.",
  stop_refused: "Шлюз запущен другим способом. Остановите его там, где запускали.",
  restart_stop_failed: "Не удалось остановить шлюз, поэтому перезапуск отменён.",
  busy: "Шлюз занят другой операцией. Подождите и повторите.",
  missing: "Шлюз не установлен. Переустановите приложение.",
  backend_unreachable: "Нет связи с приложением. Перезапустите окно.",
  already_running: "Шлюз уже работает.",
  already_stopped: "Шлюз уже остановлен.",
  init_failed: DESKTOP_ERROR_COPY.init_failed,
  desktop_loopback_required: DESKTOP_ERROR_COPY.desktop_loopback_required,
  backend_timeout: DESKTOP_ERROR_COPY.backend_timeout,
};

const TRANSITION_PHASE = {
  start: "starting",
  stop: "stopping",
  restart: "restarting",
};

const AVAILABILITY = {
  checking: { start: false, stop: false, restart: false },
  stopped: { start: true, stop: false, restart: false },
  starting: { start: false, stop: false, restart: false },
  running: { start: false, stop: true, restart: true },
  stopping: { start: false, stop: false, restart: false },
  restarting: { start: false, stop: false, restart: false },
  error: { start: true, stop: false, restart: false },
  port_busy: { start: true, stop: false, restart: false },
  missing: { start: false, stop: false, restart: false },
  backend_unreachable: { start: false, stop: false, restart: false },
};

function parsePort(details, url) {
  if (details && details.port !== undefined && details.port !== null) {
    const port = Number(details.port);
    if (Number.isFinite(port) && port > 0 && port <= 65535) {
      return port;
    }
  }
  if (url) {
    try {
      const parsed = new URL(String(url));
      if (parsed.port) {
        const port = Number(parsed.port);
        if (Number.isFinite(port) && port > 0 && port <= 65535) {
          return port;
        }
      }
      if (parsed.protocol === "https:") {
        return 443;
      }
      if (parsed.protocol === "http:") {
        return 80;
      }
    } catch (error) {
      // Fall through to the default port.
    }
  }
  return 8080;
}

export function initDesktopGateway() {
  if (!isDesktopRuntime()) {
    return;
  }
  const block = qs("[data-gateway-block]");
  if (!block) {
    return;
  }

  const state = {
    phase: "checking",
    detail: DETAILS.checking,
    port: null,
    url: null,
    paused: false,
    transition: null,
  };
  let transientText = null;
  let transientTimer = null;
  let pollTimer = null;
  let polling = false;
  let statusRequest = 0;
  let disposed = false;
  const spinTimers = new WeakMap();

  clear(block);

  const pill = el("span", {
    className: "status-pill",
    attrs: { "data-gateway-pill": true, "data-state": "checking" },
  }, [
    el("span", { className: "status-pill__dot", attrs: { "aria-hidden": "true" } }),
    el("span", { className: "status-pill__label", text: PILLS.checking.label, attrs: { "data-gateway-pill-label": true } }),
  ]);
  const statusRow = el("div", { className: "gateway-block__status" }, [pill]);

  const detailNode = el("p", {
    className: "gateway-block__detail",
    text: DETAILS.checking,
    attrs: {
      role: "status",
      "aria-live": "polite",
      "data-gateway-detail": true,
      title: DETAILS.checking,
    },
  });

  const makeAction = (action, label, className) => {
    const button = el("button", {
      className: `button ${className} gateway-block__action`,
      attrs: {
        type: "button",
        "data-gateway-action": action,
        "aria-disabled": "true",
      },
    }, [
      el("span", { className: "button__spinner", attrs: { "aria-hidden": "true" } }),
      el("span", { text: label }),
    ]);
    button.addEventListener("click", () => {
      if (button.getAttribute("aria-disabled") === "true" || state.transition) {
        return;
      }
      runAction(action);
    });
    return button;
  };

  const startButton = makeAction("start", "Запустить", "button--primary");
  const stopButton = makeAction("stop", "Остановить", "button--stop");
  const restartButton = makeAction("restart", "Перезапустить", "button--secondary");
  const actions = el("div", { className: "gateway-block__actions" }, [
    startButton,
    stopButton,
    restartButton,
  ]);

  block.append(statusRow, detailNode, actions);

  const setActionState = (button, enabled, busy) => {
    const existing = spinTimers.get(button);
    if (existing) {
      window.clearTimeout(existing);
      spinTimers.delete(button);
    }
    if (enabled) {
      button.removeAttribute("aria-disabled");
    } else {
      button.setAttribute("aria-disabled", "true");
    }
    if (busy) {
      button.dataset.busy = "true";
      button.setAttribute("aria-busy", "true");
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
    }
  };

  const currentDetail = () => transientText || state.detail;

  const render = () => {
    const palette = PILLS[state.phase] || PILLS.checking;
    const labelNode = qs("[data-gateway-pill-label]", pill);
    pill.dataset.state = palette.state;
    if (labelNode && labelNode.textContent !== palette.label) {
      labelNode.textContent = palette.label;
    }
    const detail = currentDetail();
    if (detailNode.textContent !== detail) {
      detailNode.textContent = detail;
    }
    if (detailNode.title !== detail) {
      detailNode.title = detail;
    }

    const available = AVAILABILITY[state.phase] || AVAILABILITY.checking;
    setActionState(startButton, available.start, state.transition === "start");
    setActionState(stopButton, available.stop, state.transition === "stop");
    setActionState(restartButton, available.restart, state.transition === "restart");

    const dot = qs("[data-gateway-dot]");
    if (dot) {
      dot.dataset.state = palette.state;
      dot.setAttribute("aria-label", `Шлюз: ${palette.label}`);
    }

    let status = "offline";
    if (state.phase === "checking") {
      status = "checking";
    } else if (state.phase === "running") {
      status = state.paused ? "paused" : "ok";
    }
    updateGateway({
      online: state.phase === "running",
      paused: state.phase === "running" ? Boolean(state.paused) : false,
      status,
      pillState: palette.state,
      pillLabel: palette.label,
      detail,
      homeDetail: detail,
      phase: state.phase,
    });
  };

  const clearTransient = () => {
    transientText = null;
    if (transientTimer) {
      window.clearTimeout(transientTimer);
      transientTimer = null;
    }
  };

  const showTransient = (text) => {
    clearTransient();
    transientText = text;
    transientTimer = window.setTimeout(() => {
      transientTimer = null;
      transientText = null;
      render();
    }, TRANSIENT_MS);
    render();
  };

  const setPhase = (phase, detail) => {
    state.phase = phase;
    state.detail = detail || DETAILS[phase] || DETAILS.error;
    if (phase === "stopped") {
      state.paused = false;
    }
  };

  const applyGatewayPayload = (gateway) => {
    const data = gateway && typeof gateway === "object" ? gateway : {};
    state.url = typeof data.url === "string" ? data.url : state.url;
    state.port = parsePort(null, state.url);
    state.paused = data.paused === true;
    if (data.up === true) {
      setPhase("running", DETAILS.running);
    } else if (data.status === "unverified") {
      setPhase("port_busy", "Не удалось подтвердить, что запущен шлюз приложения. Освободите порт и повторите.");
    } else if (data.checked === false) {
      setPhase("checking", DETAILS.checking);
    } else {
      setPhase("stopped", DETAILS.stopped);
    }
  };

  const applyGatewayError = (error) => {
    if (error.code === "gateway_missing") {
      setPhase("missing", DETAILS.missing);
    } else if (error.code === "port_in_use") {
      const port = parsePort(error.details, state.url);
      state.port = port;
      setPhase("port_busy", `Порт ${port} занят. Освободите его и нажмите «Запустить».`);
    } else if (error.code === "init_failed" || error.code === "desktop_loopback_required") {
      setPhase("error", DETAILS[error.code]);
    } else if (error.code === "backend_timeout") {
      setPhase("error", DETAILS.backend_timeout);
    } else if (error.code === "state_busy") {
      setPhase("error", DETAILS.busy);
    } else if (error.code === "backend_unavailable") {
      setPhase("backend_unreachable", DETAILS.backend_unreachable);
    } else {
      setPhase("backend_unreachable", DETAILS.backend_unreachable);
    }
  };

  const refreshStatus = async (options = {}) => {
    if (disposed || (polling && !options.force)) {
      return;
    }
    if (state.transition && !options.force) {
      return;
    }
    const request = ++statusRequest;
    polling = true;
    try {
      const data = await call("gateway_status");
      if (disposed || request !== statusRequest || (state.transition && !options.force)) {
        return;
      }
      applyGatewayPayload(data && data.gateway);
      render();
    } catch (error) {
      if (disposed || request !== statusRequest || (state.transition && !options.force)) {
        return;
      }
      applyGatewayError(asDesktopError(error));
      render();
    } finally {
      if (request === statusRequest) {
        polling = false;
      }
    }
  };

  const mapActionError = async (kind, error) => {
    const code = error.code;
    if (code === "user_cancelled") {
      await refreshStatus({ force: true });
      showTransient("Действие отменено.");
      return;
    }
    if (code === "gateway_missing") {
      setPhase("missing", DETAILS.missing);
      render();
      return;
    }
    if (code === "backend_unavailable") {
      setPhase("backend_unreachable", DETAILS.backend_unreachable);
      render();
      return;
    }
    if (code === "init_failed" || code === "desktop_loopback_required") {
      setPhase("error", DETAILS[code]);
      render();
      return;
    }
    if (code === "backend_timeout") {
      setPhase("error", DETAILS.backend_timeout);
      render();
      return;
    }
    if (code === "port_in_use") {
      const port = parsePort(error.details, state.url);
      state.port = port;
      setPhase("port_busy", `Порт ${port} занят. Освободите его и нажмите «Запустить».`);
      render();
      return;
    }
    if (kind === "start" || kind === "restart") {
      if (code === "start_timeout") {
        setPhase("error", DETAILS.timeout);
        render();
        return;
      }
      if (code === "start_failed" || code === "start_blocked" || code === "insecure_http") {
        setPhase("error", DETAILS.error);
        render();
        return;
      }
      if (code === "state_busy" || code === "start_conflict") {
        await refreshStatus({ force: true });
        if (state.phase === "running" || state.phase === "stopped") {
          showTransient(DETAILS.busy);
        }
        return;
      }
      if (code === "restart_stop_failed") {
        await refreshStatus({ force: true });
        if (state.phase === "running" || state.phase === "stopped") {
          showTransient(DETAILS.restart_stop_failed);
        }
        return;
      }
      setPhase("error", DETAILS.error);
      render();
      return;
    }
    // Stop errors keep the backend truth and explain what went wrong.
    let message = DETAILS.stop_failed;
    if (code === "stop_refused") {
      message = DETAILS.stop_refused;
    } else if (code === "state_busy") {
      message = DETAILS.busy;
    }
    await refreshStatus({ force: true });
    if (state.phase === "running" || state.phase === "stopped") {
      showTransient(message);
    }
  };

  const runAction = async (kind) => {
    if (state.transition) {
      return;
    }
    // A poll started before this action describes the old gateway state.
    // Ignore its result even if it arrives after the action has finished.
    statusRequest += 1;
    polling = false;
    clearTransient();
    state.transition = kind;
    setPhase(TRANSITION_PHASE[kind], DETAILS[TRANSITION_PHASE[kind]]);
    render();
    try {
      let data;
      if (kind === "start") {
        data = await call("gateway_start");
      } else if (kind === "stop") {
        data = await call("gateway_stop");
      } else {
        data = await call("gateway_restart");
      }
      state.transition = null;
      if (kind === "stop") {
        setPhase("stopped", DETAILS.stopped);
        render();
        if (data && data.stopped === false) {
          showTransient(DETAILS.already_stopped);
        }
        return;
      }
      setPhase("running", DETAILS.running);
      state.paused = false;
      render();
      if (kind === "start" && data && data.action === "reused") {
        showTransient(DETAILS.already_running);
      }
    } catch (error) {
      state.transition = null;
      await mapActionError(kind, asDesktopError(error));
    }
  };

  render();
  refreshStatus();
  pollTimer = window.setInterval(() => {
    if (!document.hidden) {
      refreshStatus();
    }
  }, POLL_MS);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      refreshStatus();
    }
  });
  window.addEventListener("focus", () => refreshStatus());

  window.addEventListener("pagehide", () => {
    disposed = true;
    if (pollTimer) {
      window.clearInterval(pollTimer);
      pollTimer = null;
    }
    clearTransient();
  });
}
