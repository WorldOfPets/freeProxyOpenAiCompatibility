import { apiGet } from "./api.js";
import {
  clear,
  createCopyControl,
  el,
  iconNode,
  makeButton,
  qs,
} from "./ui.js";

function skeletonMarkup() {
  return el("div", {}, [
    el("span", { className: "visually-hidden", text: "Загрузка…" }),
    el("div", { className: "skeleton-list", attrs: { "aria-hidden": "true" } }, [
      el("div", { className: "skeleton skeleton--row-64" }),
      el("div", { className: "skeleton skeleton--row-64" }),
      el("div", { className: "skeleton skeleton--row-64" }),
      el("div", { className: "skeleton skeleton--row-44" }),
      el("div", { className: "skeleton skeleton--row-44" }),
      el("div", { className: "skeleton skeleton--row-44" }),
      el("div", { className: "skeleton skeleton--row-44" }),
      el("div", { className: "skeleton skeleton--row-44" }),
      el("div", { className: "skeleton skeleton--row-44" }),
    ]),
  ]);
}

function isDirectModel(model) {
  if (!model || typeof model !== "object") {
    return false;
  }
  if (model.provider === "auto") {
    return false;
  }
  if (Array.isArray(model.routing) ? model.routing.length > 0 : Boolean(model.routing)) {
    return false;
  }
  return true;
}

export function initModels() {
  const screen = qs('[data-screen="models"]');
  if (!screen) {
    return;
  }
  const root = qs("[data-models-root]", screen);
  let models = [];
  let aliases = [];
  let defaultAlias = "";
  let filterValue = "";
  let modelsList = null;
  let countNode = null;
  let filterInput = null;

  const renderSkeleton = () => {
    root.setAttribute("aria-busy", "true");
    clear(root);
    root.append(skeletonMarkup());
  };

  const renderError = () => {
    root.setAttribute("aria-busy", "false");
    clear(root);
    const box = el("div", { className: "inline-error", attrs: { role: "alert" } }, [
      el("strong", { text: "Не удалось загрузить модели." }),
      el("p", { text: "Проверьте соединение со шлюзом и повторите." }),
    ]);
    const retry = makeButton({ label: "Повторить", spinner: true });
    retry.addEventListener("click", load);
    box.append(retry);
    root.append(box);
  };

  const renderEmpty = () => {
    root.setAttribute("aria-busy", "false");
    clear(root);
    root.append(
      el("section", { className: "empty-state" }, [
        el("h2", { text: "Моделей пока нет" }),
        el("p", { text: "Проверьте, что сервисы настроены и включены." }),
        el("a", { className: "button button--secondary", href: "/ui/providers", text: "Открыть сервисы" }),
      ]),
    );
  };

  const renderAliases = () => {
    const list = el("ul", { className: "sheet-list", attrs: { role: "list" } });
    if (!aliases.length) {
      list.append(
        el("li", { className: "sheet-row" }, [
          el("p", { className: "provider-row__meta", text: "Алиасов нет. Запасные модели не настроены." }),
        ]),
      );
    }
    for (const alias of aliases) {
      const name = String(alias.name || "");
      const targets = Array.isArray(alias.targets) ? alias.targets.map(String) : [];
      const chain = el("div", { className: "alias-chain", attrs: { "aria-label": "Порядок fallback" } });
      if (!targets.length) {
        chain.append(el("span", { className: "muted", text: "Запасных нет" }));
      } else {
        targets.forEach((target, index) => {
          if (index > 0) {
            chain.append(el("span", { className: "alias-chain__arrow", attrs: { "aria-hidden": "true" } }, [
              iconNode("arrow", 13),
            ]));
          }
          chain.append(el("code", { text: target }));
        });
        if (targets.length <= 1) {
          chain.append(el("span", { className: "alias-note", text: "Запасных нет" }));
        }
      }
      const copy = createCopyControl(name, `Скопировать алиас ${name}`);
      const main = el("div", { className: "alias-row__main" }, [
        el("div", { className: "alias-row__name" }, [
          el("code", { text: name }),
          name === defaultAlias ? el("span", { className: "tag", text: "по умолчанию" }) : null,
        ]),
        chain,
      ]);
      list.append(
        el("li", { className: "alias-row" }, [
          main,
          el("div", { className: "alias-controls" }, [copy.wrapper]),
        ]),
      );
    }
    return el("section", {
      className: "section models-section",
      attrs: { "aria-labelledby": "aliases-title" },
    }, [
      el("div", { className: "section-head" }, [
        el("h2", { text: "Алиасы", attrs: { id: "aliases-title" } }),
        el("span", { className: "muted", text: "Порядок слева направо" }),
      ]),
      list,
      el("p", {
        className: "field__hint section-note",
        text: "Если первый сервис недоступен, шлюз пробует следующий.",
      }),
    ]);
  };

  const buildModelRow = (model) => {
    const id = String(model.id || "");
    const copy = createCopyControl(id, `Скопировать ID ${id}`);
    const provider = String(model.provider || "");
    return el("li", { className: "model-row" }, [
      el("div", { className: "model-id" }, [
        el("span", { className: "cell-label", text: "Модель" }),
        el("code", { text: id }),
        copy.wrapper,
      ]),
      el("div", { className: "model-provider" }, [
        el("span", { className: "cell-label", text: "Сервис" }),
        el("span", { className: "tag", text: provider || "—" }),
      ]),
    ]);
  };

  const renderModelsList = () => {
    if (!modelsList) {
      return;
    }
    clear(modelsList);
    const query = filterValue.trim().toLowerCase();
    const filtered = query
      ? models.filter((model) => {
          const id = String(model.id || "").toLowerCase();
          const provider = String(model.provider || "").toLowerCase();
          return id.includes(query) || provider.includes(query);
        })
      : models;
    if (countNode) {
      countNode.textContent = `Показано ${filtered.length} из ${models.length}`;
    }
    if (!filtered.length) {
      const reset = makeButton({
        label: "Сбросить",
        className: "button button--secondary",
      });
      reset.addEventListener("click", () => {
        filterValue = "";
        if (filterInput) {
          filterInput.value = "";
          filterInput.focus();
        }
        renderModelsList();
      });
      modelsList.append(
        el("li", {}, [
          el("div", { className: "empty-state empty-state--compact" }, [
            el("h2", { text: "Ничего не найдено" }),
            el("p", { text: "Измените запрос." }),
            reset,
          ]),
        ]),
      );
      return;
    }
    for (const model of filtered) {
      modelsList.append(buildModelRow(model));
    }
  };

  const render = (data) => {
    const incoming = Array.isArray(data.models) ? data.models : [];
    models = incoming.filter(isDirectModel);
    aliases = Array.isArray(data.aliases) ? data.aliases : [];
    defaultAlias = data.default_alias ? String(data.default_alias) : "";
    if (!models.length && !aliases.length) {
      renderEmpty();
      return;
    }
    root.setAttribute("aria-busy", "false");
    clear(root);

    const aliasesSection = renderAliases();
    root.append(aliasesSection);

    const searchInput = el("input", {
      className: "input",
      attrs: {
        id: "models-filter",
        type: "search",
        placeholder: "Например, deepseek",
        autocomplete: "off",
        spellcheck: "false",
        "data-models-filter": true,
      },
    });
    searchInput.value = filterValue;
    searchInput.addEventListener("input", () => {
      filterValue = searchInput.value;
      renderModelsList();
    });
    filterInput = searchInput;
    const filterField = el("label", { className: "field", attrs: { for: "models-filter" } }, [
      el("span", { className: "field__label", text: "Найти модель" }),
      searchInput,
    ]);
    countNode = el("span", { className: "model-filter__count num" });
    const filterBar = el("div", { className: "model-filter" }, [filterField, countNode]);
    modelsList = el("ul", { className: "sheet-list", attrs: { role: "list" } });

    const modelsSection = el("section", {
      className: "section models-section",
      attrs: { "aria-labelledby": "models-list-title" },
    }, [
      el("div", { className: "section-head" }, [
        el("h2", { text: "Модели", attrs: { id: "models-list-title" } }),
      ]),
      filterBar,
      modelsList,
    ]);
    if (!models.length) {
      if (countNode) {
        countNode.textContent = "Показано 0 из 0";
      }
      if (searchInput) {
        searchInput.disabled = true;
      }
      modelsList.append(
        el("li", {}, [
          el("div", { className: "empty-state empty-state--compact" }, [
            el("h2", { text: "Моделей пока нет" }),
            el("p", { text: "Проверьте, что сервисы настроены и включены." }),
            el("a", { className: "button button--secondary", href: "/ui/providers", text: "Открыть сервисы" }),
          ]),
        ]),
      );
    } else {
      renderModelsList();
    }
    root.append(modelsSection);
  };

  const load = async () => {
    renderSkeleton();
    try {
      const data = await apiGet("/ui/api/models");
      render(data || {});
    } catch (error) {
      renderError();
    }
  };

  load();
}
