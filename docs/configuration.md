# Конфигурация

Переменные `.env` и окружения процесса (префикс `FP_*`, кроме `GIGA_*`/`YANDEX_*`). Приоритет источников — [ниже](#порядок-приоритета).

## Сеть и сервис
|Переменная|По умолчанию|Описание|
|---|---|---|
|`FP_HOST`|`127.0.0.1`|hostname, IPv4, `*`/`0.0.0.0` или IPv6 (`[::1]`, `::1`); bind нормализует `*` → `0.0.0.0` и `[::1]` → `::1` (в URL скобки остаются); порт IPv6 только через `FP_PORT`/`--port`; порт в значении, схема, пусто или битые скобки — ошибка на старте|
|`FP_PORT`|`8080`|`1..65535`, только цифры (пусто = `8080`); невалидное значение — ошибка с именем `FP_PORT`; fail-closed для `freeproxy-up`/`freeproxy-init` (см. ниже)|
|`FP_SERVER_LIMIT_CONCURRENCY`|`128`|лимит соединений uvicorn|
|`FP_ENVIRONMENT`|`local`|метка окружения в `/health`, `/admin/status` и UI|
|`FP_APP_NAME`|`FreeProxyAPI`|имя сервиса в `/health` и `/admin/status`|
|`FP_VERSION`|`0.1.0`|версия в `/health`, `/admin/status` и UI|

## Доступ клиентов и админка
|Переменная|По умолчанию|Описание|
|---|---|---|
|`FP_API_KEYS`|пусто|клиентские ключи через запятую, минимум 16 символов|
|`FP_ALLOW_ANONYMOUS`|`false`|разрешить без ключа при пустом `FP_API_KEYS`; только loopback|
|`FP_ADMIN_API_KEY`|пусто|ключ `/ui` и `/admin/*`. На безопасном loopback `freeproxy-up` оставляет его пустым и включает keyless UI для свежего `.env`, починки заглушки или пустого ключа; существующий реальный непустой ключ **сохраняется** без бэкапа (keyless не включается) до явного `--keyless-ui` (очищает ключ с бэкапом и пишет `FP_LOCAL_UI=1`). При `--force-env` существующий реальный ключ **ротируется** (генерируется новый, admin-защита сохраняется, keyless не включается); очистка возможна только с `--keyless-ui`. Публичная заглушка не принимается; непустой ключ в окружении процесса делает gateway защищённым и не меняет admin-настройки `.env`. Для admin-key UI задайте ключ и `FP_LOCAL_UI=false` (см. [матрицу](#fp_admin_api_key-и-fp_local_ui-при-freeproxy-up))|
|`FP_LOCAL_UI`|`false`|`/ui` и `/admin/*` без admin key только с loopback; `freeproxy-up` по умолчанию записывает `1` для свежего/пустого `.env` на безопасном loopback (и по `--keyless-ui`), но не меняет существующий реальный admin key (включая ротацию при `--force-env`, когда keyless не включается); на небезопасном хосте или при process-env `FP_ADMIN_API_KEY`/ложном `FP_LOCAL_UI` настройки остаются как есть. Включать только на одной доверенной машине: reverse proxy на том же хосте не определяется и может подставить loopback `Host`|
|`FP_TRUST_PROXY_HEADERS`|`false`|доверять `X-Forwarded-Proto`/`X-Forwarded-For`/`X-Real-IP` только если прямой peer входит в `FP_TRUSTED_PROXIES` (для UI/admin также нужен `FP_ADMIN_API_KEY`); только для доверенного прокси, очищающего клиентские заголовки|
|`FP_TRUSTED_PROXIES`|`127.0.0.0/8,::1/128`|CSV IP/CIDR доверенных proxy для `FP_TRUST_PROXY_HEADERS`; пусто — никому; невалидное значение — ошибка на старте; удалённый proxy нужно указать явно|

## Лимиты и очередь
|Переменная|По умолчанию|Описание|
|---|---|---|
|`FP_RATE_LIMIT_PROFILE`|`balanced`|`safe` / `balanced` / `max`, см. [rate-limiting.md](rate-limiting.md)|
|`FP_CLIENT_RPM`|`30`|запросов/мин на клиента|
|`FP_CLIENT_MAX_CONCURRENCY`|`2`|одновременных запросов на клиента|
|`FP_CLIENT_DAILY_REQUESTS`|`1000`|запросов/сутки на клиента с ключом|
|`FP_ANONYMOUS_DAILY_REQUESTS`|`1000`|запросов/сутки на анонимного клиента (демо-лаунчеры ставят `5`)|
|`FP_GLOBAL_RPM`|`60`|запросов/мин на весь шлюз|
|`FP_GLOBAL_MAX_CONCURRENCY`|`8`|одновременных запросов|
|`FP_GLOBAL_QUEUE_TIMEOUT_SECONDS`|`10`|сколько ждать общий слот|

## Тело запроса, ответ и генерация
|Переменная|По умолчанию|Описание|
|---|---|---|
|`FP_MAX_BODY_BYTES`|`8000000`|максимум тела запроса `/v1`|
|`FP_CONTROL_MAX_BODY_BYTES`|`524288`|максимум JSON-тела `/ui/api` и `/admin` (не больше `FP_MAX_BODY_BYTES`); у `/ui/api/test-chat` route-лимит 4 MiB с тем же cap|
|`FP_BODY_READ_TIMEOUT_SECONDS`|`30`|таймаут чтения тела|
|`FP_MAX_UPSTREAM_BYTES`|`16000000`|максимум ответа upstream|
|`FP_MAX_OUTPUT_TOKENS`|`8192`|максимум `max_tokens`|
|`FP_DEFAULT_MAX_TOKENS`|`4096`|подставляется, если клиент не указал|
|`FP_STRICT_MODELS`|`false`|запрещать неизвестные bare-модели|
|`FP_DEFAULT_ALIAS`|`auto`|алиас, если клиент не указал модель; должен быть в `aliases` файла `config/providers.json`, иначе ошибка на старте|

## Провайдеры, discovery и таймауты
|Переменная|По умолчанию|Описание|
|---|---|---|
|`FP_PROVIDERS_FILE`|`config/providers.json`|реестр провайдеров|
|`FP_MODEL_DISCOVERY_TTL_SECONDS`|`300`|период обновления `/models`|
|`FP_MODEL_DISCOVERY_TIMEOUT_SECONDS`|`5`|таймаут одного запроса обновления `/models`|
|`FP_REQUEST_CONNECT_TIMEOUT_SECONDS`|`10`|connect-таймаут сетевых клиентов (read — `timeout_seconds`; у in-process ASGI фазы connect нет)|
|`FP_DEMO_PROVIDER`|`false`|демо-провайдер Pollinations (без ключа; локально 60/мин, 1000/день)|
|`FP_DEMO_ONLY`|`false`|отключает не-демо провайдеров; требует включённого демо (демо-лаунчеры ставят `1`)|

## Egress-прокси
|Переменная|По умолчанию|Описание|
|---|---|---|
|`FP_PROXY_URLS`|пусто|CSV HTTP(S)/SOCKS5-прокси; credentials в URL не логируются|
|`FP_PROXY_MODE`|`off`|`off`, `egress` или `all`; при `egress`/`all` нужен непустой `FP_PROXY_URLS`|
|`FP_PROXY_REGIONS`|пусто|JSON `safe_url` → регион; пусто — регионов нет; синтаксис, дубли и неизвестные proxy проверяются на старте даже при `off`|
|`FP_PROXY_ALLOW_PRIVATE`|`false`|разрешить loopback/private/link-local прокси; только для тестов/доверенного sidecar|
|`FP_PROXY_HEALTH_URL`|`https://1.1.1.1/cdn-cgi/trace`|HTTP(S)-URL без credentials/query/fragment для проверки прокси|
|`FP_PROXY_HEALTH_INTERVAL_SECONDS`|`60`|период активной проверки|
|`FP_PROXY_HEALTH_TIMEOUT_SECONDS`|`5`|таймаут одной проверки|
|`FP_PROXY_FAILURE_THRESHOLD`|`2`|сколько подряд неудач делают endpoint нездоровым|
|`FP_PROXY_COOLDOWN_SECONDS`|`60`|пауза перед повторной проверкой нездорового endpoint|
|`FP_PROXY_MAX_ATTEMPTS`|`2`|сколько endpoint'ов пробовать за запрос (только replayable body)|

Режимы, SOCKS5, регионы и health — [egress-proxy.md](egress-proxy.md).

## Авторизация и профили браузера
|Переменная|По умолчанию|Описание|
|---|---|---|
|`FP_AUTH_STORE_PATH`|`secrets/tokens.json`|хранилище токенов (`FP_AUTH_STORE` — устаревший псевдоним, `FP_AUTH_STORE_PATH` важнее)|
|`FP_AUTH_BROWSER_DIR`|`secrets/browser`|профили Playwright|
|`FP_AUTH_BROWSER_CHANNEL`|`chrome`|браузер для `freeproxy-auth login`: `chrome` (обычный Chrome, рекомендуется для Qwen Access Verification), `chromium` (предпочитает системный Chromium, но не форсирует Playwright) или `playwright` (bundled Chromium через Playwright, системный Chrome пропускается; нужен `uv run playwright install chromium`; automation-браузер может не пройти капчу/WAF). В env/`.env` принимается алиас `bundled`; в `--browser` — только `chrome`, `chromium`, `playwright`. Значение валидируется runtime: неизвестное — ошибка значения; doctor предупреждает о неизвестном канале (`Unknown FP_AUTH_BROWSER_CHANNEL=...`)|
|`FP_AUTH_CHROME_PATH`|пусто|путь к Chrome/Edge для auth; отсутствующий/неисполняемый (включая каталог) override игнорируется runtime с откатом на автоопределение/bundled-браузер; doctor выводит WARN `ignored, runtime falls back to auto-detected browsers`|
|`FP_AUTH_TIMEOUT_SECONDS`|`600`|таймаут входа, целое `> 0`|
|`FP_AUTH_PASSPHRASE`|пусто|фраза для `freeproxy-auth profile export/import` (окружение/`.env`; иначе скрытый ввод); `clear --provider all` удаляет её из `.env`; не держите рядом с архивом|

## Sticky chat
|Переменная|По умолчанию|Описание|
|---|---|---|
|`FP_CHAT_SESSIONS_FILE`|рядом с token store|JSON для Sticky chat (`chat_sessions.json` в каталоге `FP_AUTH_STORE_PATH`); `~` раскрывается; атомарная запись `0600` под cross-process lock; файл создаётся после первого commit; >8 MiB игнорируется; process-local — один worker; flush на shutdown; пусто — путь по умолчанию; не может совпадать с token store (`FP_AUTH_STORE_PATH`), `.env`, `FP_PROVIDERS_FILE`, `config/providers.json`, `config/providers.local.json` (регистронезависимо)|
|`FP_CHAT_LOCK_TIMEOUT_SECONDS`|`60`|ожидание lease `(provider, conversation_key)`; последний target — `429 chat_busy` с `Retry-After` ≤ 30 с, следующий target busy уходит в fallback|
|`FP_CHAT_SESSION_MAX_ENTRIES`|`256`|максимум записей; старые вытесняются без активных lease; upstream-чаты не удаляются|

## Браузеры Qwen и Arena
|Переменная|По умолчанию|Описание|
|---|---|---|
|`FP_QWEN_HEADLESS`|`true`|браузер Qwen без окна|
|`FP_ARENA_HEADLESS`|`true`|экспериментальный браузер Arena без окна; в `.env.example` — `false` (видимый Chrome для Cloudflare/reCAPTCHA)|

## HITL-верификация
|Переменная|По умолчанию|Описание|
|---|---|---|
|`FP_VERIFICATION_MODE`|`hybrid`|`hybrid`, `async` или `off`, см. [verification.md](verification.md)|
|`FP_VERIFICATION_HOLD_SECONDS`|`90`|удержание запроса в `hybrid` (меньше TTL)|
|`FP_VERIFICATION_MAX_PARKED_PER_CLIENT`|`2`|удерживаемых запросов на один ключ|
|`FP_VERIFICATION_TTL_SECONDS`|`600`|срок жизни сессии верификации|
|`FP_VERIFICATION_MAX_ATTEMPTS`|`3`|раундов проверки до `failed`|
|`FP_VERIFICATION_RETRY_AFTER_SECONDS`|`5`|`Retry-After` для `503 verification_required`|
|`FP_VERIFICATION_FALLBACK_ON_TIMEOUT`|`false`|продолжить alias fallback после hold-timeout|

## GigaChat
|Переменная|По умолчанию|Описание|
|---|---|---|
|`GIGA_AUTH_KEY`|пусто|authorization key; псевдоним `FP_GIGA_AUTH_KEY` тоже принимается|
|`GIGA_CLIENT_ID`|пусто|client id для Basic-авторизации (альтернатива ключу)|
|`GIGA_CLIENT_SECRET`|пусто|client secret (пара к `GIGA_CLIENT_ID`)|
|`GIGA_SCOPE`|`GIGACHAT_API_PERS`|OAuth scope (`..._PERS`, `..._B2B`, `..._CORP`)|
|`GIGA_MODEL`|`GigaChat-3-Ultra`|модель по умолчанию (если есть в `models` провайдера)|
|`GIGA_BASE_URL`|`https://api.giga.chat/v1`|OpenAI-совместимый base URL|
|`GIGA_TOKEN_URL`|`https://ngw.devices.sberbank.ru:9443/api/v2/oauth`|OAuth endpoint|
|`GIGA_CA_BUNDLE`|пусто|объединённый PEM с российскими Root+Sub CA|
|`GIGA_VERIFY_SSL`|`true`|`false` отключает проверку TLS (небезопасно)|
|`GIGA_ALLOW_INSECURE_HTTP`|`false`|явный opt-in для `http://` в `GIGA_BASE_URL`/`GIGA_TOKEN_URL` при кредах (небезопасно); псевдоним `FP_GIGA_ALLOW_INSECURE_HTTP`|
|`GIGA_TIMEOUT_SECONDS`|`120`|таймаут HTTP-клиента|

GigaChat — платный API (креденшелы, квоты, биллинг). Все `GIGA_*` принимают псевдонимы `FP_GIGA_*` во всех командах, включая `freeproxy-up`, `freeproxy-status` и doctor; подключение (Sber ID, scope, CA, `.env`, проверка) — [gigachat.md](gigachat.md).

## YandexGPT
|Переменная|По умолчанию|Описание|
|---|---|---|
|`YANDEX_API_KEY`|пусто|API-ключ (`Authorization: Api-Key`); альтернатива `login yandex`, env важнее token store|
|`YANDEX_FOLDER_ID`|пусто|folder ID для `gpt://<folder>/<model>` и project-заголовков; альтернатива token store|
|`YANDEX_BASE_URL`|`https://llm.api.cloud.yandex.net/v1`|base URL; в консоли может быть `ai.api.cloud.yandex.net`|

По умолчанию провайдер выключен; включённому нужны `YANDEX_API_KEY` и `YANDEX_FOLDER_ID`; env/config важнее token store. `auto_enable`, `folder_id`, `model_template` и лимиты: [providers/yandexgpt.md](providers/yandexgpt.md).

## Legacy-пути
|Переменная|По умолчанию|Описание|
|---|---|---|
|`FP_DEEPSEEK_REPO`|`../FreeDeepseekAPI`|только для `freeproxy-auth export`|
|`FP_QWEN_REPO`|`../FreeQwenApi`|только для `freeproxy-auth export`|
|`FP_GLM_REPO`|`../GLM-Free-API`|legacy-путь для admin-статуса и защиты путей vault; GLM export пишет `secrets/upstream.env` и путь не использует|

## Логи, CORS и остановка
|Переменная|По умолчанию|Описание|
|---|---|---|
|`FP_LOG_LEVEL`|`INFO`|уровень логов|
|`FP_LOG_FORMAT`|`json`|`json` или `text`|
|`FP_CORS_ORIGINS`|пусто|origins через запятую; только клиентский API (`/v1/*` и не-operator пути), не `/admin*`, `/ui*` (включая `OPTIONS` и ранние `413`/`408`)|
|`FP_SHUTDOWN_TIMEOUT_SECONDS`|`15`|ожидание корректного завершения при остановке|

## `FP_PORT` и fail-closed
- Допустимо целое из десятичных цифр `1..65535`; пусто = `8080`; `+1`, `1_000` отклоняются; `freeproxy-up`/`freeproxy-init` отклоняют `0`, `>65535` и нечисловые значения **до** записи `.env`, бэкапа и запуска.
- Приоритет: `--port` → порт из `--base-url` → `FP_PORT` процесса → `FP_PORT` из `.env` → `8080`; `--port` и `--base-url` взаимоисключающие; без порта в `--base-url` эффективный порт — `80` (`http`) или `443` (`https`).
- `--force-env` валидирует эффективный порт (включая `--base-url` и env процесса) до генерации ключей; невалидный `FP_PORT` в `.env` перекрывается валидным из env/`--base-url`.
- `freeproxy-status`, `freeproxy-check` и `freeproxy-down` могут использовать `8080` при невалидном значении (display/probe/best-effort stop), но `.env` остаётся невалидным для запуска.

## `FP_ADMIN_API_KEY` и `FP_LOCAL_UI` при `freeproxy-up`
|Ситуация|Что делает `freeproxy-up`|
|---|---|
|`.env` отсутствует|создаёт файл с клиентским ключом; на безопасном loopback — keyless (`FP_ADMIN_API_KEY` пуст, `FP_LOCAL_UI=1`); на небезопасном хосте/trust proxy — WARNING, admin key остаётся, keyless не включается|
|существующий `.env`, реальный `FP_ADMIN_API_KEY` задан|**сохраняет** ключ без изменений и бэкапа, keyless не включает; подсказывает `uv run freeproxy-up --keyless-ui`; с `--force-env` — **ротирует** ключ (новый сгенерированный, admin-защита сохраняется, keyless не включается)|
|`FP_ADMIN_API_KEY` в окружении процесса|gateway остаётся защищённым; admin-настройки `.env` не меняются, keyless не включается|
|существующий `.env`, `FP_ADMIN_API_KEY` пуст/отсутствует|на безопасном loopback пишет `FP_LOCAL_UI=1` (если файл меняется — с бэкапом существующего); на небезопасном хосте — WARNING, настройки не меняет|
|`.env` с публичной заглушкой|заменяет заглушку с бэкапом; на безопасном loopback затем включает keyless, на небезопасном — оставляет admin key и WARNING|
|`--force-env`|пересоздаёт `.env` с бэкапом и новым клиентским ключом; если до запуска был реальный `FP_ADMIN_API_KEY`, генерирует новый admin key (ротация) и сохраняет admin-защиту без keyless (`FP_LOCAL_UI` не форсится в `1`); если прежнего реального admin key не было, на безопасном loopback действует keyless (`FP_LOCAL_UI=1`), на небезопасном хосте — WARNING и admin key остаётся|
|`--keyless-ui`|явно очищает `FP_ADMIN_API_KEY` в `.env` (с бэкапом существующего файла, если файл меняется), пишет `FP_LOCAL_UI=1` и открывает keyless loopback UI; см. отказы ниже; с `--force-env` очищает уже ротированный ключ (допускаются два бэкапа)|
|нужен admin-key UI|оставьте/задайте `FP_ADMIN_API_KEY` и `FP_LOCAL_UI=false`; `freeproxy-up` сохранит существующий ключ, можно также запускать `uv run freeproxy` напрямую|

После успешного запуска `freeproxy-up` автоматически открывает UI `http://127.0.0.1:8080/ui` в браузере (при сохранённом admin key —
экран входа); если браузер не открылся, откройте URL вручную. Keyless-режим рассчитан только на loopback одной доверенной машины.

По умолчанию keyless включается только для свежего/пустого admin key на безопасном loopback. На небезопасном хосте или при
`FP_TRUST_PROXY_HEADERS=true` (в `.env` или процессе) команда без `--keyless-ui` не отказывает, а печатает WARNING:
keyless не включается, gateway запускается, admin key/настройки сохраняются. `FP_ADMIN_API_KEY` в окружении процесса оставляет gateway
защищённым и не меняет admin-настройки `.env` (создание/починка файла возможны); явный ложный `FP_LOCAL_UI` в процессе также не включает
keyless и оставляет admin-настройки без изменений. `--force-env` с существующим реальным `FP_ADMIN_API_KEY` ротирует ключ (новое
сгенерированное значение с бэкапом) и сохраняет admin-защиту, не включая keyless UI; для очистки нужен явный `--keyless-ui`, в том числе
вместе с `--force-env`.

`--keyless-ui` — явный флаг для очистки существующего admin key. Он отказывает, если непустой `FP_ADMIN_API_KEY` задан в окружении процесса или
там явно задан ложный `FP_LOCAL_UI` (`false`/`0`/`no`/`off`). Без `--force` он также откажет при не-loopback `FP_HOST` (в `.env` или
процессе) либо хосте из `--base-url`, либо при `FP_TRUST_PROXY_HEADERS=true` (в `.env` или процессе). `--force` позволяет продолжить на
таком не-loopback/trust-proxy хосте только с предупреждением (и продолжить при ERROR doctor) и не обходит отказы из-за process
environment. Прежний флаг локального UI удалён: неизвестные флаги отклоняются argparse с кодом `2`; используйте `--keyless-ui`.

Один и тот же хост reverse proxy не определяется и может подставить loopback `Host`, поэтому на общем или проксируемом хосте
`FP_ADMIN_API_KEY` обязателен: оставьте ключ и `FP_LOCAL_UI=false` и запускайте `uv run freeproxy` напрямую, не используя keyless-режим.
Уже запущенный gateway перезапустите, чтобы он перечитал `.env`.

## Порядок приоритета
1. переменная процесса важнее `.env`;
2. внутри источника `GIGA_*` важнее `FP_GIGA_*`;
3. пустое значение в `.env` = «не задано»: далее псевдоним, затем следующий источник; пустая строка `GIGA_TIMEOUT_SECONDS=` в `.env` даёт `120`, ошибка — только нечисловое значение или вне диапазона;
4. пустое значение в окружении процесса — явное и важнее `.env`: пустые `GIGA_AUTH_KEY`/`GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET` выключают GigaChat; пустой `GIGA_CA_BUNDLE` = без своего CA; пустые `GIGA_VERIFY_SSL`, `GIGA_TIMEOUT_SECONDS`, `GIGA_MODEL` — ошибка конфигурации с именем переменной.

Для `FP_HOST`/`FP_PORT` CLI важнее env: `freeproxy --host HOST --port PORT` действует только для процесса и не пишет `.env`. `--help`/`--version` завершаются без запуска; `uv run python -m freeproxy --help` = `uv run freeproxy --help`. Подробнее: [installation.md](installation.md).

## Коды выхода `freeproxy-init --check`
|Код|Когда|
|---|---|
|`0`|нет ERROR в preflight и сквозная проверка прошла; пропущенный chat не ошибка|
|`1`|есть ERROR; ключа нет или он заглушка (кроме `FP_ALLOW_ANONYMOUS=true`); `health`/`readyz`/`models` (с `--chat` и chat) вернули FAIL|
|`2`|ошибка argparse: неизвестный флаг, `--chat` без `--check` и т.п.|
|`130`|Ctrl+C или отмена мастера|

`--check` без `--chat` даёт chat `SKIP`; `/readyz` всё равно проверяется (FAIL → `1`). С `--chat` запрос уходит даже при неготовом `/readyz`. `--help`/`--version` дают `0` без проверок; `InitializerError` мастера → `1`.

## `freeproxy-up`: `--base-url` и `--port`
`--port` и `--base-url` взаимоисключающие: вместе — ошибка argparse и код `2`. `--port` (1..65535) переопределяет
`FP_PORT` на запуск и пишется в `FP_PORT` при создании `.env` или `--force-env`; `--base-url` задаёт origin
`http(s)://host[:port]`, переопределяет `FP_HOST`/`FP_PORT` на запуск и в существующий `.env` не пишется; без флагов
берутся `FP_HOST`/`FP_PORT` из `.env` и env процесса.

## `config/providers.json`
```json
{
  "id": "glm", "base_url": "http://glm.native", "api_key": "",
  "auth_mode": "none", "auth_required": false, "native": "glm",
  "prefix": "glm", "models": ["glm-5.3-flash"], "default_model": "glm-5.3-flash",
  "models_path": "/v1/models", "chat_path": "/v1/chat/completions",
  "max_rpm": 6, "max_requests_per_day": 300, "max_concurrency": 1,
  "timeout_seconds": 600, "verification": true
}
```

`auth_mode`: `bearer`, `x-api-key`, `api-key` (Yandex: `Authorization: Api-Key`) или `none`. `auth_required`
(по умолчанию `true`) не даёт стартовать с пустым ключом; у нативных — `false` и `auth_mode: none`.
`"native": "glm" | "qwen" | "deepseek" | "giga" | "arena"` включает встроенный провайдер; `base_url` — синтетический
хост для `StreamingASGITransport`. `timeout_seconds` — read-таймаут; `health_url` нативным не нужен
(health проверяет token store, для `giga` — `GIGA_*`). Алиасы — в `aliases` в конце файла. Ключи можно задавать как
`${ENV_VAR}` или `${ENV_VAR:-default}`; отсутствие переменной без default — понятная ошибка на старте.

Заголовки `x-agent-session`, `x-freeproxy-chat-key`, `x-freeproxy-session`, `x-freeproxy-stateless`, `x-freeproxy-request-id`, `x-freeproxy-chat-reused` зарезервированы; в `extra_headers` их быть не должно — иначе старт с ошибкой `header '...' is reserved`.
`allow_insecure_http` (по умолчанию `false`) разрешает `http://` в
`base_url`/`health_url` включённого провайдера с `auth_mode != "none"` и непустым `api_key`;
`https://`, выключенный/`auth_mode: "none"` и пустой/placeholder-ключ — без него
(синтетические `http://*.native` допустимы без opt-in только при пустом/placeholder `api_key`).
CLI-флаг `--allow-insecure-http` — [troubleshooting.md](troubleshooting.md#http-и-ключи-в-диагностике).
