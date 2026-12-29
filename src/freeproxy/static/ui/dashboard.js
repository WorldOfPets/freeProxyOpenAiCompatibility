import { apiGet, apiPost } from "./api.js";
import { isDesktopRuntime } from "./desktop-ipc.js";
import { subscribeGateway, updateGateway } from "./state.js";
import {
  clear,
  createCopyControl,
  el,
  formatDuration,
  makeButton,
  qs,
  setBusy,
} from "./ui.js";

function statusPill(state, label) {
  return el("span", { className: "status-pill", attrs: { "data-state": state } }, [
    el("span", { className: "status-pill__dot", attrs: { "aria-hidden": "true" } }),
    el("span", { className: "status-pill__label", text: label }),
  ]);
}

function buildLoading() {
  return el("div", {}, [
    el("span", { className: "visually-hidden", text: "Загрузка…" }),
    el("div", { className: "dashboard-layout", attrs: { "aria-hidden": "true" } }, [
      el("div", { className: "dashboard-main" }, [
        el("div", { className: "skeleton skeleton--block-88" }),
        el("div", { className: "skeleton-list" }, [
          el("div", { className: "skeleton skeleton--row-56" }),
          el("div", { className: "skeleton skeleton--row-56" }),
          el("div", { className: "skeleton skeleton--row-56" }),
        ]),
      ]),
      el("div", { className: "dashboard-aside" }, [
        el("div", { className: "skeleton skeleton--block-160" }),
      ]),
    ]),
  ]);
}

function factRow(label, valueNode) {
  return el("div", { className: "facts__row" }, [
    el("dt", { text: label }),
    el("dd", {}, valueNode),
  ]);
}

function providerCounts(overview) {
  const providers = overview.providers || {};
  const total = Math.max(0, Number(providers.total) || 0);
  const enabled = Math.max(0, Number(providers.enabled) || 0);
  const healthy = Math.max(0, Number(providers.healthy) || 0);
  let checked;
  if (providers.checked !== undefined && providers.checked !== null) {
    checked = Math.max(0, Number(providers.checked) || 0);
  } else if (providers.unchecked !== undefined && providers.unchecked !== null) {
    checked = Math.max(0, enabled - Math.max(0, Number(providers.unchecked) || 0));
  } else {
    checked = healthy > 0 ? enabled : 0;
  }
  return { total, enabled, healthy, checked };
}

function authConfigured(overview) {
  const providers = overview.providers || {};
  const auth = overview.auth || {};
  if (providers.auth_required !== undefined && providers.auth_required !== null) {
    const authRequired = Math.max(0, Number(providers.auth_required) || 0);
    if (authRequired === 0) {
      return true;
    }
  }
  const configured = Number(auth.configured) || 0;
  return configured > 0 || auth.giga === "SET";
}

function serviceStatusText(overview) {
  const { total, enabled, healthy, checked } = providerCounts(overview);
  if (total === 0 || enabled === 0) {
    return "Не настроены";
  }
  if (!authConfigured(overview)) {
    return "Вход не выполнен";
  }
  if (checked === 0) {
    return "Проверка не выполнялась";
  }
  return `Готовы ${healthy} из ${enabled}`;
}

function needsSetup(overview) {
  const { total, enabled, healthy, checked } = providerCounts(overview);
  if (total === 0 || enabled === 0) {
    return true;
  }
  if (!authConfigured(overview)) {
    return true;
  }
  return checked > 0 && healthy === 0;
}

function browserStatus(overview) {
  const browser = overview.browser;
  if (!browser || typeof browser.available !== "boolean") {
    return "Не проверялось";
  }
  return browser.available ? "Найден" : "Не найден";
}

function readinessSummary(payload) {
  const health = payload && payload.health ? payload.health : {};
  const readyz = payload && payload.readyz ? payload.readyz : {};
  const healthText = health.status === "ok" ? "ок" : "нет данных";
  const status = typeof readyz.status === "string" ? readyz.status : "";
  let readyzText;
  let state;
  if (status === "ready") {
    readyzText = "готов";
    state = "ready";
  } else if (status === "paused") {
    readyzText = "не готов — шлюз на паузе";
    state = "paused";
  } else if (status === "not_ready") {
    const providers =
      readyz.providers && typeof readyz.providers === "object" && !Array.isArray(readyz.providers)
        ? readyz.providers
        : null;
    if (providers === null) {
      readyzText = "не готов — нет данных";
    } else if (Object.keys(providers).length === 0) {
      readyzText = "не готов — нет включённых сервисов";
    } else {
      readyzText = "не готов — сервисы недоступны";
    }
    state = "not_ready";
  } else {
    readyzText = "нет данных";
    state = "error";
  }
  return {
    state,
    text: `/health: ${healthText} · /readyz: ${readyzText}`,
  };
}

function opencodeStatus(status) {
  if (!status) {
    return "Не проверялось";
  }
  return status.found ? "Найден" : "Не найден";
}

function whatNextRow(title, status, href, statusClass) {
  return el("li", { className: "home-row" }, [
    el("div", { className: "home-row__body" }, [
      el("span", { className: "home-row__title", text: title }),
      el("span", { className: `home-row__status state-text ${statusClass || ""}`, text: status }),
    ]),
    el("a", { className: "button button--secondary row-action", href, text: "Открыть" }),
  ]);
}

export function initDashboard() {
  const screen = qs('[data-screen="dashboard"]');
  if (!screen) {
    return;
  }
  const primary = qs("[data-dashboard-primary]", screen);
  const root = qs("[data-dashboard-root]", screen);
  let currentOverview = null;
  let renderedPaused = null;
  let ready = false;
  let lastGatewayStatus = null;
  let lastGatewayPaused = null;
  let requestReadiness = null;

  const renderLoading = () => {
    ready = false;
    currentOverview = null;
    renderedPaused = null;
    lastGatewayStatus = null;
    lastGatewayPaused = null;
    requestReadiness = null;
    clear(root);
    root.setAttribute("aria-busy", "true");
    root.append(buildLoading());
    if (primary) {
      clear(primary);
      primary.append(el("span", { className: "skeleton skeleton--button", attrs: { "aria-hidden": "true" } }));
    }
  };

  const load = async () => {
    renderLoading();
    try {
      const [overview, opencode] = await Promise.all([
        apiGet("/ui/api/overview"),
        apiGet("/ui/api/opencode/status").catch(() => null),
      ]);
      render(overview, opencode);
    } catch (error) {
      renderError(error);
    }
  };

  const renderError = () => {
    ready = false;
    currentOverview = null;
    renderedPaused = null;
    lastGatewayStatus = null;
    lastGatewayPaused = null;
    requestReadiness = null;
    root.setAttribute("aria-busy", "false");
    clear(root);
    if (primary) {
      clear(primary);
    }
    const message = el("div", { className: "inline-error", attrs: { role: "alert" } }, [
      el("strong", { text: "Не удалось получить состояние шлюза." }),
      el("p", { text: "Проверьте, что он запущен, и повторите." }),
    ]);
    const retry = makeButton({
      label: "Повторить",
      className: "button button--secondary",
      spinner: true,
    });
    retry.addEventListener("click", load);
    message.append(retry);
    root.append(message);
  };

  const resumeFromHome = async (button) => {
    setBusy(button, true);
    const existing = root.querySelector("[data-dashboard-pause-error]");
    if (existing) {
      existing.remove();
    }
    try {
      const result = await apiPost("/ui/api/gateway-pause", { paused: false });
      const paused = Boolean(result && result.paused);
      if (currentOverview) {
        currentOverview.gateway_paused = paused;
      }
      updateGateway({
        online: true,
        paused,
        status: paused ? "paused" : "ok",
      });
    } catch (error) {
      const notice = el("div", {
        className: "inline-error",
        attrs: { role: "alert", "data-dashboard-pause-error": true },
      }, [
        el("strong", { text: "Не удалось изменить паузу." }),
        el("p", { text: error && error.message ? error.message : "Проверьте связь со шлюзом и повторите." }),
      ]);
      root.prepend(notice);
    } finally {
      if (button.isConnected) {
        setBusy(button, false);
      }
    }
  };

  const renderPrimary = (paused) => {
    if (!primary || !currentOverview) {
      return;
    }
    clear(primary);
    if (paused) {
      const resume = makeButton({
        label: "Продолжить работу",
        className: "button button--primary",
        spinner: true,
      });
      resume.addEventListener("click", () => resumeFromHome(resume));
      primary.append(resume);
    } else if (needsSetup(currentOverview)) {
      primary.append(
        el("a", { className: "button button--primary", href: "/ui/providers", text: "Открыть сервисы" }),
      );
    } else {
      primary.append(
        el("a", { className: "button button--primary", href: "/ui/playground", text: "Открыть чат" }),
      );
    }
  };

  const applyGateway = (snapshot) => {
    if (!ready || !currentOverview) {
      return;
    }
    const status = snapshot && typeof snapshot.status === "string" ? snapshot.status : "";
    const paused = Boolean(snapshot && snapshot.paused);
    if (
      status !== "checking" &&
      (status !== lastGatewayStatus || paused !== lastGatewayPaused)
    ) {
      lastGatewayStatus = status;
      lastGatewayPaused = paused;
      if (requestReadiness) {
        requestReadiness(false);
      }
    }
    const pill = root.querySelector("[data-home-status-pill]");
    const label = pill ? pill.querySelector(".status-pill__label") : null;
    if (!pill || !label) {
      return;
    }
    if (isDesktopRuntime() && snapshot && snapshot.pillLabel) {
      pill.dataset.state = snapshot.pillState || "checking";
      label.textContent = snapshot.pillLabel;
      const note = root.querySelector("[data-home-status-note]");
      if (note && snapshot.detail) {
        if (note.textContent !== snapshot.detail) {
          note.textContent = snapshot.detail;
        }
        if (note.title !== snapshot.detail) {
          note.title = snapshot.detail;
        }
      }
      if (snapshot.status !== "ok" && snapshot.status !== "paused") {
        return;
      }
    }
    if (snapshot && snapshot.status === "offline") {
      pill.dataset.state = "bad";
      label.textContent = "Нет связи";
      return;
    }
    pill.dataset.state = paused ? "warn" : "ok";
    label.textContent = paused ? "На паузе" : "Работает";
    if (isDesktopRuntime() && snapshot && snapshot.pillLabel) {
      pill.dataset.state = snapshot.pillState || pill.dataset.state;
      label.textContent = snapshot.pillLabel;
    }
    if (paused !== renderedPaused) {
      renderedPaused = paused;
      currentOverview.gateway_paused = paused;
      renderPrimary(paused);
    }
  };

  const render = (overview, opencode) => {
    currentOverview = overview;
    const paused = Boolean(overview && overview.gateway_paused);
    renderedPaused = paused;
    renderPrimary(paused);

    const apiUrl = `${window.location.origin && window.location.origin !== "null" ? window.location.origin : ""}/v1`;
    const apiCopy = createCopyControl(apiUrl, "Скопировать адрес API");
    const homePill = statusPill(paused ? "warn" : "ok", paused ? "На паузе" : "Работает");
    homePill.setAttribute("data-home-status-pill", "");

    const readinessState = el("span", {
      className: "home-readiness__state",
      text: "Проверяем готовность…",
      attrs: { "data-readiness-state": "loading", "aria-live": "polite" },
    });
    const readinessButton = makeButton({
      label: "Проверить",
      className: "button button--secondary button--sm",
      spinner: true,
      attrs: { "data-readiness-check": true },
    });
    const readinessLine = el("div", {
      className: "home-readiness",
      attrs: { "data-readiness-line": true, "data-state": "loading" },
    }, [readinessState, readinessButton]);
    let readinessBusy = false;
    let readinessPending = false;
    let readinessSeq = 0;
    const setReadiness = (state, text) => {
      readinessLine.dataset.state = state;
      readinessState.dataset.readinessState = state;
      readinessState.textContent = text;
      readinessState.title = text;
    };
    const loadReadiness = async (force = false) => {
      if (readinessBusy) {
        if (!force) {
          readinessPending = true;
        }
        return;
      }
      readinessBusy = true;
      readinessPending = false;
      const seq = ++readinessSeq;
      setBusy(readinessButton, true);
      setReadiness("loading", "Проверяем готовность…");
      try {
        const path = force ? "/ui/api/readiness?force=1" : "/ui/api/readiness";
        const data = await apiGet(path);
        if (!readinessLine.isConnected || seq !== readinessSeq) {
          return;
        }
        const summary = readinessSummary(data);
        setReadiness(summary.state, summary.text);
      } catch (error) {
        if (!readinessLine.isConnected || seq !== readinessSeq) {
          return;
        }
        setReadiness("error", "/health: нет данных · /readyz: ошибка проверки");
      } finally {
        if (seq === readinessSeq) {
          readinessBusy = false;
          if (readinessButton.isConnected) {
            setBusy(readinessButton, false);
          }
          if (readinessPending && readinessLine.isConnected) {
            readinessPending = false;
            loadReadiness(false);
          }
        }
      }
    };
    requestReadiness = loadReadiness;
    readinessButton.addEventListener("click", () => loadReadiness(true));

    const statusBlock = el("section", {
      className: "panel home-status",
      attrs: { "aria-label": "Состояние шлюза" },
    }, [
      el("div", { className: "home-status__head" }, [
        homePill,
        el("p", {
          className: "home-status__note",
          text: "Работает в фоне, окно можно закрыть.",
          attrs: {
            "data-home-status-note": true,
            title: "Работает в фоне, окно можно закрыть.",
          },
        }),
      ]),
      el("div", { className: "home-api" }, [
        el("span", { className: "home-api__label", text: "Адрес API" }),
        el("code", { text: apiUrl }),
        apiCopy.wrapper,
      ]),
      readinessLine,
    ]);

    const flow = el("section", { className: "section", attrs: { "aria-labelledby": "home-flow-title" } }, [
      el("div", { className: "section-head" }, [el("h2", { text: "Что дальше", attrs: { id: "home-flow-title" } })]),
      el("ul", { className: "home-flow", attrs: { role: "list" } }, [
        whatNextRow("Сервисы", serviceStatusText(overview), "/ui/providers"),
        whatNextRow("Chrome", browserStatus(overview), "/ui/settings"),
        whatNextRow("OpenCode", opencodeStatus(opencode), "/ui/opencode"),
      ]),
    ]);

    const firstCopy = createCopyControl("POST /v1/chat/completions", "Скопировать путь запроса");
    const firstRequest = el("section", {
      className: "section",
      attrs: { "aria-labelledby": "home-first-title" },
    }, [
      el("div", { className: "section-head" }, [
        el("h2", { text: "Первый запрос", attrs: { id: "home-first-title" } }),
      ]),
      el("div", { className: "panel home-first-request" }, [
        el("p", { text: "Ключ хранится на компьютере и не показывается. В OpenCode он подставляется сам." }),
        el("div", { className: "command" }, [
          el("code", { text: "POST /v1/chat/completions" }),
          firstCopy.wrapper,
        ]),
      ]),
    ]);

    const passportFacts = el("dl", { className: "facts" }, [
      factRow("Версия", overview.version ? el("span", { text: String(overview.version) }) : el("span", { className: "muted", text: "Нет данных" })),
      factRow("Среда", overview.environment ? el("code", { text: String(overview.environment) }) : el("span", { className: "muted", text: "Нет данных" })),
      factRow(
        "Работает",
        overview.uptime_seconds !== undefined && overview.uptime_seconds !== null
          ? el("span", { className: "num", text: formatDuration(overview.uptime_seconds) })
          : el("span", { className: "muted", text: "Нет данных" }),
      ),
      factRow(
        "Модель по умолчанию",
        overview.default_alias
          ? el("code", { text: String(overview.default_alias) })
          : el("span", { className: "muted", text: "Нет данных" }),
      ),
    ]);
    const passport = el("aside", { className: "panel passport", attrs: { "aria-labelledby": "home-passport-title" } }, [
      el("h2", { text: "Паспорт", attrs: { id: "home-passport-title" } }),
      passportFacts,
    ]);

    root.setAttribute("aria-busy", "false");
    clear(root);
    root.append(
      el("div", { className: "dashboard-layout" }, [
        el("div", { className: "dashboard-main" }, [statusBlock, flow, firstRequest]),
        el("div", { className: "dashboard-aside" }, [passport]),
      ]),
    );
    ready = true;
    lastGatewayStatus = paused ? "paused" : "ok";
    lastGatewayPaused = paused;
    updateGateway({
      online: true,
      paused,
      status: paused ? "paused" : "ok",
      overview,
    });
    loadReadiness();
  };

  subscribeGateway(applyGateway);
  load();
}
