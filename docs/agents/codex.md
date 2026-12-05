# Codex CLI

Статус: поддержан нативно через OpenAI Responses API (`POST /v1/responses`).
Проверено с Codex CLI 0.80.0 2026-11-28 (один `exec`-промпт: `codex-ok`).
Современные версии Codex (0.81+) получают `wire_api = "responses"`, старые
(≤ 0.80.x) — совместимый `wire_api = "chat"`.

## Предварительные требования

- FreeProxyAPI запущен на `http://127.0.0.1:8080`.
- Авторизован хотя бы один нативный провайдер: `uv run freeproxy-auth status`.
- У вас есть клиентский ключ из `FP_API_KEYS`.
- Node.js/npm для запуска через `npx` или локально установленный Codex CLI.
- `~/.codex/config.toml` доступен для записи.

## 1. Настройка

```bash
uv run freeproxy-setup --agent codex --dry-run
uv run freeproxy-setup --agent codex
```

CLI записывает `~/.codex/config.toml`. Если файл уже существует, слияние идёт
по таблицам: отсутствующие таблицы `[model_providers.freeproxy]` и
`[profiles.freeproxy]` добавляются, существующие не дублируются, остальной
файл сохраняется. Существующие таблицы `freeproxy` не заменяются без
`--force`; `--force` переписывает только эти две таблицы и по-прежнему
отказывается от inline-определений и dotted keys. Невалидный TOML не трогается
даже с `--force`.

Точные значения для ручной настройки (современный Codex, Responses API):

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

Для Codex CLI ≤ 0.80.x используйте `wire_api = "chat"` — CLI выбирает его
автоматически по установленной версии.

`env_key` — это имя, а не значение: Codex читает ключ из окружения. Профиль
`freeproxy` полезен, когда не хочется менять глобальные
`model`/`model_provider`; выбирайте его опцией профиля вашей версии Codex.

## 2. Установка ключа API

```bash
export FREEPROXY_API_KEY="<client key>"
```

PowerShell:

```powershell
$env:FREEPROXY_API_KEY = "<client key>"
```

Ключ должен присутствовать в окружении процесса Codex. Не вставляйте его в
`config.toml`.

## 3. Проверка

```bash
codex exec --skip-git-repo-check "Reply with exactly: codex-ok"
```

Ожидаемый вывод содержит `codex-ok`. `--skip-git-repo-check` позволяет команде
работать вне Git-репозитория. Для старых версий закрепите 0.80.x:

```bash
npx -y @openai/codex@0.80.0 exec --skip-git-repo-check \
  "Reply with exactly: codex-ok"
```

## Модели

Сгенерированный файл по умолчанию использует `coding`. Замените `model` (и
`model` профиля) на любой alias шлюза:

- `auto` — GLM Flash → Qwen Max → DeepSeek Chat → Arena.
- `fast` — GLM Flash → Qwen Plus → DeepSeek Chat → Arena.
- `coding` — Qwen 3.7 Plus → GLM 4.7 → DeepSeek Chat → Arena.
- `reasoning` — DeepSeek Reasoner → GLM 5.3 → Qwen Max.
- `vision` — Qwen 3.8 Max → GLM-5v.
- `arena-ai` — Arena Gemini 3.8 Flash → Qwen Max → DeepSeek Chat.
  Arena experimental (ToS/аккаунт risk), `tools: false`.

Arena в цепочках `auto`/`fast`/`coding` — local opt-in. Пока она выключена,
эти alias'ы идут в GLM/Qwen/DeepSeek, а `arena-ai` начинается с Qwen.

Namespaced ID, например `glm/glm-4.7`, `qwen/qwen3.7-plus` и
`deepseek/deepseek-chat`, шлюз тоже принимает. Они обходят alias-fallback.

## Версии Codex и wire API

`freeproxy-setup` определяет версию установленного `codex` и выбирает
wire-протокол:

- **0.81+** (включая текущие релизы) → `wire_api = "responses"`. Шлюз
  обслуживает `POST /v1/responses` нативно (JSON и SSE), включая function
  calling, поэтому мост не нужен.
- **≤ 0.80.x** → `wire_api = "chat"`. Это закреплённый, проверенный путь на
  `POST /v1/chat/completions`.

Если версию определить не удалось (Codex не в `PATH` или вывод не разобран),
CLI по умолчанию пишет `wire_api = "responses"` — это то, что используют
современные клиенты, а шлюз его поддерживает.

Формат `config.toml` под Responses API:

```toml
[model_providers.freeproxy]
name = "FreeProxyAPI"
base_url = "http://127.0.0.1:8080/v1"
env_key = "FREEPROXY_API_KEY"
wire_api = "responses"
```

Шлюз поддерживает stateless-подмножество Responses API: `input` (строка или
массив items), `instructions`, `tools` (`function` и `custom`), `tool_choice`,
`max_output_tokens`, `text.format`, а также `stream: true` с Responses SSE:
`response.created`, `response.output_text.delta`, `response.output_item.done`
(включая `custom_tool_call` для `apply_patch`) и `response.completed`. При
ошибке апстрима отдаются событие `error` (flat-поля плюс вложенный `error`) и
терминальное `response.failed` с `response.error`; сообщение провайдера
сохраняется.

Поле `include` принимается как advisory: `reasoning.encrypted_content` и
другие неизвестные значения игнорируются — шлюз не производит и не хранит
зашифрованный reasoning. Не поддерживаются поля, требующие серверного
состояния (`store: true`, `previous_response_id`, `conversation`,
`background`), встроенные инструменты и image/audio input — они дают `400` с
понятным `code`.

Для очень старых Codex (≤ 0.80.x) предупреждения нет; предупреждение
печатается только для версий, которые старше Responses API, но всё ещё
поддерживают `wire_api = "chat"`. Предупреждение не меняет код выхода.
Проверка смотрит только на `codex` из `PATH`; если вы запускаете закреплённую
версию через `npx`, а в `PATH` стоит другая, ориентируйтесь на реальную
версию запуска.

## Ограничения

- Проверен один неинтерактивный `exec`-промпт. Интерактивный TUI и показ
  reasoning в эту проверку не входили.
- Function calling по Responses API поддержан (JSON и streaming) и покрыт
  тестами; живая проверка tool calls конкретной версией Codex не проводилась.
- Нативные провайдеры понижают изображения до `[image]`; image input в
  Responses API отклоняется с ошибкой.
- Шлюз stateless: `store`, `previous_response_id`, `conversation` и
  `background` не поддерживаются — передавайте всю историю в `input`.
- Codex может кэшировать или показывать reasoning иначе, чем модели OpenAI;
  шлюз по-прежнему пересылает `reasoning_content`, только когда провайдер его
  присылает.

## Устранение неполадок

- **401 `invalid_api_key`** — Codex не видит `FREEPROXY_API_KEY` или значения
  нет в `FP_API_KEYS`. Убедитесь, что имя переменной в `env_key` совпадает с
  экспортированным именем.
- **404 `model_not_found`** — значение `model` не alias и не namespaced ID из
  `/v1/models`, либо в `base_url` нет `/v1`.
- **`unsupported_store` / `unsupported_previous_response_id` и т.п.** — клиент
  использует серверное состояние Responses API. Шлюз stateless: передавайте всю
  историю в `input` и `store: false`.
- **`wire_api` не поддерживается** — Codex 0.81+ требует `wire_api =
  "responses"`; перезапустите `freeproxy-setup --agent codex --force`, чтобы
  перегенерировать конфиг под установленную версию.
- **429 `rate_limit_exceeded`** — смотрите `Retry-After` и `X-RateLimit-*`;
  повторы Codex и циклы инструментов расходуют клиентские лимиты.
- **503 `provider_unavailable`** — все кандидаты alias'а недоступны или в
  cooldown. Проверьте `/readyz`, `/admin/status` и лог шлюза.
- **Streaming останавливается** — шлюз отправляет терминальное событие
  `stream_interrupted`; повторите или выберите прямую модель. Fallback возможен
  только до первого байта.
