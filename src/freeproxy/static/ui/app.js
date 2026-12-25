import { initChat } from "./chat.js";
import { initDashboard } from "./dashboard.js";
import { initLogs } from "./logs.js";
import { initModels } from "./models.js";
import { initOpencode } from "./opencode.js";
import { initProviders } from "./providers.js";
import { initSettings } from "./settings.js";
import { initShell } from "./shell.js";
import { clearChatStorage, SESSION_CHANGED_KEY, syncChatSessionMarker } from "./storage.js";
import { initCopyDelegation, qs } from "./ui.js";

const LOGIN_PENDING_KEY = "fp-ui-login-pending";

function initLoginForm() {
  const form = qs("[data-login-form]");
  if (!form) {
    return;
  }
  form.addEventListener("submit", () => {
    clearChatStorage();
    try {
      window.localStorage.setItem(SESSION_CHANGED_KEY, String(Date.now()));
      window.sessionStorage.setItem(LOGIN_PENDING_KEY, "1");
    } catch (error) {
      // Storage may be blocked; login still works server-side.
    }
  });
}

function notifyCompletedLogin() {
  let pending = false;
  try {
    pending = window.sessionStorage.getItem(LOGIN_PENDING_KEY) === "1";
    if (pending) {
      window.sessionStorage.removeItem(LOGIN_PENDING_KEY);
    }
  } catch (error) {
    pending = false;
  }
  if (!pending) {
    return;
  }
  try {
    window.localStorage.setItem(SESSION_CHANGED_KEY, String(Date.now()));
  } catch (error) {
    // Storage may be blocked; other tabs will pick up the session on reload.
  }
}

function initSessionChangedListener() {
  let reloadTimer = null;
  window.addEventListener("storage", (event) => {
    if (event.key !== SESSION_CHANGED_KEY || !event.newValue) {
      return;
    }
    if (reloadTimer !== null) {
      return;
    }
    reloadTimer = window.setTimeout(() => {
      reloadTimer = null;
      window.location.reload();
    }, 300);
  });
}

function isDesktopRuntime() {
  return document.documentElement.dataset.runtime === "desktop";
}

function loadDesktopModule(path, callback, fallback) {
  let settled = false;
  const fail = (error) => {
    if (settled) {
      return;
    }
    settled = true;
    console.error(error);
    if (typeof fallback === "function") {
      try {
        fallback();
      } catch (fallbackError) {
        console.error(fallbackError);
      }
    }
  };
  import(path)
    .then((module) => {
      if (settled) {
        return;
      }
      try {
        callback(module);
        settled = true;
      } catch (error) {
        fail(error);
      }
    })
    .catch(fail);
}

function main() {
  initCopyDelegation();
  initLoginForm();
  initSessionChangedListener();
  if (qs("[data-shell]")) {
    notifyCompletedLogin();
    syncChatSessionMarker();
  }
  initShell();
  const desktop = isDesktopRuntime();
  if (desktop && qs("[data-shell]")) {
    loadDesktopModule("./desktop-gateway.js", (module) => module.initDesktopGateway());
  }
  const page = document.body.dataset.page || "";
  if (page === "dashboard") {
    initDashboard();
  } else if (page === "providers") {
    initProviders();
    if (desktop) {
      loadDesktopModule("./desktop-providers.js", (module) => module.initDesktopProviders());
    }
  } else if (page === "models") {
    initModels();
  } else if (page === "playground") {
    initChat();
  } else if (page === "opencode") {
    if (desktop) {
      loadDesktopModule(
        "./desktop-opencode.js",
        (module) => module.initDesktopOpencode(),
        () => initOpencode(),
      );
    } else {
      initOpencode();
    }
  } else if (page === "logs") {
    initLogs();
  } else if (page === "settings") {
    if (desktop) {
      loadDesktopModule(
        "./desktop-settings.js",
        (module) => {
          module.initDesktopSettings();
          initSettings();
        },
        () => initSettings(),
      );
    } else {
      initSettings();
    }
  }
}

main();
