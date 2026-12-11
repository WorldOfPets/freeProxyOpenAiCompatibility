# Конфигурация

Все настройки шлюза имеют префикс `FP_`, кроме `GIGA_*` и провайдерских
`YANDEX_*`, и читаются из `.env`:

| Переменная | По умолчанию | Описание |
|---|---|---|
| `FP_HOST` | `127.0.0.1` | адрес прослушивания; пустое или whitespace-значение отклоняется, потому что uvicorn трактует его как все интерфейсы |
| `FP_PORT` | `8080` | порт `1..65535` (только десятичные цифры); fail-closed для `freeproxy-up`/`freeproxy-init` (см. ниже) |
| `FP_SERVER_LIMIT_CONCURRENCY` | `128` | лимит соединений uvicorn |
| `FP_API_KEYS` | пусто | клиентские ключи через запятую, минимум 16 символов |
| `FP_ALLOW_ANONYMOUS` | `false` | разрешить без ключа при пустом `FP_API_KEYS`; только для loopback-хоста |
| `FP_ADMIN_API_KEY` | пусто | ключ для `/ui` и `/admin/*`; `freeproxy-up` генерирует его по умолчанию. Пустое значение закрывает UI и админку (`403`), пока не включён `FP_LOCAL_UI` |
| `FP_LOCAL_UI` | `false` | разрешить `/ui` и `/admin/*` без admin key только с loopback; включать вручную на одной машине, reverse proxy на том же хосте не определяется |
| `FP_TRUST_PROXY_HEADERS` | `false` | доверять `X-Forwarded-Proto`/`X-Forwarded-For`/`X-Real-IP` от reverse proxy; включать только для доверенного прокси, очищающего клиентские заголовки |
| `FP_RATE_LIMIT_PROFILE` | `balanced` | `safe` / `balanced` / `max`; см. [rate-limiting.md](rate-limiting.md) |
| `FP_CLIENT_RPM` | `30` | запросов/мин на клиента |
| `FP_CLIENT_MAX_CONCURRENCY` | `2` | одновременных запросов на клиента |
| `FP_CLIENT_DAILY_REQUESTS` | `1000` | запросов/сутки на клиента с ключом |
| `FP_ANONYMOUS_DAILY_REQUESTS` | `1000` | запросов/сутки на анонимного клиента (демо-лаунчеры ставят `5`) |
| `FP_GLOBAL_RPM` | `60` | запросов/мин на весь шлюз |
| `FP_GLOBAL_MAX_CONCURRENCY` | `8` | одновременных запросов |
| `FP_GLOBAL_QUEUE_TIMEOUT_SECONDS` | `10` | сколько ждать общий слот |
| `FP_REQUEST_CONNECT_TIMEOUT_SECONDS` | `10` | connect-таймаут сетевых клиентов провайдеров (read — `timeout_seconds`; у in-process ASGI-транспорта фазы connect нет) |
| `FP_MODEL_DISCOVERY_TTL_SECONDS` | `300` | период обновления `/models` |
| `FP_MAX_BODY_BYTES` | `8000000` | максимум тела запроса `/v1` |
| `FP_CONTROL_MAX_BODY_BYTES` | `524288` | максимум JSON-тела `/ui/api` и `/admin` (не больше `FP_MAX_BODY_BYTES`); у `/ui/api/test-chat` route-specific лимит 4 MiB с тем же общим cap, остальные `/ui/api` и `/admin` — 512 KiB |
| `FP_BODY_READ_TIMEOUT_SECONDS` | `30` | таймаут чтения тела |
| `FP_MAX_UPSTREAM_BYTES` | `16000000` | максимум ответа upstream |
| `FP_MAX_OUTPUT_TOKENS` | `8192` | максимум `max_tokens` |
| `FP_DEFAULT_MAX_TOKENS` | `4096` | подставляется, если клиент не указал |
| `FP_STRICT_MODELS` | `false` | запрещать неизвестные bare-модели |
| `FP_PROVIDERS_FILE` | `config/providers.json` | реестр провайдеров |
| `FP_DEMO_PROVIDER` | `false` | включает демо-провайдера Pollinations (без ключа; локальный лимит 60/мин, 1000/день) |
| `FP_DEMO_ONLY` | `false` | отключает всех не-демо провайдеров; требует включённого демо-провайдера (демо-лаунчеры ставят `1`) |
| `FP_AUTH_STORE_PATH` | `secrets/tokens.json` | хранилище захваченных токенов (`FP_AUTH_STORE` — устаревший псевдоним, `FP_AUTH_STORE_PATH` важнее) |
| `FP_CHAT_SESSIONS_FILE` | рядом с token store | JSON-хранилище sticky-chat записей (`chat_sessions.json` в каталоге `FP_AUTH_STORE_PATH`); `~` раскрывается в домашний каталог; пишется атомарно с `0600` под cross-process lock, файл больше 8 MiB игнорируется; store process-local — запускайте один worker (`uvicorn --workers > 1` не поддерживается), запись коалесцируется в фоне и flush'ится на shutdown; пустое значение означает путь по умолчанию, сам файл появляется только после первого commit; проверяется эффективный путь — явный или выведенный из `FP_AUTH_STORE_PATH` — и сравнение регистронезависимое: он не может совпадать с token store, `.env`, `FP_PROVIDERS_FILE`, `config/providers.json`, `config/providers.local.json` или `FP_GLM_TOKENS_DB` |
| `FP_CHAT_LOCK_TIMEOUT_SECONDS` | `60` | сколько ждать lease диалога `(provider, conversation_key)`; при занятом последнем target — `429 chat_busy` с `Retry-After` не больше 30 с, при следующем target busy уходит в fallback |
| `FP_CHAT_SESSION_MAX_ENTRIES` | `256` | максимум sticky-chat записей; самые старые вытесняются, активные lease не трогаются, upstream-чаты при вытеснении не удаляются |
| `FP_AUTH_BROWSER_DIR` | `secrets/browser` | профили Playwright |
| `FP_AUTH_BROWSER_CHANNEL` | `chrome` | `chrome` или `chromium` |
| `FP_AUTH_CHROME_PATH` | пусто | путь к Chrome/Edge для auth |
| `FP_AUTH_TIMEOUT_SECONDS` | `600` | таймаут входа |
| `FP_AUTH_PASSPHRASE` | пусто | парольная фраза для `freeproxy-auth profile export/import` (окружение или `.env`); если не задана, CLI спросит скрыто. `clear --provider all` удаляет её из `.env`; лучше не держать фразу рядом с архивом |
| `FP_VERIFICATION_MODE` | `hybrid` | `hybrid`, `async` или `off` для human-in-the-loop |
| `FP_VERIFICATION_HOLD_SECONDS` | `90` | сколько держать запрос в `hybrid` (меньше TTL) |
| `FP_VERIFICATION_MAX_PARKED_PER_CLIENT` | `2` | сколько удерживаемых запросов один ключ может держать одновременно |
| `FP_VERIFICATION_TTL_SECONDS` | `600` | срок жизни сессии верификации |
| `FP_VERIFICATION_MAX_ATTEMPTS` | `3` | максимум раундов проверки до `failed` |
| `FP_VERIFICATION_RETRY_AFTER_SECONDS` | `5` | `Retry-After` для `503 verification_required` |
| `FP_VERIFICATION_FALLBACK_ON_TIMEOUT` | `false` | продолжить alias fallback после hold-timeout |
| `FP_QWEN_HEADLESS` | `true` | запускать внутренний браузер Qwen без окна |
| `FP_ARENA_HEADLESS` | `true` | запускать экспериментальный браузер Arena без окна; в `.env.example` стоит `false` — видимый Chrome для Cloudflare/reCAPTCHA (headless можно вернуть вручную) |
| `GIGA_AUTH_KEY` | пусто | authorization key GigaChat; псевдоним `FP_GIGA_AUTH_KEY` тоже принимается |
| `GIGA_CLIENT_ID` | пусто | client id для Basic-авторизации (альтернатива ключу) |
| `GIGA_CLIENT_SECRET` | пусто | client secret (пара к `GIGA_CLIENT_ID`) |
| `GIGA_SCOPE` | `GIGACHAT_API_PERS` | OAuth scope (`..._PERS`, `..._B2B`, `..._CORP`) |
| `GIGA_MODEL` | `GigaChat-3-Ultra` | модель по умолчанию (применяется, только если есть в `models` провайдера) |
| `GIGA_BASE_URL` | `https://api.giga.chat/v1` | OpenAI-compatible base URL |
| `GIGA_TOKEN_URL` | `https://ngw.devices.sberbank.ru:9443/api/v2/oauth` | OAuth endpoint |
| `GIGA_CA_BUNDLE` | пусто | объединённый PEM с российскими Root+Sub CA |
| `GIGA_VERIFY_SSL` | `true` | `false` отключает проверку TLS (небезопасно) |
| `GIGA_TIMEOUT_SECONDS` | `120` | таймаут HTTP-клиента GigaChat |
| `YANDEX_API_KEY` | пусто | API-ключ Yandex AI Studio (`Authorization: Api-Key`); альтернатива `freeproxy-auth login yandex`, env важнее token store |
| `YANDEX_FOLDER_ID` | пусто | folder ID для model URI `gpt://<folder>/<model>` и project-заголовков; альтернатива token store |
| `YANDEX_BASE_URL` | `https://llm.api.cloud.yandex.net/v1` | base URL Yandex AI Studio; в консоли может быть `ai.api.cloud.yandex.net` |
| `FP_DEEPSEEK_REPO` | `../FreeDeepseekAPI` | только для `freeproxy-auth export` |
| `FP_QWEN_REPO` | `../FreeQwenApi` | только для `freeproxy-auth export` |
| `FP_GLM_REPO` | `../GLM-Free-API` | legacy-путь для admin-статуса и защиты путей в `freeproxy-auth profile export/import`; GLM export пишет `secrets/upstream.env` и этот путь не использует |
| `FP_LOG_LEVEL` | `INFO` | уровень логов |
| `FP_LOG_FORMAT` | `json` | `json` или `text` |
| `FP_CORS_ORIGINS` | пусто | origins через запятую |

Для всех переменных `GIGA_*` выше принимаются псевдонимы `FP_GIGA_*` во всех
командах, включая `freeproxy-up`, `freeproxy-status` и doctor.

## `FP_PORT` и fail-closed

- Допустимое значение — целое число из десятичных цифр в диапазоне
  `1..65535`; пустое значение означает `8080`. Знаки и разделители (`+1`,
  `1_000`) отклоняются.
- `freeproxy-up` и `freeproxy-init` отклоняют `0`, `>65535` и нечисловые
  значения **до** записи `.env`, бэкапа и запуска шлюза.
- Эффективный порт вычисляется по приоритету: `--port` → порт из `--base-url`
  → `FP_PORT` в process environment → `FP_PORT` в `.env` → `8080`.
- Если `--base-url` не содержит порт, эффективный порт — `80` для `http` и
  `443` для `https`; `--force-env` записывает его в `.env`.
- `--force-env` валидирует эффективный порт (включая `--base-url` и process
  environment) до генерации ключей и перезаписи файла. Если `.env` содержит
  невалидный `FP_PORT`, но process environment или `--base-url` задаёт валидный,
  в файл записывается эффективный порт.
- `--port <1..65535>` переопределяет `FP_PORT` для запуска. `--port` и
  `--base-url` взаимоисключающие.
- Проверка `parse_port` в launcher'ах строже обычного `int()`: `+1` и `1_000`
  отклоняются, хотя Python `int()` их принимает.
- `freeproxy-status`, `freeproxy-check` и `freeproxy-down` могут показать или
  использовать default `8080` при невалидном значении (read-only/display/probe
  или best-effort stop), но это не делает `.env` валидным для запуска.

## Порядок приоритета

Порядок важнее всего перечисленного:

1. переменная процесса важнее значения из `.env`;
2. внутри одного источника каноническое `GIGA_*` важнее псевдонима `FP_GIGA_*`;
3. пустое значение в `.env` означает «не задано»: поиск продолжается к
   псевдониму, затем к следующему источнику;
4. пустое значение в окружении процесса это явное пустое значение, и оно
   важнее `.env`. Пустые `GIGA_AUTH_KEY`, `GIGA_CLIENT_ID` или
   `GIGA_CLIENT_SECRET` выключают GigaChat, например в systemd или Docker, без
   редактирования `.env`; пустой `GIGA_CA_BUNDLE` означает «без своего
   CA-бандла»; пустые `GIGA_VERIFY_SSL`, `GIGA_TIMEOUT_SECONDS` или `GIGA_MODEL`
   это ошибка конфигурации, в которой названо имя переменной.

Для `FP_HOST`/`FP_PORT` CLI важнее env: `freeproxy --host HOST --port PORT`
переопределяет их только для текущего процесса и ничего не пишет в `.env`.
`--help`/`--version` завершаются без запуска шлюза, а
`uv run python -m freeproxy --help` эквивалентен `uv run freeproxy --help`.
Подробнее: [installation.md](installation.md).

Пустая строка `GIGA_TIMEOUT_SECONDS=` в `.env` теперь даёт значение по
умолчанию `120`, а не ошибку валидации. Ошибкой остаются только нечисловые
значения и значения вне диапазона.

Пошаговое подключение GigaChat (Sber ID, scope, CA Минцифры, `.env`, проверка):
[gigachat.md](gigachat.md).

Веб-провайдеры (GLM, Qwen, DeepSeek) работают в процессе и не требуют внешних
upstream-ключей. GigaChat — официальный API, поэтому ему нужны креденшелы
`GIGA_*` из окружения (см. выше). YandexGPT — официальный API Yandex AI Studio:
включённому провайдеру нужны `YANDEX_API_KEY` и `YANDEX_FOLDER_ID`; env/config
важнее token store. Поля `auto_enable`, `folder_id`, `model_template` и лимиты
описаны в [providers/yandexgpt.md](providers/yandexgpt.md).

## `config/providers.json`

Для каждого провайдера задаются:

```json
{
  "id": "glm",
  "base_url": "http://glm.native",
  "api_key": "",
  "auth_mode": "none",
  "auth_required": false,
  "native": "glm",
  "prefix": "glm",
  "models": ["glm-5.3-flash"],
  "default_model": "glm-5.3-flash",
  "models_path": "/v1/models",
  "chat_path": "/v1/chat/completions",
  "max_rpm": 6,
  "max_requests_per_day": 300,
  "max_concurrency": 1,
  "timeout_seconds": 600,
  "verification": true
}
```

`auth_mode`: `bearer`, `x-api-key`, `api-key` (Yandex: `Authorization: Api-Key`)
или `none`. `auth_required` (по умолчанию `true`) не даёт запуститься с пустым
ключом; для нативных провайдеров используется `false` и `auth_mode: none`.
Поле `"native": "glm" | "qwen" | "deepseek" | "giga"` включает встроенный
провайдер; его `base_url` — только
синтетический хост для внутреннего `StreamingASGITransport`, который отдаёт SSE
по мере генерации. `timeout_seconds` задаёт read-таймаут запроса;
`FP_REQUEST_CONNECT_TIMEOUT_SECONDS` относится к сетевым клиентам, а у
in-process ASGI-транспорта фазы connect нет. `health_url` для нативных
провайдеров не нужен: health проверяет token store (для `giga` — наличие
`GIGA_*` креденшелов). Алиасы находятся в конце файла в `aliases`.

Ключи в JSON можно не хранить: используйте `${ENV_VAR}` или
`${ENV_VAR:-default}`. При отсутствии переменной без default старт завершится
понятной ошибкой.

Заголовки `x-agent-session`, `x-freeproxy-chat-key`, `x-freeproxy-session`,
`x-freeproxy-request-id` и `x-freeproxy-chat-reused` зарезервированы шлюзом.
Если раньше они были в `extra_headers` провайдера, удалите их: валидация
конфига теперь отклоняет такого провайдера на старте с ошибкой `header '...'
is reserved`.
