import { el } from "./ui.js";
import { formatBytes } from "./desktop-ipc.js";

function knownNumber(value) {
  return value !== null && value !== undefined && Number.isFinite(Number(value)) && Number(value) >= 0;
}

export function createProgressSlot() {
  const slot = el("div", {
    className: "desktop-progress-slot",
    attrs: { "data-desktop-progress-slot": true },
  });
  const inner = el("div", { className: "desktop-progress" });
  inner.hidden = true;

  const bar = el("progress", {
    className: "progress",
    attrs: {
      role: "progressbar",
      "aria-label": "Ход загрузки",
      max: "1",
      value: "0",
    },
  });
  bar.hidden = true;

  const row = el("div", { className: "desktop-progress__row" });
  const spinner = el("span", {
    className: "desktop-progress__spinner",
    attrs: { "aria-hidden": "true" },
  });
  spinner.hidden = true;
  const labelNode = el("span", { className: "desktop-progress__label" });
  const cancelButton = el("button", {
    className: "button button--secondary button--sm desktop-progress__cancel",
    attrs: { type: "button" },
  });
  cancelButton.hidden = true;
  row.append(spinner, labelNode, cancelButton);

  const live = el("span", {
    className: "visually-hidden",
    attrs: {
      role: "status",
      "aria-live": "polite",
      "data-desktop-progress-live": true,
    },
  });
  inner.append(bar, row, live);
  slot.append(inner);

  let spinTimer = null;
  let cancelHandler = null;
  let lastLiveAt = 0;
  let lastLiveText = "";

  cancelButton.addEventListener("click", () => {
    if (cancelButton.disabled || cancelButton.getAttribute("aria-disabled") === "true") {
      return;
    }
    if (typeof cancelHandler === "function") {
      cancelHandler();
    }
  });

  const clearSpinTimer = () => {
    if (spinTimer !== null) {
      window.clearTimeout(spinTimer);
      spinTimer = null;
    }
  };

  const show = (options = {}) => {
    inner.hidden = false;
    const label = options.label ? String(options.label) : "";
    const totalKnown =
      knownNumber(options.total) && Number(options.total) > 0 && knownNumber(options.downloaded);
    const downloaded = totalKnown ? Number(options.downloaded) : null;
    const total = totalKnown ? Number(options.total) : null;

    if (totalKnown) {
      const clamped = Math.max(0, Math.min(downloaded, total));
      bar.hidden = false;
      bar.max = total;
      bar.value = clamped;
      bar.setAttribute("max", String(total));
      bar.setAttribute("value", String(clamped));
      bar.setAttribute("aria-valuemin", "0");
      bar.setAttribute("aria-valuemax", String(total));
      bar.setAttribute("aria-valuenow", String(clamped));
      if (options.ariaLabel) {
        bar.setAttribute("aria-label", String(options.ariaLabel));
      }
      const bytesText = `Скачано ${formatBytes(downloaded)} из ${formatBytes(total)}`;
      labelNode.textContent = label ? `${label} · ${bytesText}` : bytesText;
    } else {
      bar.hidden = true;
      bar.removeAttribute("aria-valuenow");
      bar.removeAttribute("aria-valuemax");
      bar.removeAttribute("aria-valuemin");
      labelNode.textContent = label;
    }

    const wantSpinner = Boolean(options.busy) && !totalKnown && options.spinner !== false;
    if (wantSpinner) {
      if (!spinner.hidden) {
        // Already visible; keep it steady between progress polls.
      } else if (spinTimer === null) {
        spinTimer = window.setTimeout(() => {
          spinTimer = null;
          spinner.hidden = false;
        }, 400);
      }
    } else {
      clearSpinTimer();
      spinner.hidden = true;
    }

    cancelHandler = typeof options.onCancel === "function" ? options.onCancel : null;
    if (options.cancelLabel) {
      cancelButton.hidden = false;
      cancelButton.textContent = String(options.cancelLabel);
      cancelButton.disabled = Boolean(options.cancelDisabled);
    } else {
      cancelButton.hidden = true;
      cancelButton.disabled = false;
    }

    const announcement = [labelNode.textContent].filter(Boolean).join(". ");
    const now = Date.now();
    if (announcement && (options.forceLive || (announcement !== lastLiveText && now - lastLiveAt >= 1000))) {
      live.textContent = announcement;
      lastLiveAt = now;
      lastLiveText = announcement;
    }
    if (!announcement) {
      lastLiveText = "";
    }
  };

  const hide = () => {
    clearSpinTimer();
    inner.hidden = true;
    bar.hidden = true;
    spinner.hidden = true;
    labelNode.textContent = "";
    cancelButton.hidden = true;
    cancelButton.disabled = false;
    cancelHandler = null;
    if (live.textContent) {
      live.textContent = "";
    }
    lastLiveText = "";
  };

  return { el: slot, show, hide };
}
