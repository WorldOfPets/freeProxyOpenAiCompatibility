# OpenCode V2: подключение FreeProxyAPI

Подключение шлюза к OpenCode V2: запуск, конфиг, модели, агенты, проверка, ошибки. Демо без входа - [рецепт](#демо-без-входа-и-ключа-десктопный-opencode).

## Быстрый запуск

Установка OpenCode V2 (если ещё не установлен):

```bash
curl -fsSL https://opencode.ai/v2/install | bash
export PATH="$HOME/.opencode/bin:$PATH"
opencode --version
```

```bash
uv run freeproxy-up
uv run freeproxy-up --opencode
```

`freeproxy-up` готовит `.env` и шлюз: свежий `.env`/пустой `FP_ADMIN_API_KEY` на loopback - keyless UI (`FP_LOCAL_UI=1`; ключ сохраняется, `--keyless-ui` очищает, `--force-env` ротирует; небезопасный хост - WARNING). OpenCode - с `--opencode`. При шлюзе и `FP_API_KEYS`:

```bash
uv run freeproxy-opencode
uv run freeproxy-opencode --dry-run
uv run freeproxy-opencode --model freeproxy/giga-ultra
```

Лаунчер проверяет `/health`, `/v1/models`; создаёт `opencode.jsonc` из [`examples/opencode.jsonc`](../examples/opencode.jsonc); ставит плагин `.opencode/plugins/freeproxy-sticky/index.ts` (маркер `Managed by FreeProxyAPI`; чужой/ссылку не трогает); задаёт `FREEPROXY_API_KEY`
потомку (не печатая); запускает `opencode --standalone`; шлюз не стартует. Флаги: `--model`, `--base-url`, `--dry-run`, `--force` (только `opencode.jsonc`), `--no-standalone`, `--allow-insecure-http`, `--allow-non-tty`; после `--` - аргументы OpenCode. До probe/поиска/записи
проверяются адрес и `baseURL` провайдера с ключом (`opencode.jsonc`, `.opencode/opencode.json(c)`, `opencode.json`, глобальные/системные; `--force` - пример): origin = resolved gateway origin, иначе отказ/код `1`; не-loopback `http://` с ключом без `--allow-insecure-http` -
ошибка; loopback - warning до probe; битый/>1 MiB/вложенный JSONC - отказ; placeholder не ключ. `--dry-run` - план без записи. Без `--force` конфиг не меняется; с `--force` - бэкап `.bak-YYYYMMDD-HHMMSS` (`-1`, ...), symlink/не-файл - ошибка, read-only режим сохраняется; сбой
удаляет temp/бэкап. Коды: `0` - запуск/`--dry-run`, `1` - ошибка/не-TTY, `2` - аргументы; TUI требует TTY.

Полная генерация — `freeproxy-setup --agent opencode`. В desktop-приложении поиск, скачивание с подтверждением,
настройка, запуск в терминале и ручной путь доступны из карточки OpenCode ([desktop.md](desktop.md)).
Демо-лаунчеры `Запустить_демо.cmd`/`./start-demo.sh` —
[демо](#демо-без-входа-и-ключа-десктопный-opencode): loopback, анонимно, 5/сутки, `FP_DEMO_ONLY=1`, без `FP_API_KEYS`/CORS. Это V2
(`opencode.jsonc`, `providers`, `models`); V1 — [миграция](https://opencode.ai/docs/migrate-v1).

## 1. Что должно работать

Авторизован хотя бы один провайдер (DeepSeek: `uv run freeproxy-auth login deepseek`, `qwen`). `login all` - DeepSeek/Qwen/GLM (`--headless`); Arena - `login arena` opt-in, Yandex - `login yandex`. Шлюз `http://127.0.0.1:8080`, `FP_API_KEYS`.

```bash
uv run freeproxy-auth login deepseek
uv run freeproxy
curl http://127.0.0.1:8080/health
curl -H "Authorization: Bearer <ключ>" http://127.0.0.1:8080/v1/models
```

Bridge-процессы не нужны ([auth.md](auth.md)). `401` на `/v1/models` — ключ не из `FP_API_KEYS`; `503` на `/readyz` — `uv run freeproxy-auth status`.

## 2. Конфигурация OpenCode

`cp examples/opencode.jsonc ./opencode.jsonc`. Минимальный `opencode.jsonc` (все модели — [`examples/opencode.jsonc`](../examples/opencode.jsonc)):

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "model": "freeproxy/auto",
  "providers": {
    "freeproxy": {
      "name": "FreeProxyAPI", "env": ["FREEPROXY_API_KEY"],
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": { "baseURL": "http://127.0.0.1:8080/v1", "headerTimeout": 660000, "chunkTimeout": 660000 },
      "compatibility": { "maxTokensField": "max_tokens", "streamUsage": false },
      "models": {
        "auto": {
          "name": "Auto (DeepSeek → Qwen → GLM → Arena)", "modelID": "auto",
          "capabilities": { "tools": true, "input": ["text"], "output": ["text"], "freeform": [] },
          "limit": { "context": 128000, "output": 8192 }
        }
      }
    }
  }
}
```

Модели: `auto`, `fast`, `coding`, `reasoning`, `vision`, `arena-ai`, `glm-flash`, `glm`, `qwen-max`, `qwen-plus`, `deepseek-chat`,
`deepseek-reasoner`, `giga-ultra`, `giga-3-pro`, `giga-3-lightning`, `giga-2-max`, `giga-2-pro`, `giga-2`. Удалённый шлюз: замените
`127.0.0.1:8080` (нужен reverse proxy).

`settings.baseURL` - с `/v1`; ключ - `FREEPROXY_API_KEY`; `modelID` - ID шлюза (`auto` или `glm/glm-4.7` без fallback); `capabilities`: `tools: true`, `freeform: []`, у `arena-ai` - `tools: false`; `compatibility`: `maxTokensField: max_tokens`, `reasoningField:
reasoning_content`; `limit.*` - для UI.

## 3. Переменная с ключом

OpenCode не читает `.env` шлюза — передайте ключ в окружении процесса:

```powershell
$env:FREEPROXY_API_KEY = "<ключ из FP_API_KEYS>"; opencode
```

```bash
export FREEPROXY_API_KEY="<ключ из FP_API_KEYS>"; opencode
```

Анонимный шлюз (`FP_API_KEYS` пуст, `FP_ALLOW_ANONYMOUS=true`): подойдёт `"local"`, для работы — настоящий ключ.

## 4. Выбор модели

`/models` → `FreeProxyAPI` → `auto` или другая модель. CLI:

![Выбор модели OpenCode: FreeProxyAPI, Auto (DeepSeek → Qwen → GLM → Arena)](images/getting-started/opencode-model-selection.png)

```bash
opencode run --model freeproxy/auto "Что делает этот репозиторий?"
opencode run --model freeproxy/coding "Напиши тест для rate limiter"
```

Селектор: `providerID/modelID` (`freeproxy/auto`), не ID шлюза; `glm/glm-4.7` в `modelID` идёт в GLM без fallback.

## 5. Какие модели выбирать

| Задача | Модель OpenCode | Что внутри |
|---|---|---|
| Обычный чат | `freeproxy/auto` | DeepSeek Chat → Qwen Max → GLM 5.3 Flash → Arena |
| Быстрые ответы | `freeproxy/fast` | DeepSeek Chat → Qwen Plus → GLM 5.3 Flash → Arena |
| Код, tool calling | `freeproxy/coding` | DeepSeek Chat → Qwen 3.7 Plus → GLM 4.7 → Arena |
| Сложные рассуждения | `freeproxy/reasoning` | DeepSeek Reasoner → Qwen Max → GLM 5.3 |
| Картинки | `freeproxy/vision` | Qwen 3.8 Max → GLM-5v |
| Arena (opt-in) | `freeproxy/arena-ai` | Arena → Qwen Max → DeepSeek Chat; tools нет |
| GigaChat (Сбер) | `freeproxy/giga-ultra` | GigaChat 3 Ultra (также `giga-3-pro`, `giga-2`) |
| Конкретный провайдер | `freeproxy/glm` и т.п. | без fallback |
| Демо без входа | `freeproxy-demo/pollinations-demo` | Pollinations Classic при `FP_DEMO_PROVIDER=true` |

Агентные задачи - `coding`; при недоступном DeepSeek Chat alias уйдёт в Qwen 3.7 Plus или GLM 4.7; принудительный провайдер - `glm` (`X-FreeProxy-Provider` не задан). Демо - [демо](#демо-без-входа-и-ключа-десктопный-opencode).

## Мульти-агентная схема

[`examples/opencode-multi-agent.jsonc`](../examples/opencode-multi-agent.jsonc) → корень как `opencode.jsonc`: primary `build`
(`freeproxy/auto`), `explore`/`review`/`docs` — свои модели в `agents` ([agents/opencode.md](agents/opencode.md#мульти-агентная-схема)).
`model` субагента обязателен (иначе модель родителя); `review`/`docs` не вызывают субагентов (обход `edit`/`shell` через `general`); `docs`
— только `docs/**` на `glm-flash`. Верхнеуровневый `model` - для новой сессии; плагина провайдера по агенту нет.

## 6. Tool calling

GLM (`glm.py`), Qwen (`qwen.py`), DeepSeek (`deepseek.py`) дают tool-calls нативно; Arena — `supports_tools: false`, демо-Pollinations
вычищает `tools`/`tool_choice`. В OpenCode `capabilities.tools: true`, кроме `arena-ai: false`. Arena выключена по умолчанию (opt-in —
`config/providers.local.json`, [arena-experimental.md](providers/arena-experimental.md#локальный-opt-in)); без неё `arena-ai` → Qwen Max →
DeepSeek Chat. Агентные задачи — `coding`; сломанный JSON tool call — `coding`/`qwen-plus`/`deepseek-chat`; без tool-capable —
`503 provider_unavailable`.

## 7. Streaming и reasoning

- `stream: true` - SSE без переупаковки; обрыв → `stream_interrupted`; `reasoning_content` - через `compatibility.reasoningField`.
- `chat_reuse` включён у `deepseek` (`qwen`/`glm` - выкл.). Плагин ставит `X-Agent-Session` primary (один upstream-чат) и `X-FreeProxy-Stateless: 1` auxiliary; вручную - `X-Agent-Session` + assistant-ответ ([sticky-chat.md](providers/sticky-chat.md)).

## 8. Лимиты и 429

Запросы агента в лимитах; по умолчанию 2 одновременных на ключ (`FP_CLIENT_MAX_CONCURRENCY`). При `429`: `Retry-After`/`X-RateLimit-Scope`, `/admin/limits`, меньше `FP_CLIENT_RPM`/`FP_GLOBAL_RPM` или модель (`glm`/`qwen-max`/`deepseek-chat`). `503` - cooldown: `/readyz`, логи.

## 9. Где лежит конфиг

`<проект>/opencode.jsonc`; все проекты - `~/.config/opencode/opencode.jsonc`; мульти-пакет - `opencode.jsonc` или `.opencode/opencode.jsonc`. Конфиг горячий; после смены `FREEPROXY_API_KEY` перезапустите OpenCode.

## 10. Проверка без OpenCode

OpenAI SDK: `base_url="http://127.0.0.1:8080/v1"`, `api_key="<ключ>"`, модели `auto`, `coding`, `reasoning`, `max_tokens=16`, `"Ответь одним словом: ok"`.

OpenCode не работает при рабочем SDK: `opencode.jsonc`, `FREEPROXY_API_KEY`, версия; SDK не работает: `/readyz`, `/admin/status`, логи upstream.

## 11. Частые ошибки

`401 invalid_api_key` - `FREEPROXY_API_KEY` != `FP_API_KEYS`; `404 model_not_found` - неизвестный namespace/модель в `modelID` (`/v1/models`); `429` - лимит (`Retry-After`); `503 provider_unavailable` - upstream/cooldown: `/readyz`, логи.

### После `freeproxy-up` терминал заполняется буквами/символами

`freeproxy-up` OpenCode не запускает; `--opencode` без TTY пропускает запуск - запустите `opencode` в терминале. `--no-opencode` - совместимость: только шлюз.

### Провайдер не появился

`opencode.jsonc` в проекте/`~/.config/opencode/`; V2 - `providers` (не `provider`); `package: @opencode/ai/providers/openai-compatible`; `baseURL` с `/v1`; после смены env - перезапуск (конфиг горячий).

### `Model unavailable: freeproxy/auto`

Нет `auto` в `models` или ошибка `modelID`; скопируйте [`examples/opencode.jsonc`](../examples/opencode.jsonc).

### `Cannot initialize provider ... baseURL`

Пустой/битый `baseURL` или нет `FREEPROXY_API_KEY` (PowerShell `$env:FREEPROXY_API_KEY`).

### Модель отвечает, но tools не работают

Native - prompt-shim: битый JSON → `malformed_tool_call`; Arena с `tools` не выбирается, демо чистит `tools`; пробуйте `coding`/`qwen/qwen3.7-plus`/`deepseek/deepseek-chat`. DeepSeek DSML → `tool_calls`; повторный `malformed_tool_call` - битая разметка; `"tools": true`.

### `OpenAI Chat stream ended without finish_reason`

Upstream без `finish_reason`; обновите. Временно: `"compatibility": { "requireFinishReason": false }` (если обрыв не теряет ответ).

### Долгий первый ответ / обрыв

DeepSeek думает долго; `headerTimeout`/`chunkTimeout` увеличены; проверьте `timeout_seconds` в `providers.json`, без SSE keep-alive увеличьте `chunkTimeout`.

### Пустой ответ

Web-сессия/лимит: `/readyz`, `freeproxy-auth status`, переавторизация.

## 12. Ограничения

- Chat Completions; `/v1/responses` (Codex) есть, Anthropic `/v1/messages` нет; медиа Qwen (`images`, `videos`) не объединены.
- Провайдеры неофициальные: OpenCode ретраит, upstream меняет лимиты - следите за логами, без агрессивного concurrency.

## Демо без входа и ключа (десктопный OpenCode)

Демо для свежей установки: без команд Windows, `.env`, входа и API-ключа.

`Запустить_демо.cmd` / `./start-demo.sh`: демо-режим, `127.0.0.1`, очистка ключей, 5 анонимных запросов/сутки. `.env` читается из корня как шлюз (`python-dotenv`: `export`, BOM, табы); пути - от корня. Процессу: `FP_HOST=127.0.0.1`, `FP_ALLOW_ANONYMOUS=true`,
`FP_ANONYMOUS_DAILY_REQUESTS=5`, пустые `FP_API_KEYS`/`FP_CORS_ORIGINS`, `FP_DEMO_ONLY=1`. `FP_PORT`/`FP_PROVIDERS_FILE` не меняются; `FP_DEMO_PROVIDER` вне `1`/`true`/`yes`/`on`/`t`/`y` - отказ.

[`examples/opencode.demo.jsonc`](../examples/opencode.demo.jsonc) (`FP_DEMO_PROVIDER=true`) добавляет `freeproxy-demo` (`FreeProxyAPI Demo (no auth)` → `pollinations-demo`): без входа/ключа, без SLA; ставит `opencode.jsonc` (обычный - `opencode.jsonc.normal-backup-N`),
`FP_ANONYMOUS_DAILY_REQUESTS=5`, агент `demo` без инструментов/компактации.

### Что реально подключено

`pollinations-demo` - Pollinations Classic; `demo-glm`, `demo-qwen`, `demo-deepseek`, `demo-giga` - демо-пункты Pollinations. Вход/ключи не нужны; настоящим провайдерам нужна авторизация. `freeproxy/auto` и обычные модели отключены `FP_DEMO_ONLY=1`.

### Проверка с нуля в Windows

`uv` (иначе лаунчер пробует `python`, затем даёт ссылку; Python 3.12 `uv` подтянет сам).

1. Двойной клик по `Запустить_демо.cmd`; окно не закрывать. `/health` → `{"status":"ok",...}`.
2. OpenCode → **Open Project** → репозиторий. Демо-конфиг уже корневой `opencode.jsonc`, обычный - `opencode.jsonc.normal-backup-N`. Нет моделей - переоткрыть папку, затем полностью закрыть OpenCode (с треем).
3. `/models` → **FreeProxyAPI Demo (no auth)** → модели из [«Что реально подключено»](#что-реально-подключено); по умолчанию `pollinations-demo`.
4. `привет`: ~3 с, следующий подряд - до 45 с (лимит Pollinations). `Prompt too long ... 16,000 characters max`: Demo вместо `freeproxy/auto` и `/new` (шлюз обрезает запросы).
5. Пятый запрос → `429`; перезапуск `Запустить_демо.cmd` обнуляет счётчик.

### Linux / macOS

```sh
./start-demo.sh
```

Без бита - `sh start-demo.sh`: переход в корень, `uv run freeproxy-demo`; без `uv` - `python3 -m freeproxy.demo` (нужен пакет: `uv sync`, `pip install -e .` или venv). Далее - папка в OpenCode, `/models`.

### Важно

- Демо-запросы уходят в публичный Pollinations и могут логироваться третьей стороной; **не отправляйте секреты, пароли, ключи, персональные данные.**
- Демо-переменные - только в процессе лаунчера; `uv run freeproxy` не меняется.
- Демо ставится только при включённом демо. Возврат: свежий `opencode.jsonc.normal-backup-N` (по mtime) → `opencode.jsonc`; отключить: `FP_DEMO_PROVIDER=false` в `.env`.
