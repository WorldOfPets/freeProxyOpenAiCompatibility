# Codex CLI

Статус: поддержан нативно через OpenAI Responses API (`POST /v1/responses`).
Проверено с Codex CLI 0.80.0 2026-11-28 (один `exec`-промпт: `codex-ok`).
Современные версии (0.81+) получают `wire_api = "responses"`, старые
(≤ 0.80.x) — `wire_api = "chat"`. Общие требования, ключ, модели и ошибки — в
[гайде](../agents.md).

## Конфиг

CLI пишет `~/.codex/config.toml`; при существующем файле он сливает только
таблицы `freeproxy`, остальной файл сохраняется. С `--force` обе таблицы
переписываются целиком: комментарии и пустые строки внутри них теряются, а
backup сохраняет исходный файл. Точный современный вариант:

```toml
model = "coding"
model_provider = "freeproxy"

[model_providers.freeproxy]
name = "FreeProxyAPI"
base_url = "http://127.0.0.1:8080/v1"
env_key = "FREEPROXY_API_KEY"
wire_api = "responses"

[profiles.freeproxy]
model = "coding"
model_provider = "freeproxy"
```

`env_key` — имя переменной, не значение. Профиль `freeproxy` полезен, когда не
хочется менять глобальные `model`/`model_provider`; выбирайте его опцией
профиля вашей версии. Для ≤ 0.80.x используйте `wire_api = "chat"`.

## Проверка

```bash
codex exec --skip-git-repo-check "Reply with exactly: codex-ok"
```

Ожидаемый вывод содержит `codex-ok`. Для закреплённой старой версии:

```bash
npx -y @openai/codex@0.80.0 exec --skip-git-repo-check \
  "Reply with exactly: codex-ok"
```

## Лимиты и особенности

- Проверен один неинтерактивный `exec`-промпт; интерактивный TUI и показ
  reasoning в проверку не входили.
- Function calling по Responses API поддержан и покрыт тестами, но живая
  проверка tool calls конкретной версией Codex не проводилась.
- Шлюз stateless: передавайте всю историю в `input`; `store`,
  `previous_response_id`, `conversation` и `background` не поддерживаются.
- Codex может кэшировать или показывать reasoning иначе; шлюз пересылает
  `reasoning_content`, только когда провайдер его присылает.

## Ошибки

- **401 `invalid_api_key`** — Codex не видит `FREEPROXY_API_KEY` или значения
  нет в `FP_API_KEYS`; имя в `env_key` должно совпадать с экспортированным.
- **404 `model_not_found`** — `model` не алиас и не namespaced ID из
  `/v1/models`, либо в `base_url` нет `/v1`.
- **`unsupported_store` / `unsupported_previous_response_id`** — клиент
  использует серверное состояние; передавайте историю в `input` и
  `store: false`. **`wire_api` не поддерживается** — перегенерируйте конфиг
  через `freeproxy-setup --agent codex --force`.
