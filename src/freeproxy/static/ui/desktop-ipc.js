export function isDesktopRuntime() {
  return document.documentElement.dataset.runtime === "desktop";
}

export class DesktopError extends Error {
  constructor(code, message, details) {
    super(message || code || "desktop_error");
    this.name = "DesktopError";
    this.code = code || "internal_error";
    this.details = details && typeof details === "object" ? details : {};
  }
}

export const DESKTOP_ERROR_COPY = Object.freeze({
  init_failed: "Не удалось подготовить настройки. Проверьте папку данных и повторите.",
  desktop_loopback_required: "Проверьте .env в папке данных: приложению нужен локальный адрес FP_HOST=127.0.0.1.",
  backend_timeout: "Шлюз не ответил вовремя. Попробуйте ещё раз.",
});

function rawMessage(raw) {
  if (!raw) {
    return "";
  }
  if (typeof raw === "string") {
    return raw;
  }
  if (typeof raw.message === "string") {
    return raw.message;
  }
  return "";
}

export function asDesktopError(error) {
  if (error instanceof DesktopError) {
    return error;
  }
  return new DesktopError("backend_unavailable", rawMessage(error), {});
}

export function invoke(command, args) {
  const bridge = window.freeProxy;
  if (bridge && typeof bridge.invoke === "function") {
    return bridge.invoke(command, args);
  }
  const tauri = window.__TAURI__;
  if (tauri && tauri.core && typeof tauri.core.invoke === "function") {
    return args === undefined ? tauri.core.invoke(command) : tauri.core.invoke(command, args);
  }
  return Promise.reject(new Error("desktop bridge unavailable"));
}

export async function call(command, args) {
  let raw;
  try {
    raw = await invoke(command, args);
  } catch (error) {
    throw new DesktopError("backend_unavailable", rawMessage(error), {});
  }
  if (raw && typeof raw === "object" && raw.ok === false) {
    const detail = raw.error && typeof raw.error === "object" ? raw.error : {};
    throw new DesktopError(
      String(detail.code || "internal_error"),
      rawMessage(detail),
      detail.details,
    );
  }
  if (raw && typeof raw === "object" && raw.ok === true) {
    return raw.data;
  }
  if (raw && typeof raw === "object" && Object.prototype.hasOwnProperty.call(raw, "data")) {
    return raw.data;
  }
  return raw;
}

export function fireAndForget(command, args) {
  try {
    const result = invoke(command, args);
    if (result && typeof result.catch === "function") {
      result.catch(() => {});
    }
  } catch (error) {
    // The window can be replaced before the reply arrives.
  }
}

export function formatBytes(value) {
  const bytes = Number(value);
  if (!Number.isFinite(bytes) || bytes < 0) {
    return "";
  }
  if (bytes < 1024) {
    return `${Math.round(bytes)} Б`;
  }
  const units = ["КБ", "МБ", "ГБ"];
  let size = bytes;
  let unit = "Б";
  for (const next of units) {
    if (size < 1024) {
      break;
    }
    size /= 1024;
    unit = next;
  }
  const digits = size >= 100 ? 0 : 1;
  const formatted = new Intl.NumberFormat("ru-RU", {
    maximumFractionDigits: digits,
    minimumFractionDigits: 0,
  }).format(size);
  return `${formatted} ${unit}`;
}

export function delay(ms) {
  return new Promise((resolve) => {
    window.setTimeout(resolve, ms);
  });
}

export function formatVersion(version) {
  if (version === null || version === undefined || String(version).trim() === "") {
    return "Версия не определилась";
  }
  return `Версия ${String(version).trim()}`;
}
