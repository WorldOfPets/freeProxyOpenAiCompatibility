/* FreeProxyAPI desktop launcher: startup routing, 5-step first-run wizard
   and the stopped-gateway screen. Talks only to the shared Tauri IPC commands. */

const STEP_NAMES = ["Начало", "Сервис", "Вход", "Браузер", "Проверка"];
const PROVIDER_LABELS = { deepseek: "DeepSeek", qwen: "Qwen", glm: "GLM" };
const WIZARD_PROVIDERS = ["deepseek", "qwen", "glm"];
const DOWNLOAD_BUSY_TEXT = "Другая загрузка уже идёт. Дождитесь её окончания и повторите.";
const DEFAULT_PORT = "8080";
const LOOPBACK_REQUIRED_TEXT = "Проверьте .env в папке данных: приложению нужен локальный адрес FP_HOST=127.0.0.1.";
const DEPS_MANUAL_STORAGE_KEY = "freeproxy.desktop.browserDepsManual";
const DEPS_MANUAL_TTL_MS = 10 * 60 * 1000;
const MAX_DEPS_MANUAL_CHARS = 32768;
const DEPS_CHECK_ERROR_TEXT = "Не удалось проверить библиотеки. Проверьте приложение и повторите.";

const LOGIN_LINES = {
  checking: "Проверяем вход…",
  waiting: "Ждём, пока вы войдёте…",
  success: "Вход выполнен.",
  confirm: "Подтвердите, что вы вошли в нужный аккаунт в браузере.",
  error:
    "Вход пока не завершён. Пройдите проверку в браузере и нажмите «Проверить снова». Если окно закрылось, нажмите «Открыть браузер ещё раз».",
  offline: "Нет связи с сервисом. Проверьте интернет и нажмите «Проверить снова».",
};

/* ---------- DOM helpers ---------- */

function h(tag, props = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === null || value === undefined || value === false) {
      continue;
    }
    if (key === "class") {
      node.className = value;
    } else if (key === "text") {
      node.textContent = String(value);
    } else if (key === "dataset") {
      for (const [name, dataValue] of Object.entries(value)) {
        if (dataValue !== null && dataValue !== undefined) {
          node.dataset[name] = String(dataValue);
        }
      }
    } else if (value === true) {
      node.setAttribute(key, "");
    } else {
      node.setAttribute(key, String(value));
    }
  }
  const append = (child) => {
    if (child === null || child === undefined || child === false) {
      return;
    }
    if (Array.isArray(child)) {
      child.forEach(append);
      return;
    }
    if (child instanceof Node) {
      node.append(child);
    } else {
      node.append(document.createTextNode(String(child)));
    }
  };
  append(children);
  return node;
}

function copyIcon(size = 15) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("class", "icon");
  svg.setAttribute("width", String(size));
  svg.setAttribute("height", String(size));
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.8");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  const rect = document.createElementNS(ns, "rect");
  rect.setAttribute("x", "9");
  rect.setAttribute("y", "9");
  rect.setAttribute("width", "11");
  rect.setAttribute("height", "11");
  rect.setAttribute("rx", "2");
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", "M5 15V5a2 2 0 0 1 2-2h10");
  svg.append(rect, path);
  return svg;
}

function statusPill(state, label) {
  const pill = h("span", { class: "status-pill", dataset: { state } }, [
    h("span", { class: "status-pill__dot", "aria-hidden": "true" }),
    h("span", { class: "status-pill__label", text: label }),
  ]);
  return pill;
}

function setPill(pill, state, label) {
  pill.dataset.state = state;
  const labelNode = pill.querySelector(".status-pill__label");
  if (labelNode) {
    labelNode.textContent = label;
  }
}

function providerLabel(id) {
  if (typeof id !== "string" || !id) {
    return "сервис";
  }
  return PROVIDER_LABELS[id] || id;
}

function clampStep(value) {
  const number = Number(value);
  if (!Number.isInteger(number) || number < 1 || number > 5) {
    return 1;
  }
  return number;
}

function formatBytes(value) {
  const number = Number(value);
  if (!Number.isFinite(number) || number < 0) {
    return null;
  }
  const units = ["Б", "КБ", "МБ", "ГБ"];
  let amount = number;
  let index = 0;
  while (amount >= 1024 && index < units.length - 1) {
    amount /= 1024;
    index += 1;
  }
  const digits = index === 0 ? 0 : 1;
  const formatted = amount.toLocaleString("ru-RU", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
  return `${formatted} ${units[index]}`;
}

async function copyText(value) {
  const text = String(value === null || value === undefined ? "" : value);
  if (!text) {
    throw new Error("empty");
  }
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch (error) {
      // Fall through to the legacy path.
    }
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.className = "visually-hidden";
  document.body.append(area);
  area.focus();
  area.select();
  let copied = false;
  try {
    copied = document.execCommand("copy");
  } catch (error) {
    copied = false;
  }
  area.remove();
  if (!copied) {
    throw new Error("copy failed");
  }
}

/* ---------- Shell elements ---------- */

const els = {
  main: document.getElementById("main"),
  sheet: document.getElementById("sheet"),
  live: document.getElementById("live"),
  topTitle: document.querySelector("[data-top-title]"),
  topStep: document.querySelector("[data-top-step]"),
  slots: {
    back: document.querySelector('[data-slot="back"]'),
    secondary: document.querySelector('[data-slot="secondary"]'),
    primary: document.querySelector('[data-slot="primary"]'),
  },
};

const slotHandlers = { back: null, secondary: null, primary: null };
const spinTimers = new WeakMap();
const buttonVersions = new WeakMap();

function buttonVersion(button) {
  return buttonVersions.get(button) || 0;
}

function bumpButtonVersion(button) {
  if (!button) {
    return;
  }
  buttonVersions.set(button, buttonVersion(button) + 1);
}

function clearSpinTimer(button) {
  const timer = spinTimers.get(button);
  if (timer) {
    window.clearTimeout(timer);
    spinTimers.delete(button);
  }
}

function beginSpin(button) {
  button.setAttribute("aria-busy", "true");
  button.setAttribute("aria-disabled", "true");
  delete button.dataset.spin;
  clearSpinTimer(button);
  const timer = window.setTimeout(() => {
    if (button.getAttribute("aria-busy") === "true") {
      button.dataset.spin = "true";
    }
  }, 400);
  spinTimers.set(button, timer);
}

function clearSpin(button) {
  clearSpinTimer(button);
  delete button.dataset.spin;
  button.removeAttribute("aria-busy");
  button.removeAttribute("aria-disabled");
}

function setSlot(name, config) {
  const button = els.slots[name];
  clearSpin(button);
  slotHandlers[name] = config && typeof config.action === "function" ? config.action : null;
  if (!config) {
    button.hidden = true;
    bumpButtonVersion(button);
    return;
  }
  button.hidden = false;
  const labelNode = button.querySelector("[data-label]");
  if (labelNode) {
    labelNode.textContent = config.label || "";
  }
  if (config.busy) {
    beginSpin(button);
  } else if (config.disabled) {
    button.setAttribute("aria-disabled", "true");
  }
  bumpButtonVersion(button);
}

function setSlotBusy(name, busy) {
  const button = els.slots[name];
  if (busy) {
    beginSpin(button);
  } else {
    clearSpin(button);
  }
  bumpButtonVersion(button);
}

function setButtonBusy(button, busy) {
  if (!button) {
    return;
  }
  if (busy) {
    beginSpin(button);
  } else {
    clearSpin(button);
  }
  bumpButtonVersion(button);
}

for (const name of ["back", "secondary", "primary"]) {
  const button = els.slots[name];
  button.addEventListener("click", (event) => {
    if (button.hasAttribute("aria-disabled") || button.getAttribute("aria-busy") === "true") {
      event.preventDefault();
      return;
    }
    const handler = slotHandlers[name];
    if (handler) {
      handler();
    }
  });
}

function actionButton(label, className, onClick) {
  const button = h("button", { class: `button ${className}`, type: "button" }, [
    h("span", { class: "button__spinner", "aria-hidden": "true" }),
    h("span", { text: label }),
  ]);
  button.addEventListener("click", async () => {
    if (button.hasAttribute("aria-disabled") || button.getAttribute("aria-busy") === "true") {
      return;
    }
    await onClick(button);
  });
  return button;
}

/* ---------- Live announcements ---------- */

let liveLast = "";
let liveLastAt = 0;

function announce(text) {
  if (!text || text === liveLast) {
    return;
  }
  liveLast = text;
  liveLastAt = Date.now();
  els.live.textContent = text;
}

function announceThrottled(text) {
  if (!text || text === liveLast) {
    return;
  }
  const now = Date.now();
  if (now - liveLastAt < 1000) {
    return;
  }
  announce(text);
}

/* ---------- IPC ---------- */

function errorEnvelope(command, code, message) {
  return {
    schema_version: 1,
    ok: false,
    command,
    error: { code, message, hint: null, details: {} },
  };
}

async function invoke(command, args) {
  const tauri = window.__TAURI__;
  if (!tauri || !tauri.core || typeof tauri.core.invoke !== "function") {
    return errorEnvelope(command, "backend_unavailable", "IPC is not available.");
  }
  try {
    const result = await tauri.core.invoke(command, args || {});
    if (!result || typeof result !== "object" || typeof result.ok !== "boolean") {
      return errorEnvelope(command, "backend_unavailable", "Malformed IPC response.");
    }
    return result;
  } catch (error) {
    const message = error && typeof error.message === "string" ? error.message : "IPC call failed.";
    return errorEnvelope(command, "backend_unavailable", message);
  }
}

function errCode(result) {
  if (result && result.ok === false && result.error && typeof result.error.code === "string") {
    return result.error.code;
  }
  return "unknown_error";
}

function portFromUrl(url) {
  if (typeof url !== "string" || !url) {
    return null;
  }
  try {
    const parsed = new URL(url);
    if (parsed.port) {
      return parsed.port;
    }
  } catch (error) {
    // Fall through to the regex.
  }
  const match = /:(\d+)(?:\/|$)/.exec(url);
  return match ? match[1] : null;
}

function resolvePort(result, gateway) {
  const details = result && result.error && result.error.details ? result.error.details : {};
  const raw = details.port !== undefined && details.port !== null ? details.port : details.gateway_port;
  if (raw !== undefined && raw !== null && /^\d+$/.test(String(raw))) {
    return String(raw);
  }
  const fromGateway = gateway ? portFromUrl(gateway.url) : null;
  return fromGateway || DEFAULT_PORT;
}

function startupErrorInfo(result, context) {
  const code = errCode(result);
  if (code === "desktop_loopback_required") {
    return { pillState: "bad", pillLabel: "Настройки", detail: LOOPBACK_REQUIRED_TEXT };
  }
  if (code === "gateway_missing") {
    return {
      pillState: "bad",
      pillLabel: "Не найден",
      detail: "Шлюз не установлен. Переустановите приложение.",
    };
  }
  if (code === "backend_unavailable") {
    return {
      pillState: "bad",
      pillLabel: "Нет связи",
      detail: "Нет связи с приложением. Перезапустите окно.",
    };
  }
  if (code === "init_failed") {
    return {
      pillState: "bad",
      pillLabel: "Ошибка",
      detail: "Не удалось подготовить настройки. Проверьте папку данных и повторите.",
    };
  }
  if (code === "backend_timeout") {
    return {
      pillState: "bad",
      pillLabel: "Ошибка",
      detail: "Шлюз не ответил вовремя. Попробуйте ещё раз.",
    };
  }
  return {
    pillState: "bad",
    pillLabel: "Ошибка",
    detail:
      context === "gateway"
        ? "Не удалось проверить состояние шлюза. Попробуйте ещё раз."
        : "Не удалось проверить настройку. Попробуйте ещё раз.",
  };
}

function mapGatewayStartError(result, gateway) {
  const code = errCode(result);
  if (code === "desktop_loopback_required") {
    return { pillState: "bad", pillLabel: "Настройки", detail: LOOPBACK_REQUIRED_TEXT };
  }
  if (code === "port_in_use") {
    const port = resolvePort(result, gateway);
    return {
      pillState: "bad",
      pillLabel: "Порт занят",
      detail: `Порт ${port} занят. Освободите его и нажмите «Запустить».`,
    };
  }
  if (code === "gateway_missing") {
    return {
      pillState: "bad",
      pillLabel: "Не найден",
      detail: "Шлюз не установлен. Переустановите приложение.",
    };
  }
  if (code === "backend_unavailable") {
    return {
      pillState: "bad",
      pillLabel: "Нет связи",
      detail: "Нет связи с приложением. Перезапустите окно.",
    };
  }
  switch (code) {
    case "start_timeout":
      return {
        pillState: "bad",
        pillLabel: "Ошибка запуска",
        detail: "Шлюз не ответил вовремя. Нажмите «Запустить» ещё раз.",
      };
    case "backend_timeout":
      return {
        pillState: "bad",
        pillLabel: "Ошибка запуска",
        detail: "Шлюз не ответил вовремя. Нажмите «Запустить» ещё раз.",
      };
    case "init_failed":
      return {
        pillState: "bad",
        pillLabel: "Ошибка запуска",
        detail: "Не удалось подготовить настройки. Проверьте папку данных и повторите.",
      };
    case "state_busy":
      return {
        pillState: "bad",
        pillLabel: "Ошибка запуска",
        detail: "Шлюз занят другой операцией. Подождите и повторите.",
      };
    case "start_conflict":
      return {
        pillState: "bad",
        pillLabel: "Ошибка запуска",
        detail: "Шлюз запущен другим способом. Остановите его там, где запускали.",
      };
    default:
      return {
        pillState: "bad",
        pillLabel: "Ошибка запуска",
        detail: "Шлюз не запустился. Повторите или откройте Журнал.",
      };
  }
}

function step5ErrorText(result, gateway) {
  const code = errCode(result);
  const port = resolvePort(result, gateway);
  switch (code) {
    case "desktop_loopback_required":
      return LOOPBACK_REQUIRED_TEXT;
    case "port_in_use":
      return `Шлюз не запустился. Проверьте, что порт ${port} свободен, и нажмите «Проверить снова».`;
    case "start_timeout":
      return "Шлюз не ответил вовремя. Нажмите «Проверить снова» ещё раз.";
    case "backend_timeout":
      return "Шлюз не ответил вовремя. Попробуйте ещё раз.";
    case "init_failed":
      return "Не удалось подготовить настройки. Проверьте папку данных и повторите.";
    case "state_busy":
      return "Шлюз занят другой операцией. Подождите и повторите.";
    case "start_conflict":
      return "Шлюз запущен другим способом. Остановите его там, где запускали.";
    case "gateway_missing":
      return "Шлюз не установлен. Переустановите приложение.";
    case "backend_unavailable":
      return "Нет связи с приложением. Перезапустите окно.";
    default:
      return `Шлюз не запустился. Проверьте, что порт ${port} свободен, и нажмите «Проверить снова».`;
  }
}

function normalizeApiUrl(url) {
  if (typeof url !== "string") {
    return null;
  }
  const trimmed = url.trim().replace(/\/+$/, "");
  if (!/^https?:\/\//i.test(trimmed)) {
    return null;
  }
  const base = trimmed.replace(/\/v1$/i, "");
  return `${base}/v1`;
}

function downloadFailureText(result) {
  if (!result || result.ok !== false) {
    return "Проверьте интернет и попробуйте снова.";
  }
  const code = errCode(result);
  const details = result.error && result.error.details ? result.error.details : {};
  if (typeof details.reason === "string") {
    const reason = details.reason.trim();
    if (reason && reason.length <= 200 && /[\u0400-\u04FF]/.test(reason)) {
      return reason;
    }
  }
  if (code === "backend_unavailable" || code === "gateway_missing" || code === "init_failed") {
    return "Проверьте приложение и попробуйте снова.";
  }
  return "Проверьте интернет и попробуйте снова.";
}

/* ---------- Screen lifecycle ---------- */

let mainToken = 0;
let cleanupFns = [];
let transitionLock = false;
let transitionSnapshot = null;
let step4SkipButton = null;

function restoreButtonAttribute(button, name, value) {
  if (value === null) {
    button.removeAttribute(name);
  } else {
    button.setAttribute(name, value);
  }
}

function restoreButtonData(button, name, value) {
  if (value === null) {
    delete button.dataset[name];
  } else {
    button.dataset[name] = value;
  }
}

function snapshotTransitionButton(button) {
  return {
    button,
    version: buttonVersion(button),
    hidden: button.hidden,
    ariaBusy: button.getAttribute("aria-busy"),
    ariaDisabled: button.getAttribute("aria-disabled"),
    dataBusy: Object.prototype.hasOwnProperty.call(button.dataset, "busy")
      ? button.dataset.busy
      : null,
    dataSpin: Object.prototype.hasOwnProperty.call(button.dataset, "spin")
      ? button.dataset.spin
      : null,
  };
}

function setTransitionLock(locked) {
  if (locked) {
    if (!transitionLock) {
      const targets = [];
      for (const name of ["back", "secondary", "primary"]) {
        const button = els.slots[name];
        if (button) {
          targets.push(snapshotTransitionButton(button));
        }
      }
      if (step4SkipButton && !step4SkipButton.closest(".skip-row")?.hidden) {
        targets.push(snapshotTransitionButton(step4SkipButton));
      }
      transitionSnapshot = targets;
    }
    transitionLock = true;
    for (const record of transitionSnapshot || []) {
      if (record.hidden) {
        continue;
      }
      record.button.setAttribute("aria-disabled", "true");
      record.button.setAttribute("aria-busy", "true");
    }
    return;
  }
  transitionLock = false;
  const snapshot = transitionSnapshot;
  transitionSnapshot = null;
  if (!snapshot) {
    return;
  }
  for (const record of snapshot) {
    const button = record.button;
    if (buttonVersion(button) !== record.version) {
      // A newer setSlot/setSlotBusy render owns this button; keep its state.
      continue;
    }
    button.hidden = record.hidden;
    restoreButtonAttribute(button, "aria-busy", record.ariaBusy);
    restoreButtonAttribute(button, "aria-disabled", record.ariaDisabled);
    restoreButtonData(button, "busy", record.dataBusy);
    const keepSpin =
      record.ariaBusy === "true" && button.dataset.spin === "true";
    restoreButtonData(button, "spin", keepSpin ? "true" : record.dataSpin);
  }
}

let wizardInfo = {
  completed: false,
  step: 1,
  provider: null,
  auth_configured: [],
  browser_ready: false,
};
let chosenProvider = null;
let wizardStepNumber = 0;

function beginScreen() {
  const fns = cleanupFns;
  cleanupFns = [];
  for (const fn of fns) {
    try {
      fn();
    } catch (error) {
      // Cleanup must never break navigation.
    }
  }
  mainToken += 1;
  return mainToken;
}

function setTop(options) {
  els.topTitle.hidden = !options.titleVisible;
  els.topStep.hidden = !options.stepText;
  els.topStep.textContent = options.stepText || "";
}

function setSheet(nodes) {
  els.main.scrollTop = 0;
  els.sheet.replaceChildren(...nodes);
}

function focusHeading() {
  const heading = els.sheet.querySelector("h1");
  if (!heading) {
    return;
  }
  try {
    heading.focus({ preventScroll: true });
  } catch (error) {
    heading.focus();
  }
}

function showLoading(text) {
  const token = beginScreen();
  setTop({ titleVisible: false, stepText: "" });
  setSlot("back", null);
  setSlot("secondary", null);
  setSlot("primary", null);
  setSheet([
    h("div", { class: "sheet__plain" }, [
      h("p", { class: "loading-line", role: "status" }, [
        h("span", { class: "spinner", "aria-hidden": "true" }),
        h("span", { text }),
      ]),
    ]),
  ]);
  announce(text);
  return token;
}

function renderErrorScreen(info) {
  beginScreen();
  setTop({ titleVisible: false, stepText: "" });
  const heading = h("h1", { class: "sheet__title", tabindex: "-1", text: "FreeProxyAPI" });
  const row = h("div", { class: "status-row" }, [
    statusPill(info.pillState, info.pillLabel),
    h("p", { class: "status-row__text", text: info.detail }),
  ]);
  setSheet([h("div", { class: "sheet__plain" }, [heading, row])]);
  setSlot("back", null);
  setSlot("secondary", null);
  setSlot("primary", { label: "Повторить", action: () => runStartup() });
  focusHeading();
  announce(info.detail);
}

function renderStoppedScreen(gateway) {
  const token = beginScreen();
  setTop({ titleVisible: false, stepText: "" });
  const unverified = gateway?.status === "unverified";
  const pill = unverified ? statusPill("bad", "Порт занят") : statusPill("idle", "Остановлен");
  const detail = h("p", {
    class: "status-row__text",
    text: unverified
      ? "Не удалось подтвердить, что запущен шлюз приложения. Освободите порт и повторите."
      : "Шлюз выключен. Нажмите «Запустить».",
  });
  const heading = h("h1", { class: "sheet__title", tabindex: "-1", text: "FreeProxyAPI" });
  setSheet([h("div", { class: "sheet__plain" }, [heading, h("div", { class: "status-row" }, [pill, detail])])]);
  setSlot("back", null);
  setSlot("secondary", null);
  let starting = false;

  const setStoppedState = (pillState, pillLabel, detailText) => {
    setPill(pill, pillState, pillLabel);
    detail.textContent = detailText;
    announce(detailText);
  };

  const openHome = async (currentToken) => {
    const opened = await invoke("open_ui", { request: { screen: "home" } });
    if (currentToken !== mainToken) {
      return;
    }
    if (opened.ok) {
      showLoading("Открываем…");
      return;
    }
    starting = false;
    renderErrorScreen({
      pillState: "bad",
      pillLabel: "Ошибка",
      detail: "Не удалось открыть шлюз. Нажмите «Повторить».",
    });
  };

  const startGateway = async () => {
    if (starting) {
      return;
    }
    starting = true;
    setStoppedState("warn", "Запускается…", "Запускаем шлюз. Это может занять до минуты.");
    setSlotBusy("primary", true);
    const result = await invoke("gateway_start", {});
    if (token !== mainToken) {
      return;
    }
    if (result.ok) {
      await openHome(token);
      return;
    }
    const code = errCode(result);
    if (code === "gateway_missing" || code === "backend_unavailable") {
      starting = false;
      renderErrorScreen(startupErrorInfo(result, "gateway"));
      return;
    }
    const status = await invoke("gateway_status", {});
    if (token !== mainToken) {
      return;
    }
    if (status.ok && status.data && status.data.gateway && status.data.gateway.up === true) {
      await openHome(token);
      return;
    }
    const mapped = mapGatewayStartError(result, status.ok && status.data ? status.data.gateway : gateway);
    starting = false;
    setSlotBusy("primary", false);
    setStoppedState(mapped.pillState, mapped.pillLabel, mapped.detail);
  };

  setSlot("primary", { label: "Запустить", action: startGateway });
  focusHeading();
  announce(detail.textContent);
}

async function runStartup() {
  const token = showLoading("Проверяем настройку…");
  const wizard = await invoke("wizard_state", {});
  if (token !== mainToken) {
    return;
  }
  if (!wizard.ok) {
    renderErrorScreen(startupErrorInfo(wizard, "wizard"));
    return;
  }
  const data = wizard.data && typeof wizard.data === "object" ? wizard.data : {};
  wizardInfo = {
    completed: data.completed === true,
    step: Number.isInteger(data.step) ? clampStep(data.step) : 1,
    provider: typeof data.provider === "string" && data.provider ? data.provider : null,
    auth_configured: Array.isArray(data.auth_configured)
      ? data.auth_configured.filter((item) => typeof item === "string")
      : [],
    browser_ready: data.browser_ready === true,
  };
  if (!wizardInfo.completed) {
    chosenProvider = wizardInfo.provider;
    showStep(wizardInfo.step);
    return;
  }
  const status = await invoke("gateway_status", {});
  if (token !== mainToken) {
    return;
  }
  if (!status.ok) {
    renderErrorScreen(startupErrorInfo(status, "gateway"));
    return;
  }
  const gateway = status.data && status.data.gateway ? status.data.gateway : {};
  if (gateway.up === true) {
    const opened = await invoke("open_ui", { request: { screen: "home" } });
    if (token !== mainToken) {
      return;
    }
    if (!opened.ok) {
      renderErrorScreen({
        pillState: "bad",
        pillLabel: "Ошибка",
        detail: "Не удалось открыть шлюз. Нажмите «Повторить».",
      });
      return;
    }
    showLoading("Открываем…");
    return;
  }
  renderStoppedScreen(gateway);
}

function resolveProvider() {
  if (typeof chosenProvider === "string" && chosenProvider) {
    return chosenProvider;
  }
  if (wizardInfo && typeof wizardInfo.provider === "string" && wizardInfo.provider) {
    return wizardInfo.provider;
  }
  if (
    wizardInfo &&
    Array.isArray(wizardInfo.auth_configured) &&
    wizardInfo.auth_configured.length === 1
  ) {
    return wizardInfo.auth_configured[0];
  }
  return "deepseek";
}

/* ---------- Wizard frame and transitions ---------- */

function buildWizardFrame(stepNumber, titleText) {
  const rail = h(
    "ol",
    { class: "step-rail", "aria-label": "Шаги настройки" },
    STEP_NAMES.map((name, index) => {
      const number = index + 1;
      const classes = ["step-rail__item"];
      if (number < stepNumber) {
        classes.push("is-done");
      }
      if (number === stepNumber) {
        classes.push("is-current");
      }
      return h(
        "li",
        {
          class: classes.join(" "),
          "aria-current": number === stepNumber ? "step" : null,
        },
        [
          h("span", { class: "step-rail__bar", "aria-hidden": "true" }),
          h("span", { class: "visually-hidden", text: `Шаг ${number}. ${name}` }),
        ],
      );
    }),
  );
  const label = h("p", {
    class: "step-label",
    text: `Шаг ${stepNumber} из 5 · ${STEP_NAMES[stepNumber - 1]}`,
  });
  const heading = h("h1", { class: "sheet__title", tabindex: "-1", text: titleText });
  const body = h("div", { class: "sheet__body" });
  const frame = h("div", { class: "wizard" }, [rail, label, heading, body]);
  setTop({ titleVisible: true, stepText: `Шаг ${stepNumber} из 5` });
  return { frame, heading, body };
}

function showTransitionError(body, message) {
  let node = body.querySelector("[data-transition-error]");
  if (!node) {
    node = h("div", { class: "inline-error", role: "alert", dataset: { transitionError: "true" } }, [
      h("p", { text: message }),
    ]);
    body.append(node);
  } else {
    node.replaceChildren(h("p", { text: message }));
  }
  announce(message);
}

function clearTransitionError(body) {
  const node = body.querySelector("[data-transition-error]");
  if (node) {
    node.remove();
  }
}

async function transitionFrom(body, slotName, target, patch) {
  if (transitionLock) {
    return;
  }
  setTransitionLock(true);
  clearTransitionError(body);
  setSlotBusy(slotName, true);
  const result = await invoke("settings_set", { patch });
  setTransitionLock(false);
  if (result.ok) {
    showStep(target);
    return;
  }
  setSlotBusy(slotName, false);
  showTransitionError(body, "Не удалось сохранить настройки. Проверьте приложение и повторите.");
}

function showStep(stepNumber) {
  const step = clampStep(stepNumber);
  wizardStepNumber = step;
  setTransitionLock(false);
  const token = beginScreen();
  if (step === 1) {
    renderStep1(token);
  } else if (step === 2) {
    renderStep2(token);
  } else if (step === 3) {
    renderStep3(token);
  } else if (step === 4) {
    renderStep4(token);
  } else {
    renderStep5(token);
  }
}

/* ---------- Step 1: welcome ---------- */

function renderStep1(token) {
  void token;
  const frame = buildWizardFrame(1, "Добро пожаловать в FreeProxyAPI");
  frame.body.append(
    h("p", {
      text: "Это шлюз для моделей на вашем компьютере. Он даёт один адрес для DeepSeek, Qwen, GLM и других сервисов.",
    }),
    h("p", {
      text: "Настроим вход и браузер, проверим шлюз. Потом можно сразу открыть чат или подключить OpenCode.",
    }),
  );
  setSheet([frame.frame]);
  setSlot("back", null);
  setSlot("secondary", null);
  setSlot("primary", {
    label: "Начать",
    action: () => transitionFrom(frame.body, "primary", 2, { wizard_step: 2 }),
  });
  focusHeading();
}

/* ---------- Step 2: service choice ---------- */

function renderStep2(token) {
  const frame = buildWizardFrame(2, "Выберите сервис");
  const region = h("div", { class: "provider-region", dataset: { providerRegion: "true" } });
  frame.body.append(
    h("p", { text: "Через него шлюз будет работать с моделями. Потом можно добавить другие." }),
    region,
    h("p", {
      class: "hint",
      text: "Ключ доступа создастся автоматически и передастся программам. В приложении он не показывается.",
    }),
  );
  setSheet([frame.frame]);
  setSlot("back", {
    label: "Назад",
    action: async () => {
      await transitionFrom(frame.body, "back", 1, { wizard_step: 1 });
      if (token === mainToken) {
        updatePrimary();
      }
    },
  });
  setSlot("secondary", null);
  setSlot("primary", {
    label: "Продолжить",
    disabled: true,
    action: async () => {
      if (!chosenProvider) {
        return;
      }
      await transitionFrom(frame.body, "primary", 3, {
        wizard_step: 3,
        default_provider: chosenProvider,
      });
      if (token === mainToken) {
        updatePrimary();
      }
    },
  });
  focusHeading();

  let providerState = { status: "loading", items: [] };

  const updatePrimary = () => {
    const button = els.slots.primary;
    if (button.hidden) {
      return;
    }
    if (button.getAttribute("aria-busy") === "true") {
      return;
    }
    if (providerState.status === "ready" && chosenProvider) {
      button.removeAttribute("aria-disabled");
    } else {
      button.setAttribute("aria-disabled", "true");
    }
  };

  const renderRegion = () => {
    if (providerState.status === "loading") {
      region.replaceChildren(
        h("div", { class: "skeleton-list", "aria-hidden": "true" }, [
          h("div", { class: "skeleton skeleton--row-56" }),
          h("div", { class: "skeleton skeleton--row-56" }),
          h("div", { class: "skeleton skeleton--row-56" }),
        ]),
      );
      return;
    }
    if (providerState.status === "error") {
      const retry = actionButton("Повторить", "button--secondary button--sm", (button) => {
        setButtonBusy(button, true);
        loadProviders();
      });
      region.replaceChildren(
        h("div", { class: "inline-error", role: "alert" }, [
          h("p", { text: "Не удалось загрузить сервисы. Проверьте приложение и повторите." }),
          retry,
        ]),
      );
      return;
    }
    if (providerState.status === "empty") {
      const retry = actionButton("Проверить снова", "button--secondary button--sm", (button) => {
        setButtonBusy(button, true);
        loadProviders();
      });
      region.replaceChildren(
        h("div", { class: "empty-block" }, [
          h("p", { text: "Нет доступных сервисов для входа. Обновите приложение." }),
          retry,
        ]),
      );
      return;
    }
    const list = h("div", { class: "provider-list", role: "radiogroup", "aria-label": "Сервис" });
    for (const provider of providerState.items) {
      const input = h("input", { type: "radio", name: "provider", value: provider.id });
      input.checked = provider.id === chosenProvider;
      const isDeepSeek = provider.id === "deepseek";
      const option = h(
        "label",
        { class: `provider-option${input.checked ? " is-selected" : ""}` },
        [
          input,
          h("span", { class: "provider-option__body" }, [
            h("span", { class: "provider-option__top" }, [
              h("span", { class: "provider-option__name", text: providerLabel(provider.id) }),
              isDeepSeek ? h("span", { class: "tag", text: "Рекомендуем" }) : null,
            ]),
            isDeepSeek
              ? h("span", { class: "provider-option__note", text: "Проще всего войти. Ключ не нужен." })
              : null,
          ]),
        ],
      );
      input.addEventListener("change", () => {
        if (!input.checked) {
          return;
        }
        chosenProvider = provider.id;
        for (const row of list.querySelectorAll(".provider-option")) {
          row.classList.remove("is-selected");
        }
        option.classList.add("is-selected");
        updatePrimary();
      });
      list.append(option);
    }
    region.replaceChildren(list);
  };

  const loadProviders = async () => {
    providerState = { status: "loading", items: [] };
    clearTransitionError(frame.body);
    renderRegion();
    updatePrimary();
    announce("Загружаем сервисы…");
    const result = await invoke("gateway_status", { options: { no_network: true } });
    if (token !== mainToken) {
      return;
    }
    if (!result.ok) {
      providerState = { status: "error", items: [] };
      renderRegion();
      updatePrimary();
      announce("Не удалось загрузить сервисы. Проверьте приложение и повторите.");
      return;
    }
    const raw = result.data && Array.isArray(result.data.providers) ? result.data.providers : [];
    const seen = new Set();
    const items = [];
    for (const provider of raw) {
      if (
        !provider ||
        typeof provider.id !== "string" ||
        !WIZARD_PROVIDERS.includes(provider.id) ||
        provider.enabled === false ||
        seen.has(provider.id)
      ) {
        continue;
      }
      seen.add(provider.id);
      items.push(provider);
    }
    items.sort((a, b) => WIZARD_PROVIDERS.indexOf(a.id) - WIZARD_PROVIDERS.indexOf(b.id));
    if (!items.length) {
      providerState = { status: "empty", items: [] };
      renderRegion();
      updatePrimary();
      announce("Нет доступных сервисов для входа. Обновите приложение.");
      return;
    }
    const ids = items.map((item) => item.id);
    if (chosenProvider && ids.includes(chosenProvider)) {
      // Keep the current choice.
    } else if (wizardInfo.provider && ids.includes(wizardInfo.provider)) {
      chosenProvider = wizardInfo.provider;
    } else if (ids.includes("deepseek")) {
      chosenProvider = "deepseek";
    } else {
      chosenProvider = ids[0];
    }
    providerState = { status: "ready", items };
    renderRegion();
    updatePrimary();
    announce("Список сервисов загружен.");
  };

  loadProviders();
}

/* ---------- Step 3: browser login ---------- */

function renderStep3(token) {
  const provider = resolveProvider();
  const hasBrowser = wizardInfo.browser_ready === true;
  const configured =
    Array.isArray(wizardInfo.auth_configured) && wizardInfo.auth_configured.includes(provider);
  const showMissingBrowser = !configured && !hasBrowser;
  const configuredNoBrowser = configured && !hasBrowser;
  const frame = buildWizardFrame(3, `Войдите в ${providerLabel(provider)} в браузере`);
  const pill = statusPill("checking", "Проверяем…");
  const statusText = h("p", { class: "status-row__text", text: LOGIN_LINES.checking });
  const body = frame.body;
  if (!showMissingBrowser && !configuredNoBrowser) {
    body.append(
      h("p", {
        text: "Откроется окно браузера. Войдите в аккаунт и пройдите проверку, если она появится. Капчу нужно проходить вручную: приложение её не обходит.",
      }),
      h("div", { class: "status-row" }, [pill, statusText]),
      h("p", {
        class: "hint",
        text: "Ключ подставится в программы автоматически. Ничего копировать не нужно.",
      }),
    );
  } else if (configuredNoBrowser) {
    body.append(
      h("p", {
        text: `Вход в ${providerLabel(provider)} уже выполнен. Браузер не найден: можно продолжить к следующему шагу или сначала настроить браузер.`,
      }),
      h("div", { class: "status-row" }, [pill, statusText]),
      h("p", {
        class: "hint",
        text: "Без браузера Qwen и другие входы работать не будут. Настройка браузера не меняет системные пакеты без вашего подтверждения.",
      }),
    );
  } else {
    body.append(
      h("p", {
        text: `Для входа в ${providerLabel(provider)} нужен Chrome или Chromium: окно входа открывается в браузере. Сначала настройте браузер на шаге 4, затем вернитесь сюда и войдите в сервис.`,
      }),
      h("div", { class: "status-row" }, [pill, statusText]),
      h("p", {
        class: "hint",
        text: "Без браузера войти в сервис не получится. Установка браузера не меняет системные пакеты без вашего подтверждения.",
      }),
    );
  }
  setSheet([frame.frame]);
  focusHeading();

  let stopped = false;
  let stageState = "checking";
  let pollGen = 0;
  let pollTimer = null;
  let polling = null;
  let startingGen = null;
  let manualBusy = false;
  let restartBusy = false;
  let authStarted = false;
  let accepted = false;
  let requiresConfirmation = false;

  const stopPolling = () => {
    stopped = true;
    pollGen += 1;
    if (pollTimer) {
      window.clearTimeout(pollTimer);
      pollTimer = null;
    }
  };
  cleanupFns.push(stopPolling);

  const setStage = (stage, line) => {
    stageState = stage;
    if (stage === "waiting" || stage === "confirm") {
      setPill(pill, "warn", "Ожидание");
    } else if (stage === "success") {
      setPill(pill, "ok", "Готово");
    } else if (stage === "checking") {
      setPill(pill, "checking", "Проверяем…");
    } else if (stage === "offline") {
      setPill(pill, "bad", "Нет связи");
    } else {
      setPill(pill, "bad", "Не завершён");
    }
    if (statusText.textContent !== line) {
      statusText.textContent = line;
    }
    announce(line);
  };

  const markConfigured = () => {
    if (!wizardInfo.auth_configured.includes(provider)) {
      wizardInfo.auth_configured.push(provider);
    }
  };

  const startRunning = (result) =>
    result?.ok === true && result.data?.running === true && result.data.provider === provider;

  const schedulePoll = (delay, gen) => {
    if (stopped || gen !== pollGen) {
      return;
    }
    if (pollTimer) {
      window.clearTimeout(pollTimer);
    }
    pollTimer = window.setTimeout(() => {
      pollTimer = null;
      if (!stopped && gen === pollGen) {
        pollOnce(false, gen);
      }
    }, delay);
  };

  const setCheckMode = () => {
    setSlot("primary", { label: "Проверить снова", action: onManual });
  };

  const setNextMode = () => {
    setSlot("primary", {
      label: "Дальше",
      action: () => transitionFrom(body, "primary", 4, { wizard_step: 4 }),
    });
  };

  const handleStartError = (result) => {
    const code = errCode(result);
    if (code === "backend_unavailable" || code === "gateway_missing") {
      setStage("offline", LOGIN_LINES.offline);
    } else {
      setStage("error", LOGIN_LINES.error);
    }
  };

  async function pollOnce(manual, gen, confirmed = false) {
    if (stopped || gen !== pollGen || polling === gen || startingGen === gen) {
      return;
    }
    polling = gen;
    if (manual) {
      manualBusy = true;
      setSlotBusy("primary", true);
      setStage("checking", LOGIN_LINES.checking);
    }
    const job = await invoke("job_state", { job: "auth" });
    if (stopped || gen !== pollGen) {
      return;
    }
    // A previous valid session is not evidence that this attempt finished.
    // Read readiness *after* observing a completed job for this provider.
    const jobData = job.data || {};
    const result = jobData.result;
    const matched = result?.ok === true &&
      Array.isArray(result.data?.providers) &&
      result.data.providers.some((entry) => entry?.provider === provider);
    let wizard = null;
    if (accepted && job.ok && jobData.running === false && matched) {
      wizard = await invoke("wizard_state", {});
    }
    if (stopped || gen !== pollGen) {
      return;
    }
    polling = null;
    if (manual) {
      manualBusy = false;
      setSlotBusy("primary", false);
    }
    if (!job.ok || (wizard && !wizard.ok)) {
      setStage("offline", LOGIN_LINES.offline);
      schedulePoll(2000, gen);
      return;
    }
    if (jobData.running === true) {
      setStage("waiting", LOGIN_LINES.waiting);
      schedulePoll(1000, gen);
      return;
    }
    const configuredProviders = wizard?.data?.auth_configured;
    if (Array.isArray(configuredProviders) && configuredProviders.includes(provider)) {
      if (requiresConfirmation && !confirmed) {
        setStage("confirm", LOGIN_LINES.confirm);
        setSlot("primary", { label: "Я вошёл", action: () => pollOnce(true, pollGen, true) });
        return;
      }
      markConfigured();
      setStage("success", LOGIN_LINES.success);
      if (pollTimer) {
        window.clearTimeout(pollTimer);
        pollTimer = null;
      }
      setNextMode();
      return;
    }
    if (result) {
      setStage("error", LOGIN_LINES.error);
      return;
    }
    if (manual) {
      const started = await invoke("auth_login_start", { request: { provider } });
      if (stopped || gen !== pollGen) {
        return;
      }
      if (!started.ok) {
        handleStartError(started);
        return;
      }
      if (!startRunning(started)) {
        setStage("error", LOGIN_LINES.error);
        return;
      }
      setStage("waiting", LOGIN_LINES.waiting);
      setCheckMode();
      schedulePoll(1000, gen);
      return;
    }
    setStage("error", LOGIN_LINES.error);
  }

  async function onManual() {
    if (manualBusy || polling === pollGen || startingGen === pollGen) {
      return;
    }
    clearTransitionError(body);
    if (!accepted) {
      await startAuth(requiresConfirmation);
      return;
    }
    const gen = pollGen;
    await pollOnce(true, gen);
  }

  async function startAuth(restart) {
    if (stopped) {
      return;
    }
    if (restart) {
      if (restartBusy) {
        return;
      }
      restartBusy = true;
      setSlotBusy("secondary", true);
    }
    clearTransitionError(body);
    authStarted = true;
    accepted = false;
    requiresConfirmation = restart;
    pollGen += 1;
    const gen = pollGen;
    startingGen = gen;
    manualBusy = false;
    if (pollTimer) {
      window.clearTimeout(pollTimer);
      pollTimer = null;
    }
    setCheckMode();
    setStage("checking", LOGIN_LINES.checking);
    const request = { provider };
    if (restart) {
      request.restart = true;
    }
    const result = await invoke("auth_login_start", { request });
    if (stopped || gen !== pollGen) {
      if (restart) {
        restartBusy = false;
      }
      return;
    }
    startingGen = null;
    if (restart) {
      restartBusy = false;
      setSlotBusy("secondary", false);
    }
    if (!result.ok) {
      handleStartError(result);
      return;
    }
    if (!startRunning(result)) {
      setStage("error", LOGIN_LINES.error);
      return;
    }
    accepted = true;
    setStage("waiting", LOGIN_LINES.waiting);
    schedulePoll(1000, gen);
  }

  const resumePolling = () => {
    if (token !== mainToken) {
      return;
    }
    stopped = false;
    pollGen += 1;
    const gen = pollGen;
    if (stageState === "checking" || stageState === "waiting") {
      schedulePoll(1000, gen);
    } else if (stageState === "offline") {
      schedulePoll(2000, gen);
    }
  };

  const onBack = async () => {
    const shouldResume = authStarted;
    stopPolling();
    await transitionFrom(body, "back", 2, { wizard_step: 2 });
    if (token === mainToken) {
      if (shouldResume) {
        resumePolling();
      } else {
        stopped = false;
      }
    }
  };

  setSlot("back", { label: "Назад", action: onBack });
  if (configured) {
    if (configuredNoBrowser) {
      setSlot("secondary", {
        label: "Настроить браузер",
        action: () => transitionFrom(body, "secondary", 4, { wizard_step: 4 }),
      });
    } else {
      setSlot("secondary", {
        label: "Открыть браузер ещё раз",
        action: () => {
          startAuth(true);
        },
      });
    }
    setCheckMode();
    setStage("success", LOGIN_LINES.success);
    setNextMode();
    return;
  }
  if (showMissingBrowser) {
    setPill(pill, "warn", "Нужен браузер");
    statusText.textContent = "Браузер не найден. Настройте браузер, чтобы войти в сервис.";
    announce(statusText.textContent);
    setSlot("secondary", null);
    setSlot("primary", {
      label: "Настроить браузер",
      action: () => transitionFrom(body, "primary", 4, { wizard_step: 4 }),
    });
    return;
  }
  setSlot("secondary", {
    label: "Открыть браузер ещё раз",
    action: () => {
      startAuth(true);
    },
  });
  setCheckMode();
  startAuth(false);
}

/* ---------- Step 4: browser ---------- */

function clearStoredDepsManual() {
  try {
    window.sessionStorage.removeItem(DEPS_MANUAL_STORAGE_KEY);
  } catch (error) {
    // Storage can be unavailable; the current render still works.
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

function renderStep4(token) {
  const frame = buildWizardFrame(4, "Браузер для входа");
  const pill = statusPill("checking", "Проверяем…");
  const statusText = h("p", { class: "status-row__text", text: "Проверяем браузер…" });
  const statusRow = h("div", { class: "status-row" }, [pill, statusText]);
  const warningRegion = h("div", { class: "warning-region" });
  const errorRegion = h("div", { class: "error-region" });
  const slot = h("div", { class: "progress-slot", dataset: { progressSlot: "true" } });
  const skipButton = h(
    "button",
    {
      class: "link-button",
      type: "button",
      "data-skip-browser": "true",
    },
    [h("span", { text: "Пропустить настройку браузера" })],
  );
  const skipRow = h("div", { class: "skip-row", hidden: true }, [skipButton]);
  step4SkipButton = skipButton;

  const depsList = h("ul", {});
  const depsState = h("p", { class: "deps-state", hidden: true });
  const depsWarningText = h("p", { text: "" });
  const depsManualCode = h("code", {});
  const depsManualStatus = h("span", { class: "copy-status", role: "status" });
  const depsManualCopy = h(
    "button",
    {
      class: "copy-button",
      type: "button",
      "aria-label": "Скопировать команду установки библиотек",
      title: "Скопировать команду установки библиотек",
    },
    [copyIcon(15)],
  );
  const depsManual = h("div", { class: "deps-manual", hidden: true }, [
    h("p", {
      text: "Автоматическая установка библиотек недоступна. Выполните команду в терминале и нажмите «Проверить снова»:",
    }),
    h("div", { class: "api-row" }, [depsManualCode, depsManualCopy]),
    depsManualStatus,
  ]);
  const depsDetails = h("details", { class: "deps-details" }, [
    h("summary", { text: "Каких библиотек не хватает" }),
    depsList,
  ]);
  const depsWarning = h("div", { class: "inline-warning", hidden: true }, [
    depsWarningText,
    depsManual,
    depsDetails,
    depsState,
  ]);
  warningRegion.append(depsWarning);

  let depsCopyTimer = null;
  depsManualCopy.addEventListener("click", async () => {
    const value = depsManualCode.textContent || "";
    if (!value) {
      return;
    }
    if (depsCopyTimer) {
      window.clearTimeout(depsCopyTimer);
      depsCopyTimer = null;
    }
    try {
      await copyText(value);
      depsManualStatus.textContent = "Скопировано";
      depsCopyTimer = window.setTimeout(() => {
        depsCopyTimer = null;
        if (depsManualStatus.textContent === "Скопировано") {
          depsManualStatus.textContent = "";
        }
      }, 2000);
    } catch (error) {
      depsManualStatus.textContent = "Не удалось скопировать. Выделите текст вручную.";
    }
  });

  frame.body.append(statusRow, warningRegion, errorRegion, slot, skipRow);
  setSheet([frame.frame]);
  focusHeading();

  const s4 = {
    status: "loading",
    browser: null,
    deps: null,
    download: "idle",
    downloadFailure: null,
    progress: null,
    fromDownload: false,
    depsInstall: "idle",
    depsErrorText: null,
    depsCheckError: null,
    depsManual: "",
  };

  let stopped = false;
  let downloadTimer = null;
  let depsTimer = null;
  let downloadToken = 0;
  let depsToken = 0;
  let downloadStarting = false;
  let cancelBusy = false;
  let depsStarting = false;
  let depsCancelBusy = false;
  let reloading = false;
  let attaching = false;
  let idlePolls = 0;
  let depsIdlePolls = 0;
  let lastDepsKey = "";
  let lastManualCommand = "";
  let lastStatusText = "";
  let slotKey = "";

  const alive = () => !stopped && token === mainToken;

  const rememberBrowser = (browser) => {
    s4.browser =
      browser.data && typeof browser.data === "object"
        ? browser.data
        : { available: false, channel: null, version: null };
    wizardInfo.browser_ready = s4.browser.available === true;
  };

  let skipBusy = false;
  skipButton.addEventListener("click", async () => {
    if (skipBusy || transitionLock) {
      return;
    }
    skipBusy = true;
    setTransitionLock(true);
    clearTransitionError(frame.body);
    skipButton.setAttribute("aria-disabled", "true");
    const result = await invoke("settings_set", { patch: { wizard_step: 5 } });
    setTransitionLock(false);
    skipBusy = false;
    if (!alive()) {
      return;
    }
    if (result.ok) {
      showStep(5);
      return;
    }
    skipButton.removeAttribute("aria-disabled");
    showTransitionError(
      frame.body,
      "Не удалось сохранить настройки. Проверьте приложение и повторите.",
    );
  });

  cleanupFns.push(() => {
    stopped = true;
    downloadToken += 1;
    depsToken += 1;
    if (step4SkipButton === skipButton) {
      step4SkipButton = null;
    }
    if (downloadTimer) {
      window.clearTimeout(downloadTimer);
      downloadTimer = null;
    }
    if (depsTimer) {
      window.clearTimeout(depsTimer);
      depsTimer = null;
    }
    if (depsCopyTimer) {
      window.clearTimeout(depsCopyTimer);
      depsCopyTimer = null;
    }
  });

  const setStatusText = (text, announceNow = true) => {
    if (statusText.textContent !== text) {
      statusText.textContent = text;
    }
    if (announceNow && text !== lastStatusText) {
      lastStatusText = text;
      announce(text);
    }
  };

  const clearDepsManual = () => {
    s4.depsManual = "";
    clearStoredDepsManual();
  };

  const rememberDepsManual = (value) => {
    const text = typeof value === "string" ? value.trim() : "";
    if (!text) {
      clearDepsManual();
      return;
    }
    s4.depsManual = text;
    storeDepsManual(text);
  };

  const restoreDepsManual = () => {
    const stored = readStoredDepsManual();
    if (stored !== null) {
      s4.depsManual = stored;
    }
  };

  const resetDepsState = () => {
    s4.deps = null;
    s4.depsCheckError = null;
    clearDepsManual();
  };

  const updateBrowserStatusUI = () => {
    if (s4.status === "loading") {
      setPill(pill, "checking", "Проверяем…");
      setStatusText("Проверяем браузер…");
      return;
    }
    if (s4.status === "error") {
      setPill(pill, "bad", "Ошибка");
      setStatusText("Не удалось проверить браузер.");
      return;
    }
    if (s4.status === "found") {
      const name = s4.browser && s4.browser.channel === "chrome" ? "Chrome" : "Chromium";
      setPill(pill, "ok", "Найден");
      setStatusText(
        `${name} найден. Шлюз будет входить в сервисы через него. Скачивать ничего не нужно.`,
      );
      return;
    }
    setPill(pill, "warn", "Не найден");
    setStatusText(
      "Нужен Chrome или Chromium. Можно скачать Chromium в кэш Playwright: системные пакеты и настройки ОС не изменятся.",
    );
  };

  const updateWarningUI = () => {
    const packages = s4.deps && Array.isArray(s4.deps.packages) ? s4.deps.packages : [];
    const manual = s4.depsManual || "";
    const showDeps = s4.status === "missing" && (packages.length > 0 || Boolean(manual));
    depsWarning.hidden = !showDeps;
    if (!showDeps) {
      depsState.hidden = true;
      depsState.textContent = "";
      depsManual.hidden = true;
      depsManualCode.textContent = "";
      depsManualStatus.textContent = "";
      depsDetails.hidden = true;
      depsList.replaceChildren();
      lastDepsKey = "";
      lastManualCommand = "";
      return;
    }
    if (manual !== lastManualCommand) {
      lastManualCommand = manual;
      depsManualStatus.textContent = "";
    }
    depsWarningText.textContent = manual
      ? "Chromium не запустится: в системе не хватает компонентов, а автоматическая установка библиотек недоступна."
      : "Chromium не запустится: в системе не хватает компонентов. Нажмите «Установить библиотеки». Система запросит пароль администратора в своём окне — в приложении он не вводится и не сохраняется.";
    depsManual.hidden = !manual;
    depsManualCode.textContent = manual;
    depsDetails.hidden = !packages.length;
    const key = packages.join("\n");
    if (key !== lastDepsKey) {
      lastDepsKey = key;
      depsList.replaceChildren(...packages.map((name) => h("li", { text: name })));
    }
    let text = "";
    if (s4.depsInstall === "installing") {
      text = "Ожидаем ввод пароля в системном окне…";
    } else if (s4.depsInstall === "cancelled") {
      text = "Установка отменена. Без библиотек Chromium не запустится.";
    }
    depsState.hidden = !text;
    if (depsState.textContent !== text) {
      depsState.textContent = text;
    }
  };

  const updateErrorRegion = () => {
    errorRegion.replaceChildren();
    if (s4.download === "busy") {
      errorRegion.append(
        h("div", { class: "inline-warning", role: "status" }, [
          h("p", { text: DOWNLOAD_BUSY_TEXT }),
        ]),
      );
      announce(DOWNLOAD_BUSY_TEXT);
      return;
    }
    if (s4.download === "failed") {
      const text = s4.downloadFailure || "Проверьте интернет и попробуйте снова.";
      errorRegion.append(
        h("div", { class: "inline-error", role: "alert" }, [
          h("strong", { text: "Не удалось скачать Chromium" }),
          h("p", { text }),
        ]),
      );
      announce(`Не удалось скачать Chromium. ${text}`);
      return;
    }
    if (s4.status === "error") {
      errorRegion.append(
        h("div", { class: "inline-error", role: "alert" }, [
          h("p", { text: "Проверьте приложение и повторите." }),
        ]),
      );
      return;
    }
    if (s4.depsInstall === "failed" && s4.depsErrorText) {
      errorRegion.append(
        h("div", { class: "inline-error", role: "alert" }, [
          h("p", { text: s4.depsErrorText }),
        ]),
      );
      return;
    }
    if (s4.depsCheckError) {
      errorRegion.append(
        h("div", { class: "inline-error", role: "alert" }, [
          h("p", { text: s4.depsCheckError }),
        ]),
      );
    }
  };

  const updateProgressSlot = () => {
    let key = "";
    let nodes = [];
    let liveText = "";
    if (s4.download === "starting" || s4.download === "downloading") {
      const sameKind = s4.progress && s4.progress.kind === "browser";
      const state = sameKind ? s4.progress.state : null;
      const total =
        sameKind && typeof s4.progress.total_bytes === "number" ? s4.progress.total_bytes : null;
      const done =
        sameKind && typeof s4.progress.downloaded_bytes === "number"
          ? s4.progress.downloaded_bytes
          : null;
      if (state === "downloading" && total !== null && total > 0 && done !== null) {
        const clamped = Math.max(0, Math.min(done, total));
        const percent = Math.round((clamped / total) * 1000) / 10;
        const totalText = formatBytes(total);
        const doneText = formatBytes(clamped);
        if (totalText && doneText) {
          key = `bar:${clamped}:${total}`;
          const fill = h("span", { class: "progress__fill" });
          fill.style.width = `${percent}%`;
          liveText = `Скачано ${doneText} из ${totalText}`;
          nodes = [
            h(
              "div",
              {
                class: "progress",
                role: "progressbar",
                "aria-label": "Загрузка Chromium",
                "aria-valuemin": "0",
                "aria-valuemax": String(total),
                "aria-valuenow": String(clamped),
              },
              [fill],
            ),
            h("p", { class: "progress-line" }, [
              h("span", { class: "progress-line__text", text: liveText }),
            ]),
          ];
        }
      }
      if (!nodes.length) {
        key = "indeterminate";
        liveText = "Скачиваем Chromium…";
        nodes = [
          h(
            "div",
            { class: "progress-line", role: "progressbar", "aria-label": "Загрузка Chromium" },
            [
              h("span", { class: "spinner", "aria-hidden": "true" }),
              h("span", { class: "progress-line__text", text: liveText }),
            ],
          ),
        ];
      }
    } else if (s4.download === "cancelled") {
      key = "cancelled";
      liveText = "Загрузка отменена. Можно скачать заново.";
      nodes = [
        h("p", { class: "progress-line" }, [
          h("span", { class: "progress-line__text", text: liveText }),
        ]),
      ];
    } else if (s4.fromDownload && s4.status === "found") {
      key = "done";
      liveText = "Chromium сохранён в кэше Playwright.";
      nodes = [
        h("p", { class: "progress-line" }, [
          h("span", { class: "progress-line__text", text: liveText }),
        ]),
      ];
    }
    if (key === slotKey) {
      return;
    }
    slotKey = key;
    slot.replaceChildren(...nodes);
    if (liveText) {
      announceThrottled(liveText);
    }
  };

  const depsCheckReturnedEmpty = (result) => {
    const data =
      result && result.ok && result.data && typeof result.data === "object" ? result.data : null;
    return Boolean(
      data &&
      data.supported === true &&
      Array.isArray(data.packages) &&
      !data.packages.some((item) => typeof item === "string" && item.trim()),
    );
  };

  const applyDepsResult = (result) => {
    const data =
      result && result.ok && result.data && typeof result.data === "object" ? result.data : null;
    if (data && data.supported === true && Array.isArray(data.packages)) {
      const packages = data.packages
        .filter((item) => typeof item === "string" && item.trim())
        .map((item) => item.trim());
      s4.deps = packages.length
        ? {
            supported: true,
            packages,
            manual_command: typeof data.manual_command === "string" ? data.manual_command.trim() : "",
          }
        : null;
      if (!packages.length) {
        clearDepsManual();
      }
      s4.depsCheckError = null;
      return true;
    }
    if (data && data.supported === false) {
      const manual = typeof data.manual_command === "string" ? data.manual_command.trim() : "";
      s4.deps = null;
      if (manual) {
        rememberDepsManual(manual);
      } else {
        clearDepsManual();
      }
      s4.depsCheckError = null;
      return true;
    }
    s4.deps = null;
    clearDepsManual();
    s4.depsCheckError = DEPS_CHECK_ERROR_TEXT;
    announce(DEPS_CHECK_ERROR_TEXT);
    return false;
  };

  const scheduleDownloadPoll = (delay, gen) => {
    if (!alive() || gen !== downloadToken) {
      return;
    }
    if (downloadTimer) {
      window.clearTimeout(downloadTimer);
    }
    downloadTimer = window.setTimeout(() => {
      downloadTimer = null;
      if (alive() && gen === downloadToken) {
        pollDownload(gen);
      }
    }, delay);
  };

  const scheduleDepsPoll = (delay, gen) => {
    if (!alive() || gen !== depsToken) {
      return;
    }
    if (depsTimer) {
      window.clearTimeout(depsTimer);
    }
    depsTimer = window.setTimeout(() => {
      depsTimer = null;
      if (alive() && gen === depsToken) {
        pollDeps(gen);
      }
    }, delay);
  };

  const failDownload = (result, gen) => {
    if (gen !== undefined) {
      downloadToken += 1;
    }
    s4.download = "failed";
    s4.downloadFailure = result
      ? downloadFailureText(result)
      : "Проверьте интернет и попробуйте снова.";
    s4.progress = null;
    updateErrorRegion();
    updateProgressSlot();
    updateFooter4();
  };

  const finishDownloadSuccess = async () => {
    downloadToken += 1;
    s4.download = "done";
    s4.progress = null;
    s4.fromDownload = true;
    s4.status = "loading";
    s4.depsCheckError = null;
    updateAll();
    const browser = await invoke("browser_status", {});
    if (!alive()) {
      return;
    }
    if (!browser.ok) {
      s4.browser = null;
      s4.status = "error";
      s4.download = "done";
      s4.downloadFailure = null;
      s4.fromDownload = false;
      resetDepsState();
      updateAll();
      return;
    }
    rememberBrowser(browser);
    if (s4.browser.available === true) {
      s4.status = "found";
      resetDepsState();
      updateAll();
      announce("Chromium сохранён в кэше Playwright.");
      return;
    }
    s4.status = "missing";
    s4.download = "failed";
    s4.downloadFailure = "Проверьте интернет и попробуйте снова.";
    s4.fromDownload = false;
    restoreDepsManual();
    const deps = await invoke("browser_deps_check", {});
    if (!alive()) {
      return;
    }
    applyDepsResult(deps);
    updateAll();
  };

  const pollDownload = async (gen) => {
    if (!alive() || gen !== downloadToken) {
      return;
    }
    const [progress, job] = await Promise.all([
      invoke("download_progress", {}),
      invoke("job_state", { job: "browser_download" }),
    ]);
    if (!alive() || gen !== downloadToken) {
      return;
    }
    if (progress.ok && progress.data && progress.data.kind === "browser") {
      s4.progress = progress.data;
      updateProgressSlot();
    }
    if (!job.ok) {
      failDownload(job, gen);
      return;
    }
    const jobData = job.data || {};
    if (jobData.running === true) {
      idlePolls = 0;
      scheduleDownloadPoll(500, gen);
      return;
    }
    if (jobData.result && typeof jobData.result === "object") {
      if (jobData.result.ok === true) {
        await finishDownloadSuccess();
        return;
      }
      const code = errCode(jobData.result);
      if (code === "download_cancelled" || code === "browser_download_cancelled") {
        downloadToken += 1;
        s4.download = "cancelled";
        s4.progress = null;
        s4.downloadFailure = null;
        updateErrorRegion();
        updateProgressSlot();
        updateFooter4();
        announce("Загрузка отменена. Можно скачать заново.");
        return;
      }
      failDownload(jobData.result, gen);
      return;
    }
    idlePolls += 1;
    if (idlePolls >= 4) {
      failDownload(null, gen);
      return;
    }
    scheduleDownloadPoll(500, gen);
  };

  const failDeps = (text) => {
    depsToken += 1;
    s4.depsInstall = "failed";
    s4.depsErrorText = text;
    updateAll();
    announce(text);
  };

  const pollDeps = async (gen) => {
    if (!alive() || gen !== depsToken) {
      return;
    }
    const job = await invoke("job_state", { job: "browser_deps" });
    if (!alive() || gen !== depsToken) {
      return;
    }
    if (!job.ok) {
      depsIdlePolls += 1;
      if (depsIdlePolls >= 3) {
        failDeps("Не удалось установить библиотеки. Проверьте приложение и повторите.");
      } else {
        scheduleDepsPoll(1000, gen);
      }
      return;
    }
    const jobData = job.data || {};
    if (jobData.running === true) {
      depsIdlePolls = 0;
      scheduleDepsPoll(1000, gen);
      return;
    }
    if (jobData.result && typeof jobData.result === "object") {
      if (jobData.result.ok === true) {
        const resultData =
          jobData.result.data && typeof jobData.result.data === "object"
            ? jobData.result.data
            : {};
        const manual =
          resultData.supported === false && typeof resultData.manual_command === "string"
            ? resultData.manual_command.trim()
            : "";
        depsToken += 1;
        s4.depsInstall = "idle";
        s4.depsErrorText = null;
        s4.depsCheckError = null;
        const browser = await invoke("browser_status", {});
        if (!alive()) {
          return;
        }
        if (!browser.ok) {
          s4.browser = null;
          s4.status = "error";
          resetDepsState();
          updateAll();
          return;
        }
        rememberBrowser(browser);
        if (s4.browser.available === true) {
          s4.status = "found";
          resetDepsState();
          updateAll();
          return;
        }
        s4.status = "missing";
        restoreDepsManual();
        const deps = await invoke("browser_deps_check", {});
        if (!alive()) {
          return;
        }
        applyDepsResult(deps);
        if (manual && !s4.depsCheckError && !depsCheckReturnedEmpty(deps)) {
          rememberDepsManual(manual);
        }
        updateAll();
        if (!s4.depsCheckError) {
          if (s4.depsManual) {
            announce(
              "Автоматическая установка библиотек недоступна. Установите их вручную и нажмите «Проверить снова».",
            );
          } else {
            announce("Установка библиотек завершена.");
          }
        }
        return;
      }
      const code = errCode(jobData.result);
      if (code === "browser_deps_cancelled") {
        depsToken += 1;
        s4.depsInstall = "cancelled";
        s4.depsErrorText = null;
        updateAll();
        announce("Установка отменена. Без библиотек Chromium не запустится.");
        return;
      }
      failDeps("Не удалось установить библиотеки. Проверьте приложение и повторите.");
      return;
    }
    depsIdlePolls += 1;
    if (depsIdlePolls >= 4) {
      failDeps("Не удалось установить библиотеки. Проверьте приложение и повторите.");
      return;
    }
    scheduleDepsPoll(1000, gen);
  };

  const startDownload = async () => {
    if (
      transitionLock ||
      downloadStarting ||
      s4.download === "starting" ||
      s4.download === "downloading"
    ) {
      return;
    }
    clearTransitionError(frame.body);
    downloadStarting = true;
    s4.download = "starting";
    s4.downloadFailure = null;
    s4.depsCheckError = null;
    s4.progress = null;
    s4.fromDownload = false;
    idlePolls = 0;
    downloadToken += 1;
    const gen = downloadToken;
    updateErrorRegion();
    updateProgressSlot();
    updateFooter4();
    const result = await invoke("browser_download_start", {});
    if (!alive()) {
      return;
    }
    downloadStarting = false;
    if (!result.ok) {
      if (errCode(result) === "download_busy") {
        downloadToken += 1;
        s4.download = "busy";
        s4.downloadFailure = null;
        s4.progress = null;
        updateErrorRegion();
        updateProgressSlot();
        updateFooter4();
        return;
      }
      failDownload(result, gen);
      return;
    }
    if (!result.data || result.data.running !== true) {
      failDownload(result, gen);
      return;
    }
    s4.download = "downloading";
    updateProgressSlot();
    scheduleDownloadPoll(300, gen);
  };

  const cancelDownload = async () => {
    if (cancelBusy) {
      return;
    }
    cancelBusy = true;
    setSlotBusy("secondary", true);
    await invoke("download_cancel", {});
    if (!alive()) {
      return;
    }
    cancelBusy = false;
    setSlotBusy("secondary", false);
    if (s4.download === "starting" || s4.download === "downloading") {
      scheduleDownloadPoll(150, downloadToken);
    }
  };

  const startDepsInstall = async () => {
    if (transitionLock || depsStarting) {
      return;
    }
    clearTransitionError(frame.body);
    depsStarting = true;
    s4.depsInstall = "installing";
    s4.depsErrorText = null;
    s4.depsCheckError = null;
    depsIdlePolls = 0;
    depsToken += 1;
    const gen = depsToken;
    updateAll();
    announce("Ожидаем ввод пароля в системном окне…");
    const result = await invoke("browser_deps_install_start", {});
    if (!alive()) {
      return;
    }
    depsStarting = false;
    if (!result.ok || !result.data || result.data.running !== true) {
      failDeps("Не удалось установить библиотеки. Проверьте приложение и повторите.");
      return;
    }
    scheduleDepsPoll(500, gen);
  };

  const cancelDeps = async () => {
    if (depsCancelBusy) {
      return;
    }
    depsCancelBusy = true;
    setSlotBusy("secondary", true);
    await invoke("browser_deps_cancel", {});
    if (!alive()) {
      return;
    }
    depsCancelBusy = false;
    setSlotBusy("secondary", false);
    if (s4.depsInstall === "installing") {
      scheduleDepsPoll(100, depsToken);
    }
  };

  const loadBrowserState = async (tokenArg) => {
    s4.status = "loading";
    s4.browser = null;
    s4.deps = null;
    s4.depsCheckError = null;
    s4.download = "idle";
    s4.downloadFailure = null;
    s4.progress = null;
    s4.fromDownload = false;
    s4.depsInstall = "idle";
    s4.depsErrorText = null;
    downloadToken += 1;
    depsToken += 1;
    if (downloadTimer) {
      window.clearTimeout(downloadTimer);
      downloadTimer = null;
    }
    if (depsTimer) {
      window.clearTimeout(depsTimer);
      depsTimer = null;
    }
    updateAll();
    const browser = await invoke("browser_status", {});
    if (!alive() || tokenArg !== mainToken) {
      return;
    }
    clearTransitionError(frame.body);
    if (!browser.ok) {
      s4.browser = null;
      s4.status = "error";
      resetDepsState();
      updateAll();
      return;
    }
    rememberBrowser(browser);
    if (s4.browser.available === true) {
      s4.status = "found";
      resetDepsState();
      updateAll();
      return;
    }
    s4.status = "missing";
    restoreDepsManual();
    const deps = await invoke("browser_deps_check", {});
    if (!alive() || tokenArg !== mainToken) {
      return;
    }
    applyDepsResult(deps);
    updateAll();
  };

  const attachRunningJobs = async () => {
    const [download, deps] = await Promise.all([
      invoke("job_state", { job: "browser_download" }),
      invoke("job_state", { job: "browser_deps" }),
    ]);
    if (!alive()) {
      return;
    }
    if (download.ok && download.data && download.data.running === true && s4.download !== "downloading") {
      s4.download = "downloading";
      s4.downloadFailure = null;
      idlePolls = 0;
      downloadToken += 1;
      const gen = downloadToken;
      updateAll();
      scheduleDownloadPoll(200, gen);
    }
    if (
      deps.ok &&
      deps.data &&
      deps.data.running === true &&
      s4.depsInstall !== "installing" &&
      s4.status !== "found"
    ) {
      s4.depsInstall = "installing";
      s4.depsErrorText = null;
      s4.depsCheckError = null;
      depsIdlePolls = 0;
      depsToken += 1;
      const gen = depsToken;
      updateAll();
      announce("Ожидаем ввод пароля в системном окне…");
      scheduleDepsPoll(500, gen);
    }
  };

  const reloadBrowserAndAttach = async () => {
    attaching = true;
    try {
      await loadBrowserState(token);
      if (alive()) {
        await attachRunningJobs();
      }
    } finally {
      attaching = false;
      if (alive()) {
        updateAll();
      }
    }
  };

  const onReload = async () => {
    if (transitionLock || reloading) {
      return;
    }
    if (
      s4.download === "starting" ||
      s4.download === "downloading" ||
      s4.depsInstall === "installing"
    ) {
      return;
    }
    reloading = true;
    await reloadBrowserAndAttach();
    reloading = false;
  };

  const onStartDownload = () => {
    startDownload();
  };
  const onStartDeps = () => {
    startDepsInstall();
  };

  const updateSkipUI = () => {
    const busy =
      attaching ||
      s4.download === "starting" ||
      s4.download === "downloading" ||
      s4.download === "busy" ||
      s4.depsInstall === "installing";
    skipRow.hidden = !(s4.status === "missing" && !busy);
  };

  const updateFooter4 = () => {
    updateSkipUI();
    if (attaching) {
      setSlot("back", { label: "Назад", disabled: true });
      setSlot("primary", { label: "Проверяем браузер…", busy: true });
      setSlot("secondary", null);
      return;
    }
    setSlot("back", {
      label: "Назад",
      action: () => transitionFrom(frame.body, "back", 3, { wizard_step: 3 }),
    });
    if (s4.download === "starting" || s4.download === "downloading") {
      setSlot("primary", { label: "Скачиваем…", busy: true });
      setSlot("secondary", { label: "Отменить загрузку", action: cancelDownload });
      return;
    }
    if (s4.depsInstall === "installing") {
      setSlot("primary", { label: "Устанавливаем…", busy: true });
      setSlot("secondary", { label: "Отменить установку", action: cancelDeps });
      return;
    }
    if (s4.status === "loading") {
      setSlot("primary", { label: "Дальше", disabled: true });
      setSlot("secondary", null);
      return;
    }
    if (s4.status === "error") {
      setSlot("primary", { label: "Проверить снова", action: onReload });
      setSlot("secondary", null);
      return;
    }
    if (s4.status === "found") {
      setSlot("primary", {
        label: "Дальше",
        action: () => transitionFrom(frame.body, "primary", 5, { wizard_step: 5 }),
      });
      setSlot("secondary", { label: "Проверить снова", action: onReload });
      return;
    }
    const packages = s4.deps && Array.isArray(s4.deps.packages) ? s4.deps.packages : [];
    const depsMissing = Boolean(
      s4.deps && s4.deps.supported === true && packages.length && !s4.depsManual,
    );
    if (depsMissing) {
      setSlot("primary", { label: "Установить библиотеки", action: onStartDeps });
      setSlot("secondary", { label: "Проверить снова", action: onReload });
      return;
    }
    setSlot("primary", {
      label: s4.download === "failed" ? "Повторить" : "Скачать Chromium",
      action: onStartDownload,
    });
    setSlot("secondary", { label: "Проверить снова", action: onReload });
  };

  const updateAll = () => {
    updateBrowserStatusUI();
    updateWarningUI();
    updateErrorRegion();
    updateProgressSlot();
    updateFooter4();
  };

  (async () => {
    await reloadBrowserAndAttach();
  })();
}

/* ---------- Step 5: gateway check ---------- */

function renderStep5(token) {
  const provider = resolveProvider();
  const frame = buildWizardFrame(5, "Проверяем шлюз…");
  const titleEl = frame.heading;
  const successText = h("p", {
    hidden: true,
    text: "Шлюз запущен и отвечает. Ключ уже передан в программы автоматически — копировать его не нужно.",
  });
  const rows = [
    { tag: h("span", { class: "tag", text: "Проверяем…" }), label: `Вход в ${providerLabel(provider)}` },
    { tag: h("span", { class: "tag", text: "Проверяем…" }), label: "Браузер" },
    { tag: h("span", { class: "tag", text: "Проверяем…" }), label: "Шлюз отвечает" },
  ];
  const list = h(
    "ul",
    { class: "check-list" },
    rows.map((row) =>
      h("li", { class: "check-row" }, [
        h("span", { class: "check-row__label", text: row.label }),
        row.tag,
      ]),
    ),
  );
  const apiCode = h("code", { dataset: { apiUrl: "true" } });
  const copyStatus = h("span", {
    class: "inline-status copy-status",
    role: "status",
    dataset: { copyStatus: "true" },
  });
  const copyButton = h(
    "button",
    {
      class: "copy-button",
      type: "button",
      "aria-label": "Скопировать адрес API",
      title: "Скопировать адрес API",
    },
    [copyIcon(15)],
  );
  const apiBlock = h("div", { class: "api-block", hidden: true }, [
    h("span", { class: "api-block__label", text: "Адрес API" }),
    h("div", { class: "api-row" }, [apiCode, copyButton]),
    copyStatus,
  ]);
  const warningRegion = h("div", { class: "warning-region" });
  const errorRegion = h("div", { class: "error-region" });
  frame.body.append(successText, list, apiBlock, warningRegion, errorRegion);
  setSheet([frame.frame]);
  focusHeading();

  const setCheckTag = (tag, kind) => {
    tag.className = "tag" + (kind === "ok" ? " tag--ok" : kind === "bad" ? " tag--bad" : "");
    tag.textContent = kind === "ok" ? "Готово" : kind === "bad" ? "Ошибка" : "Проверяем…";
  };

  let checkGen = 0;
  let checking = false;
  let continuing = false;
  let opening = false;
  let copyTimer = null;

  const alive = () => token === mainToken;

  cleanupFns.push(() => {
    checkGen += 1;
    if (copyTimer) {
      window.clearTimeout(copyTimer);
      copyTimer = null;
    }
  });

  const setCopyStatus = (message) => {
    if (copyTimer) {
      window.clearTimeout(copyTimer);
      copyTimer = null;
    }
    copyStatus.textContent = message;
    if (message === "Скопировано") {
      copyTimer = window.setTimeout(() => {
        if (copyStatus.textContent === message) {
          copyStatus.textContent = "";
        }
      }, 2000);
    }
  };

  copyButton.addEventListener("click", async () => {
    const value = apiCode.textContent || "";
    if (!value) {
      return;
    }
    try {
      await copyText(value);
      setCopyStatus("Скопировано");
    } catch (error) {
      setCopyStatus("Не удалось скопировать. Выделите текст вручную.");
    }
  });

  const showStep5Error = (message) => {
    errorRegion.replaceChildren(
      h("div", { class: "inline-error", role: "alert" }, [h("p", { text: message })]),
    );
    announce(message);
  };

  const evalGateway = (status) => {
    if (status && status.ok && status.data && status.data.gateway) {
      const gateway = status.data.gateway;
      const apiUrl = normalizeApiUrl(gateway.url);
      if (gateway.up === true && apiUrl) {
        return { ok: true, gateway, apiUrl };
      }
      return { ok: false, gateway, error: null };
    }
    return { ok: false, gateway: null, error: status && status.ok === false ? status : null };
  };

  const openScreen = async (screen, slotName) => {
    if (opening) {
      return;
    }
    opening = true;
    setSlotBusy(slotName, true);
    const result = await invoke("open_ui", { request: { screen } });
    if (!alive()) {
      return;
    }
    if (!result.ok) {
      opening = false;
      setSlotBusy(slotName, false);
      const code = errCode(result);
      showStep5Error(
        code === "gateway_unavailable"
          ? "Шлюз недоступен. Попробуйте ещё раз."
          : "Не удалось открыть экран. Попробуйте ещё раз.",
      );
      return;
    }
    showLoading("Открываем…");
  };

  const renderCompleted = (gateway, { savedOk, browserSkipped = false }) => {
    titleEl.textContent = "Готово! Шлюз работает";
    successText.hidden = false;
    const apiUrl = normalizeApiUrl(gateway.url);
    apiCode.textContent = apiUrl || "";
    apiBlock.hidden = false;
    errorRegion.replaceChildren();
    warningRegion.replaceChildren();
    if (browserSkipped) {
      warningRegion.append(
        h(
          "div",
          { class: "inline-warning", role: "status", "data-browser-skipped": "true" },
          [
            h("p", {
              text: "Мастер завершён без браузера. Qwen и вход в сервисы не будут работать, пока не установите Chrome или Chromium.",
            }),
          ],
        ),
      );
    }
    if (!savedOk) {
      warningRegion.append(
        h("div", { class: "inline-warning", role: "status" }, [
          h("p", { text: "Не удалось сохранить настройки. При следующем запуске мастер откроется снова." }),
        ]),
      );
    }
    setSlot("back", null);
    setSlot("secondary", {
      label: "Настроить OpenCode",
      action: () => openScreen("opencode", "secondary"),
    });
    setSlot("primary", {
      label: "Открыть чат",
      action: () => openScreen("chat", "primary"),
    });
    announce("Готово! Шлюз работает");
  };

  const showSuccess = async (gateway, gen) => {
    const genAlive = () => alive() && gen === checkGen;
    titleEl.textContent = "Готово! Шлюз работает";
    successText.hidden = false;
    const apiUrl = normalizeApiUrl(gateway.url);
    apiCode.textContent = apiUrl || "";
    apiBlock.hidden = false;
    errorRegion.replaceChildren();
    const saved = await invoke("settings_set", { patch: { wizard_completed: true } });
    if (!genAlive()) {
      return;
    }
    renderCompleted(gateway, { savedOk: saved.ok, browserSkipped: false });
  };

  const continueWithoutBrowser = async (gateway, gen) => {
    if (continuing || transitionLock) {
      return;
    }
    continuing = true;
    setTransitionLock(true);
    setSlotBusy("primary", true);
    const saved = await invoke("settings_set", { patch: { wizard_completed: true } });
    setTransitionLock(false);
    continuing = false;
    if (!alive() || gen !== checkGen) {
      return;
    }
    if (!saved.ok) {
      setSlotBusy("primary", false);
      showStep5Error("Не удалось сохранить настройки. Проверьте приложение и повторите.");
      return;
    }
    renderCompleted(gateway, { savedOk: true, browserSkipped: true });
  };

  const showIncomplete = (serviceOk, browserOk, gateway, gen) => {
    titleEl.textContent = "Проверка не завершена";
    successText.hidden = true;
    apiBlock.hidden = true;
    let text;
    if (!serviceOk && !browserOk) {
      text = `Вход в ${providerLabel(provider)} не выполнен и браузер не готов. Вернитесь к шагам 3 и 4 и завершите настройку.`;
    } else if (!serviceOk) {
      text = `Вход в ${providerLabel(provider)} не выполнен. Вернитесь к шагу 3 и войдите в сервис.`;
    } else {
      text = "Браузер не готов. Qwen и вход в сервисы требуют Chrome или Chromium. Вернитесь к шагу 4 или продолжите без браузера.";
    }
    errorRegion.replaceChildren(
      h("div", { class: "inline-error", role: "alert" }, [h("p", { text })]),
    );
    setSlot("back", null);
    setSlot("secondary", {
      label: "Назад",
      action: () => backToStep4(),
    });
    if (serviceOk && !browserOk) {
      setSlot("primary", {
        label: "Продолжить без браузера",
        action: () => continueWithoutBrowser(gateway, gen),
      });
    } else {
      setSlot("primary", {
        label: "Проверить снова",
        action: () => runCheck(),
      });
    }
    announce(text);
  };

  const showFailure = (errorResult, gateway) => {
    titleEl.textContent = "Шлюз не отвечает";
    successText.hidden = true;
    apiBlock.hidden = true;
    const text = step5ErrorText(errorResult, gateway);
    errorRegion.replaceChildren(
      h("div", { class: "inline-error", role: "alert" }, [h("p", { text })]),
    );
    setSlot("back", null);
    setSlot("secondary", {
      label: "Назад",
      action: () => backToStep4(),
    });
    setSlot("primary", {
      label: "Проверить снова",
      action: () => runCheck(),
    });
    announce(text);
  };

  const backToStep4 = async () => {
    if (transitionLock) {
      return;
    }
    setTransitionLock(true);
    setSlotBusy("secondary", true);
    const result = await invoke("settings_set", { patch: { wizard_step: 4 } });
    setTransitionLock(false);
    if (!alive()) {
      return;
    }
    if (result.ok) {
      showStep(4);
      return;
    }
    setSlotBusy("secondary", false);
    showStep5Error("Не удалось сохранить настройки. Проверьте приложение и повторите.");
  };

  const runCheck = async () => {
    if (checking || transitionLock) {
      return;
    }
    checking = true;
    continuing = false;
    checkGen += 1;
    const gen = checkGen;
    const genAlive = () => alive() && gen === checkGen;
    titleEl.textContent = "Проверяем шлюз…";
    successText.hidden = true;
    apiBlock.hidden = true;
    copyStatus.textContent = "";
    errorRegion.replaceChildren();
    warningRegion.replaceChildren();
    for (const row of rows) {
      setCheckTag(row.tag, "checking");
    }
    setSlot("back", null);
    setSlot("secondary", null);
    setSlot("primary", { label: "Проверяем…", busy: true });
    announce("Проверяем шлюз…");

    const servicePromise = (async () => {
      const wizard = await invoke("wizard_state", {});
      if (!genAlive()) {
        return false;
      }
      const ok =
        wizard.ok &&
        wizard.data &&
        Array.isArray(wizard.data.auth_configured) &&
        wizard.data.auth_configured.includes(provider);
      setCheckTag(rows[0].tag, ok ? "ok" : "bad");
      return ok;
    })();

    const browserPromise = (async () => {
      const browser = await invoke("browser_status", {});
      if (!genAlive()) {
        return false;
      }
      const ok = browser.ok && browser.data && browser.data.available === true;
      setCheckTag(rows[1].tag, ok ? "ok" : "bad");
      return ok;
    })();

    const gatewayPromise = (async () => {
      const start = await invoke("gateway_start", {});
      if (!genAlive()) {
        return { ok: false, stale: true };
      }
      if (!start.ok) {
        const status = await invoke("gateway_status", {});
        if (!genAlive()) {
          return { ok: false, stale: true };
        }
        if (status.ok && status.data && status.data.gateway && status.data.gateway.up === true) {
          return evalGateway(status);
        }
        return {
          ok: false,
          error: start,
          gateway: status.ok && status.data ? status.data.gateway : null,
        };
      }
      const status = await invoke("gateway_status", {});
      if (!genAlive()) {
        return { ok: false, stale: true };
      }
      return evalGateway(status);
    })();

    const [serviceOk, browserOk, gatewayResult] = await Promise.all([
      servicePromise,
      browserPromise,
      gatewayPromise,
    ]);
    if (!genAlive()) {
      return;
    }
    checking = false;
    if (gatewayResult.stale) {
      return;
    }
    if (!gatewayResult.ok) {
      setCheckTag(rows[2].tag, "bad");
      showFailure(gatewayResult.error, gatewayResult.gateway);
      return;
    }
    setCheckTag(rows[2].tag, "ok");
    if (serviceOk && browserOk) {
      await showSuccess(gatewayResult.gateway, gen);
    } else {
      showIncomplete(serviceOk, browserOk, gatewayResult.gateway, gen);
    }
  };

  runCheck();
}

/* ---------- Boot ---------- */

// A confirmed native stop returns to a trusted, explicitly stopped screen.
// Opening this screen must not automatically resume login or the wizard.
if (window.location.hash === "#gateway-stopped") {
  renderStoppedScreen({ up: false });
} else {
  runStartup();
}
