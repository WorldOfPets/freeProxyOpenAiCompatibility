# Desktop-контракт `freeproxy-ctl`

`freeproxy-ctl` - стабильный машинный интерфейс для desktop-приложения. Каждый вызов печатает в stdout ровно один ASCII-safe JSON-объект с переводом строки; stderr при нормальной работе пуст. Ошибки использования тоже приходят JSON-объектом.

## Оболочка

Успех:

```json
{"schema_version":1,"ok":true,"command":"status","data":{},"warnings":[]}
```

Ошибка:

```json
{"schema_version":1,"ok":false,"command":"start","error":{"code":"start_timeout","message":"...","hint":null,"details":{}}}
```

Поля: `schema_version` (`1`), `ok`, `command` (`status`, `auth login`, `opencode launch-plan`, ...), `data` или `error` (`code`, `message`, `hint`, `details`), `warnings` (только успех). `command` - имя команды через пробел.

Коды выхода: `0` - команда выполнена, даже если состояние плохое (шлюз не запущен, doctor нашёл ERROR, check не прошёл); `1` - типизированная ошибка операции; `2` - ошибка аргументов (JSON); `130` - прерывание (`Ctrl+C`).

Секреты: значения ключей, токенов, cookies, паролей и `.env` в конверт не попадают. Секретные значения из окружения,
`.env`, proxy URL userinfo и `config/providers.json` (включая `${VAR:-default}`) заменяются на `<redacted>`; `sk-`,
`Bearer`, заголовки и абсолютные пути чистятся в `data` (структурные ID сохраняются; глубина >64 обрезается в `null`),
в ошибках и warnings дополнительно чистятся длинные токены. Пути в `data` показываются через `safe_path` (`~/...`,
относительный или имя файла); в свободном тексте (doctor/error/warnings) абсолютные пути становятся `[path]`;
userinfo удаляется из URL любого scheme и длины. Короткие (<8) секреты заменяются только целиком, `localhost` не
портится; `is_placeholder_key` и `opencode.ANONYMOUS_KEY` (`local`) пропускаются. До обрезки до `limit` учитывается
длина секрета, поэтому префикс секрета на границе не утекает.
`--help` возвращает JSON-успех `command:"help"` с текстом справки. `logs` не следует за файлом, читает последние
256 KiB (хвост без newline возвращается как частичная строка), ограничивает 200 строк по 1000 символов, отклоняет
symlink/junction для файла лога и каталога состояния и не-обычные файлы (на Windows проверка и открытие не атомарны);
строки лога чистятся полным bare-token redaction (32+ символов, включая request ID, становятся `[redacted]`), а
структурированные ID в `data` (verification/session ID) сохраняются.

## Команды

|Команда|Аргументы|Данные и поведение|
|---|---|---|
|`status`|`--no-network`, `--allow-insecure-http`|Как `freeproxy-status --json`; шлюз недоступен - тоже `ok:true`.|
|`start`|`--timeout`, `--lock-timeout`, `--allow-insecure-http`|Неинтерактивный путь `freeproxy-up`: без браузера, вопросов и OpenCode. Повторный запуск переиспользует живой шлюз. `data`: `pid`, `origin`, `action` (`started`/`reused`), `readiness` (`ready`, `providers`, `provider_count` - только авторизованные provider id и их число, не все настроенные).|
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
|`opencode launch-plan`|`--base-url`, `--model`, `--no-standalone`, `--allow-insecure-http`|`dry-run` план: `command` (имя бинарника), `binary` (safe path), `args` - только display/прямой запуск; исполняемый контракт GUI: `launcher` (`freeproxy-opencode`), `launcher_module` (`freeproxy.opencode`), `launcher_args` (`--model`/`--base-url`/`--no-standalone`/`--allow-insecure-http`), `cwd:"."`, `workspace` (safe path для показа), `env_vars` (имена, ключа нет), `client_key`, `base_url`. GUI запускает `freeproxy-opencode <launcher_args>` или `python -m freeproxy.opencode <launcher_args>` с cwd=workspace и тем же FP_HOME: OpenCode не читает `.env`.|
|`init`||Первый запуск без вопросов: шаблон `config/providers.json` проверяется до записи; при отсутствии - `init_failed` (код `1`), `.env` не создаётся. Затем `.env` через `freeproxy-up` логику (ключи не возвращаются) и копирование конфига. Без запуска шлюза и браузера.|

## Ошибки и конкурентность

Коды ошибок: `usage_error`, `insecure_http` (код `2`); `start_timeout`, `start_blocked`, `port_in_use`,
`start_conflict`, `start_failed`; `stop_refused`, `stop_failed`; `restart_stop_failed`; `state_error`, `state_busy`;
`init_failed`; `logs_unavailable`; `models_error`; `invalid_gateway_url`; `auth_failed`, `interactive_required`;
`opencode_error`; `verify_failed`; `internal_error`; `interrupted` (`130`).

`start`, `stop`, `restart`, а также `freeproxy-up`/`freeproxy-down` сериализуются на `gateway.lock` в каталоге
состояния (рядом `gateway.pid`/`gateway.log`); таймаут - `state_busy` (код `1`). `--lock-timeout` влияет только на
`freeproxy-ctl`; человеческие `freeproxy-up`/`freeproxy-down` ждут фиксированные 120 с.
