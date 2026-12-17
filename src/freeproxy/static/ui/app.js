"use strict";

(() => {
  document.documentElement.classList.add("js");

  const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || "";

  // --- utilities ---------------------------------------------------------

  function qs(selector, root = document) {
    return root.querySelector(selector);
  }

  function qsa(selector, root = document) {
    return Array.from(root.querySelectorAll(selector));
  }

  function findByData(name, value) {
    return qsa(`[${name}]`).find((node) => node.getAttribute(name) === value) || null;
  }

  function create(tag, className, text) {
    const node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function setText(node, text) {
    if (node) {
      const value = text === undefined || text === null ? "" : String(text);
      node.textContent = value;
      if (
        node.classList.contains("profile-control__status") ||
        node.classList.contains("gateway-switch__status")
      ) {
        node.title = value;
      }
    }
  }

  function setHidden(node, hidden) {
    if (node) {
      node.hidden = hidden;
    }
  }

  function errorMessage(error) {
    const message = String(error?.message || error || "").trim();
    return message || "Неизвестная ошибка";
  }

  function formatNumber(value) {
    const number = Number(value);
    if (!Number.isFinite(number)) {
      return String(value ?? "—");
    }
    return new Intl.NumberFormat("ru-RU").format(number);
  }

  function showToast(message, kind = "ok") {
    const region = qs("[data-toast-region]");
    if (!region) {
      return;
    }
    while (region.children.length >= 3) {
      region.firstElementChild?.remove();
    }
    const toast = create("div", `toast toast--${kind}`);
    if (kind === "bad") {
      toast.setAttribute("role", "alert");
    }
    const dot = create("span", "toast__dot");
    dot.setAttribute("aria-hidden", "true");
    toast.append(dot, create("span", "toast__text", message));
    region.append(toast);
    window.setTimeout(() => {
      toast.classList.add("is-leaving");
      window.setTimeout(() => toast.remove(), 220);
    }, 4200);
  }

  function setBusy(button, busy) {
    if (!button) {
      return;
    }
    button.disabled = busy;
    if (busy) {
      button.setAttribute("aria-busy", "true");
    } else {
      button.removeAttribute("aria-busy");
    }
  }

  function isSessionExpired(response, payload) {
    return response.status === 401 && payload?.error?.code === "session_required";
  }

  function expireSession() {
    // The session expired: drop this tab's Playground snapshot before it
    // redirects to the login form (the storage is per tab).
    clearPlaygroundStorage();
    window.location.assign("/ui/login");
  }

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

    let response;
    try {
      response = await fetch(path, init);
    } catch (error) {
      throw new Error("Не удалось связаться с сервером. Проверьте, что freeproxy запущен.");
    }

    let payload = null;
    try {
      payload = await response.json();
    } catch (error) {
      payload = null;
    }

    if (!response.ok) {
      if (isSessionExpired(response, payload)) {
        expireSession();
      }
      throw new Error(payload?.error?.message || `HTTP ${response.status}`);
    }
    return payload;
  }

  const PLAYGROUND_STORAGE_PREFIX = "freeproxy.playground.";

  function clearPlaygroundStorage() {
    try {
      const storage = window.sessionStorage;
      const keys = [];
      for (let index = 0; index < storage.length; index += 1) {
        const key = storage.key(index);
        if (key && key.startsWith(PLAYGROUND_STORAGE_PREFIX)) {
          keys.push(key);
        }
      }
      for (const key of keys) {
        storage.removeItem(key);
      }
    } catch (error) {
      // Blocked storage must never block login or logout.
    }
  }

  async function copyText(value) {
    const text = String(value ?? "");
    if (!text.trim()) {
      throw new Error("Нечего копировать");
    }
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return;
    }
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.className = "visually-hidden";
    document.body.appendChild(area);
    area.select();
    area.setSelectionRange(0, text.length);
    const copied = document.execCommand("copy");
    area.remove();
    if (!copied) {
      throw new Error("Буфер обмена недоступен");
    }
  }

  // --- theme -------------------------------------------------------------

  const THEME_KEY = "fp-ui-theme";
  const THEME_LABELS = {
    system: "авто",
    dark: "тёмная",
    light: "светлая",
  };

  function normalizeTheme(value) {
    return value === "dark" || value === "light" || value === "system" ? value : "system";
  }

  function setupTheme() {
    const root = document.documentElement;
    const toggle = qs("[data-theme-toggle]");
    if (!toggle) {
      return;
    }

    function applyTheme(value, persist) {
      const theme = normalizeTheme(value);
      root.dataset.theme = theme;
      if (persist) {
        try {
          window.localStorage.setItem(THEME_KEY, theme);
        } catch (error) {
          // Private mode or a blocked storage does not prevent the in-memory theme.
        }
      }
      toggle.setAttribute("aria-label", `Тема: ${THEME_LABELS[theme]}. Переключить`);
    }

    applyTheme(root.dataset.theme || "system", false);

    toggle.addEventListener("click", () => {
      const current = normalizeTheme(root.dataset.theme);
      const next = current === "system" ? "dark" : current === "dark" ? "light" : "system";
      applyTheme(next, true);
    });

    window.addEventListener("storage", (event) => {
      if (event.key === null) {
        applyTheme("system", false);
      } else if (event.key === THEME_KEY) {
        applyTheme(event.newValue, false);
      }
    });
  }

  // --- navigation --------------------------------------------------------

  function setupNavigation() {
    const toggle = qs("[data-nav-toggle]");
    const nav = qs("#main-nav");
    if (!toggle || !nav) {
      return;
    }

    function close() {
      nav.classList.remove("is-open");
      toggle.setAttribute("aria-expanded", "false");
      toggle.setAttribute("aria-label", "Открыть навигацию");
    }

    toggle.addEventListener("click", () => {
      const open = toggle.getAttribute("aria-expanded") === "true";
      nav.classList.toggle("is-open", !open);
      toggle.setAttribute("aria-expanded", String(!open));
      toggle.setAttribute("aria-label", open ? "Открыть навигацию" : "Закрыть навигацию");
    });

    nav.addEventListener("click", (event) => {
      if (event.target.closest("a")) {
        close();
      }
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        close();
      }
    });

    const media = window.matchMedia("(max-width: 1000px)");
    media.addEventListener?.("change", (event) => {
      if (!event.matches) {
        close();
      }
    });
  }

  // --- copy buttons ------------------------------------------------------

  function setupCopyButtons() {
    document.addEventListener("click", async (event) => {
      const button = event.target.closest("[data-copy], [data-copy-target]");
      if (!button) {
        return;
      }
      event.preventDefault();
      let value = button.getAttribute("data-copy");
      if (value === null) {
        const target = qs(button.getAttribute("data-copy-target"));
        value = target ? target.textContent : "";
      }
      if (!String(value || "").trim()) {
        showToast(button.getAttribute("data-copy-empty") || "Нечего копировать", "warn");
        return;
      }
      try {
        await copyText(value);
        showToast("Скопировано в буфер обмена");
      } catch (error) {
        showToast(errorMessage(error), "bad");
      }
    });
  }

  // --- HTML forms --------------------------------------------------------

  function formBody(form) {
    const data = new FormData(form);
    const body = new URLSearchParams();
    for (const [key, value] of data.entries()) {
      body.append(key, String(value));
    }
    return body;
  }

  async function submitForm(form) {
    const action = form.getAttribute("action") || window.location.href;
    return fetch(action, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded",
        Accept: "text/html",
        "X-CSRF-Token": csrfToken,
      },
      body: formBody(form).toString(),
      redirect: "follow",
    });
  }

  function setupAuthForms() {
    const login = qs("[data-login-form]");
    if (login) {
      const errorBox = qs("[data-login-error]");
      const errorText = qs("[data-login-error-text]");
      const keyInput = qs("#admin-key", login);
      const submit = login.querySelector('button[type="submit"]');

      login.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (!login.reportValidity()) {
          return;
        }
        setHidden(errorBox, true);
        setBusy(submit, true);
        try {
          const response = await submitForm(login);
          const target = new URL(response.url, window.location.href);
          if (response.ok && target.pathname === "/ui") {
            clearPlaygroundStorage();
            window.location.assign("/ui");
            return;
          }
          let message = "Не удалось войти. Попробуйте ещё раз.";
          if (response.status === 401) {
            message = "Неверный ключ администратора.";
          } else if (response.status === 429) {
            message = "Слишком много попыток входа. Повторите через минуту.";
          } else if (response.status === 403) {
            message = "Сессия истекла. Обновите страницу входа.";
          }
          if (keyInput) {
            keyInput.value = "";
            keyInput.focus();
          }
          setText(errorText, message);
          setHidden(errorBox, false);
        } catch (error) {
          setText(errorText, errorMessage(error));
          setHidden(errorBox, false);
        } finally {
          setBusy(submit, false);
        }
      });
    }

    const logout = qs("[data-logout-form]");
    if (logout) {
      const submit = logout.querySelector('button[type="submit"]');
      logout.addEventListener("submit", async (event) => {
        event.preventDefault();
        setBusy(submit, true);
        try {
          const response = await submitForm(logout);
          if (response.status === 403) {
            clearPlaygroundStorage();
            showToast("Сессия уже завершена или истекла. Обновите страницу.", "warn");
            setBusy(submit, false);
            return;
          }
          clearPlaygroundStorage();
          window.location.assign("/ui/login");
        } catch (error) {
          showToast(errorMessage(error), "bad");
          setBusy(submit, false);
        }
      });
    }
  }

  // --- rate limit --------------------------------------------------------

  function updateLimitNodes(limits) {
    if (!limits) {
      return;
    }
    const mapping = {
      rpm: "rpm",
      daily: "daily_requests",
      global_rpm: "global_rpm",
      concurrency: "client_max_concurrency",
      global_concurrency: "global_max_concurrency",
    };
    for (const [name, key] of Object.entries(mapping)) {
      const node = qs(`[data-limit="${name}"]`);
      if (!node) {
        continue;
      }
      const raw = limits[key];
      node.textContent = Number(raw) === 0 ? "∞" : formatNumber(raw);
    }
  }

  function setupRateLimit() {
    const inputs = qsa("[data-rate-limit]");
    if (!inputs.length) {
      return;
    }
    const status = qs("[data-rate-limit-status]");
    const statusText = qs("[data-rate-limit-status-text]");
    const statusDetail = qs("[data-rate-limit-status-detail]");
    const warning = qs("[data-rate-limit-warning]");
    const pendingBadge = qs("[data-rate-limit-pending-badge]");
    let active = (inputs.find((input) => input.checked) || inputs[0]).value;
    let busy = false;

    // The desktop status slot is a fixed 9em one-liner so the pause switch does
    // not move (issue #143). Keep the short label short; the full sentence is
    // announced through the hidden live region and replaces the label below
    // 721px. The tooltip lives on the aria-hidden label rather than on the
    // role="status" region, so it never becomes the region's accessible name.
    function setStatus(short, full, tone) {
      setText(statusText, short);
      setText(statusDetail, full);
      if (statusText) {
        statusText.title = full;
      }
      if (status) {
        status.classList.toggle("profile-control__status--bad", tone === "bad");
      }
    }

    function syncWarning() {
      setHidden(warning, active !== "max");
    }

    syncWarning();

    async function change(input) {
      const next = input.value;
      if (busy || next === active) {
        return;
      }
      const previous = active;
      active = next;
      busy = true;
      const restoreFocus = inputs.includes(document.activeElement)
        ? document.activeElement
        : null;
      inputs.forEach((item) => {
        item.disabled = true;
      });
      setStatus("Применяем…", "Применяем профиль…");
      syncWarning();
      try {
        const data = await api("/ui/api/rate-limit", {
          method: "POST",
          json: { profile: next },
        });
        updateLimitNodes(data.client_limits);
        const partial = data.status === "partial" || (data.restart_required || []).length > 0;
        setHidden(pendingBadge, !partial);
        setHidden(qs("[data-rate-limit-hero-pending]"), !partial);
        setText(qs("[data-rate-limit-profile-badge]"), data.profile);
        setText(qs("[data-rate-limit-hero-profile]"), data.profile);
        if (partial) {
          setStatus("Частично", "Лимиты применены, но concurrency ждёт завершения активных запросов.");
          showToast("Профиль применён частично: concurrency ждёт завершения запросов", "warn");
        } else {
          setStatus(`Готово: ${data.profile}`, `Профиль ${data.profile} применён.`);
          showToast(`Профиль ${data.profile} применён`);
        }
      } catch (error) {
        const restore = inputs.find((item) => item.value === previous);
        if (restore) {
          restore.checked = true;
        }
        active = previous;
        syncWarning();
        setStatus("Ошибка", "Не удалось применить профиль.", "bad");
        showToast(errorMessage(error), "bad");
      } finally {
        busy = false;
        inputs.forEach((item) => {
          item.disabled = false;
        });
        if (restoreFocus) {
          restoreFocus.focus();
        }
      }
    }

    inputs.forEach((input) => {
      input.addEventListener("change", () => {
        void change(input);
      });
    });
  }

  // --- gateway pause -----------------------------------------------------

  function setupGatewayPause() {
    const root = qs("[data-gateway-pause]");
    if (!root) {
      return;
    }
    const input = qs("[data-gateway-pause-input]", root);
    const status = qs("[data-gateway-pause-status]", root);
    if (!input || !status) {
      return;
    }
    const strip = root.closest(".status-strip");
    const stateText = qs("[data-gateway-state]");
    const stateDot = qs("[data-gateway-state-dot]");
    let busy = false;

    function renderState(paused) {
      if (strip) {
        strip.classList.toggle("status-strip--paused", paused);
      }
      if (stateText) {
        setText(
          stateText,
          paused ? "Шлюз на паузе" : stateText.dataset.defaultLabel || "Шлюз работает",
        );
      }
      if (stateDot) {
        stateDot.className = paused
          ? "state-dot state-dot--warn"
          : stateDot.dataset.defaultClass || "state-dot state-dot--ok";
      }
    }

    async function apply(paused) {
      if (busy) {
        return;
      }
      busy = true;
      const restoreFocus = document.activeElement === input;
      input.disabled = true;
      root.setAttribute("aria-busy", "true");
      status.classList.remove("gateway-switch__status--bad");
      setText(status, paused ? "Ставим на паузу…" : "Снимаем с паузы…");
      try {
        const data = await api("/ui/api/gateway-pause", {
          method: "POST",
          json: { paused },
        });
        const actual = Boolean(data?.paused);
        input.checked = actual;
        root.dataset.paused = String(actual);
        renderState(actual);
        setText(status, actual ? "Пауза включена." : "Пауза снята.");
        showToast(actual ? "Шлюз поставлен на паузу" : "Пауза шлюза снята");
      } catch (error) {
        input.checked = !paused;
        setText(status, `Не удалось изменить паузу: ${errorMessage(error)}`);
        status.classList.add("gateway-switch__status--bad");
        showToast(`Пауза шлюза: ${errorMessage(error)}`, "bad");
      } finally {
        busy = false;
        input.disabled = false;
        root.removeAttribute("aria-busy");
        if (restoreFocus) {
          input.focus();
        }
      }
    }

    input.addEventListener("change", () => {
      void apply(input.checked);
    });
  }

  // --- providers ---------------------------------------------------------

  function setupProviders() {
    const cards = qsa("[data-provider-card]");
    const filters = qsa("[data-provider-filter]");
    const hint = qs("[data-provider-filter-hint]");
    const empty = qs("[data-provider-empty]");
    let activeFilter = "all";

    function applyFilter() {
      let visible = 0;
      cards.forEach((card) => {
        const matches = activeFilter === "all" || card.dataset.state === activeFilter;
        card.hidden = !matches;
        if (matches) {
          visible += 1;
        }
      });
      setHidden(empty, visible !== 0);
      if (hint) {
        if (activeFilter === "all") {
          hint.textContent = "";
          hint.hidden = true;
        } else {
          hint.hidden = false;
          hint.textContent = `Показано ${visible} из ${cards.length}`;
        }
      }
    }

    function updateFilterCounts() {
      const counts = { all: cards.length, healthy: 0, degraded: 0, disabled: 0 };
      cards.forEach((card) => {
        if (Object.hasOwn(counts, card.dataset.state)) {
          counts[card.dataset.state] += 1;
        }
      });
      filters.forEach((button) => {
        const key = button.getAttribute("data-provider-filter") || "all";
        setText(qs(".chip__count", button), counts[key] ?? 0);
      });
    }

    function applyMeter(card, kind, used, limit, label) {
      if (!card) {
        return;
      }
      const value = Number(used) || 0;
      const max = Number(limit) || 0;
      const meter = qs(`[data-provider-${kind}-meter]`, card);
      const text = qs(`[data-provider-${kind}-text]`, card);
      if (text) {
        text.textContent = `${value} / ${max || "∞"}`;
      }
      if (!meter) {
        return;
      }
      meter.hidden = !max;
      meter.max = max || 1;
      meter.value = max ? value : 0;
      if (max && label) {
        meter.setAttribute("aria-label", `${label}: ${value} из ${max}`);
      } else {
        meter.removeAttribute("aria-label");
      }
      meter.classList.remove("meter--warn", "meter--bad");
      if (max) {
        const percent = (value / max) * 100;
        if (percent >= 90) {
          meter.classList.add("meter--bad");
        } else if (percent >= 70) {
          meter.classList.add("meter--warn");
        }
      }
    }

    function applyBreaker(card, breaker) {
      if (!card) {
        return;
      }
      const state = breaker || {};
      const badge = qs("[data-provider-breaker]", card);
      if (badge) {
        badge.className = state.open ? "badge badge--bad" : "badge badge--ok";
        badge.textContent = state.open ? "открыт" : "закрыт";
      }
      const failures = qs("[data-provider-failures]", card);
      if (!failures) {
        return;
      }
      failures.replaceChildren(
        document.createTextNode(`ошибок подряд: ${state.consecutive_failures || 0}`),
      );
      if (state.open && state.open_for) {
        failures.append(document.createTextNode(" "));
        failures.append(create("span", "muted nowrap", `· ещё ${state.open_for} с`));
      }
    }

    function applyProviderStatus(card, provider) {
      if (!card || !provider) {
        return;
      }
      let state = "healthy";
      if (!provider.enabled) {
        state = "disabled";
      } else if (provider.breaker?.open || !provider.health?.ok) {
        state = "degraded";
      }
      card.dataset.state = state;

      const resetButton = qs("[data-provider-reset]", card);
      if (resetButton) {
        resetButton.hidden = state === "disabled" || !provider.breaker?.open;
        const empty = qs(".row-actions__empty", card);
        if (empty) {
          empty.hidden = !resetButton.hidden;
        }
      }

      const stateBadge = qs("[data-provider-state-badge]", card);
      if (stateBadge) {
        if (state === "healthy") {
          stateBadge.className = "badge badge--ok";
          stateBadge.textContent = "здоров";
        } else if (state === "disabled") {
          stateBadge.className = "badge badge--plain";
          stateBadge.textContent = "выключен";
        } else if (!provider.health?.status_code && !provider.breaker?.open) {
          stateBadge.className = "badge badge--warn";
          stateBadge.textContent = "не проверен";
        } else {
          stateBadge.className = "badge badge--warn";
          stateBadge.textContent = "проблема";
        }
      }

      const icon = qs(".provider-card__icon", card);
      if (icon) {
        icon.className = `provider-card__icon provider-card__icon--${state}`;
      }

      const health = provider.health || {};
      const healthMini = qs(".provider-card__metrics .mini", card);
      if (healthMini) {
        const healthValue = qs(".mini__value", healthMini);
        if (healthValue) {
          healthValue.replaceChildren(
            document.createTextNode(health.status_code ? String(health.status_code) : "—"),
          );
          const latency = Number(health.latency_ms);
          if (Number.isFinite(latency) && latency > 0) {
            healthValue.append(document.createTextNode(" "));
            healthValue.append(create("span", "muted", `· ${Math.round(latency)} мс`));
          }
        }
        const healthNote = qs(".mini__sub", healthMini);
        if (healthNote) {
          healthNote.textContent = health.ok
            ? "отвечает"
            : health.status_code
              ? "ошибка health"
              : "нет данных";
        }
      }

      applyBreaker(card, provider.breaker);
      applyMeter(card, "rpm", provider.rpm?.used, provider.rpm?.limit, `RPM ${provider.name}`);
      applyMeter(
        card,
        "daily",
        provider.daily?.used,
        provider.daily?.limit,
        `Суточная квота ${provider.name}`,
      );
    }

    async function refreshProviderCard(providerId, card) {
      if (!card) {
        return;
      }
      const data = await api("/ui/api/providers");
      const provider = (data?.providers || []).find((item) => item.id === providerId);
      if (!provider) {
        throw new Error("Провайдер не найден в ответе.");
      }
      applyProviderStatus(card, provider);
      updateFilterCounts();
      applyFilter();
    }

    filters.forEach((button) => {
      button.addEventListener("click", () => {
        activeFilter = button.getAttribute("data-provider-filter") || "all";
        filters.forEach((item) => {
          item.setAttribute("aria-pressed", String(item === button));
        });
        applyFilter();
      });
    });

    applyFilter();

    qsa("[data-provider-reset]").forEach((button) => {
      button.addEventListener("click", async () => {
        const providerId = button.getAttribute("data-provider-reset");
        const status = findByData("data-provider-reset-status", providerId);
        const card = button.closest("[data-provider-card]");
        setBusy(button, true);
        setText(status, "Сбрасываем…");
        try {
          await api(`/ui/api/providers/${encodeURIComponent(providerId)}/reset`, {
            method: "POST",
          });
          // Keep the reset visible even if the follow-up refresh fails.
          applyBreaker(card, { open: false, consecutive_failures: 0 });
          try {
            await refreshProviderCard(providerId, card);
            setText(status, "Сброшено: breaker, RPM и суточный счётчик.");
            showToast(`Провайдер ${providerId}: breaker и счётчики сброшены`);
          } catch (refreshError) {
            setText(
              status,
              "Сброшено, но карточку не удалось обновить. Обновите страницу.",
            );
            showToast(
              `Breaker сброшен, но свежие данные не загрузились: ${errorMessage(refreshError)}`,
              "warn",
            );
          }
        } catch (error) {
          setText(status, "Не удалось сбросить.");
          showToast(errorMessage(error), "bad");
        } finally {
          setBusy(button, false);
        }
      });
    });
  }

  // --- models ------------------------------------------------------------

  function isEditableTarget(target) {
    if (!target || !(target instanceof Element)) {
      return false;
    }
    return Boolean(target.closest("input, textarea, select, [contenteditable='true']"));
  }

  function setupModels() {
    const input = qs("[data-model-search]");
    if (!input) {
      return;
    }
    const items = qsa("[data-model-item]");
    const count = qs("[data-model-count]");
    const empty = qs("[data-model-empty]");
    const total = items.length;

    function applyFilter() {
      const query = input.value.trim().toLocaleLowerCase("ru");
      let visible = 0;
      items.forEach((item) => {
        const matches =
          !query || item.textContent.toLocaleLowerCase("ru").includes(query);
        item.hidden = !matches;
        if (matches) {
          visible += 1;
        }
      });
      if (count) {
        count.textContent = `Показано ${visible} из ${total}`;
      }
      setHidden(empty, visible !== 0);
    }

    input.addEventListener("input", applyFilter);
    input.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        input.value = "";
        applyFilter();
      }
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "/" && !isEditableTarget(event.target)) {
        event.preventDefault();
        input.focus();
      }
    });
    applyFilter();
  }

  // --- auth export -------------------------------------------------------

  function setupAuthExport() {
    const button = qs("[data-auth-export]");
    if (!button) {
      return;
    }
    const status = qs("[data-auth-export-status]");
    button.addEventListener("click", async () => {
      const confirmed = window.confirm(
        "Экспортировать auth-файлы? Копии не содержат значений токенов.",
      );
      if (!confirmed) {
        return;
      }
      setBusy(button, true);
      setText(status, "Экспортируем auth-файлы…");
      try {
        const data = await api("/ui/api/auth/export", { method: "POST" });
        const names = (data.exported || []).map((item) => `${item.provider}/${item.name}`);
        if (names.length) {
          setText(status, `Экспортировано: ${names.join(", ")}`);
          showToast(`Экспортировано файлов: ${names.length}`);
        } else {
          setText(status, "Нет файлов для экспорта.");
          showToast("Нет файлов для экспорта", "warn");
        }
      } catch (error) {
        setText(status, `Ошибка экспорта: ${errorMessage(error)}`);
        showToast(errorMessage(error), "bad");
      } finally {
        setBusy(button, false);
      }
    });
  }

  // --- logs --------------------------------------------------------------

  function levelBadge(level) {
    const value = String(level || "info");
    const badge = create("span", "badge");
    if (value === "warning") {
      badge.classList.add("badge--warn");
    } else if (value === "error" || value === "critical") {
      badge.classList.add("badge--bad");
    } else if (value === "info") {
      badge.classList.add("badge--info");
    } else {
      badge.classList.add("badge--plain");
    }
    badge.textContent = value;
    return badge;
  }

  function logRow(entry) {
    const row = create("tr", "log-row");

    const seqCell = create("td", "col-seq");
    seqCell.dataset.label = "Seq";
    seqCell.append(create("span", "seq", entry.seq));

    const timeCell = create("td", "col-time");
    timeCell.dataset.label = "Время";
    const timestamp = String(entry.ts || "");
    const time = create("time", "", timestamp.slice(11, 19));
    time.dateTime = timestamp;
    time.title = timestamp;
    timeCell.append(time);

    const levelCell = create("td", "col-level");
    levelCell.dataset.label = "Уровень";
    levelCell.append(levelBadge(entry.level));

    const loggerCell = create("td", "col-logger");
    loggerCell.dataset.label = "Логгер";
    const logger = create("code", "", entry.logger || "");
    loggerCell.append(logger);

    const messageCell = create("td", "col-message");
    messageCell.dataset.label = "Сообщение";
    const messageBox = create("div", "log-cell");
    messageBox.append(create("span", "log-message", entry.message || ""));

    const badges = create("span", "log-badges");
    if (entry.provider) {
      badges.append(create("span", "badge badge--tag", entry.provider));
    }
    if (entry.status_code) {
      badges.append(create("span", "badge badge--tag", entry.status_code));
    }
    if (entry.exception_type) {
      badges.append(create("span", "badge badge--bad", entry.exception_type));
    }
    if (badges.children.length) {
      messageBox.append(badges);
    }
    messageCell.append(messageBox);

    row.append(seqCell, timeCell, levelCell, loggerCell, messageCell);
    return row;
  }

  function setupLogs() {
    const body = qs("[data-log-endpoint]");
    if (!body) {
      return;
    }
    const endpoint = body.getAttribute("data-log-endpoint");
    const level = qs("[data-log-level]");
    const provider = qs("[data-log-provider]");
    const follow = qs("[data-log-follow]");
    const live = qs("[data-log-live]");
    const liveText = qs("[data-log-live-text]");
    const count = qs("[data-log-count]");
    const errorBox = qs("[data-log-error]");
    const errorText = qs("[data-log-error-text]");
    let after = Number(body.getAttribute("data-log-after") || "0");
    let busy = false;
    let timer = null;
    let generation = 0;
    let queued = false;

    function setLive(kind, text) {
      if (!live) {
        return;
      }
      live.classList.remove("live--paused", "live--error");
      if (kind === "paused") {
        live.classList.add("live--paused");
      } else if (kind === "error") {
        live.classList.add("live--error");
      }
      setText(liveText, text);
    }

    function updateCount() {
      if (count) {
        count.textContent = `${body.querySelectorAll("tr.log-row").length} в снимке`;
      }
    }

    function emptyRow(text) {
      body.querySelector("[data-log-empty]")?.remove();
      const row = create("tr");
      row.dataset.logEmpty = "";
      const cell = create("td");
      cell.colSpan = 5;
      const box = create("div", "empty-state empty-state--compact");
      box.append(create("strong", "", text));
      cell.append(box);
      row.append(cell);
      body.append(row);
      updateCount();
    }

    function updateLiveFromFollow() {
      if (follow && !follow.checked) {
        setLive("paused", "пауза · polling остановлен");
      } else {
        setLive("ok", "в реальном времени");
      }
    }

    async function poll(force = false) {
      if (busy) {
        if (force) {
          queued = true;
        }
        return;
      }
      if (!force && follow && !follow.checked) {
        return;
      }
      const run = generation;
      busy = true;
      try {
        const params = new URLSearchParams({ after: String(after), limit: "100" });
        if (level?.value) {
          params.set("level", level.value);
        }
        const providerValue = provider?.value.trim();
        if (providerValue) {
          params.set("provider", providerValue);
        }
        const data = await api(`${endpoint}?${params.toString()}`);
        if (run !== generation) {
          return;
        }
        setHidden(errorBox, true);
        const entries = data.entries || [];
        if (entries.length) {
          body.querySelector("[data-log-empty]")?.remove();
          entries.forEach((entry) => body.append(logRow(entry)));
          while (body.children.length > 500) {
            body.firstElementChild?.remove();
          }
        } else if (!body.querySelector("tr.log-row")) {
          emptyRow("Новых записей нет");
        }
        updateCount();
        after = Number(data.next_after ?? after);
        body.setAttribute("data-log-after", String(after));
        updateLiveFromFollow();
      } catch (error) {
        if (run === generation) {
          setLive("error", "ошибка обновления");
          setText(errorText, errorMessage(error));
          setHidden(errorBox, false);
        }
      } finally {
        busy = false;
        if (queued) {
          queued = false;
          void poll(true);
        }
      }
    }

    function reset() {
      generation += 1;
      after = 0;
      body.replaceChildren();
      emptyRow("Загружаем логи…");
      void poll(true);
    }

    level?.addEventListener("change", reset);
    provider?.addEventListener("input", () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(reset, 350);
    });
    follow?.addEventListener("change", () => {
      updateLiveFromFollow();
      if (follow.checked) {
        void poll(true);
      }
    });
    qs("[data-log-refresh]")?.addEventListener("click", () => {
      void poll(true);
    });
    qs("[data-log-clear]")?.addEventListener("click", () => {
      generation += 1;
      after = Number(body.getAttribute("data-log-after") || after);
      body.replaceChildren();
      emptyRow("Вид очищен — ждём новые записи");
      showToast("Вид очищен. Серверный буфер не изменён.", "warn");
      updateLiveFromFollow();
      void poll(true);
    });

    updateLiveFromFollow();
    void poll();
    window.setInterval(() => {
      void poll();
    }, 2000);
  }

  // --- playground --------------------------------------------------------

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
    const form = qs("#playground-form");
    if (!form) {
      return;
    }
    const endpoint = form.getAttribute("data-test-chat-endpoint");
    const model = qs("#playground-model", form);
    const prompt = qs("#playground-prompt", form);
    const maxTokens = qs("#playground-max-tokens", form);
    const submit = form.querySelector('button[type="submit"]');
    const stop = qs("[data-test-chat-stop]");
    const newChat = qs("[data-test-chat-new]");
    const statusLine = qs("[data-test-chat-status]", form);
    const statusBadge = qs("[data-test-chat-status-badge]");
    const output = qs("[data-test-chat-output]");
    const placeholder = qs("[data-chat-placeholder]");
    const errorBox = qs("[data-test-chat-error]");
    const errorText = qs("[data-test-chat-error-text]");
    const reasoningBox = qs("[data-chat-reasoning-box]");
    const reasoningOutput = qs("[data-test-chat-reasoning]");
    const reasoningCount = qs("[data-chat-reasoning-count]");
    const metaProvider = qs("[data-chat-provider]");
    const metaModel = qs("[data-chat-model]");
    const metaRequest = qs("[data-chat-request]");
    const metaConversation = qs("[data-chat-conversation]");
    const stickyBadge = qs("[data-test-chat-sticky]");
    const finishBadge = qs("[data-chat-finish]");
    const usageBox = qs("[data-test-chat-usage]");
    const usagePrompt = qs("[data-chat-prompt]");
    const usageCompletion = qs("[data-chat-completion]");
    const usageTotal = qs("[data-chat-total]");
    const promptCount = qs("[data-prompt-count]");
    const lastAnswer = qs("[data-chat-last-answer]");

    const maxMessages = 100;
    const maxMessageChars = 32000;
    const maxTotalChars = 256000;
    const conversationPattern = /^[A-Za-z0-9._:-]{1,128}$/;
    const storageKeys = {
      messages: "freeproxy.playground.messages",
      conversation: "freeproxy.playground.conversation",
      model: "freeproxy.playground.model",
      maxTokens: "freeproxy.playground.max_tokens",
    };

    let messages = [];
    let conversationId = "";
    let running = false;
    let controller = null;
    let currentAssistant = null;
    let pendingUser = null;
    let lastAssistantContent = "";
    let previousModel = model ? model.value : "";

    function readStorage(key) {
      try {
        return window.sessionStorage.getItem(key);
      } catch (error) {
        return null;
      }
    }

    function writeStorage(key, value) {
      try {
        window.sessionStorage.setItem(key, value);
      } catch (error) {
        // Private mode or a blocked storage does not break the in-memory chat.
      }
    }

    function removeStorage(key) {
      try {
        window.sessionStorage.removeItem(key);
      } catch (error) {
        // Ignore: the in-memory state stays authoritative.
      }
    }

    function randomHex(length) {
      const bytes = new Uint8Array(Math.ceil(length / 2));
      try {
        if (window.crypto && typeof window.crypto.getRandomValues === "function") {
          window.crypto.getRandomValues(bytes);
          return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0"))
            .join("")
            .slice(0, length);
        }
      } catch (error) {
        // Fall through to Math.random below.
      }
      let value = "";
      for (let index = 0; index < length; index += 1) {
        value += Math.floor(Math.random() * 16).toString(16);
      }
      return value;
    }

    function createConversationId() {
      try {
        if (window.crypto && typeof window.crypto.randomUUID === "function") {
          return `ui-${window.crypto.randomUUID()}`;
        }
      } catch (error) {
        // Fall through to a random hex id.
      }
      return `ui-${randomHex(32)}`;
    }

    function normalizeHistory(value) {
      if (!Array.isArray(value) || value.length > maxMessages) {
        return null;
      }
      const history = [];
      let total = 0;
      for (let index = 0; index < value.length; index += 1) {
        const item = value[index];
        if (!item || typeof item !== "object") {
          return null;
        }
        const role = item.role;
        const content = item.content;
        if (role !== "user" && role !== "assistant") {
          return null;
        }
        if (typeof content !== "string" || content.length > maxMessageChars) {
          return null;
        }
        if (role !== (index % 2 === 0 ? "user" : "assistant")) {
          return null;
        }
        if (role === "user" && !content.trim()) {
          return null;
        }
        total += content.length;
        if (total > maxTotalChars) {
          return null;
        }
        history.push({ role, content });
      }
      if (history.length && history[history.length - 1].role !== "assistant") {
        return null;
      }
      return history;
    }

    function lastAssistantFromMessages() {
      for (let index = messages.length - 1; index >= 0; index -= 1) {
        if (messages[index].role === "assistant") {
          return messages[index].content;
        }
      }
      return "";
    }

    function saveState() {
      // Keep the previous valid snapshot when the current history is invalid
      // or over the transport limits: a reload then restores the last good
      // conversation instead of dropping the whole transcript.
      if (normalizeHistory(messages) !== null) {
        writeStorage(storageKeys.messages, JSON.stringify(messages));
      }
      if (conversationId) {
        writeStorage(storageKeys.conversation, conversationId);
      }
      writeStorage(storageKeys.model, model ? model.value : "");
      writeStorage(storageKeys.maxTokens, maxTokens ? maxTokens.value : "");
    }

    function restoreState() {
      const storedModel = readStorage(storageKeys.model);
      if (model && storedModel) {
        const option = Array.from(model.options).find((entry) => entry.value === storedModel);
        if (option) {
          model.value = storedModel;
        } else {
          removeStorage(storageKeys.model);
        }
      }

      const storedMaxTokens = readStorage(storageKeys.maxTokens);
      if (maxTokens && storedMaxTokens !== null && /^\d+$/.test(storedMaxTokens)) {
        const value = Number(storedMaxTokens);
        const min = Number(maxTokens.min || 1);
        const max = Number(maxTokens.max || 0);
        if (Number.isInteger(value) && value >= min && (!max || value <= max)) {
          maxTokens.value = String(value);
        } else {
          removeStorage(storageKeys.maxTokens);
        }
      } else if (maxTokens && storedMaxTokens !== null) {
        removeStorage(storageKeys.maxTokens);
      }

      let restored = null;
      let invalidHistory = false;
      const rawMessages = readStorage(storageKeys.messages);
      if (rawMessages !== null) {
        try {
          restored = normalizeHistory(JSON.parse(rawMessages));
        } catch (error) {
          restored = null;
        }
        invalidHistory = restored === null;
      }
      if (restored !== null) {
        messages = restored;
      } else {
        if (rawMessages !== null) {
          removeStorage(storageKeys.messages);
        }
        messages = [];
      }
      const storedConversation = readStorage(storageKeys.conversation) || "";
      const validConversation = conversationPattern.test(storedConversation);
      if (validConversation) {
        conversationId = storedConversation;
      } else {
        if (storedConversation) {
          removeStorage(storageKeys.conversation);
        }
        conversationId = createConversationId();
      }
      previousModel = model ? model.value : "";
      renderHistory();
      updateConversationMeta();
      clearResponseMeta();
      syncPlaceholder();
      saveState();
      if (invalidHistory) {
        showError(
          "Сохранённая история Playground повреждена или превышает лимиты; диалог начат заново.",
          "история сброшена",
          "warn",
        );
      }
    }

    function setChatState(kind, text) {
      if (statusBadge) {
        statusBadge.className = `badge badge--${kind}`;
        statusBadge.textContent = text;
      }
      setText(statusLine, text);
    }

    function showError(message, statusText = "ошибка", statusKind = "bad") {
      setText(errorText, message);
      setHidden(errorBox, false);
      setChatState(statusKind, statusText);
    }

    function clearError() {
      setHidden(errorBox, true);
      setText(errorText, "");
    }

    function setSticky(value) {
      if (!stickyBadge) {
        return;
      }
      if (value === true) {
        stickyBadge.className = "badge badge--ok";
        setText(stickyBadge, "продолжение");
        stickyBadge.title = "Сервер продолжил существующий upstream-чат.";
        stickyBadge.dataset.stickyState = "reused";
      } else if (value === false) {
        stickyBadge.className = "badge badge--info";
        setText(stickyBadge, "новый чат");
        stickyBadge.title = "Сервер начал новый upstream-чат.";
        stickyBadge.dataset.stickyState = "new";
      } else {
        stickyBadge.className = "badge badge--plain";
        setText(stickyBadge, "sticky: —");
        stickyBadge.title = "Sticky-статус неизвестен: провайдер не сообщил chat_reused.";
        stickyBadge.dataset.stickyState = "unknown";
      }
    }

    function updateConversationMeta() {
      if (!metaConversation) {
        return;
      }
      const tail = conversationId.slice(-8);
      setText(metaConversation, tail ? `диалог: …${tail}` : "");
      metaConversation.title = conversationId;
      setHidden(metaConversation, !tail);
    }

    function nearBottom(node) {
      if (!node) {
        return true;
      }
      return node.scrollHeight - node.scrollTop - node.clientHeight < 90;
    }

    function scrollIfNear(node, wasNear) {
      if (node && wasNear) {
        node.scrollTop = node.scrollHeight;
      }
    }

    function appendText(node, text) {
      if (!node || !text) {
        return;
      }
      const wasNear = nearBottom(node);
      node.append(document.createTextNode(text));
      scrollIfNear(node, wasNear);
    }

    function renderAssistantText(node, value) {
      const formatter = window.FreeProxyChatFormat;
      if (formatter && typeof formatter.renderChatText === "function") {
        formatter.renderChatText(node, value, { markdown: true });
      } else if (node) {
        node.textContent = value || "";
      }
    }

    function createTurn(role, content) {
      const wasNear = nearBottom(output);
      const row = create("div", `chat-turn chat-turn--${role}`);
      row.setAttribute("data-chat-role", role);
      const head = create("div", "chat-turn__head");
      head.append(
        create("span", "chat-turn__role", role === "user" ? "Вы" : "Ассистент"),
      );
      const bubble = create("div", "chat-turn__bubble");
      const text = create("div", "chat-turn__text");
      if (content) {
        if (role === "assistant") {
          renderAssistantText(text, content);
        } else {
          text.textContent = content;
        }
      }
      bubble.append(text);
      row.append(head, bubble);
      output.append(row);
      scrollIfNear(output, wasNear);
      return { row, bubble, text, content: content || "" };
    }

    function ensureAssistantTurn() {
      if (!currentAssistant) {
        currentAssistant = createTurn("assistant", "");
        currentAssistant.row.classList.add("is-streaming");
        syncPlaceholder();
      }
      return currentAssistant;
    }

    function appendAssistant(content) {
      const turn = ensureAssistantTurn();
      const wasNear = nearBottom(output);
      turn.content += content;
      renderAssistantText(turn.text, turn.content);
      scrollIfNear(output, wasNear);
    }

    function clearReasoning() {
      setHidden(reasoningBox, true);
      if (reasoningBox) {
        reasoningBox.open = false;
      }
      setText(reasoningOutput, "");
      setText(reasoningCount, "0 символов");
    }

    function clearResponseMeta() {
      setHidden(usageBox, true);
      setText(usagePrompt, "—");
      setText(usageCompletion, "—");
      setText(usageTotal, "—");
      setHidden(metaProvider, true);
      setHidden(metaModel, true);
      setHidden(metaRequest, true);
      setHidden(finishBadge, true);
      setText(metaProvider, "");
      setText(metaModel, "");
      setText(metaRequest, "");
      setText(finishBadge, "");
      setSticky(null);
    }

    function syncPlaceholder() {
      setHidden(placeholder, Boolean(output?.children.length));
    }

    function renderHistory() {
      if (!output) {
        return;
      }
      output.replaceChildren();
      currentAssistant = null;
      pendingUser = null;
      messages.forEach((message) => {
        const turn = createTurn(message.role, message.content);
        if (message.role === "assistant" && !message.content) {
          turn.bubble.append(create("span", "chat-turn__note", "Пустой ответ"));
        }
      });
      lastAssistantContent = lastAssistantFromMessages();
      setText(lastAnswer, lastAssistantContent);
      syncPlaceholder();
    }

    function updateUsage(data) {
      setHidden(usageBox, false);
      setText(usagePrompt, data.prompt_tokens ?? "—");
      setText(usageCompletion, data.completion_tokens ?? "—");
      setText(usageTotal, data.total_tokens ?? "—");
    }

    function finalizeAssistant(reason) {
      const turn = ensureAssistantTurn();
      turn.row.classList.remove("is-streaming");
      turn.row.setAttribute("data-chat-state", "done");
      if (!turn.content) {
        turn.bubble.append(create("span", "chat-turn__note", "Пустой ответ"));
      }
      messages.push({ role: "assistant", content: turn.content });
      lastAssistantContent = turn.content;
      setText(lastAnswer, lastAssistantContent);
      currentAssistant = null;
      pendingUser = null;
      setText(finishBadge, reason);
      setHidden(finishBadge, false);
      setChatState("ok", `готово · ${reason}`);
      syncPlaceholder();
      // saveState() keeps the last valid snapshot when this turn overflowed
      // the transport limits; the warning below explains why the next request
      // would be rejected instead of silently dropping history on reload.
      saveState();
      const totalChars = messages.reduce(
        (total, message) => total + message.content.length,
        0,
      );
      if (messages.length >= maxMessages || totalChars >= maxTotalChars) {
        showError(
          "История достигла транспортного лимита UI. Начните новый диалог, иначе следующий запрос будет отклонён.",
          "лимит истории",
          "warn",
        );
      }
    }

    function rollbackTurn(promptValue, message, statusText = "ошибка", statusKind = "bad") {
      if (currentAssistant) {
        currentAssistant.row.remove();
        currentAssistant = null;
      }
      if (pendingUser) {
        pendingUser.row.remove();
        const last = messages[messages.length - 1];
        if (last && last.role === "user" && last.content === pendingUser.content) {
          messages.pop();
        }
        pendingUser = null;
      }
      clearReasoning();
      clearResponseMeta();
      lastAssistantContent = lastAssistantFromMessages();
      setText(lastAnswer, lastAssistantContent);
      syncPlaceholder();
      saveState();
      showError(message, statusText, statusKind);
      if (prompt) {
        // Never drop either the sent question or a draft typed while the
        // stream was running: keep both, sent question first.
        const draft = prompt.value;
        if (draft.trim() && draft.trim() !== promptValue) {
          prompt.value = `${promptValue}\n\n${draft}`;
        } else {
          prompt.value = promptValue;
        }
        setText(promptCount, formatNumber(prompt.value.length));
        prompt.focus();
      }
    }

    function requestedMaxTokens() {
      const value = Number(maxTokens?.value);
      if (Number.isInteger(value) && value > 0) {
        return value;
      }
      const fallback = Number(maxTokens?.getAttribute("max"));
      return Number.isInteger(fallback) && fallback > 0 ? Math.min(fallback, 256) : 256;
    }

    function setRunning(value) {
      running = value;
      setBusy(submit, value);
      if (stop) {
        stop.hidden = !value;
        stop.disabled = false;
      }
      if (newChat) {
        newChat.disabled = value;
      }
      if (model) {
        model.disabled = value;
      }
      if (maxTokens) {
        maxTokens.disabled = value;
      }
    }

    function confirmNewConversation() {
      // Ask before clearing anything the user would lose: the transcript, an
      // unsent draft, or both. Returning true is a no-op when nothing exists.
      const hasHistory = messages.length > 0;
      const hasDraft = Boolean(prompt && prompt.value.trim());
      if (!hasHistory && !hasDraft) {
        return true;
      }
      const target = hasHistory
        ? hasDraft
          ? "История диалога и черновик будут очищены."
          : "Текущая история будет очищена."
        : "Черновик будет очищен.";
      return window.confirm(`Начать новый диалог? ${target}`);
    }

    function startNewConversation(options = {}) {
      if (running) {
        return false;
      }
      if (options.confirm !== false && !confirmNewConversation()) {
        return false;
      }
      messages = [];
      currentAssistant = null;
      pendingUser = null;
      conversationId = createConversationId();
      if (output) {
        output.replaceChildren();
      }
      clearReasoning();
      clearResponseMeta();
      clearError();
      setChatState("info", "ожидание");
      updateConversationMeta();
      lastAssistantContent = "";
      setText(lastAnswer, "");
      syncPlaceholder();
      if (prompt) {
        prompt.value = "";
        setText(promptCount, "0");
        prompt.focus();
      }
      previousModel = model ? model.value : "";
      saveState();
      return true;
    }

    function handleEvent(event) {
      if (!event) {
        return false;
      }
      const data = event.data || {};
      if (event.event === "meta") {
        setText(metaProvider, data.provider || "");
        setText(metaModel, data.model || "");
        setText(
          metaRequest,
          data.request_id ? `request_id: ${data.request_id}` : "",
        );
        setHidden(metaProvider, !data.provider);
        setHidden(metaModel, !data.model);
        setHidden(metaRequest, !data.request_id);
        setSticky(data.chat_reused);
        setChatState("info", "поток открыт");
      } else if (event.event === "delta") {
        const content = data.content || "";
        if (content) {
          setHidden(placeholder, true);
          appendAssistant(content);
        }
      } else if (event.event === "reasoning") {
        const content = data.content || "";
        if (content) {
          setHidden(reasoningBox, false);
          setHidden(placeholder, true);
          appendText(reasoningOutput, content);
          const length = (reasoningOutput.textContent || "").length;
          setText(reasoningCount, `${formatNumber(length)} символов`);
        }
      } else if (event.event === "usage") {
        updateUsage(data);
      } else if (event.event === "done") {
        finalizeAssistant(data.finish_reason || "stop");
        return true;
      } else if (event.event === "error") {
        const code = data.code ? ` (${data.code})` : "";
        throw new Error(`${data.message || "Ошибка upstream"}${code}`);
      }
      return false;
    }

    function parseAndHandle(block) {
      return handleEvent(parseSseBlock(block));
    }

    async function stopStream() {
      if (!controller) {
        return;
      }
      if (stop) {
        stop.disabled = true;
      }
      controller.abort();
    }

    stop?.addEventListener("click", () => {
      void stopStream();
    });

    newChat?.addEventListener("click", () => {
      startNewConversation();
    });

    model?.addEventListener("change", () => {
      if (running) {
        model.value = previousModel;
        return;
      }
      const nextModel = model.value;
      if (messages.length) {
        if (!confirmNewConversation()) {
          model.value = previousModel;
          return;
        }
        previousModel = nextModel;
        startNewConversation({ confirm: false });
      } else {
        previousModel = nextModel;
        saveState();
      }
    });

    maxTokens?.addEventListener("change", () => {
      saveState();
    });

    prompt?.addEventListener("input", () => {
      setText(promptCount, formatNumber((prompt.value || "").length));
    });

    prompt?.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
        event.preventDefault();
        form.requestSubmit();
      }
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && running) {
        void stopStream();
      }
    });

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (running) {
        return;
      }
      if (!form.reportValidity()) {
        return;
      }
      const promptValue = prompt.value.trim();
      if (!promptValue) {
        showError("Промпт не должен быть пустым.");
        prompt.focus();
        return;
      }
      if (messages.length >= maxMessages) {
        showError(
          "История достигла лимита в 100 сообщений. Начните новый диалог.",
        );
        return;
      }
      const totalChars =
        messages.reduce((total, message) => total + message.content.length, 0) +
        promptValue.length;
      if (totalChars > maxTotalChars) {
        showError(
          "История диалога длиннее 256 000 символов. Начните новый диалог.",
        );
        return;
      }
      if (!conversationPattern.test(conversationId)) {
        conversationId = createConversationId();
        updateConversationMeta();
      }

      clearError();
      clearReasoning();
      clearResponseMeta();
      setChatState("info", "отправляем…");
      const userTurn = createTurn("user", promptValue);
      messages.push({ role: "user", content: promptValue });
      pendingUser = { row: userTurn.row, content: promptValue };
      syncPlaceholder();
      prompt.value = "";
      setText(promptCount, "0");

      setRunning(true);
      controller = new AbortController();
      let reader = null;
      let completed = false;

      async function closeReader() {
        if (!reader || completed) {
          return;
        }
        try {
          await reader.cancel();
        } catch (error) {
          // The stream is already closed or aborted.
        } finally {
          completed = true;
          reader = null;
        }
      }

      try {
        const response = await fetch(endpoint, {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "Content-Type": "application/json",
            "X-CSRF-Token": csrfToken,
            Accept: "text/event-stream",
          },
          body: JSON.stringify({
            model: model ? model.value : "",
            messages: messages.map(({ role, content }) => ({ role, content })),
            conversation_id: conversationId,
            max_tokens: requestedMaxTokens(),
          }),
          signal: controller.signal,
        });

        if (!response.ok) {
          let payload = null;
          try {
            payload = await response.json();
          } catch (error) {
            payload = null;
          }
          if (isSessionExpired(response, payload)) {
            // Do not fall through to rollbackTurn(): it calls saveState(),
            // which would write this tab's private history back into
            // sessionStorage right after expireSession() cleared it.
            expireSession();
            return;
          }
          throw new Error(payload?.error?.message || `HTTP ${response.status}`);
        }
        if (!response.body) {
          throw new Error("Сервер не вернул поток ответа.");
        }

        ensureAssistantTurn();
        reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        let terminal = false;

        while (!terminal) {
          const { value, done } = await reader.read();
          if (done) {
            break;
          }
          buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");
          let index = buffer.indexOf("\n\n");
          while (index >= 0) {
            const block = buffer.slice(0, index);
            buffer = buffer.slice(index + 2);
            if (parseAndHandle(block)) {
              terminal = true;
              break;
            }
            index = buffer.indexOf("\n\n");
          }
        }

        if (!terminal) {
          buffer += decoder.decode();
          if (buffer.trim() && parseAndHandle(buffer)) {
            terminal = true;
          }
        }
        if (!terminal) {
          throw new Error("Поток завершён без финального события.");
        }
        // UITestChatStream sees the upstream [DONE], drains the inner gateway
        // to EOF after [DONE], and only then emits the UI done event, so sticky
        // commit, native delete and success metrics are already done. Cancelling
        // the remaining HTTP response is therefore safe.
        await closeReader();
      } catch (error) {
        if (error && error.name === "AbortError") {
          rollbackTurn(
            promptValue,
            "Запрос остановлен. Сообщение возвращено в поле ввода.",
            "остановлено",
            "warn",
          );
        } else {
          const message =
            error instanceof TypeError
              ? "Не удалось связаться с сервером. Проверьте, что freeproxy запущен."
              : errorMessage(error);
          rollbackTurn(promptValue, message);
        }
      } finally {
        await closeReader();
        setRunning(false);
        controller = null;
        if (output?.children.length) {
          setHidden(placeholder, true);
        }
      }
    });

    restoreState();
  }

  // --- OpenCode ----------------------------------------------------------

  function highlightLine(fragment, line) {
    const append = (value, className) => {
      if (!value) {
        return;
      }
      if (className) {
        const span = create("span", className, value);
        fragment.append(span);
      } else {
        fragment.append(document.createTextNode(value));
      }
    };

    let index = 0;
    while (index < line.length) {
      const char = line[index];
      if (char === "/" && line[index + 1] === "/") {
        append(line.slice(index), "tok-comment");
        break;
      }
      if (char === '"') {
        let end = index + 1;
        let escaped = false;
        while (end < line.length) {
          const current = line[end];
          if (escaped) {
            escaped = false;
          } else if (current === "\\") {
            escaped = true;
          } else if (current === '"') {
            end += 1;
            break;
          }
          end += 1;
        }
        const token = line.slice(index, end);
        let lookahead = end;
        while (lookahead < line.length && /\s/.test(line[lookahead])) {
          lookahead += 1;
        }
        append(token, line[lookahead] === ":" ? "tok-key" : "tok-string");
        index = end;
        continue;
      }
      if (char === "-" || (char >= "0" && char <= "9")) {
        let end = index + 1;
        while (end < line.length && /[0-9.eE+-]/.test(line[end])) {
          end += 1;
        }
        append(line.slice(index, end), "tok-number");
        index = end;
        continue;
      }
      if (/[A-Za-z_$]/.test(char)) {
        let end = index + 1;
        while (end < line.length && /[A-Za-z0-9_$]/.test(line[end])) {
          end += 1;
        }
        const word = line.slice(index, end);
        append(word, /^(true|false|null)$/.test(word) ? "tok-literal" : "");
        index = end;
        continue;
      }
      if ("{}[],:".includes(char)) {
        append(char, "tok-punct");
        index += 1;
        continue;
      }
      append(char);
      index += 1;
    }
  }

  function highlightJsonc(code) {
    const text = code.textContent || "";
    if (!text) {
      return;
    }
    try {
      const lines = text.split("\n");
      const fragment = document.createDocumentFragment();
      lines.forEach((line, index) => {
        highlightLine(fragment, line);
        if (index < lines.length - 1) {
          fragment.append(document.createTextNode("\n"));
        }
      });
      code.replaceChildren(fragment);
    } catch (error) {
      // Keep the plain text fallback if highlighting fails.
    }
  }

  function setupOpencode() {
    const root = qs("#opencode-config");
    if (!root) {
      return;
    }
    const code = qs("[data-opencode-code]", root) || root;
    const endpoint = root.getAttribute("data-opencode-endpoint");
    const status = qs("[data-opencode-status]");
    const copy = qs("[data-opencode-copy]");
    const download = qs("[data-opencode-download]");
    const raw = code.textContent || "";

    highlightJsonc(code);

    copy?.addEventListener("click", async () => {
      try {
        await copyText(raw);
        setText(status, "Конфиг скопирован.");
        showToast("Конфиг скопирован в буфер обмена");
      } catch (error) {
        setText(status, "Не удалось скопировать конфиг.");
        showToast(errorMessage(error), "bad");
      }
    });

    download?.addEventListener("click", async () => {
      setBusy(download, true);
      try {
        const data = await api(endpoint);
        const blob = new Blob([data.content || ""], {
          type: "application/json;charset=utf-8",
        });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = data.filename || "opencode.jsonc";
        document.body.appendChild(link);
        link.click();
        link.remove();
        URL.revokeObjectURL(url);
        setText(status, `Файл ${data.filename || "opencode.jsonc"} скачан.`);
        showToast("Конфиг скачан");
      } catch (error) {
        setText(status, "Не удалось скачать конфиг.");
        showToast(errorMessage(error), "bad");
      } finally {
        setBusy(download, false);
      }
    });
  }

  // --- init --------------------------------------------------------------

  function main() {
    setupTheme();
    setupNavigation();
    setupCopyButtons();
    setupAuthForms();
    setupRateLimit();
    setupGatewayPause();
    setupProviders();
    setupModels();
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
})();
