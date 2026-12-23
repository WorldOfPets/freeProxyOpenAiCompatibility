import { clearChatStorage } from "./storage.js";

let sessionRedirecting = false;

function handleSessionExpired() {
  clearChatStorage();
  try {
    window.dispatchEvent(new Event("fp-session-expired"));
  } catch (error) {
    // Event dispatch must not block the redirect.
  }
  if (sessionRedirecting) {
    return;
  }
  if (window.location && window.location.pathname === "/ui/login") {
    return;
  }
  sessionRedirecting = true;
  try {
    window.location.assign("/ui/login");
  } catch (error) {
    sessionRedirecting = false;
  }
}

export class ApiError extends Error {
  constructor(message, options = {}) {
    super(message);
    this.name = "ApiError";
    this.status = options.status || 0;
    this.code = options.code || "";
    this.kind = options.kind || "http";
  }
}

export function csrfToken() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? String(meta.getAttribute("content") || "") : "";
}

const NETWORK_MESSAGE = "Нет связи со шлюзом. Проверьте, что он запущен.";
const GENERIC_MESSAGE =
  "Не удалось выполнить действие. Проверьте соединение со шлюзом и повторите.";
const SESSION_MESSAGE = "Сессия истекла. Обновите страницу.";
const CSRF_MESSAGE = "Сессия устарела. Обновите страницу и повторите действие.";
const PAUSED_MESSAGE = "Шлюз на паузе. Нажмите Продолжить в боковой панели.";
const LONG_MESSAGE =
  "Сообщение или история слишком длинные. Начните новый диалог или сократите текст.";

export function safeMessageFor(status, code, fallback) {
  if (status === 401) {
    return SESSION_MESSAGE;
  }
  if (status === 403) {
    return CSRF_MESSAGE;
  }
  if (code === "gateway_paused") {
    return PAUSED_MESSAGE;
  }
  if (status === 429) {
    return "Слишком много запросов. Подождите немного и повторите.";
  }
  if (status === 413) {
    return LONG_MESSAGE;
  }
  if (status === 422) {
    if (code === "messages_too_long" || code === "prompt_too_long" || code === "invalid_max_tokens") {
      return LONG_MESSAGE;
    }
    if (code === "invalid_model") {
      return "Модель недоступна. Выберите другую модель из списка.";
    }
    return "Проверьте введённые данные и повторите.";
  }
  if (status === 400) {
    if (code === "invalid_model") {
      return "Модель недоступна. Выберите другую модель из списка.";
    }
    if (code === "client_key_missing") {
      return "Клиентский ключ не настроен. Проверьте настройки шлюза.";
    }
    return fallback || "Проверьте запрос и повторите.";
  }
  if (status === 408) {
    return "Шлюз не ответил вовремя. Повторите действие.";
  }
  if (status === 404) {
    return fallback || "Данные не найдены.";
  }
  if (status === 503 && code === "ui_capacity") {
    return "Слишком много открытых вкладок. Закройте лишние и обновите страницу.";
  }
  return fallback || GENERIC_MESSAGE;
}

async function readJson(response) {
  try {
    return await response.json();
  } catch (error) {
    return null;
  }
}

export async function apiRequest(path, options = {}) {
  const method = (options.method || "GET").toUpperCase();
  const headers = new Headers(options.headers || {});
  const init = {
    method,
    credentials: "same-origin",
    headers,
    signal: options.signal,
  };
  if (method !== "GET" && method !== "HEAD") {
    headers.set("X-CSRF-Token", csrfToken());
  }
  if (options.json !== undefined) {
    headers.set("Content-Type", "application/json");
    init.body = JSON.stringify(options.json);
  }
  let response;
  try {
    response = await fetch(path, init);
  } catch (error) {
    if (error && error.name === "AbortError") {
      throw error;
    }
    throw new ApiError(NETWORK_MESSAGE, { kind: "network", code: "network_error" });
  }
  const payload = await readJson(response);
  if (!response.ok) {
    const code = payload && payload.error && typeof payload.error.code === "string"
      ? payload.error.code
      : "";
    if (response.status === 401) {
      handleSessionExpired();
    }
    const message = safeMessageFor(response.status, code, options.fallbackMessage);
    const kind = response.status === 401 ? "session" : "http";
    throw new ApiError(message, { status: response.status, code, kind });
  }
  return payload;
}

export function apiGet(path, options = {}) {
  return apiRequest(path, { ...options, method: "GET" });
}

export function apiPost(path, json, options = {}) {
  return apiRequest(path, { ...options, method: "POST", json });
}

export function apiPostEmpty(path, options = {}) {
  return apiRequest(path, { ...options, method: "POST" });
}

export async function testChatRequest(payload, options = {}) {
  const headers = new Headers({
    Accept: "text/event-stream",
    "Content-Type": "application/json",
    "X-CSRF-Token": csrfToken(),
  });
  let response;
  try {
    response = await fetch(options.endpoint || "/ui/api/test-chat", {
      method: "POST",
      credentials: "same-origin",
      headers,
      body: JSON.stringify(payload),
      signal: options.signal,
    });
  } catch (error) {
    if (error && error.name === "AbortError") {
      throw error;
    }
    throw new ApiError(NETWORK_MESSAGE, { kind: "network", code: "network_error" });
  }
  if (!response.ok) {
    const body = await readJson(response);
    const code = body && body.error && typeof body.error.code === "string"
      ? body.error.code
      : "";
    if (response.status === 401) {
      handleSessionExpired();
    }
    const message = safeMessageFor(response.status, code, "Не удалось получить ответ. Проверьте соединение и попробуйте снова.");
    const kind = response.status === 401 ? "session" : "http";
    throw new ApiError(message, { status: response.status, code, kind });
  }
  if (!response.body) {
    throw new ApiError(
      "Не удалось получить ответ. Проверьте соединение и попробуйте снова.",
      { kind: "network", code: "empty_stream" },
    );
  }
  return response;
}

function findSseSeparator(text) {
  const match = /\r?\n\r?\n/.exec(text);
  if (!match) {
    return null;
  }
  return { index: match.index, length: match[0].length };
}

function dispatchSseBlock(block, onEvent) {
  const lines = block.split(/\r?\n/);
  let eventName = "message";
  const dataLines = [];
  for (const line of lines) {
    if (!line || line.startsWith(":")) {
      continue;
    }
    if (line.startsWith("event:")) {
      eventName = line.slice(6).trim();
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice(5).trimStart());
    }
  }
  if (!dataLines.length) {
    return;
  }
  let payload = null;
  try {
    payload = JSON.parse(dataLines.join("\n"));
  } catch (error) {
    return;
  }
  onEvent(eventName, payload);
}

export async function consumeSse(response, onEvent, signal) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  const abortHandler = () => {
    try {
      reader.cancel();
    } catch (error) {
      // Reader may already be closed.
    }
  };
  if (signal) {
    if (signal.aborted) {
      abortHandler();
    } else {
      signal.addEventListener("abort", abortHandler, { once: true });
    }
  }
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) {
        break;
      }
      buffer += decoder.decode(value, { stream: true });
      while (true) {
        const separator = findSseSeparator(buffer);
        if (!separator) {
          break;
        }
        const block = buffer.slice(0, separator.index);
        buffer = buffer.slice(separator.index + separator.length);
        if (block.trim()) {
          dispatchSseBlock(block, onEvent);
        }
      }
    }
    buffer += decoder.decode();
    if (buffer.trim()) {
      dispatchSseBlock(buffer, onEvent);
    }
  } finally {
    if (signal) {
      signal.removeEventListener("abort", abortHandler);
    }
    try {
      reader.releaseLock();
    } catch (error) {
      // Already released.
    }
  }
}

export function mapStreamError(code) {
  switch (code) {
    case "gateway_paused":
      return PAUSED_MESSAGE;
    case "rate_limit_exceeded":
    case "too_many_requests":
      return "Слишком много запросов. Подождите немного и повторите.";
    case "messages_too_long":
    case "prompt_too_long":
    case "invalid_max_tokens":
      return LONG_MESSAGE;
    case "invalid_model":
      return "Модель недоступна. Выберите другую модель из списка.";
    case "session_required":
    case "not_authenticated":
      return SESSION_MESSAGE;
    case "csrf_failed":
    case "origin_rejected":
      return CSRF_MESSAGE;
    case "upstream_timeout":
      return "Превышено время ожидания ответа. Попробуйте снова.";
    default:
      return "Не удалось получить ответ. Проверьте соединение и попробуйте снова.";
  }
}
