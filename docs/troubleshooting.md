# Troubleshooting

Сбои: запуск, токены, HTTP, GigaChat, OpenCode, Docker, Windows. Начните с `uv run freeproxy-doctor`.

## Сначала диагностика

```bash
uv run freeproxy-doctor
```

`--json`: JSON, `--no-network`: без сети, exit `1`: есть ERROR. `uv run freeproxy-status`: статус (`--json`, `--no-network`, `--strict`,
`--base-url`), ошибки с `error.hint`. PID/лог `freeproxy-up`: `~/.local/state/freeproxy` (`uv run freeproxy-logs`, `uv run freeproxy-down`).

## Команды диагностики

Секреты не выводятся.

### `freeproxy-init --check`

Read-only проверка окружения; с валидным ключом: `health`/`readyz`/`models`, без чата/временных файлов. Windows:
`--check`/`--dry-run` без файлов; запись: WARN «не проверены» (ACL без пробы), не ложный OK; полный `freeproxy-init` пишет/удаляет временный файл.

```bash
uv run freeproxy-init --check
uv run freeproxy-init --check --chat  # + чат
```

Публичная заглушка (`replace-with-...`, `sk-your-...`) = отсутствующий ключ: `--check`: exit `1`; первичные `freeproxy-init`/`freeproxy-up`
заменяют с бэкапом до старта; recovery `freeproxy-init` только показывает issue (`.env` правит `freeproxy-up --force-env`); doctor:
блокирующая ошибка даже при `FP_ALLOW_ANONYMOUS=true`. См.:
[`FP_API_KEYS contains a public placeholder`](troubleshooting/http-errors.md#fp_api_keys-contains-a-public-placeholder),
[api.md](api.md#авторизация).

### `freeproxy-doctor`: что проверяет

```bash
uv run freeproxy-doctor          # проверки
uv run freeproxy-doctor --json
uv run freeproxy-doctor --no-network
```

Проверяет `.env`/`Settings`, длины ключей, auth store, GigaChat CA bundle, Playwright/Chromium (включая реальный короткий headless-запуск
найденного браузера с временным профилем и allowlist env без унаследованных `FP_*`/`GIGA_*`/proxy-секретов, `--no-proxy-server` и
`--host-resolver-rules=MAP * ~NOTFOUND`; процесс в отдельной группе/сессии и при таймауте или `Ctrl+C` (`KeyboardInterrupt`) завершается
вместе с потомками;
неработающий бинарник/отсутствующий executable в кэше → WARN с подсказкой `uv run playwright install chromium`), неизвестный
`FP_AUTH_BROWSER_CHANNEL` → WARN, отсутствующий/неисполняемый `FP_AUTH_CHROME_PATH` → WARN `ignored, runtime falls back to
auto-detected browsers` с продолжением проверки без override; `config/providers.json`, egress (`FP_PROXY_MODE`/`FP_PROXY_URLS`: URL,
private/loopback без `FP_PROXY_ALLOW_PRIVATE`, opt-in, giga + `GIGA_VERIFY_SSL=false`), шлюз (`/health`, `/readyz`, `/v1/models`). Exit: `0`
без ERROR, `1` есть ERROR. `FP_HOST`: хост/IP без схемы/порта; IPv6: `::1` или `[::1]`.

### `freeproxy-status`

Адрес, `/health`, `/readyz`; провайдеры, breaker/RPM из `/admin/providers` (или модели из `/v1/models`), конфиг, алиасы, egress,
auth store, лимиты. `Egress proxy`: `mode`, число URL, провайдеры с `egress_proxy=true`, политика, region-map; credentials URL не печатаются,
`safe_url` (`scheme://host:port`) возможен в region-секции.

```bash
uv run freeproxy-status
uv run freeproxy-status --json
uv run freeproxy-status --no-network
uv run freeproxy-status --strict   # exit 1 при settings error/down
```

`--strict`: `1` при `Settings` ошибке, отсутствии провайдеров, шлюзе down/not ready или неизвестном состоянии; `--strict --no-network` всегда `1`;
без `--strict` exit `0`. Вывод: длины токенов, SET/MISSING, пути, HTTP-статусы. `--base-url http://host:port` меняет адрес;
credentials, path, query, fragment отклоняются. Ошибки чтения `.env`/`config/providers.json` (права, не-UTF-8): ERROR-секции
`settings`/`config`; проверки продолжаются.

### `freeproxy-check`

`freeproxy-status`: состояние; `freeproxy-check`: путь клиента `/health` → `/readyz` → `/v1/models` →
`POST /v1/chat/completions` (alias `auto`). Строки `OK`/`FAIL`/`SKIP` с подсказкой.

```bash
uv run freeproxy-check              # + короткий чат
uv run freeproxy-check --no-chat    # без провайдера
uv run freeproxy-check --json
uv run freeproxy-check --model auto --timeout 10
```

`--timeout`: конечное > 0; `nan`, `inf`, `1e400`: exit `2` до probe-запросов. Ключ: `FP_API_KEYS` из `.env`, `--api-key` или
`--api-key-env` (по умолчанию `FREEPROXY_API_KEY`); адрес: `FP_HOST`/`FP_PORT` или `--base-url`. Exit: `0` всё прошло, `1` есть `FAIL`.
Без авторизации `/readyz`: `503` и подсказка `freeproxy-auth login ...`; отчёт содержит `message`/`hint` (например, `glm=503, qwen=401`).

### HTTP и ключи в диагностике

`--allow-insecure-http` есть у `status`/`check`/`verify`/`setup`/`init`/`models`/`doctor`/`up`,
`freeproxy-opencode` и `scripts/smoke.py`.
Loopback `http://` — предупреждение в stderr, кроме `doctor`. Не-loopback
`http://` без флага: `status`/`check`/`verify`/`models`/`setup` — exit `2` без
запроса/записи (`--json` у первых четырёх — `{"ok": false, "error": ...}` в
stdout); `init` — exit `1` до запроса; `doctor` пропускает `/v1/models` с WARN;
`up` отказывается до запросов/записи; `freeproxy-opencode` — ошибка и exit `1`
до запроса/записи (включая `--dry-run`); `scripts/smoke.py` — `FAIL` и exit `1`
до запроса. С флагом — предупреждение и продолжение (у `doctor` — без него).
Ключи: `status` (клиентский/admin), `verify` (admin), остальные — клиентский;
`setup` всегда, кроме `--list`; `status --no-network` не проверяет; у
`freeproxy-opencode` анонимный placeholder ключом не считается, но проверяются
`baseURL` провайдера с ключом в локальных `opencode.jsonc`/`.opencode/opencode.json(c)`/
`opencode.json` и глобальных/системных конфигах OpenCode (битый/нечитаемый/больше 1 MiB JSONC — отказ; `--force` берёт пример), предупреждения — до probe/записи. Значения ключей
не печатаются.

### CA bundle для GigaChat

GigaChat: TLS с цепочкой Russian Trusted Root/Sub CA вне trust store Python. Путь: `--path`/`--dir` →
`GIGA_CA_BUNDLE` из `.env` (относительно текущего каталога) → окружение → `secrets/certs` (`giga-ca-bundle.pem`). У `freeproxy-ca` `.env`
важнее процесса; у `freeproxy-up`, `freeproxy-status`, doctor: процесс важнее `.env`.

```bash
uv run freeproxy-ca install                 # secrets/certs или GIGA_CA_BUNDLE
uv run freeproxy-ca install --dir secrets/certs --force
uv run freeproxy-ca check
uv run freeproxy-ca check --json
uv run freeproxy-ca remove --dry-run
uv run freeproxy-ca remove --yes
uv run freeproxy-ca remove --all --yes      # + root/sub в каталоге
```

`install`: скачивает оба сертификата, валидирует `ssl`, атомарно пишет `russian_trusted_root_ca.pem`, `russian_trusted_sub_ca.pem`,
`giga-ca-bundle.pem` (`600`), печатает `GIGA_CA_BUNDLE=<путь>`. Без `--force` не перезаписывает; с ним рядом `.bak-YYYYmmdd-HHMMSS`.
Симлинк (висячий/рабочий) = существующий: без `--force` отказ; с `--force` ссылка остаётся `.bak-*` (цель не читается/пишется), на месте
файл `600`; занятое `.bak-*`: `-1`, `-2`, ...

`check`: `0` для загружаемого bundle, `1` иначе; `--json`: `{ok, path, size}` или `{"ok": false, "error": ...}`. При ошибке сертификата
`gu-st.ru` загрузка один раз повторяется без проверки с предупреждением; остальные запросы и шлюз проверку не отключают.

`remove`: без `--yes` спрашивает `y/N`; каталоги, `.env`, token store, auth-файлы не удаляются, отсутствующие: `not found`, exit `0`; `--all`
удаляет три известных CA-файла, не каталог; `--json` требует `--yes` или `--dry-run`, иначе exit `2`; успешный JSON: `ok: true`; `--dry-run`
JSON: `would_remove`, `removed` пуст, файлы не трогаются. Exit: `0` успех, `1` ошибка, `2` неверные аргументы.

### Остановка и логи

```bash
uv run freeproxy-down
uv run freeproxy-down --dry-run
uv run freeproxy-logs              # 100 строк
uv run freeproxy-logs -n 200
uv run freeproxy-logs --follow
```

`freeproxy-down` читает PID-файл из каталога состояния:

|Платформа|Каталог состояния|
|---|---|
|Linux/macOS|`$XDG_STATE_HOME/freeproxy` или `~/.local/state/freeproxy`|
|Windows|`%LOCALAPPDATA%\FreeProxyAPI\state`|
|Portable|`$FP_HOME/state`|

Останавливает только freeproxy (`/proc/<pid>/cmdline` в Linux, `Win32_Process` в Windows; на macOS/POSIX без `/proc` — `ps` плюс
реальный исполняемый файл из `ps -o comm=` (`python*`/`freeproxy`), а не только текст аргументов: `tail`/`git`/`cat` с `freeproxy` в
аргументах не считаются шлюзом): SIGTERM, при необходимости SIGKILL; Windows: `taskkill` → `taskkill /F`. Чужие процессы не трогаются.
`--force` без PID-файла: `/health` (payload FreeProxyAPI), поиск PID через `/proc/net/tcp` и fd (Linux), `lsof` (macOS/POSIX без `/proc`)
или `netstat -ano` (Windows), повторная проверка cmdline; чужой сервис не завершается. `freeproxy-logs`: `gateway.log` оттуда же;
`--path` другой файл.

`freeproxy-up` на POSIX создаёт/приводит каталог состояния к `0700`, `gateway.log` к `0600`; symlink, не-каталог и не-обычный файл
отклоняются с подсказкой ([installation.md](installation.md)). Windows mode bits не применяет: права задаёт ACL portable-лаунчера.

|Команда|Код|Значение|
|---|---:|---|
|`freeproxy-down`|`0`|остановлено; или шлюз не запущен / stale PID-файл удалён|
||`1`|сигнал отклонён, процесс не завершился или нужен ручной stop|
||`2`|неверные аргументы (argparse)|
|`freeproxy-logs`|`0`|хвост показан; `--follow` завершён по Ctrl+C|
||`1`|файла нет или его нельзя прочитать|
||`2`|неверные аргументы (argparse)|

`--follow` (`tail -f`): переименование/создание файла: переоткрытие с начала; обрезание (`copytruncate`, `> gateway.log`): чтение с 0;
неполная строка: после `\n`. `freeproxy-down` и `freeproxy-logs` работают на Linux, macOS и Windows: `/proc` (Linux), `ps`/`lsof` (macOS и
POSIX без `/proc`), `netstat -ano`/Win32 API (Windows). Portable-сборка macOS не выпускается. `freeproxy-down --json`:
`{running, pid, action, stopped}`, при ошибке: `{"ok": false, "error": ...}`.

## Прокси из окружения игнорируется

Внутренние клиенты, auth/captcha, браузеры: `trust_env=False` / `--no-proxy-server`; **намеренно игнорируют**
`HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY`, чтобы токены и cookies не ушли в чужой прокси; egress явно через `FP_PROXY_*` ([egress-proxy.md](egress-proxy.md)).

## Egress-прокси

`proxy_unavailable`, allowlist, регионы, SOCKS5, `407`, WAF после смены IP: [troubleshooting/egress.md](troubleshooting/egress.md).
Production-чек-лист: [egress-proxy.md](egress-proxy.md#статус-и-обязательная-ручная-проверка).

## Дальше три проверки

```bash
curl -s http://127.0.0.1:8080/health
curl -s http://127.0.0.1:8080/readyz
uv run python scripts/check_upstreams.py
```

`/health`: жив; `/readyz`: token store; `check_upstreams.py`: провайдеры без ключей. Живой шлюз:

```bash
curl -H "Authorization: Bearer <key>" http://127.0.0.1:8080/v1/models
curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/status
```

## Шлюз не стартует

### `Configuration error: FP_API_KEYS is empty ...`

**Клиентский** ключ (`Authorization`), не токен провайдера. Задайте `FP_API_KEYS=<длинный-ключ>` или `FP_ALLOW_ANONYMOUS=true`; с одним
здоровым провайдером `/readyz`: `200`.

### `Missing environment variables referenced by providers config`

В `providers.json` `${VAR}` без default не задана. Добавьте в `.env` (например, `SOME_UPSTREAM_KEY=`) или `${VAR:-default}`.

### `Providers config not found`

В текущем каталоге нет `config/providers.json` или `FP_PROVIDERS_FILE` указывает не туда. Сообщение подсказывает запустить команду из
корня проекта; перейдите в корень (`cd freeProxyOpenAiCompatibility`) или задайте `FP_PROVIDERS_FILE=config/providers.json uv run freeproxy`.

### `Invalid JSON in ...`

Синтаксическая ошибка в `config/providers.json` (строка/колонка в сообщении).

### Порт занят

`Get-NetTCPConnection -LocalPort 8080`; либо `FP_PORT=8081` и `settings.baseURL` в OpenCode.

### `FP_PORT must be an integer between 1 and 65535`

`FP_PORT`: `0`, больше `65535`, не число или неканонические цифры (`+1`, `1_000`); пустой `FP_PORT=` не ошибка (`8080`).
`freeproxy-up`/`freeproxy-init` fail-closed до записи `.env`/запуска, включая `--force-env`. Эффективный порт: `--port` или порт
`--base-url` (взаимоисключающие) → `FP_PORT` процесса → `.env` → `8080`; `--force-env` пишет валидный эффективный порт; status/check/down
могут показать `8080`, но шлюз не стартует.

## Токены провайдеров

```bash
uv run freeproxy-auth status
```

Если `freeproxy-up` напечатал `FreeProxyAPI started, but no provider is authorized yet`, выполните `uv run freeproxy-auth login deepseek`
(или `login qwen`) и снова запустите `uv run freeproxy-up`. `login all` авторизует DeepSeek, Qwen и GLM; Arena и Yandex — только явные
`login arena`/`login yandex`; GLM после логина отвечает fail-closed (`captcha_failed`). При `not configured`/`EXPIRED` повторите
`uv run freeproxy-auth login <provider>`; перезапуск обычно не нужен (store читается всегда). `provider_not_configured` non-parkable: запрос
не ждёт 90 секунд и не создаёт HITL-сессию, сразу уходит в fallback или получает `503`. Qwen `browser_unavailable`: `uv run playwright
install chromium` (или Google Chrome); неверный `FP_AUTH_BROWSER_CHANNEL` — ошибка значения (не `browser_unavailable`), а
отсутствующий/неисполняемый `FP_AUTH_CHROME_PATH` игнорируется с откатом на автоопределение/Chromium. Занятый профиль Qwen
(`SingletonLock: File exists`): CLI различает gateway/Playwright и окно Chrome/Chromium и показывает PID; остановите gateway
(`uv run freeproxy-down`), затем `login qwen` и `uv run freeproxy-up` (окно Chrome/Chromium закройте); для HITL —
`freeproxy-verify --provider qwen`; устаревший/огромный/zombie или переиспользованный чужой PID lock CLI очищает сам с перепроверкой PID
перед удалением (битый/нечитаемый lock не блокирует вход и не удаляется) ([auth.md](auth.md#занятый-профиль-qwen)).
Инструкция: [auth.md](auth.md). Arena: `SKIP arena: disabled` выключена в `config/providers.json`;
``FAIL arena: native (Arena cookies missing or incomplete; run `uv run freeproxy-auth login arena`)`` повторите login. GigaChat не в token
store: `GIGA_AUTH_KEY` или `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET`, затем перезапуск: [gigachat.md](gigachat.md).

## HTTP-ошибки

`401`/`403`, `404`, `429`, `502`/`503`, `verification_required`, `provider_unavailable`, `provider_busy`, `upstream_error`, upstream и Arena:
[troubleshooting/http-errors.md](troubleshooting/http-errors.md).

## Sticky chat

OpenCode: плагин ставит `X-Agent-Session` primary-запросу и `X-FreeProxy-Stateless: 1` auxiliary. `429 chat_busy`, «диалог не продолжается», shared API key/trust domain и `502 stream_incomplete`: [providers/sticky-chat.md](providers/sticky-chat.md).

## GigaChat

TLS/CA, `401` после обновления токена, `429`, `provider_not_configured`, `2xx` с телом ошибки: [gigachat.md](gigachat.md#8-ошибки); настройка:
[gigachat.md](gigachat.md).

## OpenCode

TUI в `freeproxy-up`, провайдер не появился, `Model unavailable`, tools, `finish_reason`, долгий/пустой ответ: [opencode.md](opencode.md#11-частые-ошибки).

## Docker

- GLM/Qwen/DeepSeek/GigaChat/Arena нативные; YandexGPT и демо Pollinations — обычный HTTP; `127.0.0.1:3001/3264/9655` не нужны.
  `config/providers.docker.json`: хосты `glm.native`, `qwen.native`, `deepseek.native`. Arena выключена (`"enabled": false`): без видимого Chrome
  Cloudflare/reCAPTCHA блокирует запросы.
- Образ: Chromium для Qwen; `secrets/` writable для token store; `.env` читает compose. Native GLM не решает captcha и fail-closed: DeepSeek/Qwen.

```bash
docker compose ps
docker compose logs -f gateway
docker compose exec gateway python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/health').read())"
```

## Windows

- `curl.exe`, если PowerShell-алиас `curl` ведёт себя странно.
- JSON: `Invoke-RestMethod` или файл с телом.
- `uv` не найден: перезапустите терминал; порт занят: `Get-NetTCPConnection -LocalPort 8080`.

## Логи

JSON в stdout; запись с `request_id` (`X-Request-ID`); поиск: `uv run freeproxy 2>&1 | grep <request-id>` (Linux/macOS). Промпты и ключи не
логируются. `FP_LOG_FORMAT=text`, `FP_LOG_LEVEL=DEBUG` (access-логи `/health` и `/readyz`, без тел).

## Сброс состояния

```bash
curl -X POST http://127.0.0.1:8080/admin/providers/glm/reset \
  -H "X-Admin-Key: <admin-key>"
curl -X POST http://127.0.0.1:8080/admin/limits/reset \
  -H "X-Admin-Key: <admin-key>"
```

Без `FP_ADMIN_API_KEY` админка закрыта. При `FP_LOCAL_UI=1` локальный POST требует ещё `X-FreeProxy-Admin: true` (CSRF). На свежем
`.env`/пустом `FP_ADMIN_API_KEY` на безопасном loopback `freeproxy-up` по умолчанию очищает сгенерированный/пустой admin key (при изменении
существующего файла — бэкап) и ставит `FP_LOCAL_UI=1`; существующий реальный `FP_ADMIN_API_KEY` сохраняется (а `--force-env` ротирует
его, сохраняя admin-защиту), для его очистки — `--keyless-ui`. Для admin-key UI оставьте/задайте `FP_ADMIN_API_KEY` и `FP_LOCAL_UI=false` и
запускайте `uv run freeproxy` напрямую.
Перезапуск сбрасывает in-memory лимиты и breaker'ы.
