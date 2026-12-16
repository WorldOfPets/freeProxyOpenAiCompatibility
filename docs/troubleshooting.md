# Troubleshooting

Типовые сбои: запуск шлюза, токены провайдеров, HTTP-ошибки, GigaChat, OpenCode, Docker и Windows.
Начните с `uv run freeproxy-doctor`; подробные подсказки — в разделе «Команды диагностики».

## Сначала диагностика

```bash
uv run freeproxy-doctor
```

`--json` — машиночитаемый вывод, `--no-network` — без сети, exit `1` — есть ERROR. `uv run freeproxy-status` показывает
шлюз, провайдеров, readiness, лимиты и auth store (`--json`, `--no-network`, `--strict`, `--base-url`); ошибки содержат
`error.hint`. PID/лог от `freeproxy-up` — в `~/.local/state/freeproxy`
(`uv run freeproxy-logs`, `uv run freeproxy-down`).

## Команды диагностики

При сбое: `uv run freeproxy-doctor`, затем `freeproxy-init --check`, `freeproxy-status`, `freeproxy-check`. Секреты в вывод не попадают.

### `freeproxy-init --check`

Read-only проверка окружения и при валидном ключе `health`/`readyz`/`models`; чат не отправляется, временные файлы не создаются.
На Windows `--check`/`--dry-run` не создают файлов, поэтому проверка записи в существующие каталоги даёт WARN «не проверены» (ACL нельзя надёжно узнать без пробы) вместо ложного OK; полный `freeproxy-init` проверяет запись временным файлом и удаляет его.

```bash
uv run freeproxy-init --check
uv run freeproxy-init --check --chat  # + сквозной запрос в чат
```

Публичный ключ-заглушка (`replace-with-...`, `sk-your-...` и т.п.) считается
отсутствующим: `--check` → exit `1`; первичные `freeproxy-init`/`freeproxy-up`
заменяют его с бэкапом до запуска шлюза; recovery-режим `freeproxy-init` только
показывает issue (`.env` правит `freeproxy-up --force-env`); doctor —
блокирующая ошибка даже при `FP_ALLOW_ANONYMOUS=true`. Подробно:
[`FP_API_KEYS contains a public placeholder`](troubleshooting/http-errors.md#fp_api_keys-contains-a-public-placeholder),
[api.md](api.md#авторизация).

### `freeproxy-doctor`: что проверяет

```bash
uv run freeproxy-doctor          # проверки и подсказки
uv run freeproxy-doctor --json
uv run freeproxy-doctor --no-network
```

Проверяет: `.env` и загрузку `Settings`; длины клиентских/admin-ключей, токены
auth store; GigaChat CA bundle, Playwright/Chromium, `config/providers.json`;
egress-пул (`FP_PROXY_MODE`/`FP_PROXY_URLS`: пустой/невалидный URL,
private/loopback без `FP_PROXY_ALLOW_PRIVATE`, отсутствие opt-in, несовместимость
giga с `GIGA_VERIFY_SSL=false`); запущенный шлюз (`/health`, `/readyz`,
`/v1/models`). Exit code: `0` — без ERROR, `1` — есть ERROR. `FP_HOST` — имя
хоста или IP без схемы/порта; IPv6: `::1` или `[::1]`.

### `freeproxy-status`

Показывает адрес и `/health`, `/readyz`; здоровье провайдеров, breaker/RPM из `/admin/providers`
(или число моделей из `/v1/models`); провайдеров из конфига, алиасы, egress-пул, auth store, лимиты. Секция
`Egress proxy`: `mode`, число валидных URL, провайдеры с `egress_proxy=true`, политика, region-map; URL с credentials не
печатается, `safe_url` (`scheme://host:port`) без credentials может быть в region-секции.

```bash
uv run freeproxy-status
uv run freeproxy-status --json
uv run freeproxy-status --no-network
uv run freeproxy-status --strict   # exit 1 при settings error или down/not ready
```

`--strict` → `1`, если `Settings` не загрузились, не включён ни один провайдер, шлюз не ready/down или состояние
неизвестно; `--strict --no-network` всегда `1`. Без `--strict` exit code всегда `0`. Только длины токенов, SET/MISSING,
пути и HTTP-статусы, без секретов. `--base-url http://host:port` переопределяет адрес; credentials, path, query и
fragment отклоняются. Ошибки чтения `.env`/`config/providers.json` (права, не-UTF-8) — ERROR-секции `settings`/`config`,
проверки не прерываются.

### `freeproxy-check`

`freeproxy-status` только показывает состояние; `freeproxy-check` проходит весь путь клиента: `/health` → `/readyz` → `/v1/models` → реальный `POST /v1/chat/completions` (по умолчанию alias `auto`). Каждая строка `OK`/`FAIL`/`SKIP` идёт с подсказкой-командой исправления.

```bash
uv run freeproxy-check              # health, readyz, models + короткий чат
uv run freeproxy-check --no-chat    # без запроса к провайдеру
uv run freeproxy-check --json
uv run freeproxy-check --model auto --timeout 10
```

`--timeout` — конечное число > 0; `nan`, `inf`, `1e400` → ошибка аргумента,
exit `2` до probe-запросов. Параметры: ключ — `FP_API_KEYS` из `.env`,
`--api-key` или переменная из `--api-key-env` (по умолчанию
`FREEPROXY_API_KEY`); адрес — `FP_HOST`/`FP_PORT` или `--base-url`. Exit code:
`0` — всё прошло, `1` — есть `FAIL`. Если провайдеры не авторизованы, `/readyz`
вернёт `503`, команда подскажет `freeproxy-auth login ...`; в отчёт попадают
`message`/`hint` шлюза (например, `glm=503, qwen=401`).

### CA bundle для GigaChat

GigaChat отдаёт TLS с цепочкой Russian Trusted Root/Sub CA, которой нет в стандартном trust store Python. Путь:
`--path`/`--dir` → `GIGA_CA_BUNDLE` из `.env` в текущем каталоге (относительный путь от него) → окружение →
`secrets/certs` (`giga-ca-bundle.pem`). Для `freeproxy-ca` `.env` важнее переменной процесса — историческое исключение;
`freeproxy-up`, `freeproxy-status` и doctor используют обычный порядок (процесс важнее `.env`).

```bash
uv run freeproxy-ca install                 # secrets/certs или каталог GIGA_CA_BUNDLE
uv run freeproxy-ca install --dir secrets/certs --force
uv run freeproxy-ca check
uv run freeproxy-ca check --json
uv run freeproxy-ca remove --dry-run
uv run freeproxy-ca remove --yes
uv run freeproxy-ca remove --all --yes      # ещё root/sub в том же каталоге
```

`install` скачивает оба сертификата, валидирует через `ssl`, атомарно пишет `russian_trusted_root_ca.pem`,
`russian_trusted_sub_ca.pem`, `giga-ca-bundle.pem` с правами `600`, печатает `GIGA_CA_BUNDLE=<путь>`. Существующие файлы
не перезаписываются без `--force`; с ним рядом остаётся `.bak-YYYYmmdd-HHMMSS`. Симлинк в целевом пути
(висячий или рабочий) считается существующим: без `--force` `install` отказывается; с `--force` ссылка сохраняется как
`.bak-*` (цель не читается и не пишется), на месте появляется файл `600`; занятое имя `.bak-*` пропускается
(`-1`, `-2`, ...).

`check`: `0` для загружаемого bundle, `1` иначе; `--json` → `{ok, path, size}` или `{"ok": false, "error": ...}`. Если `gu-st.ru` не проходит проверку сертификата, загрузка один раз повторяется без проверки с предупреждением; остальные запросы и шлюз проверку не отключают.

`remove`: без `--yes` спрашивает `y/N`; каталоги, `.env`, token store и auth-файлы не удаляются, отсутствующие файлы —
`not found`, exit `0`; `--all` удаляет только три известных CA-файла, не каталог; `--json` требует `--yes` или
`--dry-run`, иначе exit `2`, успешный JSON содержит `ok: true`; при `--dry-run` JSON содержит `would_remove` со списком
путей, `removed` остаётся пустым, файлы не трогаются. Exit code: `0` — успех, `1` — ошибка, `2` — неверные аргументы.

### Остановка и логи

```bash
uv run freeproxy-down
uv run freeproxy-down --dry-run
uv run freeproxy-logs              # последние 100 строк
uv run freeproxy-logs -n 200
uv run freeproxy-logs --follow
```

`freeproxy-down` читает PID-файл из каталога состояния:

| Платформа | Каталог состояния |
|---|---|
| Linux | `$XDG_STATE_HOME/freeproxy` или `~/.local/state/freeproxy` |
| Windows | `%LOCALAPPDATA%\FreeProxyAPI\state` |
| Portable | `$FP_HOME/state` |

Перед остановкой проверяет, что это freeproxy (`/proc/<pid>/cmdline` или `Win32_Process`); затем SIGTERM, при
необходимости SIGKILL; Windows — `taskkill`, затем `taskkill /F`. Чужие процессы не трогаются. `--force` без PID-файла
ищет слушателя порта: проверяет `/health` (payload FreeProxyAPI), находит PID через `/proc/net/tcp` и fd-ссылки (Linux)
или `netstat -ano` (Windows), повторяет проверку cmdline; чужой сервис не завершается. `freeproxy-logs` читает
`gateway.log` из того же каталога; `--path` задаёт другой файл.

`freeproxy-up` на POSIX создаёт/приводит каталог состояния к `0700`, а `gateway.log` — к `0600`; symlink, не-каталог и
не-обычный файл отклоняются ошибкой с подсказкой (подробнее — [installation.md](installation.md)). На Windows mode bits
не применяются — права задаёт ACL-слой portable-лаунчера.

Exit codes:

| Команда | Код | Значение |
|---|---:|---|
| `freeproxy-down` | `0` | остановлено; или шлюз не запущен / stale PID-файл удалён |
| | `1` | сигнал отклонён, процесс не завершился или нужен ручной stop |
| | `2` | неверные аргументы (argparse) |
| `freeproxy-logs` | `0` | хвост показан; `--follow` завершён по Ctrl+C |
| | `1` | файла нет или его нельзя прочитать |
| | `2` | неверные аргументы (argparse) |

`--follow` (как `tail -f`): при переименовании/создании файла переоткрывает с начала; при обрезании
(`copytruncate`, `> gateway.log`) читает с 0; неполную строку показывает после `\n`. Linux использует `/proc`, Windows —
`netstat -ano` и Win32 API. `freeproxy-down --json` → `{running, pid, action, stopped}`, при ошибке —
`{"ok": false, "error": ...}`.

## Прокси из окружения игнорируется

Внутренние клиенты, auth/captcha и браузеры используют `trust_env=False` / `--no-proxy-server` и **намеренно игнорируют** `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY`, чтобы токены и cookies не ушли в чужой прокси; egress — явно через `FP_PROXY_*` ([egress-proxy.md](egress-proxy.md)).

## Egress-прокси

`proxy_unavailable`, allowlist, регионы, SOCKS5, `407`, WAF после смены IP — [troubleshooting/egress.md](troubleshooting/egress.md). Чек-лист перед production — [egress-proxy.md](egress-proxy.md#статус-и-обязательная-ручная-проверка).

## Дальше три проверки

```bash
curl -s http://127.0.0.1:8080/health
curl -s http://127.0.0.1:8080/readyz
uv run python scripts/check_upstreams.py
```

`/health` — жив ли шлюз; `/readyz` — token store; `check_upstreams.py` — статус провайдеров без ключей. Если шлюз жив:

```bash
curl -H "Authorization: Bearer <key>" http://127.0.0.1:8080/v1/models
curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/status
```

## Шлюз не стартует

### `Configuration error: FP_API_KEYS is empty ...`

Это **клиентский** ключ (`Authorization`), не токен провайдера. Задайте `FP_API_KEYS=<длинный-ключ>` или `FP_ALLOW_ANONYMOUS=true`; с одним здоровым провайдером `/readyz` → `200`.

### `Missing environment variables referenced by providers config`

В `providers.json` есть `${VAR}` без default, а переменная не задана. Добавьте её в `.env` (например, `SOME_UPSTREAM_KEY=`) или используйте `${VAR:-default}`.

### `Providers config not found`

`FP_PROVIDERS_FILE` указывает не туда; из корня: `FP_PROVIDERS_FILE=config/providers.json uv run freeproxy`.

### `Invalid JSON in ...`

Синтаксическая ошибка в `config/providers.json` (сообщение содержит строку и колонку).

### Порт занят

`Get-NetTCPConnection -LocalPort 8080`; либо `FP_PORT=8081` и `settings.baseURL` в OpenCode.

### `FP_PORT must be an integer between 1 and 65535`

`FP_PORT` — `0`, больше `65535`, не число или неканонические цифры (`+1`, `1_000`); пустой `FP_PORT=` — не ошибка
(`8080`). `freeproxy-up`/`freeproxy-init` fail-closed (ошибка до записи `.env`/запуска, включая `--force-env`).
Эффективный порт: `--port` или порт из `--base-url` (взаимоисключающие) → `FP_PORT` процесса → `.env` → `8080`;
`--force-env` записывает валидный эффективный порт, status/check/down могут показать `8080`, но шлюз не стартует.

## Токены провайдеров

```bash
uv run freeproxy-auth status
```

При `not configured`/`EXPIRED` — `uv run freeproxy-auth login <provider>`; перезапуск `freeproxy` обычно не нужен
(store читается при каждом запросе). Полная инструкция — [auth.md](auth.md). Arena (cookies): `SKIP arena: disabled` —
выключена в `config/providers.json`;
``FAIL arena: native (Arena cookies missing or incomplete; run `uv run freeproxy-auth login arena`)`` — повторите login.
GigaChat не в token store: `GIGA_AUTH_KEY` или `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET`, затем перезапуск —
[gigachat.md](gigachat.md).

## HTTP-ошибки

`401`/`403`, `404`, `429`, `502`/`503`, `verification_required`, `provider_unavailable`, `provider_busy`, `upstream_error`, upstream и Arena: [troubleshooting/http-errors.md](troubleshooting/http-errors.md).

## Sticky chat

`429 chat_busy`, «диалог не продолжается», shared API key/trust domain и `502 stream_incomplete`: [providers/sticky-chat.md](providers/sticky-chat.md).

## GigaChat

TLS/CA, `401` после обновления токена, `429`, `provider_not_configured`, `2xx` с телом ошибки: [gigachat.md](gigachat.md#8-ошибки); настройка — [gigachat.md](gigachat.md).

## OpenCode

TUI в `freeproxy-up`, провайдер не появился, `Model unavailable`, tools, `finish_reason`, долгий/пустой ответ: [opencode.md](opencode.md#11-частые-ошибки).

## Docker

- Все провайдеры нативные; `127.0.0.1:3001/3264/9655` не нужны. `config/providers.docker.json` использует хосты `glm.native`, `qwen.native`, `deepseek.native`. Arena выключена (`"enabled": false`): без видимого Chrome Cloudflare/reCAPTCHA блокирует запросы.
- Образ содержит Chromium для Qwen; `secrets/` writable для token store; `.env` читается compose. Native GLM не решает captcha и fail-closed — DeepSeek/Qwen.

```bash
docker compose ps
docker compose logs -f gateway
docker compose exec gateway python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/health').read())"
```

## Windows

- `curl.exe`, если PowerShell-алиас `curl` ведёт себя странно.
- JSON — `Invoke-RestMethod` или файл с телом.
- `uv` не находится — перезапустите терминал; порт занят — `Get-NetTCPConnection -LocalPort 8080`.

## Логи

JSON в stdout; каждая запись с `request_id` (он же `X-Request-ID`). Ищите по нему: `uv run freeproxy 2>&1 | grep <request-id>` (Linux/macOS). Промпты и ключи не логируются. Текстовый формат: `FP_LOG_FORMAT=text`, `FP_LOG_LEVEL=DEBUG` (access-логи `/health` и `/readyz`, но не тела запросов).

## Сброс состояния

```bash
curl -X POST http://127.0.0.1:8080/admin/providers/glm/reset \
  -H "X-Admin-Key: <admin-key>"
curl -X POST http://127.0.0.1:8080/admin/limits/reset \
  -H "X-Admin-Key: <admin-key>"
```

Без `FP_ADMIN_API_KEY` админка закрыта. При `FP_LOCAL_UI=1` локальный POST требует ещё `X-FreeProxy-Admin: true` (CSRF); лучше задать admin key. Перезапуск шлюза сбрасывает in-memory лимиты и breaker'ы.
