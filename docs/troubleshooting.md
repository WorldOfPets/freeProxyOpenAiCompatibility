# Troubleshooting

Диагностика разбита по темам: начните с `freeproxy-doctor`, а подробности
по каждой команде и коду ошибки ищите на подстраницах.

## Сначала диагностика

```bash
uv run freeproxy-doctor
```

Read-only проверка покажет, что именно сломано (`.env`, ключи, auth store,
CA bundle, провайдеры, шлюз), и подскажет команду для исправления. Для
машиночитаемого вывода добавьте `--json`, для проверки без сети —
`--no-network`. Exit code `1` означает хотя бы одну ERROR.

Что именно запущено (шлюз, провайдеры, readiness, лимиты, auth store),
показывает `uv run freeproxy-status`; добавьте `--json` для скриптов,
`--no-network` для вывода без обращения к шлюзу и `--strict`, чтобы получить
exit code `1` при невалидных Settings или недоступном/неготовом шлюзе. Если
`.env` или
`config/providers.json` не читаются (права доступа, не-UTF-8), статус
покажет ERROR в секциях `settings` / `config` и продолжит остальные
проверки. `--base-url` принимает только `http(s)://host[:port]` без
credentials и пути.

Ответы шлюза на ошибки содержат необязательное поле `error.hint` с готовой
подсказкой (какой ключ отправить, где смотреть модели, когда повторить,
какие команды auth/doctor запустить). Если шлюз запускал `freeproxy-up`,
его PID и лог лежат в `~/.local/state/freeproxy`; `uv run freeproxy-logs`
показывает хвост, `uv run freeproxy-down` останавливает процесс.

## Команды диагностики

Полный разбор `freeproxy-init --check`, `freeproxy-doctor`, `freeproxy-status`,
`freeproxy-check`, CA bundle и остановки шлюза:
[troubleshooting/diagnostics.md](troubleshooting/diagnostics.md).

## Прокси из окружения игнорируется

Внутренние HTTP-клиенты провайдеров, auth/captcha и браузеры запускаются с
`trust_env=False` / `--no-proxy-server` и **намеренно не используют**
`HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` из окружения. Так токены и cookies не
уходят в чужой прокси. Если egress-прокси действительно нужен, включайте его
явно через `FP_PROXY_*`: см. [egress-proxy.md](egress-proxy.md).

## Egress-прокси

Разбор `proxy_unavailable`, allowlist, регионов, SOCKS5, `407` и WAF после смены
IP — в [troubleshooting/egress.md](troubleshooting/egress.md); чек-лист перед
production — в [egress-proxy.md](egress-proxy.md#статус-и-обязательная-ручная-проверка).

## Дальше три проверки

```bash
curl http://127.0.0.1:8080/health
curl http://127.0.0.1:8080/readyz
uv run python scripts/check_upstreams.py
```

- `/health` — жив ли шлюз.
- `/readyz` — проверяет token store нативных провайдеров.
- `check_upstreams.py` — показывает статус каждого провайдера без ключей.

Дальше:

```bash
curl -H "Authorization: Bearer <key>" http://127.0.0.1:8080/v1/models
curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/status
```

## Шлюз не стартует

### `Configuration error: FP_API_KEYS is empty ...`

Это **клиентский** ключ, который OpenCode/curl отправляет в `Authorization`, а не
токен провайдера. Без него сервис не стартует при
`FP_ALLOW_ANONYMOUS=false`. Для локальной проверки можно либо задать
`FP_API_KEYS=<длинный-ключ>`, либо поставить `FP_ALLOW_ANONYMOUS=true`.
Наличие одного или нескольких провайдерских токенов на это не влияет: сервис
работает и с одним провайдером, `/readyz` станет `200`, если хотя бы один
провайдер здоров.

### `Missing environment variables referenced by providers config`

В `providers.json` есть `${VAR}` без default, а переменная не задана. Добавьте
её в `.env` (например `SOME_UPSTREAM_KEY=`) или используйте
`${VAR:-default}`.

### `Providers config not found`

В текущем каталоге нет `config/providers.json` или `FP_PROVIDERS_FILE`
указывает не туда. Сообщение теперь прямо подсказывает запустить команду из
корня проекта (где лежат `.env` и `config/providers.json`). Перейдите в корень
проекта (`cd freeProxyOpenAiCompatibility`) или явно задайте файл:

```bash
FP_PROVIDERS_FILE=config/providers.json uv run freeproxy
```

### `Invalid JSON in ...`

В `config/providers.json` синтаксическая ошибка. Проверьте запятые/кавычки;
сообщение содержит строку и колонку.

### Порт занят

```powershell
Get-NetTCPConnection -LocalPort 8080
```

Или задайте `FP_PORT=8081` и обновите `settings.baseURL` в OpenCode.

### `FP_PORT must be an integer between 1 and 65535`

`FP_PORT` содержит `0`, значение больше `65535`, не число или неканонические
цифры вроде `+1`/`1_000`. Пустое значение (`FP_PORT=`) ошибкой не является:
launcher и Settings используют `8080`. `freeproxy-up` и `freeproxy-init` теперь
fail-closed: ошибка появляется до записи `.env`, бэкапа и запуска, включая
`--force-env`. Эффективный порт: `--port` или порт из `--base-url` (флаги
взаимоисключающие), иначе `FP_PORT` из process environment, иначе из `.env`,
иначе `8080`; `--force-env` записывает валидный эффективный порт. Исправьте
`.env`/окружение или передайте `--port <1..65535>`.
`freeproxy-status`, `freeproxy-check` (display/probe) и `freeproxy-down`
(best-effort stop) могут показать/использовать default `8080`, но шлюз с таким
`.env` не стартует.

## Токены провайдеров

Если `freeproxy-up` напечатал `FreeProxyAPI started, but no provider is
authorized yet`, шлюз запущен, но ни один провайдер ещё не авторизован:
выполните `uv run freeproxy-auth login deepseek` (или `login qwen`) и снова
запустите `uv run freeproxy-up`. `login all` авторизует DeepSeek, Qwen и GLM;
Arena и YandexGPT подключаются только явными `login arena` и `login yandex`.
GLM после логина отвечает fail-closed (`captcha_failed`).

Если `freeproxy-auth login qwen` сообщает о занятом профиле браузера (PID
указан в ошибке; раньше это был сырой `SingletonLock: File exists`), профиль
держит запущенный gateway или другое окно Chrome. Выполните
`uv run freeproxy-down`, затем `uv run freeproxy-auth login qwen` и снова
`uv run freeproxy-up`; для HITL используйте
`uv run freeproxy-verify --provider qwen`. Устаревший lock CLI очищает сам.
Подробнее: [auth.md](auth.md#занятый-профиль-qwen).

Сначала:

```bash
uv run freeproxy-auth status
```

Для первого входа достаточно одного провайдера — начните с
`uv run freeproxy-auth login deepseek` (или `qwen`). Если провайдер
`not configured`/`EXPIRED`, повторите
`uv run freeproxy-auth login <provider>`; перезапуск `freeproxy` обычно не нужен,
потому что нативные провайдеры читают store при каждом запросе. Ошибка
`provider_not_configured` non-parkable: запрос не ждёт 90 секунд и не создаёт
HITL-сессию, а сразу уходит в fallback к следующему кандидату alias или
получает `503`. Если Qwen отвечает `503 browser_unavailable`, установите Google
Chrome или выполните `uv run playwright install chromium`. Полная
инструкция — [auth.md](auth.md).

Arena использует cookies, а не token: `SKIP arena: disabled` в checker означает,
что провайдер выключен в `config/providers.json`, а
``FAIL arena: native (Arena cookies missing or incomplete; run `uv run freeproxy-auth login arena`)``
— cookies не найдены или неполные, нужен повторный
`uv run freeproxy-auth login arena`.

GigaChat не использует token store и браузерный вход: задайте `GIGA_AUTH_KEY`
или пару `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET` в окружении и перезапустите
шлюз. Пошаговая настройка — [gigachat.md](gigachat.md).

## HTTP-ошибки

`401`/`403`, `404`, `429` и `502`/`503`: `verification_required`,
`provider_unavailable`, `provider_busy`, `upstream_error`, ошибки upstream и
Arena: [troubleshooting/http-errors.md](troubleshooting/http-errors.md).

## Sticky chat

`429 chat_busy`, «диалог не продолжается», shared API key/trust domain и
`502 stream_incomplete`:
[troubleshooting/sticky-chat.md](troubleshooting/sticky-chat.md).

## GigaChat

Ошибки TLS/CA, `401` после обновления токена, `429`, `provider_not_configured`
и `2xx` с телом ошибки: [troubleshooting/gigachat.md](troubleshooting/gigachat.md).
Настройка доступа: [gigachat.md](gigachat.md).

## OpenCode

TUI в `freeproxy-up`, провайдер не появился, `Model unavailable`, tools,
`finish_reason`, долгий ответ и пустой ответ:
[troubleshooting/opencode.md](troubleshooting/opencode.md).

## Docker

- Все провайдеры нативные; `127.0.0.1:3001/3264/9655` больше не нужны.
- `config/providers.docker.json` использует синтетические хосты
  `glm.native`, `qwen.native`, `deepseek.native`.
- Arena в Docker-конфиге выключена (`"enabled": false`). Не включайте её в
  контейнере по умолчанию: без видимого Chrome Cloudflare/reCAPTCHA, скорее
  всего, заблокирует запросы; local opt-in рассчитан на видимый браузер.
- Образ содержит Chromium для Qwen; `secrets/` монтируется writable для
  token store; `.env` читается compose, а не образом.
- Native GLM не решает captcha и по умолчанию отвечает fail-closed:
  используйте DeepSeek/Qwen или другого провайдера.
- Проверка:

```bash
docker compose ps
docker compose logs -f gateway
docker compose exec gateway python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/health').read())"
```

## Windows

- Используйте `curl.exe`, если PowerShell-алиас `curl` ведёт себя странно.
- Для JSON в PowerShell удобнее `Invoke-RestMethod` или файл с телом.
- Если `uv` не находится, перезапустите терминал после установки.
- Порт занят другим процессом — `Get-NetTCPConnection -LocalPort 8080`.

## Логи

По умолчанию JSON в stdout. Каждая запись содержит `request_id`; он же в
заголовке `X-Request-ID`. Ищите по нему:

```bash
# Linux/macOS
uv run freeproxy 2>&1 | grep <request-id>
```

Промпты и ключи не логируются. Если нужен текстовый формат:

```dotenv
FP_LOG_FORMAT=text
FP_LOG_LEVEL=DEBUG
```

`DEBUG` включает access-логи `/health` и `/readyz`, но не тела запросов.

## Сброс состояния

```bash
curl -X POST http://127.0.0.1:8080/admin/providers/glm/reset \
  -H "X-Admin-Key: <admin-key>"
curl -X POST http://127.0.0.1:8080/admin/limits/reset \
  -H "X-Admin-Key: <admin-key>"
```

Если `FP_ADMIN_API_KEY` не задан, `/admin/*` закрыт полностью; при
`FP_LOCAL_UI=1` локальный POST дополнительно требует
`X-FreeProxy-Admin: true` (защита от CSRF). По умолчанию `freeproxy-up`
очищает `FP_ADMIN_API_KEY` в `.env` (с бэкапом) и записывает `FP_LOCAL_UI=1`
для keyless loopback UI. Если нужен admin key, задайте `FP_ADMIN_API_KEY` и
`FP_LOCAL_UI=false` вручную и запускайте `uv run freeproxy` напрямую.

Перезапуск шлюза сбрасывает все in-memory лимиты и breaker'ы.
