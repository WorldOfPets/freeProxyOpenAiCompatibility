# Настройка AI-агентов (`freeproxy-setup`)

`freeproxy-setup` подключает AI-агентов к запущенному FreeProxyAPI (`http://127.0.0.1:8080/v1`). Клиентский ключ в конфиг **не пишется** — только имя переменной (`FREEPROXY_API_KEY` по умолчанию).
Термины — [глоссарий](getting-started.md#глоссарий), установка — [installation.md](installation.md).

```bash
uv sync
uv run freeproxy-setup --list
uv run freeproxy-setup --agent opencode
uv run freeproxy-setup --agent codex --path /tmp/codex.toml --dry-run
uv run freeproxy-setup --agent all --yes
```

## Матрица поддержки

`auto` — CLI пишет конфиг, `manual` — печатает значения для GUI, `incompatible` — объясняет мост и ничего не пишет.

| Агент | Режим | Проверка | Гайд |
| --- | --- | --- | --- |
| OpenCode | `auto` | 2.3.2: чат, streaming, алиасы | [opencode.md](agents/opencode.md) |
| Codex CLI | `auto` | 0.80.0: `exec`; 0.81+ через Responses API (`/v1/responses`) | [codex.md](agents/codex.md) |
| Continue | `auto` | CLI 1.5.47: headless-проверка (`continue-ok`) | [Continue](#continue) |
| Cline | `manual` | вручную в UI, 2026-11-28 | [Cline](#cline) |
| Roo Code | `manual` | вручную в UI, 2026-11-28 | [Roo Code](#roo-code) |
| Cursor | `manual` | 3.32.10: нет Override Base URL; CLI для старых сборок | [Cursor](#cursor) |
| Claude Code | `incompatible` | мост LiteLLM 1.112.2 + Claude Code 2.1.304 (2026-12-12, macOS): чат, streaming, tool use на DeepSeek; 2.1.337/Windows — чат и streaming (2026-12-05) | [claude.md](agents/claude.md) |

Владелец матрицы: maintainers. Сверка: перед релизом; последняя редакция — 2026-12-12.

### Чек-лист перед релизом

- [ ] `uv run freeproxy-setup --list` совпадает с таблицей.
- [ ] Для `auto` выполнен `--dry-run`/`--print`; в конфиге нет значений ключей.
- [ ] Сверены версии CLI: `opencode --version`, `codex --version`, `cn --version`, `cursor-agent --version`, `claude --version` (или CLI недоступен).
- [ ] Для `manual`/`incompatible` обновлены даты, ссылки на issue/PR и ограничения.
- [ ] Обновлены дата сверки и, при необходимости, владелец.

Пример мульти-агентной схемы OpenCode — `examples/opencode-multi-agent.jsonc` ([opencode.md](agents/opencode.md)).

## Предварительные требования

- Шлюз запущен на loopback (`http://127.0.0.1:8080`), авторизован провайдер (`uv run freeproxy-auth status`), есть клиентский ключ из `FP_API_KEYS`.
- Установлены `uv`, агент (для Codex/Claude Code через `npx`/npm — Node.js); каталог конфига доступен для записи.

## Клиентский ключ

Конфиги получают только **имена** переменных (`env`, `env_key`, `${{ secrets.… }}`); Cline и Roo хранят ключ в настройках.
Не печатайте, не логируйте и не коммитьте ключ; не вставляйте его в файлы проекта, `.env` или скриншоты.

```bash
export FREEPROXY_API_KEY="<client key>"
```

```powershell
$env:FREEPROXY_API_KEY = "<client key>"
```

## Общие модели и алиасы

Маршрут — порядок кандидатов; резервный маршрут возможен только до первого байта ответа.

| Алиас | Маршрут |
| --- | --- |
| `auto` | GLM Flash → Qwen Max → DeepSeek Chat → Arena |
| `fast` | GLM Flash → Qwen Plus → DeepSeek Chat → Arena |
| `coding` | Qwen 3.7 Plus → GLM 4.7 → DeepSeek Chat → Arena |
| `reasoning` | DeepSeek Reasoner → GLM 5.3 → Qwen Max |
| `vision` | Qwen 3.8 Max → GLM-5v |
| `arena-ai` | Arena Gemini 3.8 Flash → Qwen Max → DeepSeek Chat |

Arena в `auto`/`fast`/`coding` — local opt-in; пока выключена, алиасы идут в GLM/Qwen/DeepSeek, а `arena-ai` начинается с Qwen.
`arena-ai` — experimental (ToS/аккаунт risk), `tools: false`. Namespaced ID (`glm/glm-4.7`, `qwen/qwen3.7-plus`, `deepseek/deepseek-chat`) обходят резервный маршрут; список — `GET /v1/models`.
Клиентские лимиты общие: `FP_CLIENT_RPM=30`, `FP_CLIENT_MAX_CONCURRENCY=2`, `FP_CLIENT_DAILY_REQUESTS=1000`. Циклы агента и субагенты упираются в `429` с `Retry-After` и `X-RateLimit-*` ([rate-limiting.md](rate-limiting.md)).
Запросы бесплатны (веб-чаты), ценой являются квоты и риск блокировки аккаунта.

## CLI

| Флаг | Действие |
| --- | --- |
| `--agent <name>` | агент; можно повторять, `all` — все |
| `--list` | список агентов и уровня поддержки |
| `--base-url <url>` | адрес шлюза (по умолчанию `http://127.0.0.1:8080/v1`) |
| `--api-key-env <name>` | имя env-переменной (по умолчанию `FREEPROXY_API_KEY`), формат `[A-Za-z_][A-Za-z0-9_]*` |
| `--path <file>` | путь для одного файлового агента (`opencode`, `codex`, `continue`) |
| `--dry-run` | показать действие, ничего не писать |
| `--print` | напечатать конфиг в stdout |
| `--force` | backup и замена существующего конфига |
| `--yes` | без интерактивного подтверждения |
| `--no-verify` | не проверять `/v1/models` и `/health` |

`--path` работает только с одним `--agent` и только для файловых агентов; для `manual`/`incompatible` даёт ошибку аргументов.

## Поведение `freeproxy-setup`

### Существующие файлы

- **OpenCode и Continue.** Без `--force` файл не трогается; JSONC/YAML-мержа нет.
- **Codex.** Слияние по `[model_providers.freeproxy]` и `[profiles.freeproxy]` независимо: добавляется только
  отсутствующая; обе есть — no-op (exit 0). `--force` переписывает обе таблицы целиком, остальной файл сохраняется
  (комментарии и пустые строки внутри теряются, backup хранит исходник). Inline-таблицы и dotted keys `--force` не
  переписывает: отказ без записи и backup. При отличии таблицы вывод перечисляет только имена ключей (без значений), без
  `--force` таблица не перезаписывается.

### TOML, backup и симлинки

- **Валидация TOML.** Итог Codex-конфига проверяется `tomllib.loads` **до** записи и backup; невалидный текст — exit 1, файл и backup не создаются. Невалидный исходный `config.toml` не меняется даже с `--force`.
- **Backup.** `<path>.bak-YYYYmmdd-HHMMSS` создаётся только при реальной перезаписи (не при создании, no-op, `--dry-run`, `--print`). POSIX сохраняет права файла; Windows mode не переносит. Для симлинка backup хранит саму ссылку, путь заменяется обычным файлом (режим по умолчанию), цель не меняется.
- **Симлинки.** Симлинк (висячий или рабочий) считается существующим и не разыменовывается. OpenCode/Continue без
  `--force` отказывают (`refused`/`would-refuse`), даже для висячей ссылки. Codex читает файл для мержа: без `--force`
  no-op или добавление таблиц, с `--force` — перезапись таблиц; висячую ссылку создаёт заново в обоих режимах. Занятое
  висячее имя `.bak-*` пропускается в пользу `-1`, `-2`, ...

### Режимы и проверки

- **`--dry-run`** показывает `would-create`, `would-update` (точные блоки для Codex), `would-noop` (обе таблицы есть) или `would-refuse` (OpenCode/Continue без `--force`); ничего не пишет и backup не создаёт.
- **`--print`** печатает конфиг; для Codex — итоговый файл (существующий текст + добавленные блоки), даже при no-op.
- **`--path`** переопределяет путь ровно для одного файлового агента; **`--yes`** отключает подтверждение (в неинтерактивном режиме оно не запрашивается).
- **Проверка шлюза.** Если `FREEPROXY_API_KEY` задан, CLI делает `GET {base_url}/models` с `Authorization: Bearer …` и проверяет `/health` по origin; ошибка — предупреждение, запись идёт. Без ключа — предупреждение и пропуск; `--no-verify` отключает проверку.
- **Atomic write.** Временный файл в том же каталоге, замена через `os.replace`; права файла сохраняются.

### Валидация и коды выхода

- `--base-url` — только абсолютный `http(s)` без credentials, query и fragment, путь пустой, `/` или `/v1`; пустой путь/корень дополняется до `/v1`.
- `--api-key-env` — имя env-переменной `[A-Za-z_][A-Za-z0-9_]*`; ошибка — exit 2 без записи.
- Коды: `0` — успех/no-op и любой `--dry-run` (включая `would-refuse`); `1` — отказ без `--force` или ошибка записи; `2` — ошибка аргументов.

## Codex CLI и версии

`freeproxy-setup` смотрит `codex` из `PATH` (`codex --version`) и выбирает wire-протокол:

- **0.81+** → `wire_api = "responses"` (`POST /v1/responses`: JSON/SSE, function calling).
- **≤ 0.80.x** → `wire_api = "chat"` (`POST /v1/chat/completions`).
- **Версия неизвестна** → по умолчанию `responses`.

Предупреждение печатается только для старых версий с `chat` (советует обновиться до 0.84+), код выхода не меняется; проверяется только `codex` из `PATH`, для `npx` ориентируйтесь на реальную версию.

Stateless-подмножество Responses API: `input` (строка/items), `instructions`, `tools` (`function`/`custom`),
`tool_choice`, `max_output_tokens`, `text.format`, `stream: true`. `include` — advisory
(`reasoning.encrypted_content` и неизвестные значения игнорируются). Не поддерживаются `store`, `previous_response_id`,
`conversation`, `background`, встроенные инструменты, image/audio input — `400`.

## Общие ограничения

- Vision: нативные провайдеры заменяют изображения на `[image]`; `vision` выбирает модели с поддержкой изображений, но не восстанавливает пиксели. `reasoning_content` — только если модель его возвращает и задан `compatibility.reasoningField`.
- Tool calling пересылается; нативные провайдеры используют prompt shim, кроме Arena (с непустым `tools` не выбирается; demo-провайдер вычищает tools).
- `streamUsage` для OpenCode равен `false`; usage-чанков OpenAI в streaming нет.
- Sticky chat (`chat_reuse`) по умолчанию выключен; если включён, передавайте стабильный `X-Agent-Session` и историю предыдущего хода (без заголовка ключ из первого user-сообщения, <8 символов — stateless). См. [providers/sticky-chat.md](providers/sticky-chat.md).
- Windows-пути (`%APPDATA%`, `%USERPROFILE%`) не поддержаны в Phase 1; используйте `--path`.

### Отличия по агентам

| Агент | Особенности и ограничения |
| --- | --- |
| OpenCode | Tool calls вживую не проверялись; если модель ломает JSON tool calls, начните с `coding`. OpenCode V1 не тестировался, используйте формат V2. |
| Codex CLI | Проверен один `exec`-промпт 0.80.0. TUI и показ reasoning не проверялись; function calling покрыт тестами, живой проверки tool calls не было. |
| Continue | CLI 1.5.47 headless; расширение VS Code/JetBrains, edit/apply и цикл инструментов не проверялись. IDE из GUI может не видеть `export` из терминала — перезапустите её из shell с переменной. |
| Cline | Агентное использование инструментов вживую не проверялось. Ключ хранится в настройках Cline: очистка данных расширения его удаляет, экспорт настроек может раскрыть. |
| Roo Code | Агентное использование инструментов вживую не проверялось. Секреты в secret storage VS Code: экспорт/импорт или синхронизация профиля переносят их на другую машину. |
| Cursor | 3.32.10 несовместим: нет **Override OpenAI Base URL**; `cursor-agent` говорит на проприетарном API Cursor. Vision и reasoning недоступны. Старые сборки с override не проверялись. |
| Claude Code | Чат, streaming и tool use через LiteLLM 1.112.2; tool use подтверждён на DeepSeek (2026-12-12, Claude Code 2.1.304), Qwen и GLM не проверены. Anthropic thinking, `cache_control`, server tools и vision не поддерживаются/не проверены; forced `tool_choice` не проверен. На Windows Bash требует Git Bash, Read/Write работают без него. Большой системный промпт и tools упираются в `FP_MAX_BODY_BYTES`/`FP_MAX_OUTPUT_TOKENS`. |

Названия пунктов GUI в Cline и Roo меняются между релизами; значения настроек прежние.

## Continue

Continue CLI 1.5.47 проверен (2026-11-28): headless-вызов вернул `continue-ok`. Расширение VS Code/JetBrains читает тот же `~/.continue/config.yaml`, но отдельно не проверялось. Общие требования и модели — в [матрице поддержки](#матрица-поддержки).
CLI пишет `~/.continue/config.yaml`. YAML-мержа нет: существующий файл отклоняется без `--force`, а `--force` делает
backup и заменяет его одним блоком. С другими моделями используйте `--print` и добавьте запись вручную. `apiKey` —
ссылка на секрет из окружения; `apiBase` содержит `/v1` (Continue сам дописывает `/chat/completions`).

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

Ожидаемый вывод: `continue-ok`. Для нового файла `--dry-run` показывает `would-create`, для существующего без `--force` — `would-refuse`.

## Cline

Cline — GUI-расширение VS Code; проверено вручную в UI 2026-11-28. Файлового конфига нет: `freeproxy-setup --agent cline` только печатает значения и не трогает storage Cline. Общие требования и модели — в [матрице поддержки](#матрица-поддержки).

Запустите `uv run freeproxy-setup --agent cline` и перенесите значения в VS Code: Cline → **Settings** → **API
Configuration**. **API Provider** — `OpenAI Compatible`; **Base URL** — `http://127.0.0.1:8080/v1`
(Cline сам дописывает `/chat/completions`); **API Key** — клиентский ключ из `FP_API_KEYS` (хранится настройками Cline);
**Model ID** — `coding` (или другой алиас из общей таблицы).

Проверка: в чате выберите модель и отправьте `Reply with exactly: cline-ok`. Ожидаемый ответ: `cline-ok`. Проверка ручная, в среде проверки не выполнялась.

## Cursor

Cursor 3.32.10 **несовместим** с FreeProxyAPI (проверено 2026-11-28). Файлового конфига нет:
`freeproxy-setup --agent cursor` только печатает справку и не настраивает ни IDE, ни CLI; в 3.32.10 нет **Override
OpenAI Base URL**, применить значения нельзя. Значения для старых сборок, где override ещё был: Base URL
`http://127.0.0.1:8080/v1`; API key — клиентский ключ из `FP_API_KEYS` (не вставляйте в файл репозитория); Model ID —
алиас или namespaced ID, например `deepseek/deepseek-chat`.

Проверка: `uv run freeproxy-setup --agent cursor`.

## Roo Code

Roo Code — GUI-расширение VS Code; проверено вручную в UI 2026-11-28. Файлового конфига нет: `freeproxy-setup --agent roo` только печатает значения и не трогает storage Roo. Общие требования и модели — в [матрице поддержки](#матрица-поддержки).

Запустите `uv run freeproxy-setup --agent roo` и перенесите значения в VS Code: Roo Code → **Settings** → **Providers**.
**Provider** — `OpenAI Compatible`; **Base URL** — `http://127.0.0.1:8080/v1` (Roo сам дописывает `/chat/completions`);
**API Key** — клиентский ключ из `FP_API_KEYS` (хранится самим Roo); **Model ID** — `coding`
(или другой алиас из общей таблицы).

Проверка: в чате выберите модель и отправьте `Reply with exactly: roo-ok`. Ожидаемый ответ: `roo-ok`. Проверка ручная, в среде проверки не выполнялась.

## Безопасность

- В конфиги попадают только имена переменных, не значения; ключ не печатается и не логируется; backup может содержать прежний конфиг — храните локально.
- CLI не читает `.env`, `secrets/`, `config/providers.local.json` и storage Cline/Roo/Cursor; шлюз должен работать на loopback, `freeproxy-setup` не открывает его в интернет.

## Общие ошибки

- **401 `invalid_api_key`** — агент не видит `FREEPROXY_API_KEY` или ключа нет в `FP_API_KEYS`. Проверьте имя переменной и `env`/`env_key`/`apiKey`, не печатая значение (`test -n "$FREEPROXY_API_KEY" && echo set`); ключ может быть пустым, токеном провайдера или содержать пробелы.
- **404 `model_not_found`** — ключ не определён в `models`, в base URL нет `/v1` (или уже есть `/chat/completions`), либо ошибочный `modelID`. Сверьтесь с `/v1/models`.
- **429 `rate_limit_exceeded`** — смотрите `Retry-After` и `X-RateLimit-*`; циклы агента умножают запросы, concurrency по умолчанию 2.
- **503 `provider_unavailable`** — все кандидаты алиаса недоступны/в cooldown; проверьте `/readyz`, `/admin/status`, лог шлюза.
- **Streaming останавливается** — ищите `stream_interrupted`, затем повторите; резервный маршрут только до первого байта.

### Ошибки конкретных агентов

| Агент | Ошибка | Что делать |
| --- | --- | --- |
| Claude Code | `400 'max_tokens' exceeds the gateway limit` | `CLAUDE_CODE_MAX_OUTPUT_TOKENS` ≤ `FP_MAX_OUTPUT_TOKENS`. |
| Claude Code | `400 Invalid model name passed in model=...` | `ANTHROPIC_MODEL` и `ANTHROPIC_DEFAULT_HAIKU_MODEL` должны совпадать с `model_name` в `bridge.yaml`. |
| Claude Code | `401 invalid_api_key` | Claude Code получает `master_key` моста, а мост в `FREEPROXY_API_KEY` — ключ шлюза. |
| Codex | `unsupported_store` / `unsupported_previous_response_id` | Передавайте историю в `input` и `store: false`. |
| Codex | `wire_api` не поддерживается | `freeproxy-setup --agent codex --force`. |
| Continue | существующий конфиг не обновился | YAML-мержа нет: `--force` после backup или добавьте блок вручную. |
| OpenCode | субагент работает не на своей модели | В блоке субагента нет `model`; без него наследуется модель родителя. |
| Cursor | `POST /v1/auth/exchange_user_api_key` → 404 | `cursor-agent` вызвал проприетарный endpoint вместо Chat Completions. |
| Cursor | `Warning: The provided API key is invalid.` | CLI ожидает ключ Cursor, а не ключ шлюза. |
| Cursor | нет поля `Override OpenAI Base URL` | В 3.32.10 недоступно; используйте OpenCode, Codex, Continue, Cline или Roo. |
