"use strict";

const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || "";

async function api(path, options = {}) {
  const init = { credentials: "same-origin", ...options };
  const headers = new Headers(init.headers || {});
  if (init.method && init.method.toUpperCase() !== "GET") {
    headers.set("X-CSRF-Token", csrfToken);
  }
  if (init.json !== undefined) {
    headers.set("Content-Type", "application/json");
    init.body = JSON.stringify(init.json);
    delete init.json;
  }
  init.headers = headers;
  const response = await fetch(path, init);
  let payload = null;
  try {
    payload = await response.json();
  } catch (error) {
    payload = null;
  }
  if (!response.ok) {
    const message = payload?.error?.message || `HTTP ${response.status}`;
    const code = payload?.error?.code || "request_failed";
    throw new Error(`${message} (${code})`);
  }
  return payload;
}

function setText(node, text) {
  if (node) {
    node.textContent = text;
  }
}

function setupRateLimit() {
  const select = document.querySelector("[data-rate-limit]");
  if (!select) {
    return;
  }
  const status = document.querySelector("[data-rate-limit-status]");
  select.addEventListener("change", async () => {
    setText(status, "Применяем…");
    try {
      const data = await api("/ui/api/rate-limit", {
        method: "POST",
        json: { profile: select.value },
      });
      const suffix = data.status === "partial" ? " (concurrency применится после завершения запросов)" : "";
      setText(status, `Профиль: ${data.profile}${suffix}`);
    } catch (error) {
      setText(status, String(error.message || error));
    }
  });
}

function setupProviderReset() {
  document.querySelectorAll("[data-provider-reset]").forEach((button) => {
    button.addEventListener("click", async () => {
      const providerId = button.getAttribute("data-provider-reset");
      const status = document.querySelector(`[data-provider-reset-status="${providerId}"]`);
      button.disabled = true;
      try {
        await api(`/ui/api/providers/${encodeURIComponent(providerId)}/reset`, { method: "POST" });
        setText(status, "Сброшено");
      } catch (error) {
        setText(status, String(error.message || error));
      } finally {
        button.disabled = false;
      }
    });
  });
}

function setupAuthExport() {
  const button = document.querySelector("[data-auth-export]");
  if (!button) {
    return;
  }
  const status = document.querySelector("[data-auth-export-status]");
  button.addEventListener("click", async () => {
    button.disabled = true;
    setText(status, "Экспортируем…");
    try {
      const data = await api("/ui/api/auth/export", { method: "POST" });
      const names = (data.exported || []).map((item) => `${item.provider}/${item.name}`);
      setText(status, names.length ? names.join(", ") : "Нет файлов для экспорта");
    } catch (error) {
      setText(status, String(error.message || error));
    } finally {
      button.disabled = false;
    }
  });
}

function logRow(entry) {
  const row = document.createElement("tr");
  const cells = [
    String(entry.seq),
    entry.ts || "",
    entry.level || "",
    entry.logger || "",
  ];
  for (const value of cells) {
    const cell = document.createElement("td");
    cell.textContent = value;
    row.appendChild(cell);
  }
  const message = document.createElement("td");
  message.textContent = entry.message || "";
  for (const field of ["provider", "status_code", "exception_type"]) {
    if (entry[field] !== undefined && entry[field] !== null) {
      const badge = document.createElement("span");
      badge.className = field === "exception_type" ? "badge bad" : "badge";
      badge.textContent = String(entry[field]);
      message.appendChild(document.createTextNode(" "));
      message.appendChild(badge);
    }
  }
  row.appendChild(message);
  return row;
}

function setupLogs() {
  const body = document.querySelector("[data-log-endpoint]");
  if (!body) {
    return;
  }
  const endpoint = body.getAttribute("data-log-endpoint");
  const level = document.querySelector("[data-log-level]");
  const provider = document.querySelector("[data-log-provider]");
  const follow = document.querySelector("[data-log-follow]");
  let after = Number(body.getAttribute("data-log-after") || "0");
  let busy = false;

  async function poll() {
    if (busy || (follow && !follow.checked)) {
      return;
    }
    busy = true;
    try {
      const params = new URLSearchParams({ after: String(after), limit: "100" });
      if (level?.value) {
        params.set("level", level.value);
      }
      if (provider?.value.trim()) {
        params.set("provider", provider.value.trim());
      }
      const data = await api(`${endpoint}?${params.toString()}`);
      for (const entry of data.entries || []) {
        body.appendChild(logRow(entry));
      }
      while (body.children.length > 500) {
        body.firstElementChild.remove();
      }
      after = Number(data.next_after || after);
      body.setAttribute("data-log-after", String(after));
    } catch (error) {
      if (String(error.message || "").includes("session_required")) {
        window.location.assign("/ui/login");
      }
    } finally {
      busy = false;
    }
  }

  function reset() {
    after = 0;
    body.replaceChildren();
    poll();
  }

  level?.addEventListener("change", reset);
  provider?.addEventListener("change", reset);
  poll();
  window.setInterval(poll, 2000);
}

function parseSseBlock(block) {
  let event = "message";
  const dataLines = [];
  for (const line of block.split("\n")) {
    if (line.startsWith("event:")) {
      event = line.slice(6).trim();
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice(5).trimStart());
    }
  }
  if (!dataLines.length) {
    return null;
  }
  try {
    return { event, data: JSON.parse(dataLines.join("\n")) };
  } catch (error) {
    return null;
  }
}

function setupPlayground() {
  const form = document.querySelector("#playground-form");
  if (!form) {
    return;
  }
  const endpoint = form.getAttribute("data-test-chat-endpoint");
  const output = document.querySelector("[data-test-chat-output]");
  const reasoning = document.querySelector("[data-test-chat-reasoning]");
  const meta = document.querySelector("[data-test-chat-meta]");
  const status = document.querySelector("[data-test-chat-status]");
  const stop = document.querySelector("[data-test-chat-stop]");
  let controller = null;

  function finish() {
    if (stop) {
      stop.hidden = true;
    }
    controller = null;
  }

  stop?.addEventListener("click", () => {
    controller?.abort();
    setText(status, "Остановлено");
    finish();
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const model = form.querySelector("#playground-model").value;
    const prompt = form.querySelector("#playground-prompt").value;
    const maxTokens = Number(form.querySelector("#playground-max-tokens").value || 256);
    setText(output, "");
    setText(reasoning, "");
    setText(meta, "");
    setText(status, "Отправляем…");
    controller = new AbortController();
    if (stop) {
      stop.hidden = false;
    }
    try {
      const response = await fetch(endpoint, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": csrfToken,
          "Accept": "text/event-stream",
        },
        body: JSON.stringify({ model, prompt, max_tokens: maxTokens }),
        signal: controller.signal,
      });
      if (!response.ok) {
        let payload = null;
        try {
          payload = await response.json();
        } catch (error) {
          payload = null;
        }
        throw new Error(payload?.error?.message || `HTTP ${response.status}`);
      }
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let terminal = false;
      while (true) {
        const { value, done } = await reader.read();
        if (done) {
          break;
        }
        buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");
        let index = buffer.indexOf("\n\n");
        while (index >= 0) {
          const block = buffer.slice(0, index);
          buffer = buffer.slice(index + 2);
          const parsed = parseSseBlock(block);
          if (!parsed) {
            index = buffer.indexOf("\n\n");
            continue;
          }
          const data = parsed.data || {};
          if (parsed.event === "meta") {
            const route = [data.provider, data.model].filter(Boolean).join(" / ") || "—";
            setText(meta, `Провайдер: ${route}; request_id: ${data.request_id || "—"}`);
          } else if (parsed.event === "delta") {
            output.textContent += data.content || "";
          } else if (parsed.event === "reasoning") {
            reasoning.textContent += data.content || "";
          } else if (parsed.event === "usage") {
            const promptTokens = data.prompt_tokens ?? "?";
            const completionTokens = data.completion_tokens ?? "?";
            setText(status, `Готово: ${promptTokens} + ${completionTokens} токенов`);
          } else if (parsed.event === "done") {
            terminal = true;
            setText(status, `Готово (${data.finish_reason || "stop"})`);
          } else if (parsed.event === "error") {
            terminal = true;
            setText(status, `Ошибка: ${data.message || "неизвестно"} (${data.code || "error"})`);
          }
          index = buffer.indexOf("\n\n");
        }
      }
      if (!terminal) {
        setText(status, "Поток завершился без терминального события");
      }
    } catch (error) {
      if (error.name === "AbortError") {
        setText(status, "Остановлено");
      } else {
        setText(status, `Ошибка: ${error.message || error}`);
      }
    } finally {
      finish();
    }
  });
}

function setupOpencode() {
  const pre = document.querySelector("#opencode-config");
  if (!pre) {
    return;
  }
  const endpoint = pre.getAttribute("data-opencode-endpoint");
  const status = document.querySelector("[data-opencode-status]");
  const copy = document.querySelector("[data-opencode-copy]");
  const download = document.querySelector("[data-opencode-download]");

  copy?.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(pre.textContent || "");
      setText(status, "Скопировано");
    } catch (error) {
      setText(status, "Не удалось скопировать автоматически");
    }
  });

  download?.addEventListener("click", async () => {
    try {
      const data = await api(endpoint);
      const blob = new Blob([data.content || ""], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = data.filename || "opencode.jsonc";
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
      setText(status, "Файл скачан");
    } catch (error) {
      setText(status, String(error.message || error));
    }
  });
}

function main() {
  setupRateLimit();
  setupProviderReset();
  setupAuthExport();
  setupLogs();
  setupPlayground();
  setupOpencode();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", main);
} else {
  main();
}
