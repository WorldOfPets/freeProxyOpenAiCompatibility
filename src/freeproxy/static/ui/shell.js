import { apiGet, apiPost } from "./api.js";
import { gatewayState, subscribeGateway, updateGateway } from "./state.js";
import { clearChatStorage } from "./storage.js";
import { qs, setBusy } from "./ui.js";

const GATEWAY_POLL_MS = 10000;

function initDrawer() {
  const toggle = qs("[data-nav-toggle]");
  const sidebar = qs("[data-sidebar]");
  const scrim = qs("[data-drawer-scrim]");
  if (!toggle || !sidebar) {
    return;
  }
  const media = window.matchMedia("(min-width: 900px)");
  let isOpen = false;

  const focusable = () =>
    Array.from(
      sidebar.querySelectorAll(
        'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])',
      ),
    ).filter((node) => !node.hidden && node.getClientRects().length > 0);

  const open = () => {
    if (media.matches || isOpen) {
      return;
    }
    isOpen = true;
    document.body.classList.add("drawer-open");
    toggle.setAttribute("aria-expanded", "true");
    toggle.setAttribute("aria-label", "Закрыть навигацию");
    const openIcon = qs(".nav-toggle__open", toggle);
    const closeIcon = qs(".nav-toggle__close", toggle);
    if (openIcon) {
      openIcon.hidden = true;
    }
    if (closeIcon) {
      closeIcon.hidden = false;
    }
    if (scrim) {
      scrim.hidden = false;
    }
    const first = focusable()[0];
    if (first) {
      first.focus();
    }
  };

  const close = (restoreFocus = true) => {
    if (!isOpen) {
      return;
    }
    isOpen = false;
    document.body.classList.remove("drawer-open");
    toggle.setAttribute("aria-expanded", "false");
    toggle.setAttribute("aria-label", "Открыть навигацию");
    const openIcon = qs(".nav-toggle__open", toggle);
    const closeIcon = qs(".nav-toggle__close", toggle);
    if (openIcon) {
      openIcon.hidden = false;
    }
    if (closeIcon) {
      closeIcon.hidden = true;
    }
    if (scrim) {
      scrim.hidden = true;
    }
    if (restoreFocus) {
      toggle.focus();
    }
  };

  toggle.addEventListener("click", () => {
    if (isOpen) {
      close();
    } else {
      open();
    }
  });

  if (scrim) {
    scrim.addEventListener("click", () => close());
  }

  sidebar.addEventListener("click", (event) => {
    const link = event.target instanceof Element ? event.target.closest("a[href]") : null;
    if (link && isOpen) {
      close(false);
    }
  });

  document.addEventListener("keydown", (event) => {
    if (!isOpen) {
      return;
    }
    if (event.key === "Escape") {
      if (document.querySelector("dialog[open]")) {
        return;
      }
      event.preventDefault();
      close();
      return;
    }
    if (event.key === "Tab") {
      const items = focusable();
      if (items.length === 0) {
        return;
      }
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    }
  });

  const onMedia = () => {
    if (media.matches) {
      close(false);
    }
  };
  if (typeof media.addEventListener === "function") {
    media.addEventListener("change", onMedia);
  } else if (typeof media.addListener === "function") {
    media.addListener(onMedia);
  }
}

function initLogout() {
  const form = qs("[data-logout-form]");
  if (!form) {
    return;
  }
  form.addEventListener("submit", () => {
    clearChatStorage();
    try {
      window.localStorage.setItem("fp-ui-session-logout", String(Date.now()));
    } catch (error) {
      // Blocked storage does not prevent logout.
    }
  });
}

function initCrossTabSession() {
  window.addEventListener("storage", (event) => {
    if (event.key !== "fp-ui-session-logout" || !event.newValue) {
      return;
    }
    clearChatStorage();
    window.dispatchEvent(new Event("fp-session-expired"));
    if (window.location.pathname !== "/ui/login") {
      window.location.assign("/ui/login");
    }
  });
}

function initGateway() {
  if (document.documentElement.dataset.runtime === "desktop") {
    return;
  }
  const block = qs("[data-gateway-block]");
  if (!block) {
    return;
  }
  const pill = qs("[data-gateway-pill]", block);
  const pillLabel = qs("[data-gateway-pill-label]", block);
  const dot = qs("[data-gateway-dot]");
  const pauseButton = qs("[data-gateway-pause-toggle]", block);
  const pauseLabel = qs("[data-gateway-pause-label]", block);
  const actionStatus = qs("[data-gateway-action-status]", block);
  let saving = false;
  let inFlight = false;
  let messageTimer = null;

  const setActionMessage = (text, title) => {
    if (!actionStatus) {
      return;
    }
    if (messageTimer) {
      window.clearTimeout(messageTimer);
      messageTimer = null;
    }
    actionStatus.textContent = text;
    actionStatus.title = title || text;
    if (text) {
      messageTimer = window.setTimeout(() => {
        actionStatus.textContent = "";
        actionStatus.title = "";
      }, 4000);
    }
  };

  const render = (snapshot) => {
    let pillState = "checking";
    let label = "Проверка…";
    if (snapshot.status === "offline") {
      pillState = "bad";
      label = "Нет связи";
    } else if (snapshot.status === "paused") {
      pillState = "warn";
      label = "На паузе";
    } else if (snapshot.status === "ok") {
      pillState = "ok";
      label = "Работает";
    }
    if (pill) {
      pill.dataset.state = pillState;
    }
    if (pillLabel) {
      pillLabel.textContent = label;
    }
    if (dot) {
      dot.dataset.state = pillState;
      dot.setAttribute("aria-label", `Шлюз: ${label}`);
    }
    const online = snapshot.status === "ok" || snapshot.status === "paused";
    if (pauseButton) {
      pauseButton.disabled = !online || saving;
      pauseButton.setAttribute("aria-busy", saving ? "true" : "false");
      if (saving) {
        pauseButton.dataset.busy = "true";
      } else {
        delete pauseButton.dataset.busy;
      }
    }
    if (pauseLabel) {
      pauseLabel.textContent = snapshot.paused ? "Продолжить" : "Пауза";
    }
  };

  subscribeGateway(render);

  const refreshOverview = async () => {
    if (inFlight) {
      return;
    }
    inFlight = true;
    try {
      const overview = await apiGet("/ui/api/overview");
      const paused = Boolean(overview && overview.gateway_paused);
      updateGateway({
        online: true,
        paused,
        status: paused ? "paused" : "ok",
        overview,
      });
    } catch (error) {
      if (error && (error.status === 401 || error.kind === "session")) {
        return;
      }
      updateGateway({ online: false, status: "offline" });
    } finally {
      inFlight = false;
    }
  };

  if (pauseButton) {
    pauseButton.addEventListener("click", async () => {
      if (saving || gatewayState.status === "checking" || gatewayState.status === "offline") {
        return;
      }
      const target = !gatewayState.paused;
      saving = true;
      setBusy(pauseButton, true);
      try {
        const result = await apiPost("/ui/api/gateway-pause", { paused: target });
        const paused = Boolean(result && result.paused);
        updateGateway({
          online: true,
          paused,
          status: paused ? "paused" : "ok",
        });
        setActionMessage(paused ? "Пауза включена" : "Приём возобновлён");
      } catch (error) {
        const text = error && error.message
          ? error.message
          : "Не удалось изменить паузу. Проверьте связь со шлюзом и повторите.";
        setActionMessage("Не удалось изменить паузу.", text);
      } finally {
        saving = false;
        setBusy(pauseButton, false);
        render(gatewayState);
      }
    });
  }

  refreshOverview();
  window.setInterval(() => {
    if (!document.hidden) {
      refreshOverview();
    }
  }, GATEWAY_POLL_MS);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      refreshOverview();
    }
  });
  window.addEventListener("focus", () => {
    refreshOverview();
  });
}

export function initShell() {
  initLogout();
  const shell = qs("[data-shell]");
  if (!shell) {
    return;
  }
  initDrawer();
  initGateway();
  initCrossTabSession();
}
