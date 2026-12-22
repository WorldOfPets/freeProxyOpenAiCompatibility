# Desktop-контракт `freeproxy-ctl`

`freeproxy-ctl` - стабильный машинный интерфейс для desktop-приложения: один ASCII-safe JSON-объект на вызов в stdout, stderr в норме пуст; ошибки аргументов тоже JSON.

## Оболочка

Успех:

```json
{"schema_version":1,"ok":true,"command":"status","data":{},"warnings":[]}
```

Ошибка:

```json
{"schema_version":1,"ok":false,"command":"start","error":{"code":"start_timeout","message":"...","hint":null,"details":{}}}
```

Поля: `schema_version` (`1`), `ok`, `command` (`status`, `auth login`, ...), `data` или `error` (`code`, `message`, `hint`, `details`), `warnings` (успех); `command` - имя через пробел.

Коды: `0` - выполнено даже при плохом состоянии (шлюз не запущен, doctor ERROR, check не прошёл); `1` - ошибка операции; `2` - ошибка аргументов; `130` - `Ctrl+C`.

Секреты: значения ключей, токенов, cookies, паролей и `.env` в конверт не попадают. Секреты из окружения, `.env`,
proxy URL userinfo и `config/providers.json` (включая `${VAR:-default}`) заменяются на `<redacted>`; `sk-`, `Bearer`,
заголовки и абсолютные пути чистятся в `data` (структурные ID сохраняются; глубина >64 даёт `null`, warning
`response truncated at depth limit` или `error.details.truncated:true`), ошибки и warnings чистят длинные токены. Пути
в `data` - `safe_path` (`~/...`, относительный или имя файла), в свободном тексте - `[path]`; userinfo удаляется из
URL любого scheme и длины (апостроф в userinfo сохраняется до последнего `@`, `@` в query/fragment URL не меняет).
Секреты сеются от 4 символов (1-3 не сеются), короткие (<8) заменяются целиком, `localhost` не портится;
`is_placeholder_key` пропускается, `local` - только как анонимный placeholder (`FREEPROXY_API_KEY`), не реальный
секрет. До обрезки до `limit` учитывается длина секрета.
`--help` JSON `command:"help"`. `logs` не следует за файлом, читает последние 256 KiB (на границе
строки первая строка сохраняется, с середины - отбрасывается; без newline - частичная строка), ограничивает 200
строк по 1000 символов, отклоняет symlink/junction для файла, каталога состояния и предков ниже workspace/app home
и не-обычные файлы (на Windows проверка и открытие не атомарны); строки лога - полный bare-token redaction (32+,
включая request ID, -> `[redacted]`), структурные ID в `data` сохраняются.

## Команды

|Команда|Аргументы|Данные и поведение|
|---|---|---|
|`status`|`--no-network`, `--allow-insecure-http`|Как `freeproxy-status --json`; шлюз недоступен - тоже `ok:true`.|
|`start`|`--timeout`, `--lock-timeout`, `--allow-insecure-http`|Неинтерактивный `freeproxy-up`: без браузера, вопросов и OpenCode; живой шлюз переиспользуется. `data`: `pid`, `origin`, `action` (`started`/`reused`), `readiness` (`ready`, `providers`, `provider_count` - только авторизованные provider id и их число).|
|`stop`|`--lock-timeout`|Обёртка `freeproxy-down`. Не запущен или stale PID - `0`, `stopped:false`. Успешная остановка - `running:false`, `stopped:true`, `was_running:true`. Чужой PID - `stop_refused`.|
|`restart`|`--timeout`, `--lock-timeout`, `--allow-insecure-http`|Сначала `stop`, затем `start`; при ошибке остановки `start` не вызывается.|
|`doctor`|`--no-network`, `--allow-insecure-http`|Как `freeproxy-doctor --json`; ERROR не меняет код на `1`.|
|`check`|`--base-url`, `--model`, `--timeout`, `--no-chat`, `--allow-insecure-http`|Как `freeproxy-check --json`; проваленные проверки остаются в `data`, код `0`.|
|`models`|`--no-network`, `--provider`, `--allow-insecure-http`|Как `freeproxy-models --json`; ошибка конфигурации - `models_error`.|
|`logs`|`-n/--lines` 1..200 (100)|Хвост `gateway.log`, отредактированный, максимум 200 строк и 1000 символов на строку. Нет файла - `ok:true`, `exists:false`, warning.|
|`auth status`||Секция `auth` статуса: пути, наличие, длины, сроки; без значений.|
|`auth login`|`<provider>` или `all`|Браузерный вход без вопросов в терминале (`confirm=None`); действие GUI и есть подтверждение, captcha/WAF остаётся ручной. `all` - `deepseek`, `qwen`, `glm`. Ручные провайдеры (`yandex`) - `interactive_required`.|
|`verify list`|`--provider`, `--base-url`, `--allow-insecure-http`|Сессии из admin API. Шлюз недоступен - `ok:true`, `available:false`, `error`.|
|`opencode status`||Наличие `opencode.jsonc` и плагина, `base_url`, флаг клиентского ключа, путь к `opencode` и версия (`opencode --version`, 5 с; при ошибке `version:null` и safe warning).|
|`opencode configure`|`--force`|Пишет `opencode.jsonc` и плагин `freeproxy-sticky`; не запускает OpenCode и не спрашивает TTY. При частичной ошибке `error.details.written` показывает, что записано.|
|`opencode launch-plan`|`--base-url`, `--model`, `--no-standalone`, `--allow-insecure-http`|`dry-run` план; display: `command`, `binary` (safe path), `args`. Исполняемые поля (`render` сохраняет их через `ExecutablePath`, чистит секреты/userinfo): `python` (abs `sys.executable`), `module` (`freeproxy.opencode`), `launcher` (`freeproxy-opencode`), `launcher_module`, `launcher_args`, `cwd` и `workspace` (abs), `tty_required:true`, `non_tty_flag:"--allow-non-tty"`, `env_vars` (имена, без ключа), `client_key`, `base_url`, `notes`. GUI: `python -m freeproxy.opencode --allow-non-tty <launcher_args>`, cwd=workspace, FP_HOME=workspace; без флага нужен TTY.|
|`init`||Первый запуск без вопросов: шаблон проверяется и читается до `.env`; при отсутствии - `init_failed` (`1`), `.env` не создаётся. Затем `.env` (ключи не возвращаются) и атомарный конфиг; при ошибке конфига новый `.env` удаляется, существующий сохраняется, `error.details`: `env_created`, `env_removed`, `config_exists`, `providers_file`. Без запуска шлюза и браузера.|

## Ошибки и конкурентность

Коды ошибок: `usage_error`, `insecure_http` (код `2`); `start_timeout`, `start_blocked`, `port_in_use`,
`start_conflict`, `start_failed`; `stop_refused`, `stop_failed`; `restart_stop_failed`; `state_error`, `state_busy`;
`init_failed`; `logs_unavailable`; `models_error`; `invalid_gateway_url`; `auth_failed`, `interactive_required`;
`opencode_error`; `verify_failed`; `internal_error`; `interrupted` (`130`).

`start`, `stop`, `restart`, `freeproxy-up`/`-down` сериализуются на `gateway.lock` в каталоге состояния (рядом
`gateway.pid`/`gateway.log`); таймаут - `state_busy` (`1`). `--lock-timeout` только у `freeproxy-ctl`; людям 120 с,
`--dry-run` лок не открывает. Каталог создаётся 0700 (POSIX); link/junction-компоненты ниже workspace/app home
отклоняются. `start` берёт код только из `UpError.code`
(`start_timeout`/`start_blocked`/`port_in_use`/`start_conflict`/`insecure_http`), иначе - `start_failed`.
