# Настройка AI-агентов (`freeproxy-setup`)

`freeproxy-setup` — CLI, которое подключает популярные AI-агенты к уже
запущенному FreeProxyAPI (`http://127.0.0.1:8080/v1`). Ключ клиента **никогда
не записывается в конфиг**: агент читает его из переменной окружения
(`FREEPROXY_API_KEY` по умолчанию). Термины — в [глоссарии](glossary.md),
установка и запуск — в [installation.md](installation.md).

```bash
uv sync
uv run freeproxy-setup --list
uv run freeproxy-setup --agent opencode
uv run freeproxy-setup --agent codex --path /tmp/codex.toml --dry-run
uv run freeproxy-setup --agent all --yes
```

## Матрица поддержки

В таблице зафиксированы версии и известные даты проверок; актуальность
сверяется по чек-листу ниже. `auto` — CLI пишет конфиг, `manual` — печатает
значения для GUI, `incompatible` — объясняет мост и ничего не пишет.

| Агент | Режим | Проверка | Гайд |
| --- | --- | --- | --- |
| OpenCode | `auto` | 2.3.2: чат, streaming, алиасы | [opencode.md](agents/opencode.md) |
| Codex CLI | `auto` | 0.80.0: `exec`; 0.81+ через Responses API (`/v1/responses`) | [codex.md](agents/codex.md) |
| Continue | `auto` | CLI 1.5.47: headless-проверка (`continue-ok`) | [continue.md](agents/continue.md) |
| Cline | `manual` | проверено вручную в UI, 2026-11-28 | [cline.md](agents/cline.md) |
| Roo Code | `manual` | проверено вручную в UI, 2026-11-28 | [roo.md](agents/roo.md) |
| Cursor | `manual` | 3.32.10: нет Override Base URL; CLI печатает manual-инструкции для старых сборок | [cursor.md](agents/cursor.md) |
| Claude Code | `incompatible` | мост LiteLLM 1.112.2 + Claude Code 2.1.304 (2026-12-12, macOS): чат, streaming, tool use на DeepSeek; 2.1.337/Windows — чат и streaming (2026-12-05) | [claude.md](agents/claude.md) |

**Владелец матрицы:** maintainers. **Сверка:** перед каждым релизом;
последняя редакция — 2026-12-12.

### Чек-лист перед релизом

- [ ] `uv run freeproxy-setup --list` показывает те же режимы, что и таблица.
- [ ] Для `auto`-агентов выполнен `--dry-run` или `--print`; в конфиге нет
  значений ключей.
- [ ] Версии сверены с установленными CLI: `opencode --version`,
  `codex --version`, `cn --version`, `cursor-agent --version`,
  `claude --version` (или зафиксировано, что CLI недоступен).
- [ ] Для `manual`/`incompatible` обновлены даты, ссылки на issue/PR и
  ограничения.
- [ ] Обновлены дата последней сверки и, при необходимости, владелец.

Для OpenCode есть готовый мульти-агентный пример
`examples/opencode-multi-agent.jsonc`; детали — в [opencode.md](agents/opencode.md).

## Предварительные требования

- FreeProxyAPI запущен на loopback, по умолчанию `http://127.0.0.1:8080`.
- Авторизован хотя бы один нативный провайдер: `uv run freeproxy-auth status`.
- Есть клиентский ключ из `FP_API_KEYS` (не токен провайдера).
- Установлены `uv` и нужная версия агента; для Codex и Claude Code через
  `npx`/npm нужен Node.js.
- Каталог конфига агента доступен для записи.

## Клиентский ключ

OpenCode и Continue читают ключ из переменной, указанной в `env`/`apiKey`;
Codex — из имени в `env_key`; Cline и Roo хранят его в своих настройках.
В конфиги попадают только **имена** переменных (`env`, `env_key`,
`${{ secrets.… }}`), не значения.

```bash
export FREEPROXY_API_KEY="<client key>"
```

PowerShell:

```powershell
$env:FREEPROXY_API_KEY = "<client key>"
```

Значение не печатается и не логируется. Не вставляйте ключ в файл проекта,
закоммиченный `.env`, `config.toml`, `config.yaml` или скриншот.

## Общие модели и алиасы

Все агенты используют одни и те же алиасы шлюза. Маршрут — порядок
кандидатов; резервный маршрут возможен только до первого байта ответа.

| Алиас | Маршрут |
| --- | --- |
| `auto` | GLM Flash → Qwen Max → DeepSeek Chat → Arena |
| `fast` | GLM Flash → Qwen Plus → DeepSeek Chat → Arena |
| `coding` | Qwen 3.7 Plus → GLM 4.7 → DeepSeek Chat → Arena |
| `reasoning` | DeepSeek Reasoner → GLM 5.3 → Qwen Max |
| `vision` | Qwen 3.8 Max → GLM-5v |
| `arena-ai` | Arena Gemini 3.8 Flash → Qwen Max → DeepSeek Chat |

Arena в цепочках `auto`/`fast`/`coding` — local opt-in. Пока она выключена, эти
алиасы идут в GLM/Qwen/DeepSeek, а `arena-ai` начинается с Qwen. `arena-ai` —
experimental (ToS/аккаунт risk), `tools: false`.

Namespaced ID, например `glm/glm-4.7`, `qwen/qwen3.7-plus` и
`deepseek/deepseek-chat`, шлюз тоже принимает. Они обходят резервный маршрут
алиаса. Актуальный список — `GET /v1/models`.

Все агенты делят клиентские лимиты: `FP_CLIENT_RPM=30`,
`FP_CLIENT_MAX_CONCURRENCY=2`, `FP_CLIENT_DAILY_REQUESTS=1000`. Циклы агента
умножают запросы, поэтому одновременные субагенты легко упираются в `429` с
`Retry-After` и `X-RateLimit-*`. Денежная стоимость запроса нулевая (бесплатные
веб-чаты), ценой являются квоты и риск блокировки аккаунта. Подробнее —
[rate-limiting.md](rate-limiting.md).

## CLI

| Флаг | Действие |
| --- | --- |
| `--agent <name>` | агент; можно повторять, `all` — все |
| `--list` | список агентов и уровня поддержки |
| `--base-url <url>` | адрес шлюза (по умолчанию `http://127.0.0.1:8080/v1`); абсолютный `http(s)` без credentials, query и fragment, путь только пустой, `/` или `/v1`, пустой путь дополняется до `/v1` |
| `--api-key-env <name>` | имя env-переменной (по умолчанию `FREEPROXY_API_KEY`), допустимый формат `[A-Za-z_][A-Za-z0-9_]*` |
| `--path <file>` | путь для одного файлового агента (`opencode`, `codex`, `continue`) |
| `--dry-run` | показать действие, ничего не писать |
| `--print` | напечатать конфиг в stdout |
| `--force` | backup и замена существующего конфига |
| `--yes` | без интерактивного подтверждения |
| `--no-verify` | не проверять `/v1/models` и `/health` |
| `--allow-insecure-http` | разрешить настройку агента на не-loopback `http://`; без флага такой адрес даёт ошибку exit 2 |

`--path` работает только с одним `--agent` и только для файловых агентов; для
`manual`/`incompatible` он даёт ошибку аргументов.

## HTTP и API-ключ

`freeproxy-setup` проверяет `--base-url` перед записью конфига, потому что
агент будет отправлять клиентский ключ позже. Проверка выполняется всегда,
даже с `--no-verify`, `--dry-run` или `--print` (кроме `--list`).

- `https://` — без предупреждений.
- `http://` на loopback (`127.0.0.1`, `::1`, `localhost`) — конфиг
  настраивается, но в stderr печатается предупреждение. Такой адрес —
  значение по умолчанию, поэтому предупреждение появляется и без явного
  `--base-url`.
- `http://` на не-loopback хосте без `--allow-insecure-http` — ошибка
  аргументов с кодом `2`; файлы и backup не создаются, конфиг не печатается.
  С флагом команда печатает предупреждение в stderr и продолжает работу.

Предупреждения и ошибки не содержат значения ключа. В `--json` режима
`freeproxy-setup` нет; строка `{"ok": false, ...}` для non-loopback `http://`
появляется у `freeproxy-status`, `freeproxy-check` и `freeproxy-verify`.

## Поведение `freeproxy-setup`

- **Существующие файлы.** OpenCode и Continue: файл не трогается без
  `--force` (JSONC- и YAML-мерж не поддерживается). Codex: слияние TOML
  выполняется по таблицам `[model_providers.freeproxy]` и
  `[profiles.freeproxy]` независимо — добавляется только отсутствующая
  таблица, существующая не дублируется. Если обе таблицы уже есть, это no-op
  (exit 0); `--force` переписывает обе таблицы целиком, сохраняя остальной
  файл. Комментарии и пустые строки внутри `[model_providers.freeproxy]` и
  `[profiles.freeproxy]` при этом теряются; backup сохраняет исходный файл.
  Inline-таблицы и dotted keys `--force` не переписывает: отказ означает
  отсутствие записи и backup, файл остаётся байт-в-байт прежним. Если
  существующая таблица отличается от ожидаемой, вывод перечисляет только имена
  ключей (без значений), а без `--force` она не перезаписывается.
- **Валидация TOML.** Итоговый текст Codex-конфига проверяется через
  `tomllib.loads` **до** записи и backup. Если он невалиден, CLI завершается с
  кодом 1, файл и backup не создаются. Это же защищает сложные раскладки,
  например многострочный массив с вложенными `[...]`: такая замена тоже
  отклоняется до записи. Невалидный исходный `config.toml` не меняется даже с
  `--force` — исправьте файл вручную.
- **Backup.** Копия `<path>.bak-YYYYmmdd-HHMMSS` создаётся только когда файл
  действительно перезаписывается (создание нового файла, no-op, `--dry-run` и
  `--print` backup не делают). Права обычного файла сохраняются на POSIX; на
  Windows перенос mode пропускается, и бэкап сохраняет режим, выставленный при
  создании; если путь — симлинк, backup хранит саму ссылку, а путь заменяется
  обычным файлом с режимом по умолчанию, цель ссылки не изменяется.
- **Симлинки.** Симлинк в целевом пути (висячий или рабочий) считается
  существующим (для проверки и backup) и не разыменовывается при записи.
  OpenCode и Continue без `--force` отказываются (`refused`/`would-refuse`),
  даже если ссылка висячая. Codex читает существующий файл для TOML-мержа:
  без `--force` это no-op или добавление недостающих таблиц, с `--force` —
  перезапись таблиц; висячую ссылку он создаёт заново в обоих режимах. При
  записи backup сохраняет саму ссылку, а путь заменяется обычным файлом; цель
  ссылки не перезаписывается (Codex может прочитать её для мержа). Занятое
  висячее имя `.bak-*` пропускается в пользу `-1`, `-2`, ...
- **`--dry-run`** показывает реальный исход: `would-create`, `would-update`
  (включая точные блоки для Codex), `would-noop` (обе таблицы уже есть) или
  `would-refuse` (существующий OpenCode/Continue-файл без `--force`). Ничего не
  пишется, backup не создаётся.
- **`--print`** печатает готовый конфиг в stdout. Для Codex печатается итоговый
  файл (существующий текст плюс добавленные блоки) даже когда изменение было бы
  no-op.
- **`--path`** переопределяет путь ровно для одного файлового агента.
- **Валидация аргументов.** `--base-url` принимает только абсолютный
  `http(s)` адрес без credentials, query и fragment, где путь пустой, `/` или
  `/v1`; пустой путь или корень дополняется до `/v1`. `--api-key-env` должен быть
  корректным именем переменной окружения (`[A-Za-z_][A-Za-z0-9_]*`); при любой
  ошибке CLI завершается с кодом 2 и не пишет файлы.
- **`--yes`** отключает интерактивное подтверждение; в неинтерактивном режиме
  подтверждение не запрашивается.
- **Проверка шлюза.** Если `FREEPROXY_API_KEY` задан, CLI делает
  `GET {base_url}/models` с `Authorization: Bearer …` и проверяет `/health` по
  origin. Ошибка или недоступность — предупреждение, запись всё равно
  выполняется. Незаданный ключ — предупреждение и пропуск проверки.
  `--no-verify` отключает её полностью.
- **Atomic write.** Временный файл создаётся в том же каталоге и заменяется
  через `os.replace`; права существующего файла сохраняются.
- **Коды выхода.** `0` — успех/no-op, а также любой `--dry-run` (включая
  `would-refuse`; ошибка аргументов по-прежнему `2`); `1` — реальный отказ без
  `--force` или ошибка записи; `2` — ошибка аргументов.

## Codex CLI и версии

`freeproxy-setup` определяет версию установленного `codex` (`codex --version`)
и выбирает wire-протокол:

- **0.81+** → `wire_api = "responses"`. Шлюз нативно обслуживает
  `POST /v1/responses` (JSON и SSE, function calling), мост не нужен.
- **≤ 0.80.x** → `wire_api = "chat"`. Проверенный путь на
  `POST /v1/chat/completions`.
- **Версия неизвестна** (Codex не в `PATH` или вывод не разобран) → по
  умолчанию `wire_api = "responses"`.

Предупреждение печатается только для версий, которые старше Responses API, но
всё ещё поддерживают `chat`; оно подсказывает обновиться до 0.84+, код выхода
не меняется. Проверка смотрит только на `codex` из `PATH`; при запуске
закреплённой версии через `npx` ориентируйтесь на реальную версию запуска.

Stateless-подмножество Responses API: `input` (строка/items), `instructions`,
`tools` (`function`/`custom`), `tool_choice`, `max_output_tokens`,
`text.format`, `stream: true`. Поле `include` принимается как advisory:
`reasoning.encrypted_content` и другие неизвестные значения игнорируются.
Не поддерживаются `store`, `previous_response_id`, `conversation`,
`background`, встроенные инструменты и image/audio input — они дают `400` с
понятным кодом.

## Общие ограничения

- Vision: нативные провайдеры заменяют изображения на `[image]`; алиас `vision`
  выбирает модели с поддержкой изображений, но не восстанавливает пиксели.
  `reasoning_content` появляется, только когда модель апстрима его возвращает и
  в записи модели задан `compatibility.reasoningField`.
- Tool calling шлюз пересылает; нативные провайдеры используют prompt shim,
  кроме Arena: с непустым `tools` она не выбирается, а демо-провайдер вычищает
  tools.
- `streamUsage` для OpenCode равен `false`; не ожидайте usage-чанков OpenAI во
  время streaming.
- Sticky chat (`chat_reuse`) по умолчанию выключен. Если он включён у
  native-провайдера, агенту рекомендуется передавать стабильный
  `X-Agent-Session` и возвращать assistant-ответ предыдущего хода; без
  заголовка ключ выводится из первого user-сообщения (короче 8 символов —
  stateless). См. [providers/sticky-chat.md](providers/sticky-chat.md).
- Windows-пути (`%APPDATA%`, `%USERPROFILE%`) не поддержаны в Phase 1;
  используйте `--path`.

### Отличия по агентам

| Агент | Что проверено | Особенности и ограничения |
| --- | --- | --- |
| OpenCode | чат, streaming, алиасы | Tool calls вживую не проверялись: если модель ломает JSON tool calls, начните с `coding`. OpenCode V1 не тестировался, используйте формат V2. |
| Codex CLI | один `exec`-промпт 0.80.0 | TUI и показ reasoning не проверялись, Codex может кэшировать или показывать reasoning иначе; function calling покрыт тестами, но живой проверки tool calls конкретной версией не было. |
| Continue | Continue CLI 1.5.47, headless | Расширение VS Code/JetBrains, edit/apply и цикл инструментов не проверялись. Переменную должен унаследовать процесс расширения: IDE из GUI может не видеть `export` из терминала, перезапустите её из shell с этой переменной. |
| Cline | вручную в UI | Агентное использование инструментов вживую не проверялось. Ключ хранится в настройках Cline: очистка данных расширения его удаляет, экспорт настроек может раскрыть. |
| Roo Code | вручную в UI | Агентное использование инструментов вживую не проверялось. Секреты лежат в secret storage VS Code: экспорт/импорт или синхронизация профиля переносят их на другую машину. |
| Cursor | manual для старых сборок; 3.32.10 несовместим | Нет **Override OpenAI Base URL**, настройки моделей не принимают произвольный OpenAI-эндпоинт; Cursor Agent CLI (`cursor-agent`, сборка `2026.11.22`) говорит на проприетарном API Cursor, а не на Chat Completions. Vision и reasoning недоступны. Старые сборки с base URL override не проверялись. |
| Claude Code | чат, streaming и tool use через LiteLLM 1.112.2 | Tool use подтверждён на DeepSeek (2026-12-12, Claude Code 2.1.304); Qwen и GLM не проверены. Anthropic thinking, кэш промптов (`cache_control`), server tools и vision не поддерживаются или не проверены; forced `tool_choice` не проверен. На Windows Bash требует Git Bash, Read и Write работают без него. Claude Code отправляет свой системный промпт и много инструментов, поэтому запросы крупные: учитывайте `FP_MAX_BODY_BYTES` и `FP_MAX_OUTPUT_TOKENS`. |

Названия пунктов GUI в Cline и Roo меняются между релизами; значения из
разделов настройки остаются прежними.

## Безопасность

- В конфиги попадают только **имена** переменных, не значения ключей.
- Значение ключа не печатается и не логируется. В документации, примерах и
  скриншотах указывайте только имя `FREEPROXY_API_KEY`, а не клиентский ключ
  из `FP_API_KEYS`.
- OpenCode и Continue не перезаписываются без `--force`; Codex сливается по
  таблицам. Backup `<path>.bak-YYYYmmdd-HHMMSS` создаётся только при реальной
  перезаписи и может содержать прежний конфиг — храните его локально.
- CLI не читает `.env`, `secrets/`, `config/providers.local.json` и не
  обращается к внутреннему storage Cline/Roo/Cursor.
- Запускайте шлюз на loopback; `freeproxy-setup` не открывает его в интернет.

## Общие ошибки

- **401 `invalid_api_key`** — агент не видит `FREEPROXY_API_KEY` или значения
  нет в `FP_API_KEYS`. Проверьте имя переменной и `env`/`env_key`/`apiKey`, не
  печатая значение (`test -n "$FREEPROXY_API_KEY" && echo set`); поле ключа
  может быть пустым, содержать токен провайдера вместо клиентского ключа или
  лишние пробелы по краям.
- **404 `model_not_found`** — выбранный ключ не определён в `models`, в
  base URL нет `/v1` (или он уже включает `/chat/completions`) либо прямой
  `modelID` указан с ошибкой. Сверьтесь с `/v1/models`.
- **429 `rate_limit_exceeded`** — смотрите `Retry-After` и `X-RateLimit-*`.
  Циклы агента умножают запросы; клиентская concurrency по умолчанию — 2.
- **503 `provider_unavailable`** — все кандидаты алиаса недоступны или в
  cooldown. Проверьте `/readyz`, `/admin/status` и лог шлюза.
- **Streaming останавливается** — ищите терминальное событие
  `stream_interrupted`, затем повторите. Резервный маршрут возможен только до
  первого байта.

### Ошибки конкретных агентов

| Агент | Ошибка | Что делать |
| --- | --- | --- |
| Claude Code | `400 'max_tokens' exceeds the gateway limit` | `CLAUDE_CODE_MAX_OUTPUT_TOKENS` не больше `FP_MAX_OUTPUT_TOKENS`. |
| Claude Code | `400 Invalid model name passed in model=...` | `ANTHROPIC_MODEL` и `ANTHROPIC_DEFAULT_HAIKU_MODEL` должны совпадать с `model_name` в `bridge.yaml`. |
| Claude Code | `401 invalid_api_key` | Перепутаны ключи: Claude Code получает `master_key` моста, а мост в `FREEPROXY_API_KEY` — ключ шлюза. |
| Codex | `unsupported_store` / `unsupported_previous_response_id` | Клиент использует серверное состояние: передавайте историю в `input` и `store: false`. |
| Codex | `wire_api` не поддерживается | Перегенерируйте конфиг: `freeproxy-setup --agent codex --force`. |
| Continue | существующий конфиг не обновился | YAML-мержа нет: используйте `--force` после backup или добавьте сгенерированный блок вручную. |
| OpenCode | субагент работает не на своей модели | В блоке субагента нет `model`; без него OpenCode наследует модель родительской сессии. |
| Cursor | `POST /v1/auth/exchange_user_api_key` → 404 | `cursor-agent` вызвал проприетарный endpoint вместо Chat Completions. |
| Cursor | `Warning: The provided API key is invalid.` | CLI ожидает ключ Cursor, а не ключ шлюза. |
| Cursor | нет поля `Override OpenAI Base URL` | В 3.32.10 настройку применить нельзя; используйте OpenCode, Codex, Continue, Cline или Roo. |
