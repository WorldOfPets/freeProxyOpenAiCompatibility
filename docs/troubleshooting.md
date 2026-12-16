# Troubleshooting

## Сначала диагностика

```bash
uv run freeproxy-doctor
```

`--json` — машиночитаемый вывод, `--no-network` — без сети, exit `1` — есть
ERROR. `uv run freeproxy-status` показывает шлюз, провайдеров, readiness,
лимиты и auth store (`--json`, `--no-network`, `--strict`, `--base-url`);
ошибки содержат `error.hint`. PID/лог от `freeproxy-up` — в
`~/.local/state/freeproxy` (`uv run freeproxy-logs`, `uv run freeproxy-down`).

## Команды диагностики

doctor/status/check, `freeproxy-init --check`, CA, логи: [troubleshooting/diagnostics.md](troubleshooting/diagnostics.md).

## Прокси из окружения игнорируется

Внутренние клиенты, auth/captcha и браузеры используют `trust_env=False` /
`--no-proxy-server` и **намеренно игнорируют** `HTTP_PROXY`/`HTTPS_PROXY`/
`NO_PROXY`, чтобы токены и cookies не ушли в чужой прокси; egress — явно через
`FP_PROXY_*` ([egress-proxy.md](egress-proxy.md)).

## Egress-прокси

`proxy_unavailable`, allowlist, регионы, SOCKS5, `407`, WAF после смены IP —
[troubleshooting/egress.md](troubleshooting/egress.md). Чек-лист перед production —
[egress-proxy.md](egress-proxy.md#статус-и-обязательная-ручная-проверка).

## Дальше три проверки

```bash
curl -s http://127.0.0.1:8080/health
curl -s http://127.0.0.1:8080/readyz
uv run python scripts/check_upstreams.py
```

`/health` — жив ли шлюз; `/readyz` — token store; `check_upstreams.py` — статус
провайдеров без ключей. Если шлюз жив:

```bash
curl -H "Authorization: Bearer <key>" http://127.0.0.1:8080/v1/models
curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/status
```

## Шлюз не стартует

### `Configuration error: FP_API_KEYS is empty ...`

Это **клиентский** ключ (`Authorization`), не токен провайдера. Задайте
`FP_API_KEYS=<длинный-ключ>` или `FP_ALLOW_ANONYMOUS=true`; с одним здоровым
провайдером `/readyz` → `200`.

### `Missing environment variables referenced by providers config`

В `providers.json` есть `${VAR}` без default, а переменная не задана. Добавьте
её в `.env` (например, `SOME_UPSTREAM_KEY=`) или используйте `${VAR:-default}`.

### `Providers config not found`

`FP_PROVIDERS_FILE` указывает не туда; из корня:
`FP_PROVIDERS_FILE=config/providers.json uv run freeproxy`.

### `Invalid JSON in ...`

Синтаксическая ошибка в `config/providers.json` (сообщение содержит строку и колонку).

### Порт занят

`Get-NetTCPConnection -LocalPort 8080`; либо `FP_PORT=8081` и `settings.baseURL` в OpenCode.

### `FP_PORT must be an integer between 1 and 65535`

`FP_PORT` — `0`, больше `65535`, не число или неканонические цифры (`+1`,
`1_000`); пустой `FP_PORT=` — не ошибка (`8080`). `freeproxy-up`/`freeproxy-init`
fail-closed (ошибка до записи `.env`/запуска, включая `--force-env`).
Эффективный порт: `--port` или порт из `--base-url` (взаимоисключающие) →
`FP_PORT` процесса → `.env` → `8080`; `--force-env` записывает валидный
эффективный порт, status/check/down могут показать `8080`, но шлюз не стартует.

## Токены провайдеров

```bash
uv run freeproxy-auth status
```

При `not configured`/`EXPIRED` — `uv run freeproxy-auth login <provider>`;
перезапуск `freeproxy` обычно не нужен (store читается при каждом запросе).
Полная инструкция — [auth.md](auth.md). Arena (cookies): `SKIP arena: disabled` —
выключена в `config/providers.json`; ``FAIL arena: native (Arena cookies
missing or incomplete; run `uv run freeproxy-auth login arena`)`` — повторите
login. GigaChat не в token store: `GIGA_AUTH_KEY` или `GIGA_CLIENT_ID`/
`GIGA_CLIENT_SECRET`, затем перезапуск — [gigachat.md](gigachat.md).

## HTTP-ошибки

`401`/`403`, `404`, `429`, `502`/`503`, `verification_required`,
`provider_unavailable`, `provider_busy`, `upstream_error`, upstream и Arena:
[troubleshooting/http-errors.md](troubleshooting/http-errors.md).

## Sticky chat

`429 chat_busy`, «диалог не продолжается», shared API key/trust domain и
`502 stream_incomplete`: [troubleshooting/sticky-chat.md](troubleshooting/sticky-chat.md).

## GigaChat

TLS/CA, `401` после обновления токена, `429`, `provider_not_configured`, `2xx`
с телом ошибки: [troubleshooting/gigachat.md](troubleshooting/gigachat.md);
настройка — [gigachat.md](gigachat.md).

## OpenCode

TUI в `freeproxy-up`, провайдер не появился, `Model unavailable`, tools,
`finish_reason`, долгий/пустой ответ:
[troubleshooting/opencode.md](troubleshooting/opencode.md).

## Docker

- Все провайдеры нативные; `127.0.0.1:3001/3264/9655` не нужны.
  `config/providers.docker.json` использует хосты `glm.native`, `qwen.native`,
  `deepseek.native`. Arena выключена (`"enabled": false`): без видимого Chrome
  Cloudflare/reCAPTCHA блокирует запросы.
- Образ содержит Chromium для Qwen; `secrets/` writable для token store; `.env`
  читается compose. Native GLM не решает captcha и fail-closed — DeepSeek/Qwen.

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

JSON в stdout; каждая запись с `request_id` (он же `X-Request-ID`). Ищите по
нему: `uv run freeproxy 2>&1 | grep <request-id>` (Linux/macOS). Промпты и
ключи не логируются. Текстовый формат: `FP_LOG_FORMAT=text`,
`FP_LOG_LEVEL=DEBUG` (access-логи `/health` и `/readyz`, но не тела запросов).

## Сброс состояния

```bash
curl -X POST http://127.0.0.1:8080/admin/providers/glm/reset \
  -H "X-Admin-Key: <admin-key>"
curl -X POST http://127.0.0.1:8080/admin/limits/reset \
  -H "X-Admin-Key: <admin-key>"
```

Без `FP_ADMIN_API_KEY` админка закрыта. При `FP_LOCAL_UI=1` локальный POST требует
ещё `X-FreeProxy-Admin: true` (CSRF); лучше задать admin key. Перезапуск шлюза
сбрасывает in-memory лимиты и breaker'ы.
