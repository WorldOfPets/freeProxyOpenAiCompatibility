const busyTimers = new WeakMap();
const dialogReturnFocus = new WeakMap();
const dialogSuppressFocus = new WeakSet();
const copyTimers = new WeakMap();

export function qs(selector, root = document) {
  return root.querySelector(selector);
}

export function qsa(selector, root = document) {
  return Array.from(root.querySelectorAll(selector));
}

export function el(tag, options = {}, children = []) {
  const node = document.createElement(tag);
  if (options.className) {
    node.className = options.className;
  }
  if (options.text !== undefined && options.text !== null) {
    node.textContent = String(options.text);
  }
  if (options.href !== undefined && options.href !== null) {
    node.setAttribute("href", String(options.href));
  }
  if (options.attrs) {
    for (const [name, value] of Object.entries(options.attrs)) {
      if (value === false || value === null || value === undefined) {
        continue;
      }
      if (value === true) {
        node.setAttribute(name, "");
      } else {
        node.setAttribute(name, String(value));
      }
    }
  }
  if (options.dataset) {
    for (const [name, value] of Object.entries(options.dataset)) {
      if (value !== null && value !== undefined) {
        node.dataset[name] = String(value);
      }
    }
  }
  const appendChild = (child) => {
    if (child === null || child === undefined || child === false) {
      return;
    }
    if (Array.isArray(child)) {
      for (const item of child) {
        appendChild(item);
      }
      return;
    }
    if (typeof child === "string" || typeof child === "number") {
      node.append(document.createTextNode(String(child)));
    } else {
      node.append(child);
    }
  };
  appendChild(children);
  return node;
}

export function clear(node) {
  if (node) {
    node.replaceChildren();
  }
}

export function iconNode(name, size) {
  const template = document.getElementById(`tpl-icon-${name}`);
  if (!template || !template.content) {
    return document.createTextNode("");
  }
  const node = template.content.firstElementChild;
  if (!node) {
    return document.createTextNode("");
  }
  const clone = node.cloneNode(true);
  if (size) {
    clone.setAttribute("width", String(size));
    clone.setAttribute("height", String(size));
  }
  return clone;
}

export function setBusy(button, busy) {
  if (!button) {
    return;
  }
  const pending = busyTimers.get(button);
  if (pending) {
    window.clearTimeout(pending.timer);
    busyTimers.delete(button);
  }
  if (busy) {
    button.dataset.busy = "true";
    button.setAttribute("aria-busy", "true");
    button.disabled = true;
    const timer = window.setTimeout(() => {
      if (button.dataset.busy === "true") {
        button.dataset.spin = "true";
      }
    }, 400);
    busyTimers.set(button, { timer });
  } else {
    delete button.dataset.busy;
    delete button.dataset.spin;
    button.removeAttribute("aria-busy");
    button.disabled = false;
  }
}

export function formatNumber(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) {
    return "Нет данных";
  }
  return new Intl.NumberFormat("ru-RU").format(number);
}

export function formatDuration(value) {
  const total = Math.max(0, Math.floor(Number(value)));
  if (!Number.isFinite(total) || value === null || value === undefined) {
    return "Нет данных";
  }
  if (total < 60) {
    return `${total} с`;
  }
  if (total < 3600) {
    const minutes = Math.floor(total / 60);
    const seconds = total % 60;
    return `${minutes} мин${seconds ? ` ${seconds} с` : ""}`;
  }
  if (total < 86400) {
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    return `${hours} ч${minutes ? ` ${minutes} мин` : ""}`;
  }
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  return `${days} д${hours ? ` ${hours} ч` : ""}`;
}

export function formatUtc(timestamp) {
  const text = String(timestamp || "");
  const match = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})/.exec(text);
  if (!match) {
    return text;
  }
  return `${match[1]} ${match[2]} UTC`;
}

export function prefersReducedMotion() {
  return Boolean(
    window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches,
  );
}

export async function copyText(value) {
  const text = String(value === null || value === undefined ? "" : value);
  if (!text) {
    throw new Error("Нечего копировать.");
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
    throw new Error("Не удалось скопировать. Выделите текст вручную.");
  }
}

export function setCopyStatus(button, message, resetDelay = 2000) {
  if (!button) {
    return;
  }
  const host = button.closest(".copy-control, .command-row, .actions-row, .model-id, .alias-controls");
  const status = host ? host.querySelector("[data-copy-status]") : null;
  if (!status) {
    return;
  }
  const previous = copyTimers.get(status);
  if (previous) {
    window.clearTimeout(previous);
    copyTimers.delete(status);
  }
  status.textContent = message;
  if (resetDelay > 0) {
    const timer = window.setTimeout(() => {
      if (status.textContent === message) {
        status.textContent = "";
      }
      copyTimers.delete(status);
    }, resetDelay);
    copyTimers.set(status, timer);
  }
}

export async function copyWithFeedback(button, value) {
  try {
    await copyText(value);
    setCopyStatus(button, "Скопировано");
    return true;
  } catch (error) {
    setCopyStatus(button, "Не удалось скопировать. Выделите текст вручную.", 0);
    return false;
  }
}

export function initCopyDelegation() {
  document.addEventListener("click", async (event) => {
    const target = event.target instanceof Element ? event.target.closest("[data-copy]") : null;
    if (!target || target.disabled) {
      return;
    }
    const value = target.getAttribute("data-copy") || "";
    await copyWithFeedback(target, value);
  });
}

export function createCopyControl(value, label, options = {}) {
  const wrapper = el("span", { className: "copy-control" });
  const button = el("button", {
    className: options.className || "icon-button copy-button",
    attrs: {
      type: "button",
      "aria-label": label,
      title: label,
    },
  });
  button.append(iconNode("copy", 15));
  wrapper.append(button);
  const status = el("span", {
    className: "inline-status copy-status",
    attrs: { role: "status", "data-copy-status": true },
  });
  wrapper.append(status);
  button.addEventListener("click", async () => {
    await copyWithFeedback(button, value);
  });
  return { wrapper, button, status };
}

export function openDialog(dialog, trigger) {
  if (!dialog || dialog.open) {
    return;
  }
  dialogSuppressFocus.delete(dialog);
  if (trigger) {
    dialogReturnFocus.set(dialog, trigger);
  }
  dialog.addEventListener(
    "close",
    () => {
      const target = dialogReturnFocus.get(dialog);
      const suppress = dialogSuppressFocus.has(dialog);
      dialogReturnFocus.delete(dialog);
      dialogSuppressFocus.delete(dialog);
      if (suppress) {
        return;
      }
      if (target && typeof target.focus === "function" && document.contains(target)) {
        target.focus();
      }
    },
    { once: true },
  );
  dialog.showModal();
}

export function closeDialog(dialog, options = {}) {
  if (dialog && dialog.open) {
    if (options.restoreFocus === false) {
      dialogSuppressFocus.add(dialog);
    }
    dialog.close();
  }
}

export function makeButton(options = {}) {
  const button = el("button", {
    className: options.className || "button button--secondary",
    attrs: {
      type: options.type || "button",
      "aria-label": options.ariaLabel || null,
      title: options.title || null,
      ...(options.attrs || {}),
    },
  });
  if (options.spinner) {
    button.append(
      el("span", { className: "button__spinner", attrs: { "aria-hidden": "true" } }),
    );
  }
  if (options.icon) {
    button.append(iconNode(options.icon, 15));
  }
  if (options.label !== undefined && options.label !== null) {
    button.append(el("span", { text: options.label }));
  }
  return button;
}

export function makeCopyButton(label, options = {}) {
  const button = el("button", {
    className: options.className || "icon-button copy-button",
    attrs: { type: "button", "aria-label": label, title: label },
  });
  button.append(iconNode("copy", 15));
  return button;
}
