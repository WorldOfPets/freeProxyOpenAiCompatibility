# Настройка AI-агентов (`freeproxy-setup`)

`freeproxy-setup` — CLI, которое подключает популярные AI-агенты к уже
запущенному FreeProxyAPI (`http://127.0.0.1:8080/v1`). Ключ клиента **никогда
не записывается в конфиг**: агент читает его из переменной окружения
(`FREEPROXY_API_KEY` по умолчанию).

```bash
uv sync
uv run freeproxy-setup --list
uv run freeproxy-setup --agent opencode
uv run freeproxy-setup --agent codex --path /tmp/codex.toml --dry-run
uv run freeproxy-setup --agent all --yes
```

## Матрица поддержки

Даты проверок указаны в таблице. `auto` — CLI пишет конфиг, `manual` — печатает
значения для GUI, `incompatible` — объясняет мост и ничего не пишет.

| Агент | Режим | Проверка | Гайд |
| --- | --- | --- | --- |
| OpenCode | `auto` | 2.3.2: чат, streaming, alias'ы | [opencode.md](agents/opencode.md) |
| Codex CLI | `auto` | 0.80.0: `exec`; 0.81+ через Responses API (`/v1/responses`) | [codex.md](agents/codex.md) |
| Continue | `auto` | CLI 1.5.47: headless-проверка (`continue-ok`) | [continue.md](agents/continue.md) |
| Cline | `manual` | проверено вручную в UI, 2026-11-28 | [cline.md](agents/cline.md) |
| Roo Code | `manual` | проверено вручную в UI, 2026-11-28 | [roo.md](agents/roo.md) |
| Cursor | `incompatible` | 3.32.10: нет Override Base URL; CLI использует свой API | [cursor.md](agents/cursor.md) |
| Claude Code | `incompatible` | мост LiteLLM 1.112.2 + Claude Code 2.1.337 (2026-12-05): чат и streaming; tool use ждёт #89 | [claude.md](agents/claude.md) |

## Гайды по агентам

- [OpenCode](agents/opencode.md) — проверено вживую; `opencode.jsonc` и
  мульти-агентный пример `examples/opencode-multi-agent.jsonc`.
- [Codex CLI](agents/codex.md) — проверено на 0.80.0 (`chat`), современные
  версии — через нативный Responses API.
- [Continue](agents/continue.md) — проверено через Continue CLI (`continue-ok`).
- [Cline](agents/cline.md) — проверено вручную в UI.
- [Roo Code](agents/roo.md) — проверено вручную в UI.
- [Cursor](agents/cursor.md) — несовместим в 3.32.10 (нет base URL override;
  CLI использует собственный API).
- [Claude Code](agents/claude.md) — прямого подключения нет, проверен мост LiteLLM: чат и streaming работают, tool use ждёт исправления #89.

## CLI

```bash
uv run freeproxy-setup --list
uv run freeproxy-setup --agent opencode --dry-run
uv run freeproxy-setup --agent codex
uv run freeproxy-setup --agent continue --print
uv run freeproxy-setup --agent opencode --path /tmp/opencode.jsonc --force
uv run freeproxy-setup --agent all --yes
```

| Флаг | Действие |
| --- | --- |
| `--agent <name>` | агент; можно повторять, `all` — все |
| `--list` | список агентов и уровня поддержки |
| `--base-url <url>` | адрес шлюза (по умолчанию `http://127.0.0.1:8080/v1`) |
| `--api-key-env <name>` | имя env-переменной (по умолчанию `FREEPROXY_API_KEY`) |
| `--path <file>` | путь для одного файлового агента (`opencode`, `codex`, `continue`) |
| `--dry-run` | показать действие, ничего не писать |
| `--print` | напечатать конфиг в stdout |
| `--force` | backup и замена существующего конфига |
| `--yes` | без интерактивного подтверждения |
| `--no-verify` | не проверять `/v1/models` и `/health` |

`--path` работает только с одним `--agent` и только для файловых агентов;
для `manual`/`incompatible` он даёт ошибку аргументов. Подробности о backup,
слиянии и кодах выхода — в разделе «Поведение».

## Codex CLI и версии

`freeproxy-setup` определяет версию установленного `codex` (`codex --version`)
и выбирает wire-протокол:

- **0.81+** (современные версии) → `wire_api = "responses"`. Шлюз нативно
  обслуживает `POST /v1/responses` (JSON и SSE, function calling), поэтому мост
  не нужен.
- **≤ 0.80.x** → `wire_api = "chat"`. Проверенный путь на
  `POST /v1/chat/completions`.
- **версия неизвестна** (Codex не в `PATH` или вывод не разобран) → по
  умолчанию `wire_api = "responses"`.

Предупреждение печатается только для версий, которые старше Responses API
(то есть всё ещё поддерживают `chat`): они получат `wire_api = "chat"` и
подсказку обновиться до 0.84+. Код выхода не меняется. Проверка смотрит только
на `codex` из `PATH`; при запуске закреплённой версии через `npx` ориентируйтесь
на реальную версию запуска.

Stateless-подмножество Responses API: `input` (строка/items), `instructions`,
`tools` (`function`/`custom`), `tool_choice`, `max_output_tokens`,
`text.format`, `stream: true`. Поле `include` принимается как advisory:
`reasoning.encrypted_content` и другие неизвестные значения игнорируются.
Не поддерживаются `store`, `previous_response_id`, `conversation`,
`background`, встроенные инструменты и image/audio input — они дают `400` с
понятным кодом.

## Поведение

- **Существующие файлы.** OpenCode и Continue: файл не трогается без
  `--force` (JSONC- и YAML-мерж не поддерживается). Codex: слияние TOML
  выполняется по таблицам `[model_providers.freeproxy]` и
  `[profiles.freeproxy]` независимо — добавляется только отсутствующая
  таблица, существующая не дублируется. Если обе таблицы уже есть, это no-op
  (exit 0); `--force` переписывает их на месте, сохраняя остальной файл.
  Если таблица задана inline или через dotted keys, `--force` откажется её
  переписывать; отказ означает отсутствие записи и backup — файл остаётся
  байт-в-байт прежним. Если существующая таблица отличается от ожидаемой, вывод
  перечисляет только имена ключей (без значений), а без `--force` она не
  перезаписывается.
- **Валидация TOML.** Итоговый текст Codex-конфига проверяется через
  `tomllib.loads` **до** записи и backup. Если он невалиден, CLI завершается с
  кодом 1, файл и backup не создаются. Это же защищает сложные раскладки,
  например многострочный массив с вложенными `[...]` в заменяемой таблице:
  такая замена тоже отклоняется до записи. Если исходный `config.toml`
  невалиден, CLI отказывается его менять даже с `--force` — исправьте файл
  вручную.
- **Backup.** Копия `<path>.bak-YYYYmmdd-HHMMSS` создаётся только когда файл
  действительно перезаписывается (создание нового файла, no-op, `--dry-run` и
  `--print` backup не делают). Права обычного файла сохраняются на POSIX; на
  Windows перенос mode пропускается, и бэкап сохраняет режим, выставленный при
  создании; если путь — симлинк, backup хранит саму ссылку, а путь заменяется
  обычным файлом с режимом по умолчанию, цель ссылки не изменяется.
- **Симлинки.** Симлинк в целевом пути конфига (висячий или рабочий) считается
  существующим (для проверки и backup) и не разыменовывается при записи.
  OpenCode и Continue без `--force` отказываются
  (`refused`/`would-refuse`), даже если ссылка висячая. Codex читает
  существующий файл для TOML-мержа: без `--force` это no-op или добавление
  недостающих таблиц без перезаписи существующих, с `--force` — перезапись
  таблиц; висячую ссылку он создаёт заново в обоих режимах. При записи backup
  сохраняет саму ссылку как `<path>.bak-YYYYmmdd-HHMMSS`, а путь заменяется
  обычным файлом; цель ссылки не перезаписывается (Codex может прочитать её
  для мержа). Занятое висячее имя `.bak-*` пропускается в пользу `-1`, `-2`, ...
- **`--dry-run`** показывает реальный исход: `would-create`, `would-update`
  (включая точные блоки, которые будут добавлены в Codex-конфиг),
  `would-noop` (обе таблицы уже есть) или `would-refuse` (существующий
  OpenCode/Continue-файл без `--force`). Ничего не пишется, backup не
  создаётся.
- **`--print`** печатает готовый конфиг в stdout. Для Codex печатается
  итоговый файл (существующий текст плюс добавленные блоки) даже когда
  изменение было бы no-op.
- **`--path`** переопределяет путь ровно для одного файлового агента
  (`opencode`, `codex`, `continue`).
- **`--yes`** отключает интерактивное подтверждение. В неинтерактивном режиме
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

## Безопасность

- В конфиги попадают только **имена** переменных (`env`, `env_key`,
  `${{ secrets.… }}`), не значения ключей.
- Значение ключа не печатается и не логируется. В документации, примерах и
  скриншотах указывайте только имя `FREEPROXY_API_KEY`, а не клиентский ключ
  из `FP_API_KEYS`.
- OpenCode и Continue не перезаписываются без `--force`; Codex сливается по
  таблицам. Backup `<path>.bak-YYYYmmdd-HHMMSS` создаётся только при реальной
  перезаписи и может содержать прежний конфиг — храните его локально.
- CLI не читает `.env`, `secrets/`, `config/providers.local.json` и не
  обращается к внутреннему storage Cline/Roo/Cursor.
- Запускайте шлюз на loopback; `freeproxy-setup` не открывает его в интернет.

## Ограничения

- OpenCode: JSONC-файл при `--force` заменяется целиком; комментарии и
  пользовательские правки не сохраняются. Мерж отложен до следующей фазы.
- Continue: YAML-мерж не выполняется; существующий конфиг заменяется только с
  `--force` (после backup).
- Codex: слияние выполняется по таблицам, поэтому существующие настройки
  (`model`, другие таблицы, комментарии вне заменяемых таблиц) сохраняются.
  При `--force` две таблицы `freeproxy` заменяются целиком, поэтому
  комментарии **внутри** `[model_providers.freeproxy]` и
  `[profiles.freeproxy]` теряются. Блоки, заданные inline или через dotted
  keys, `--force` не переписывает — их нужно править вручную. Невалидный
  исходный `config.toml` не перезаписывается даже с `--force`.
- Vision: нативные провайдеры пока заменяют изображения на `[image]`;
  reasoning-модели отдают `reasoning_content`.
- Windows-пути (`%APPDATA%`, `%USERPROFILE%`) не поддержаны в Phase 1;
  используйте `--path`.
- Claude Code несовместим с OpenAI-совместимым эндпоинтом без моста; CLI не
  пишет его конфигурацию.
