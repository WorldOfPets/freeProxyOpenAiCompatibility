export const CHAT_STORAGE_PREFIX = "freeproxy.playground.";
export const SESSION_MARKER_KEY = `${CHAT_STORAGE_PREFIX}session`;
export const SESSION_CHANGED_KEY = "fp-ui-session-changed";
export const THEME_KEY = "fp-ui-theme";

function safeSession() {
  try {
    return window.sessionStorage;
  } catch (error) {
    return null;
  }
}

function safeLocal() {
  try {
    return window.localStorage;
  } catch (error) {
    return null;
  }
}

export function sessionGet(key) {
  const storage = safeSession();
  if (!storage) {
    return null;
  }
  try {
    return storage.getItem(key);
  } catch (error) {
    return null;
  }
}

export function sessionSet(key, value) {
  const storage = safeSession();
  if (!storage) {
    return false;
  }
  try {
    storage.setItem(key, String(value));
    return true;
  } catch (error) {
    return false;
  }
}

export function sessionRemove(key) {
  const storage = safeSession();
  if (!storage) {
    return;
  }
  try {
    storage.removeItem(key);
  } catch (error) {
    // Storage may be blocked; nothing to do.
  }
}

export function clearChatStorage() {
  const storage = safeSession();
  if (!storage) {
    return;
  }
  try {
    const keys = [];
    for (let index = 0; index < storage.length; index += 1) {
      const key = storage.key(index);
      if (key && key.startsWith(CHAT_STORAGE_PREFIX)) {
        keys.push(key);
      }
    }
    for (const key of keys) {
      storage.removeItem(key);
    }
  } catch (error) {
    // Blocked storage must never break actions.
  }
}

function hasOtherChatKeys() {
  const storage = safeSession();
  if (!storage) {
    return false;
  }
  try {
    for (let index = 0; index < storage.length; index += 1) {
      const key = storage.key(index);
      if (key && key.startsWith(CHAT_STORAGE_PREFIX) && key !== SESSION_MARKER_KEY) {
        return true;
      }
    }
  } catch (error) {
    return false;
  }
  return false;
}

export function syncChatSessionMarker() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  const token = meta ? String(meta.getAttribute("content") || "") : "";
  if (!token) {
    return;
  }
  const stored = sessionGet(SESSION_MARKER_KEY);
  if (stored && stored !== token) {
    clearChatStorage();
  } else if (!stored && hasOtherChatKeys()) {
    clearChatStorage();
  }
  sessionSet(SESSION_MARKER_KEY, token);
}

export function writeTheme(theme) {
  const value = theme === "light" ? "light" : "dark";
  const storage = safeLocal();
  if (!storage) {
    return false;
  }
  try {
    storage.setItem(THEME_KEY, value);
    return true;
  } catch (error) {
    return false;
  }
}
