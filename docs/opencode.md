# OpenCode V2: подключение FreeProxyAPI

Подключение шлюза к OpenCode V2: запуск, конфиг, модели, мульти-агентность, проверка и ошибки. Демо без входа и ключа — [отдельный рецепт](#демо-без-входа-и-ключа-десктопный-opencode).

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

`freeproxy-up` готовит `.env` и поднимает шлюз: на свежем `.env`/пустом `FP_ADMIN_API_KEY` на безопасном loopback — keyless UI (очищает
сгенерированный/пустой admin key, ставит `FP_LOCAL_UI=1`, открывает UI в браузере), существующий реальный `FP_ADMIN_API_KEY` сохраняет (для
очистки — `--keyless-ui`; `--force-env` с реальным admin key ротирует его и сохраняет admin-защиту; на небезопасном хосте keyless по
умолчанию не включается, WARNING). OpenCode — только с `--opencode`. При
запущенном шлюзе и `FP_API_KEYS`:

```bash
uv run freeproxy-opencode
uv run freeproxy-opencode --dry-run
uv run freeproxy-opencode --model freeproxy/giga-ultra
```

Лаунчер проверяет `/health`, `/v1/models`; создаёт `opencode.jsonc` из [`examples/opencode.jsonc`](../examples/opencode.jsonc) при
отсутствии; ставит управляемый плагин `.opencode/plugins/freeproxy-sticky/index.ts` (маркер `Managed by FreeProxyAPI`; свой файл
обновляет, чужой не трогает, symlink/junction/не-файл — ошибка); задаёт `FREEPROXY_API_KEY` потомку (не печатая); запускает `opencode --standalone`; шлюз не стартует (подсказка
`uv run freeproxy`). Флаги: `--model`, `--base-url`, `--dry-run`, `--force` (только `opencode.jsonc`), `--no-standalone`,
`--allow-insecure-http`, `--allow-non-tty` (явный запуск без TTY для GUI); после `--` — аргументы OpenCode. До проверок шлюза, поиска `opencode` и записи конфига/плагина лаунчер проверяет адрес и
`baseURL` провайдера с ключом из `opencode.jsonc` (также `.opencode/opencode.json(c)`, `opencode.json`, глобальных `$XDG_CONFIG_HOME/opencode/opencode.json(c)`/`~/.config/...` и системных при наличии; при `--force` — из примера):
не-loopback `http://` с реальным ключом без `--allow-insecure-http` — ошибка и код `1`; loopback `http://` — предупреждение в stderr до probe
(печатается и при 401/сбое записи); битый/нечитаемый/больше 1 MiB/слишком вложенный JSONC — отказ; анонимный placeholder ключом не считается. `--dry-run`
— команда/адрес/переменная без записи файлов (`--force` игнорируется). Без `--force` `opencode.jsonc` (в т.ч. symlink) не
перезаписывается; с `--force` — бэкап `.bak-YYYYmmdd-HHMMSS` (`-1`, `-2`, …), symlink/не-файлы — ошибка, read-only сохраняет режим (сбой
удаляет temp/бэкап). Коды: `0` — запуск/`--dry-run`, `1` — ошибка/не-TTY, `2` — неверные аргументы; TUI требует TTY (CI/pipe — `--dry-run` или `--allow-non-tty`).

Полная генерация — `freeproxy-setup --agent opencode`. Демо-лаунчеры `Запустить_демо.cmd`/`./start-demo.sh` —
[демо](#демо-без-входа-и-ключа-десктопный-opencode): loopback, анонимно, 5/сутки, `FP_DEMO_ONLY=1`, без `FP_API_KEYS`/CORS. Это V2
(`opencode.jsonc`, `providers`, `models`); V1 — [миграция](https://opencode.ai/docs/migrate-v1).

## 1. Что должно работать

Авторизован хотя бы один провайдер, например DeepSeek (`uv run freeproxy-auth login deepseek`, или `qwen`). `uv run freeproxy-auth login all`
авторизует DeepSeek, Qwen и GLM; `login all --headless` идёт по тем же трём провайдерам. Arena — только явный `login arena` при opt-in,
Yandex — явный `login yandex`. Шлюз на `http://127.0.0.1:8080`, ключ `FP_API_KEYS`.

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

`settings.baseURL` — с `/v1`; ключ — `FREEPROXY_API_KEY`; `modelID` — ID шлюза (`auto` или `glm/glm-4.7` без fallback); `capabilities`:
`tools: true`, `freeform: []`, у `arena-ai` — `tools: false`; `compatibility`: `maxTokensField: max_tokens`,
`reasoningField: reasoning_content`; `limit.context`/`limit.output` — приблизительные для UI.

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

Селектор использует `providerID/modelID` (`freeproxy/auto`), не ID шлюза; `glm/glm-4.7` в `modelID` идёт в GLM без fallback.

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

Агентные задачи — `coding`; если DeepSeek Chat недоступен, alias уйдёт в Qwen 3.7 Plus или GLM 4.7; принудительный провайдер — `glm` и т.п. (`X-FreeProxy-Provider` в примере не задан). Демо — [демо](#демо-без-входа-и-ключа-десктопный-opencode).

## Мульти-агентная схема

[`examples/opencode-multi-agent.jsonc`](../examples/opencode-multi-agent.jsonc) → корень как `opencode.jsonc`: primary `build`
(`freeproxy/auto`), `explore`/`review`/`docs` — свои модели в `agents` ([agents/opencode.md](agents/opencode.md#мульти-агентная-схема)).
`model` субагента обязателен (иначе модель родителя); `review`/`docs` не вызывают субагентов (обход `edit`/`shell` через `general`); `docs`
— только `docs/**` на `glm-flash`. Верхнеуровневый `model` — для новой сессии; плагина провайдера по агенту нет (issue #6).

## 6. Tool calling

GLM (`glm.py`), Qwen (`qwen.py`), DeepSeek (`deepseek.py`) дают tool-calls нативно; Arena — `supports_tools: false`, демо-Pollinations
вычищает `tools`/`tool_choice`. В OpenCode `capabilities.tools: true`, кроме `arena-ai: false`. Arena выключена по умолчанию (opt-in —
`config/providers.local.json`, [arena-experimental.md](providers/arena-experimental.md#локальный-opt-in)); без неё `arena-ai` → Qwen Max →
DeepSeek Chat. Агентные задачи — `coding`; сломанный JSON tool call — `coding`/`qwen-plus`/`deepseek-chat`; без tool-capable —
`503 provider_unavailable`.

## 7. Streaming и reasoning

- `stream: true` — SSE без переупаковки; обрыв → `stream_interrupted`; `reasoning_content` — через `compatibility.reasoningField`.
- В поставляемых конфигах `chat_reuse` включён у `deepseek` (`qwen`/`glm` — выкл.). Плагин `freeproxy-opencode` ставит `X-Agent-Session` primary-запросу
  (одна сессия — один upstream-чат) и `X-FreeProxy-Stateless: 1` auxiliary; вручную — `X-Agent-Session` + assistant-ответ
  ([sticky-chat.md](providers/sticky-chat.md)).

## 8. Лимиты и 429

Запросы агента учитываются в лимитах; по умолчанию на API-ключ 2 одновременных (`FP_CLIENT_MAX_CONCURRENCY`). При `429`:
`Retry-After`/`X-RateLimit-Scope`, `/admin/limits`, уменьшите `FP_CLIENT_RPM`/`FP_GLOBAL_RPM` или выберите модель
(`glm`/`qwen-max`/`deepseek-chat`). `503` — cooldown/недоступность: `/readyz`, логи шлюза/upstream.

## 9. Где лежит конфиг

`<проект>/opencode.jsonc`; все проекты — `~/.config/opencode/opencode.jsonc`; мульти-пакет — `opencode.jsonc` или `.opencode/opencode.jsonc`. Конфиг перезагружается горячо; после смены `FREEPROXY_API_KEY` перезапустите OpenCode.

## 10. Проверка без OpenCode

OpenAI SDK: `base_url="http://127.0.0.1:8080/v1"`, `api_key="<ключ>"`, модели `auto`, `coding`, `reasoning`, `max_tokens=16`, user-сообщение `"Ответь одним словом: ok"`.

OpenCode не работает при рабочем SDK: `opencode.jsonc`, `FREEPROXY_API_KEY`, версия OpenCode; SDK не работает: `/readyz`, `/admin/status`, логи upstream.

## 11. Частые ошибки

`401 invalid_api_key` — `FREEPROXY_API_KEY` не совпадает с `FP_API_KEYS`; `404 model_not_found` — неизвестный namespace/модель в `modelID`
(сверьтесь с `/v1/models`); `429` — лимит клиента/шлюза/провайдера, смотрите `Retry-After`; `503 provider_unavailable` — upstream не
отвечает/cooldown, `/readyz`, логи upstream.

### После `freeproxy-up` терминал заполняется буквами/символами

`freeproxy-up` OpenCode не запускает; `--opencode` без TTY (захваченный вывод, запуск из OpenCode) пропускает запуск (подсказка);
запустите `opencode` в терминале. `--no-opencode` — флаг совместимости: запустить только шлюз без OpenCode.

### Провайдер не появился

`opencode.jsonc` в проекте/`~/.config/opencode/`; V2 — `providers` (не `provider`); `package: @opencode/ai/providers/openai-compatible`; `baseURL` с `/v1`; после смены env — перезапуск (конфиг горячий).

### `Model unavailable: freeproxy/auto`

Нет `auto` в `models` или ошибка `modelID`; скопируйте [`examples/opencode.jsonc`](../examples/opencode.jsonc).

### `Cannot initialize provider ... baseURL`

Пустой/битый `baseURL` или нет `FREEPROXY_API_KEY` (PowerShell `$env:FREEPROXY_API_KEY`).

### Модель отвечает, но tools не работают

Native — prompt-shim: сломанный JSON → `malformed_tool_call`; Arena с `tools` не выбирается, демо вычищает `tools`; пробуйте `coding`/`qwen/qwen3.7-plus`/`deepseek/deepseek-chat`. DeepSeek DSML → `tool_calls`; повторный `malformed_tool_call` — сломанная разметка, повторите; `"tools": true`.

### `OpenAI Chat stream ended without finish_reason`

Upstream без chunk `finish_reason`; обновите upstream. Временная мера: `"compatibility": { "requireFinishReason": false }` (если обрыв не теряет ответ).

### Долгий первый ответ / обрыв

DeepSeek думает долго; `headerTimeout`/`chunkTimeout` увеличены. Проверьте `timeout_seconds` в `providers.json`; без SSE keep-alive увеличьте `chunkTimeout`.

### Пустой ответ

Web-сессия/лимит: `/readyz`, `freeproxy-auth status`, переавторизация.

## 12. Ограничения

- Chat Completions; `/v1/responses` (Codex) есть, Anthropic `/v1/messages` нет; медиа Qwen (`images`, `videos`) не объединены.
- Провайдеры неофициальные: OpenCode ретраит, upstream меняет лимиты — следите за логами, без агрессивного concurrency.

## Демо без входа и ключа (десктопный OpenCode)

Демо для свежей установки: без команд Windows, `.env`, входа и API-ключа.

`Запустить_демо.cmd` (Windows, двойной клик) / `./start-demo.sh` или `sh start-demo.sh`: демо-режим, только `127.0.0.1`, очистка клиентских
ключей процесса, 5 анонимных запросов/сутки. `.env` читается из корня (даже из подкаталога) как шлюз (`python-dotenv`: `export`, BOM, табы);
относительные пути — от корня. Процессу: `FP_HOST=127.0.0.1`, `FP_ALLOW_ANONYMOUS=true`, `FP_ANONYMOUS_DAILY_REQUESTS=5`, пустые
`FP_API_KEYS`/`FP_CORS_ORIGINS`, `FP_DEMO_ONLY=1`. `FP_PORT`/`FP_PROVIDERS_FILE` не меняются; `FP_DEMO_PROVIDER` вне
`1`/`true`/`yes`/`on`/`t`/`y` — отказ без установки.

[`examples/opencode.demo.jsonc`](../examples/opencode.demo.jsonc) (`FP_DEMO_PROVIDER=true`) добавляет `freeproxy-demo`
(`FreeProxyAPI Demo (no auth)` → `pollinations-demo`): без входа/ключа, без SLA (промпты могут логироваться); ставится `opencode.jsonc`
(обычный — `opencode.jsonc.normal-backup-N`), `FP_ANONYMOUS_DAILY_REQUESTS=5` (обычно `1000`); агент `demo` отключает
инструменты/компактацию.

### Что реально подключено

`pollinations-demo` — Pollinations Classic; `demo-glm`, `demo-qwen`, `demo-deepseek`, `demo-giga` — **не настоящие модели** этих сервисов,
а демо-пункты, тоже отвечающие через публичный Pollinations. Вход и ключи для всех пяти не нужны; настоящим провайдерам нужна авторизация.
`freeproxy/auto` и обычные модели отключены `FP_DEMO_ONLY=1`.

### Проверка с нуля в Windows

`uv` (иначе лаунчер пробует `python`, затем даёт ссылку; Python 3.12 `uv` подтянет сам).

1. Двойной клик по `Запустить_демо.cmd`; окно не закрывать. `/health` → `{"status":"ok",...}`.
2. OpenCode → **Open Project** → репозиторий. Демо-конфиг уже корневой `opencode.jsonc`, обычный — `opencode.jsonc.normal-backup-N`. Нет моделей — переоткрыть папку, затем полностью закрыть OpenCode (включая трей) и открыть заново.
3. `/models` → **FreeProxyAPI Demo (no auth)** → модели из [«Что реально подключено»](#что-реально-подключено); по умолчанию `pollinations-demo`.
4. `привет`: ~3 с, следующий подряд — до 45 с (лимит Pollinations). `Prompt too long ... 16,000 characters max`: модель Demo вместо `freeproxy/auto` и `/new` (шлюз обрезает запросы, свежая сессия быстрее).
5. Пятый запрос → `429`; перезапуск `Запустить_демо.cmd` обнуляет счётчик или ждите следующий день.

### Linux / macOS

```sh
./start-demo.sh
```

Без бита — `sh start-demo.sh`. Скрипт переходит в корень, запускает `uv run freeproxy-demo`; без `uv` — `python3 -m freeproxy.demo` (в `src/`-раскладке нужен пакет: `uv sync`, `pip install -e .` или venv). Далее — папка в OpenCode, `/models`, демо-модель.

### Важно

- Демо-запросы уходят в публичный Pollinations и могут логироваться третьей стороной; **не отправляйте секреты, пароли, ключи, персональные данные.**
- Демо-переменные — только в процессе лаунчера; `uv run freeproxy` не меняется.
- Демо ставится только при включённом демо. Возврат: свежий `opencode.jsonc.normal-backup-N` (по mtime) → `opencode.jsonc`; отключить: `FP_DEMO_PROVIDER=false` в `.env` — лаунчер завершится, конфиг не тронет.
