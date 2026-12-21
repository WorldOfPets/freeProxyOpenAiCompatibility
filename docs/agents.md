# Настройка AI-агентов (`freeproxy-setup`)

`freeproxy-setup` подключает AI-агентов к FreeProxyAPI (`http://127.0.0.1:8080/v1`). Клиентский ключ в конфиг **не пишется** — только имя переменной (`FREEPROXY_API_KEY`).
Термины — [глоссарий](installation.md#глоссарий), установка — [installation.md](installation.md).

```bash
uv sync
uv run freeproxy-setup --list
uv run freeproxy-setup --agent opencode
uv run freeproxy-setup --agent codex --path /tmp/codex.toml --dry-run
uv run freeproxy-setup --agent all --yes
```

## Матрица поддержки

`auto` — пишет конфиг; `manual` — печатает для GUI; `incompatible` — объясняет мост.

| Агент | Режим | Проверка | Гайд |
|---|---|---|---|
| OpenCode | `auto` | 2.3.2: чат, streaming, алиасы | [opencode.md](agents/opencode.md) |
| Codex CLI | `auto` | 0.80.0: `exec`; 0.81+ — Responses API (`/v1/responses`) | [codex.md](agents/codex.md) |
| Continue | `auto` | CLI 1.5.47: headless (`continue-ok`) | [Continue](#continue) |
| Cline | `manual` | вручную в UI, 2026-11-28 | [Cline](#cline) |
| Roo Code | `manual` | вручную в UI, 2026-11-28 | [Roo Code](#roo-code) |
| Cursor | `manual` | 3.32.10: нет Override Base URL; CLI для старых сборок | [Cursor](#cursor) |
| Claude Code | `incompatible` | мост LiteLLM 1.112.2 + 2.1.304 (2026-12-12, macOS): чат, streaming, tool use на DeepSeek; 2.1.337/Windows: чат/streaming (2026-12-05) | [claude.md](agents/claude.md) |

Владелец: maintainers. Сверка: перед релизом; редакция 2026-12-12.

### Чек-лист перед релизом

- [ ] `uv run freeproxy-setup --list` = таблица.
- [ ] `auto`: `--dry-run`/`--print`; в конфиге нет значений ключей.
- [ ] Версии: `opencode --version`, `codex --version`, `cn --version`, `cursor-agent --version`, `claude --version` (или CLI нет).
- [ ] `manual`/`incompatible`: даты, issue/PR, ограничения.
- [ ] Дата сверки и владелец обновлены.

Пример мульти-агентной схемы OpenCode — `examples/opencode-multi-agent.jsonc` ([opencode.md](agents/opencode.md)).

## Предварительные требования

- Loopback-шлюз (`http://127.0.0.1:8080`), авторизованный провайдер (`uv run freeproxy-auth status`), ключ из `FP_API_KEYS`.
- `uv`, агент (Codex/Claude Code через `npx`/npm — Node.js); запись в каталог конфига.

## Клиентский ключ

Конфиги получают только **имена** переменных (`env`, `env_key`, `${{ secrets.… }}`); Cline и Roo хранят ключ в настройках.
Не печатайте, не логируйте и не коммитьте ключ; не вставляйте в файлы проекта, `.env`, скриншоты.

```bash
export FREEPROXY_API_KEY="<client key>"
```

```powershell
$env:FREEPROXY_API_KEY = "<client key>"
```

## Общие модели и алиасы

Маршрут — порядок кандидатов; fallback возможен только до первого байта ответа.

|Алиас|Маршрут|
|---|---|
|`auto`|DeepSeek Chat → Qwen Max → GLM 5.3 Flash → Arena|
|`fast`|DeepSeek Chat → Qwen Plus → GLM 5.3 Flash → Arena|
|`coding`|DeepSeek Chat → Qwen 3.7 Plus → GLM 4.7 → Arena|
|`reasoning`|DeepSeek Reasoner → Qwen Max → GLM 5.3|
|`vision`|Qwen 3.8 Max → GLM-5v|
|`arena-ai`|Arena Gemini 3.8 Flash → Qwen Max → DeepSeek Chat|

Arena в `auto`/`fast`/`coding` — local opt-in; пока выключена, алиасы идут в DeepSeek/Qwen/GLM, `arena-ai` начинается с Qwen.
`arena-ai` — experimental (ToS/аккаунт risk), `tools: false`. Namespaced ID (`glm/glm-4.7`, `qwen/qwen3.7-plus`, `deepseek/deepseek-chat`) обходят fallback; список — `GET /v1/models`.
Лимиты: `FP_CLIENT_RPM=30`, `FP_CLIENT_MAX_CONCURRENCY=2`, `FP_CLIENT_DAILY_REQUESTS=1000`; циклы агента и субагенты упираются в `429` с `Retry-After` и `X-RateLimit-*` ([rate-limiting.md](rate-limiting.md)).
Запросы бесплатны (веб-чаты), ценой — квоты и риск бана.

## CLI

|Флаг|Действие|
|---|---|
|`--agent <name>`|агент; можно повторять, `all` — все|
|`--list`|список агентов и уровня поддержки|
|`--base-url <url>`|адрес шлюза (по умолчанию `http://127.0.0.1:8080/v1`)|
|`--api-key-env <name>`|имя env-переменной (по умолчанию `FREEPROXY_API_KEY`), формат `[A-Za-z_][A-Za-z0-9_]*`|
|`--path <file>`|путь для одного файлового агента (`opencode`, `codex`, `continue`)|
|`--dry-run`|показать действие, ничего не писать|
|`--print`|напечатать конфиг в stdout|
|`--force`|backup и замена существующего конфига|
|`--yes`|без интерактивного подтверждения|
|`--no-verify`|не проверять `/v1/models` и `/health`|
|`--allow-insecure-http`|разрешить не-loopback `http://` (иначе exit 2 до записи)|

`--path` — только с одним `--agent` и только для файловых агентов; для `manual`/`incompatible` — ошибка аргументов.

`--base-url` проверяется всегда, кроме `--list`: `https://` — без
предупреждений, loopback `http://` — предупреждение в stderr, не-loopback без
`--allow-insecure-http` — exit `2` без записи/backup/печати (даже с
`--no-verify`/`--dry-run`/`--print`). Ключ не печатается.

## Поведение `freeproxy-setup`

### Существующие файлы

- **OpenCode и Continue.** Без `--force` файл не трогается; JSONC/YAML-мержа нет.
- **Codex.** Таблицы `[model_providers.freeproxy]` и `[profiles.freeproxy]` сливаются независимо: недостающая добавляется, обе есть — no-op (exit 0).
  `--force` переписывает обе целиком, остальной файл сохраняется (комментарии/пустые строки теряются, backup хранит исходник).
  Inline-таблицы и dotted keys `--force` не переписывает: отказ без записи/backup. При отличии вывод печатает только имена ключей (без значений); без `--force` таблица не перезаписывается.

### TOML, backup и симлинки

- **TOML.** Итог Codex-конфига проверяется `tomllib.loads` **до** записи и backup; невалидный — exit 1 без файла/backup. Невалидный исходный `config.toml` не меняется даже с `--force`.
- **Backup.** `<path>.bak-YYYYmmdd-HHMMSS` — только при реальной перезаписи (не создание, no-op, `--dry-run`, `--print`). POSIX сохраняет права, Windows mode — нет. Для симлинка backup хранит ссылку, путь заменяется обычным файлом, цель не меняется.
- **Симлинки.** Ссылка (висячая/рабочая) считается существующей и не разыменовывается. OpenCode/Continue без `--force` отказывают (`refused`/`would-refuse`), даже для висячей.
  Codex читает файл для мержа: без `--force` no-op или добавление таблиц, с `--force` — перезапись; висячую создаёт заново в обоих режимах. Занятое висячее `.bak-*` пропускается в пользу `-1`, `-2`, ...

### Режимы и проверки

- **`--dry-run`** показывает `would-create`, `would-update` (точные блоки Codex), `would-noop` (обе таблицы) или `would-refuse` (OpenCode/Continue без `--force`); без записи/backup.
- **`--print`** печатает конфиг; Codex — итоговый файл (исходный текст + добавленные блоки), даже при no-op.
- **`--path`** — путь ровно для одного файлового агента; **`--yes`** отключает подтверждение (неинтерактивно его нет).
- **Проверка шлюза.** С `FREEPROXY_API_KEY` — `GET {base_url}/models` с `Authorization: Bearer …` и `/health` по origin; ошибка — предупреждение, запись идёт. Без ключа — предупреждение и пропуск; `--no-verify` отключает.
- **Atomic write.** Временный файл в том же каталоге, `os.replace`; права сохраняются.

### Валидация и коды выхода

- `--base-url` — абсолютный `http(s)` без credentials/query/fragment; путь пустой, `/` или `/v1`; пустой путь/корень → `/v1`.
- `--api-key-env` — `[A-Za-z_][A-Za-z0-9_]*`; ошибка — exit 2 без записи.
- Коды: `0` — успех/no-op и любой `--dry-run` (включая `would-refuse`); `1` — отказ без `--force` или ошибка записи; `2` — ошибка аргументов.

## Codex CLI и версии

`freeproxy-setup` смотрит `codex` из `PATH` (`codex --version`) и выбирает wire-протокол:

- **0.81+** → `wire_api = "responses"` (`POST /v1/responses`: JSON/SSE, function calling).
- **≤ 0.80.x** → `wire_api = "chat"` (`POST /v1/chat/completions`).
- **Версия неизвестна** → `responses`.

Предупреждение — только для `chat` (совет обновиться до 0.84+), код выхода не меняется; проверяется `codex` из `PATH`, для `npx` — по реальной версии.
Stateless-подмножество Responses API: `input` (строка/items), `instructions`, `tools` (`function`/`custom`), `tool_choice`, `max_output_tokens`, `text.format`, `stream: true`.
`include` — advisory (`reasoning.encrypted_content` и неизвестные значения игнорируются). Не поддерживаются `store`, `previous_response_id`, `conversation`, `background`, встроенные инструменты, image/audio input — `400`.

## Общие ограничения

- Vision: нативные заменяют изображения на `[image]`; `vision` выбирает image-модели, пиксели не восстанавливает. `reasoning_content` — только если модель возвращает его и задан `compatibility.reasoningField`.
- Tool calling пересылается; нативные — prompt shim, кроме Arena (с непустым `tools` не выбирается; demo вычищает tools).
- `streamUsage` OpenCode — `false`; usage-чанков OpenAI в streaming нет.
- Sticky chat (`chat_reuse`): опция по умолчанию выключена, в поставляемых конфигах включена у DeepSeek; передавайте стабильный
  `X-Agent-Session` и историю предыдущего хода (`X-FreeProxy-Stateless: 1` — принудительный stateless; без заголовка ключ из первого
  user-сообщения, <8 символов — stateless; anonymous — только с явным заголовком). См. [providers/sticky-chat.md](providers/sticky-chat.md).
- Windows-пути (`%APPDATA%`, `%USERPROFILE%`) не поддержаны в Phase 1; используйте `--path`.

### Отличия по агентам

|Агент|Особенности и ограничения|
|---|---|
|OpenCode|Tool calls вживую не проверялись; при поломке JSON tool calls начните с `coding`. V1 не тестировался, нужен V2.|
|Codex CLI|Один `exec`-промпт 0.80.0; TUI/reasoning не проверялись; function calling в тестах, live tool calls нет.|
|Continue|CLI 1.5.47 headless; VS Code/JetBrains, edit/apply, цикл инструментов не проверялись. GUI-IDE может не видеть `export` — перезапустите из shell.|
|Cline|Агентные инструменты вживую не проверялись. Ключ в настройках: очистка данных расширения удаляет, экспорт настроек может раскрыть.|
|Roo Code|Агентные инструменты вживую не проверялись. Secret storage VS Code: экспорт/импорт или синхронизация профиля переносят на другую машину.|
|Cursor|3.32.10 несовместим: нет **Override OpenAI Base URL**; `cursor-agent` использует проприетарный API Cursor. Vision/reasoning недоступны. Старые сборки с override не проверялись.|
|Claude Code|LiteLLM 1.112.2: чат, streaming, tool use на DeepSeek (Claude Code 2.1.304, 2026-12-12); Qwen/GLM не проверены. Anthropic thinking, `cache_control`, server tools, vision не поддерживаются/не проверены; forced `tool_choice` не проверен. Windows: Bash требует Git Bash, Read/Write без него. Большие prompt/tools упираются в `FP_MAX_BODY_BYTES`/`FP_MAX_OUTPUT_TOKENS`.|

Названия пунктов GUI в Cline и Roo меняются между релизами; значения настроек прежние.

## Continue

CLI 1.5.47 проверен (2026-11-28): headless вернул `continue-ok`. Расширение VS Code/JetBrains читает тот же `~/.continue/config.yaml`, отдельно не проверялось. Требования/модели — [матрица](#матрица-поддержки).
CLI пишет `~/.continue/config.yaml`: YAML-мержа нет, существующий отклоняется без `--force`, `--force` делает backup и заменяет одним блоком. Другие модели — `--print` + вручную. `apiKey` — ссылка на секрет окружения; `apiBase` содержит `/v1` (Continue дописывает `/chat/completions`).

```yaml
name: FreeProxyAPI
version: 0.0.1
schema: v1
models:
  - name: FreeProxyAPI Auto
    provider: openai
    model: auto
    apiBase: http://127.0.0.1:8080/v1
    apiKey: ${{ secrets.FREEPROXY_API_KEY }}
    roles: [chat, edit, apply]
```

Проверка:

```bash
export FREEPROXY_API_KEY="<client key>"
cn --config ~/.continue/config.yaml -p "Reply with exactly: continue-ok" --readonly
```

Ожидается `continue-ok`. Новый файл: `--dry-run` → `would-create`; существующий без `--force` → `would-refuse`.

## Cline

Cline — GUI VS Code, вручную 2026-11-28. Файла нет: `freeproxy-setup --agent cline` печатает значения, storage не трогает. Требования/модели — [матрица](#матрица-поддержки).
`uv run freeproxy-setup --agent cline` → Cline → **Settings** → **API Configuration**:
**API Provider** `OpenAI Compatible`; **Base URL** `http://127.0.0.1:8080/v1` (Cline дописывает `/chat/completions`);
**API Key** — ключ из `FP_API_KEYS` (хранит Cline); **Model ID** — `coding` или другой алиас.
Проверка: в чате модель и `Reply with exactly: cline-ok` → `cline-ok`; ручная, не выполнялась.

## Cursor

Cursor 3.32.10 **несовместим** (2026-11-28). Файла нет: `freeproxy-setup --agent cursor` печатает справку, IDE/CLI не настраивает; в 3.32.10 нет **Override OpenAI Base URL**.
Старым сборкам с override: Base URL `http://127.0.0.1:8080/v1`; API key — ключ из `FP_API_KEYS` (не в репозиторий); Model ID — алиас или namespaced ID, например `deepseek/deepseek-chat`.
Проверка: `uv run freeproxy-setup --agent cursor`.

## Roo Code

Roo Code — GUI VS Code, вручную 2026-11-28. Файла нет: `freeproxy-setup --agent roo` печатает значения, storage не трогает. Требования/модели — [матрица](#матрица-поддержки).
`uv run freeproxy-setup --agent roo` → Roo Code → **Settings** → **Providers**:
**Provider** `OpenAI Compatible`; **Base URL** `http://127.0.0.1:8080/v1` (Roo дописывает `/chat/completions`);
**API Key** — ключ из `FP_API_KEYS` (хранит Roo); **Model ID** — `coding` или другой алиас.
Проверка: в чате модель и `Reply with exactly: roo-ok` → `roo-ok`; ручная, не выполнялась.

## Безопасность

- В конфиги попадают только имена переменных, не значения; ключ не печатается/не логируется; backup может содержать прежний конфиг — храните локально.
- CLI не читает `.env`, `secrets/`, `config/providers.local.json`, storage Cline/Roo/Cursor; шлюз — на loopback, `freeproxy-setup` не открывает его в интернет.

## Общие ошибки

- **401 `invalid_api_key`** — агент не видит `FREEPROXY_API_KEY` или ключа нет в `FP_API_KEYS`. Проверьте имя и `env`/`env_key`/`apiKey` без печати (`test -n "$FREEPROXY_API_KEY" && echo set`); ключ может быть пустым, токеном провайдера или с пробелами.
- **404 `model_not_found`** — ключ не определён в `models`, в base URL нет `/v1` (или уже есть `/chat/completions`), либо ошибочный `modelID`. Сверьтесь с `/v1/models`.
- **429 `rate_limit_exceeded`** — смотрите `Retry-After` и `X-RateLimit-*`; циклы агента умножают запросы, concurrency по умолчанию 2.
- **503 `provider_unavailable`** — кандидаты алиаса недоступны/в cooldown; проверьте `/readyz`, `/admin/status`, лог шлюза.
- **Streaming останавливается** — ищите `stream_interrupted`, повторите; fallback только до первого байта.

### Ошибки конкретных агентов

|Агент|Ошибка|Что делать|
|---|---|---|
|Claude Code|`400 'max_tokens' exceeds the gateway limit`|`CLAUDE_CODE_MAX_OUTPUT_TOKENS` ≤ `FP_MAX_OUTPUT_TOKENS`.|
|Claude Code|`400 Invalid model name passed in model=...`|`ANTHROPIC_MODEL` и `ANTHROPIC_DEFAULT_HAIKU_MODEL` = `model_name` из `bridge.yaml`.|
|Claude Code|`401 invalid_api_key`|Claude Code получает `master_key` моста, а мост в `FREEPROXY_API_KEY` — ключ шлюза.|
|Codex|`unsupported_store` / `unsupported_previous_response_id`|История в `input`, `store: false`.|
|Codex|`wire_api` не поддерживается|`freeproxy-setup --agent codex --force`.|
|Continue|существующий конфиг не обновился|YAML-мержа нет: `--force` после backup или блок вручную.|
|OpenCode|субагент работает не на своей модели|В блоке субагента нет `model`; иначе наследуется модель родителя.|
|Cursor|`POST /v1/auth/exchange_user_api_key` → 404|`cursor-agent` вызвал проприетарный endpoint вместо Chat Completions.|
|Cursor|`Warning: The provided API key is invalid.`|CLI ожидает ключ Cursor, а не ключ шлюза.|
|Cursor|нет поля `Override OpenAI Base URL`|В 3.32.10 недоступно; используйте OpenCode, Codex, Continue, Cline или Roo.|
