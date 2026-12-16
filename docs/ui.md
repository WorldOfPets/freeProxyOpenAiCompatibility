# Локальный веб-интерфейс (`/ui`)

`/ui` — HTML-панель над `/v1` и `/admin` (статус, провайдеры, логи, Playground):
своя сессия, CSRF, CSP, локальные ассеты и IBM Plex без CDN. Клиентский API —
[api.md](api.md), egress-пул — [egress-proxy.md](egress-proxy.md),
безопасность — [SECURITY.md](../SECURITY.md).

## Запуск

```bash
uv run freeproxy
# UI:      http://127.0.0.1:8080/ui
# Swagger: http://127.0.0.1:8080/docs
```

Admin key — `FP_ADMIN_API_KEY` из `.env`. Keyless-режим:
`uv run freeproxy-up --local-ui` очищает ключ в `.env` (бэкап) и пишет
`FP_LOCAL_UI=1`; перезапустите gateway. UI включён всегда, в OpenAPI не входит.

## Доступ

Правила как у `/admin/*` ([api.md](api.md#авторизация)); режимов три:

1. **`FP_ADMIN_API_KEY` задан.** Вход на `GET /ui`; неверный ключ — `401` без
   эха, throttle 5 ошибок за 60 с на peer IP (`/admin/*`: 5 неверных
   `X-Admin-Key` → `429`, scope `admin`).
2. **`FP_ADMIN_API_KEY` пуст, `FP_LOCAL_UI=1`.** Только loopback (`127.0.0.1`,
   `::1`, `localhost`); proxy-заголовки и не-loopback `Host` → `403`,
   `X-Forwarded-Proto` игнорируется; `Origin` на safe-методах =
   `scheme://Host[:port]` (чужой/`null` → `403`); `POST login/logout` —
   CSRF/`Origin`.
3. **`FP_ADMIN_API_KEY` пуст, `FP_LOCAL_UI` выключен.** `403` даже с loopback.

`--local-ui` отказывается при `FP_ADMIN_API_KEY` в окружении; без `--force` —
при не-loopback `FP_HOST`/`--base-url` или `FP_TRUST_PROXY_HEADERS=true`;
`FP_LOCAL_UI=false/0/no/off` — отказ. На общем/проксируемом хосте admin key
обязателен; доверие proxy-заголовкам — `FP_TRUST_PROXY_HEADERS`/
`FP_TRUSTED_PROXIES` ([configuration.md](configuration.md)).

Сессия нужна для `/ui/*` и `/ui/api/*`, кроме `/ui/static/*` (ассеты без сессии;
в loopback-режиме проверяются `Host`, proxy-заголовки и `Origin`).

## Сессии, CSRF и cookie

- In-memory: TTL 8 ч, idle 30 мин, максимум 256; pre-auth вытесняются, иначе
  `503 ui_capacity`; multi-worker не поддерживается.
- Cookie `fp_ui_session`: `HttpOnly`, `SameSite=Lax`, `Path=/ui`,
  `Max-Age=28800`, `Secure` при HTTPS (`X-Forwarded-Proto` — только доверенный
  proxy).
- CSRF: `<meta name="csrf-token">`/hidden input, `X-CSRF-Token` или `csrf_token`,
  constant-time; `Origin`/`Sec-Fetch-Site` — same-origin/`none`, иначе `403`
  (`Origin: null` требует CSRF); `POST /ui/logout` — CSRF + удаление сессии/cookie.
- Форма login/logout: 64 КБ, `FP_BODY_READ_TIMEOUT_SECONDS`; >64 КБ —
  `413 payload_too_large`, таймаут — `408 request_timeout`.
- Audit `freeproxy.audit`: `ui.login`, `ui.logout`, `ui.rate_limit`,
  `ui.provider_reset`, `ui.auth_export`, `ui.gateway_pause` — без секретов,
  prompt и IP; CSRF/session ID не логируются.

## Заголовки безопасности

Для каждого ответа `/ui` (включая `/ui/static/*`):

```text
Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'
X-Content-Type-Options: nosniff
Referrer-Policy: no-referrer
X-Frame-Options: DENY
Permissions-Policy: camera=(), microphone=(), geolocation=()
Cross-Origin-Opener-Policy: same-origin
Cross-Origin-Resource-Policy: same-origin
Cache-Control: no-store
```

Middleware — чистый ASGI, SSE не буферизуется. На `/docs`, `/redoc`,
`/openapi.json`, `/v1/*`, `/admin/*` CSP нет. 500-е `/ui` получают заголовки
явно, error-страницы с сессией — CSRF-токен. Jinja autoescape без `|safe`; JS —
`textContent`/`createElement`, без `innerHTML`/`eval`/inline-обработчиков.

## Страницы

| Путь | Назначение |
|---|---|
| `/ui` | dashboard: статус-строка, пауза шлюза, сводка, предупреждения, лимиты |
| `/ui/login` | форма admin key (в loopback-режиме редирект на `/ui`) |
| `/ui/logout` | `POST` + CSRF, завершение сессии |
| `/ui/providers` | health, breaker, RPM/квоты/concurrency, сброс провайдера, read-only egress-карточка |
| `/ui/models` | алиасы, fallback-цепочки, доступные модели |
| `/ui/auth` | auth-статус, GigaChat credentials, экспорт auth-файлов |
| `/ui/logs` | ring buffer логов с фильтрами и polling |
| `/ui/playground` | многоходовой тестовый чат через SSE |
| `/ui/opencode` | генератор `opencode.jsonc` (без ключа) |

Dashboard/providers/models/auth/opencode рендерятся сервером и работают без JS;
JS нужен для ошибок, лимитов, сброса, экспорта, polling логов, SSE-теста и
конфига. Шаблоны получают `admin_key_required` для бейджа и кнопки выхода.

### Чувствительные действия

- «Сбросить breaker и счётчики» — для включённого провайдера с открытым breaker;
  очищает breaker, RPM и суточный счётчик, не меняя модели/auth/конфигурацию.
- «Экспортировать auth-файлы» — подтверждение перед `POST`, без значений токенов.

### Пауза шлюза

`POST /ui/api/gateway-pause` (`{"paused": true|false}`, strict boolean, CSRF) →
`{"paused": bool}`; флаг только в памяти процесса (worker'ы не разделяют).
Клиентские `/v1`, `/v1/*`, `/models`, `/chat/completions`, `/responses` получают
`503 gateway_paused` (`Retry-After: 30`, `Cache-Control: no-store`), стримы не
обрываются; `/ui`, `/health` (`paused: true`), `/admin/*`, `/docs` доступны,
`/readyz` и Playground — `503`. При запросе switch disabled с `aria-busy`, при
ошибке — возврат, inline-ошибка и toast.

### Sticky chat

Если включён `chat_reuse`, статус-строка показывает `entries / max_entries` и
активные lease'ы, иначе «выключен». Записи, ключи, ID, salt и путь не показываются.

### Egress-прокси

Над списком провайдеров — **read-only карточка «Egress-прокси»**: режим пула
(`off|egress|all`), счётчики endpoints, badge «активен»/«выключен»; источник
истины — `.env` и `config/providers.json`, форм нет. Endpoints: `safe_url` без
userinfo, схема, регион, health, latency, failures, cooldown, ошибка. Browser
egress отдаёт прокси cookies/localStorage/WAF; auth/verification вне пула;
SOCKS5 — только HTTP; без здоровых endpoints fail closed. Детали —
[egress-proxy.md](egress-proxy.md).

## Оформление и темы

Токены — `src/freeproxy/static/ui/app.css`; IBM Plex Sans/Mono self-hosted
(`src/freeproxy/static/ui/fonts/`, SIL OFL 1.1). Тема: `system` по умолчанию,
`system → dark → light`, `localStorage["fp-ui-theme"]`. Адаптив: 1000/1024/760 px;
`:focus-visible`, `prefers-reduced-motion`.

## Скриншоты

Снимки — с локальным stub-провайдером (без аккаунтов, `.env` и сети): desktop 1440×900, mobile 390×844 (`providers-mobile` — 390×1400).

### Обзор
![Обзор, desktop](images/ui/dashboard-desktop.png) ![Обзор, mobile](images/ui/dashboard-mobile.png) ![Обзор, тёмная тема](images/ui/dashboard-dark.png)
### Вход
![Вход, desktop](images/ui/login-desktop.png) ![Вход, mobile](images/ui/login-mobile.png)
### Провайдеры
![Провайдеры, desktop](images/ui/providers-desktop.png) ![Провайдеры, mobile](images/ui/providers-mobile.png)
### Модели
![Модели, desktop](images/ui/models-desktop.png) ![Модели, mobile](images/ui/models-mobile.png)
### Авторизация
![Авторизация, desktop](images/ui/auth-desktop.png) ![Авторизация, mobile](images/ui/auth-mobile.png)
### Логи
![Логи, desktop](images/ui/logs-desktop.png) ![Логи, mobile](images/ui/logs-mobile.png)
### Playground
![Playground, desktop](images/ui/playground-desktop.png) ![Playground, mobile](images/ui/playground-mobile.png)
### OpenCode
![OpenCode, desktop](images/ui/opencode-desktop.png) ![OpenCode, mobile](images/ui/opencode-mobile.png)

```bash
uv run playwright install chromium  # один раз
uv run python scripts/ui_screenshots.py
```

Скрипт поднимает приложение на loopback-порту и сохраняет 17 PNG в `docs/images/ui/`.

## Проверка стабильности вёрстки

```bash
uv run playwright install chromium  # один раз
uv run python scripts/check_ui_layout.py
```

Скрипт падает при сдвиге контролов/колонок или высоты строк статуса; проверяет тему, паузу, лимиты, фильтр провайдеров,
сброс breaker, экспорт auth и счётчик логов на 360, 600, 768, 1440 px (`--viewport 1440 --scheme light`), без `.env`.
Workflow `UI layout` (`.github/workflows/ui-layout.yml`), не в PR CI; перед релизом — `workflow_dispatch`; без браузера
— код 1.

## JSON API

JSON API отвечает JSON; исключение — `POST /ui/api/test-chat` (SSE). Ошибки: `{"error": {"message": "Текст для оператора", "code": "machine_code"}}`.

`POST`/`PUT`/`PATCH` на `/ui/api/*` и `/admin/*` — body-limit `min(FP_CONTROL_MAX_BODY_BYTES, FP_MAX_BODY_BYTES)`
(512 КБ): `413 payload_too_large`, таймаут — `408 request_timeout`; `/v1/*` — `FP_MAX_BODY_BYTES`/`read_limited_body`.
`/ui/api/test-chat` — 4 MiB (не больше `FP_MAX_BODY_BYTES`), чтобы 256 000 CJK/эмодзи (до ~1 МБ UTF-8) вернули
`422 messages_too_long`, а не `413`; больше 4 MiB — `413`. 413/408 `/ui/api` — CSP и `no-store`, `/admin` — без UI CSP.
`FP_CORS_ORIGINS` — только клиентский API; `/admin`, `/admin/*`, `/ui`, `/ui/*` CORS не получают
(включая `OPTIONS` и ранние 413/408). Early 413/408 — `Connection: close` для HTTP/1.x; HTTP/2 терминируется на proxy.

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/ui/api/session` | `authenticated`, `admin_key_required`, `csrf_token`, `expires_at`; нужна сессия, pre-auth создаёт страница входа |
| `GET` | `/ui/api/overview` | service/version/environment/uptime, alias, limits, `gateway_paused`, сводка провайдеров/auth/verification, metrics |
| `GET` | `/ui/api/providers` | санитизированный список провайдеров и сводка egress |
| `POST` | `/ui/api/providers/{id}/reset` | сброс breaker/RPM/суточной квоты |
| `GET` | `/ui/api/models` | alias'ы, `available_models()`, `default_alias`, `strict_models` |
| `GET` | `/ui/api/auth` | статус auth store, профили, GigaChat, безопасный путь store |
| `POST` | `/ui/api/auth/export` | экспорт auth-файлов; возвращает только basename |
| `GET` | `/ui/api/logs` | `after` (строго больше `seq`), `limit` (1..200), `level`, `provider` |
| `POST` | `/ui/api/rate-limit` | `{"profile": "safe|balanced|max"}`; `202` при pending concurrency |
| `POST` | `/ui/api/gateway-pause` | `{"paused": true\|false}`; ответ `{"paused": bool}`; пауза клиентов, не процесса |
| `POST` | `/ui/api/test-chat` | SSE-тест многоходового чата |
| `GET` | `/ui/api/opencode-config` | готовый `opencode.jsonc` |

`providers` не отдают `health.detail`, `breaker.last_error`, ключи и cookies; `base_url` проходит `safe_url`. Auth API
скрывает абсолютный путь store (относительный под CWD, `~/...` под home, иначе basename). GigaChat — только
`SET|INCOMPLETE|MISSING` и CA bundle; Yandex — `has_api_key`/`has_folder_id`, `profile_present: false`, `source`
(`env`/`config`/`store`), без значений. `/ui/api/models` показывает все enabled-модели, включая `yandex/...`; `/readyz`
список не фильтрует.

`/ui/api/providers` содержит `egress`: `enabled`, `mode`, `endpoints_count`, `healthy_count`, `cooldown_count`,
`unchecked_count`, `regions`, `endpoints`
(`index`, `safe_url`, `scheme`, `region`, `healthy`, `latency_ms`, `failures`, `cooldown_remaining`, `last_error`);
`safe_url` без userinfo, `last_error` санитизирован пулом; `egress_auth: "direct"` ([egress-proxy.md](egress-proxy.md)).

## SSE-тест чата (Playground)

Playground шлёт историю и стабильный `conversation_id`:

```json
{
  "model": "deepseek/deepseek-chat",
  "messages": [
    {"role": "user", "content": "Привет"},
    {"role": "assistant", "content": "Здравствуйте!"},
    {"role": "user", "content": "Продолжи"}
  ],
  "conversation_id": "ui-8f14e45f-ceea-4a7b-9a2d-1b2c3d4e5f60",
  "max_tokens": 256
}
```

- `model` — alias или ID из `GET /v1/models`, иначе `400 invalid_model`.
- `messages` — 1..100, последнее `user`; `user`/`system` не пустые, `assistant` может быть пустым; сообщение до 32 000 символов, история до 256 000; `role` — `system`/`user`/`assistant`; `prompt` — устаревший one-shot.
- `conversation_id` — 1–128 символов `[A-Za-z0-9._:-]`, во внутренний `/v1/chat/completions` идёт как `X-FreeProxy-Session` (sticky-chat).
- `max_tokens` — 1..`min(FP_MAX_OUTPUT_TOKENS, 1024)`, по умолчанию `min(256, лимит)`; превышение — `422 invalid_max_tokens` (без clamp).

Лимиты 256 000/100 — транспортные, не окно контекста; native-провайдеры могут компактить prompt (~80 000 символов).
Сервер вызывает `/v1/chat/completions` с `stream: true` первым ключом `FP_API_KEYS`
(без ключей при `FP_ALLOW_ANONYMOUS` — без заголовка); admin key клиентским ключом не служит, все операторы делят
`client_id` и лимиты ключа.

Нормализованный SSE:

```text
event: meta
data: {"provider":"deepseek","model":"deepseek-chat","request_id":"...","max_tokens":256,"chat_reused":true}

event: delta
data: {"content":"..."}

event: reasoning
data: {"content":"..."}

event: usage
data: {"prompt_tokens":1,"completion_tokens":2,"total_tokens":3}

event: done
data: {"finish_reason":"stop"}

event: error
data: {"message":"Безопасный текст","code":"rate_limit_exceeded"}
```

`meta.chat_reused`: `true`/`false`/`null` (продолжен/новый/нет статуса). Sticky — только у провайдеров с `chat_reuse`;
для DeepSeek — `deepseek/deepseek-chat`, не `auto`. История и настройки — в `sessionStorage` (`freeproxy.playground.*`),
очищаются при login/logout/истечении сессии; это не tenant-граница. «Новый диалог» очищает transcript и даёт
`ui-<uuid>`; при ошибке/отмене assistant-реплика удаляется, последняя user возвращается в ввод.

Ровно одно терминальное событие: `done` или `error`. Ошибка upstream → `error` безопасным текстом; пустой поток —
`upstream_stream_empty`, без `[DONE]`/`finish_reason` — `upstream_stream_incomplete`, таймаут — `upstream_timeout`, сеть
— `upstream_unavailable`. Таймаут после полного ответа не меняет `done`. Таймауты: connect 5 с, read 120 с, cap 180 с;
cleanup — 10 с. Заголовки: `text/event-stream`, `Cache-Control: no-store`, `X-Accel-Buffering: no`; запрос не
логируется.

## Логи

`LogBuffer` в памяти: `deque(maxlen=500)`, монотонный `seq`; запись — `ts`, `level`, `logger`, redacted `message`,
`seq`, allowlisted extras
(`request_id`, `provider`, `status_code`, `route`, `duration_ms`, `event`, `verification_id`, `reason`, `action`, `status`, `actor`, `attempt`, `rate_limit_profile` и др.)
и `exception_type` **без traceback**; тела, промпты и `exc_info` не сохраняются.

Stdout-форматтеры `JsonFormatter`/`TextFormatter` также редактируют `message`, extras и traceback (`exception` в JSON) через
`redact_text`; `TextFormatter` — ещё и `stack_info` и сохраняет control-escaping extras. Структурированные
`request_id`/`verification_id` сохраняются как ID; `LogBuffer` по-прежнему хранит только `exception_type` без traceback.

`redact_text` вырезает `Authorization`/`Cookie`, `Bearer ...`, токены, секреты, пароли, `sk-...` и длинные токены; абсолютные пути → `[path]` (`/tmpfoo`, `/homepage` не пути), API-пути и URL не затрагиваются.

Self-poll `GET /ui/api/logs` не пишется в ring buffer (polling раз в 2 с), но остаётся в stdout. Access log `/v1/chat/completions`: метод, путь, статус, длительность, `request_id`, `client`, `provider`, `model`, `route`, `rate_limit_profile`, `provider_rate_limit_profile` — без prompt/ответа/тела.

## OpenCode-конфиг

`GET /ui/api/opencode-config` возвращает `opencode.jsonc` с комментарием, что ключ не включён:
`model: "freeproxy/<default_alias>"` (обычно `freeproxy/auto`), `env: ["FREEPROXY_API_KEY"]`, `settings.baseURL` из
`FP_HOST/FP_PORT` (`0.0.0.0`/`::` → `127.0.0.1`), `compatibility.maxTokensField = "max_tokens"`, `streamUsage: false`,
`models` по текущим alias'ам.

В анонимном режиме — комментарий про `FREEPROXY_API_KEY=local` (ключ не вставляется) и `anonymous_mode: true` при пустом `FP_API_KEYS` и `FP_ALLOW_ANONYMOUS=true`. `.env` не читается.

## Если что-то не работает

| Что видите | Что проверить |
|---|---|
| `403` на `/ui` или `/admin/*` | `FP_ADMIN_API_KEY` пуст при выключенном `FP_LOCAL_UI`; либо loopback-режим и proxy-заголовок, не-loopback `Host` или чужой `Origin`. См. «Доступ». |
| `401` на форме входа | Неверный admin key; сообщение общее, значение не повторяется. |
| `429` при входе | 5 неверных ключей за 60 с на peer IP; тот же throttle у `/admin/*` (scope `admin`). |
| `403` у открытой формы входа | Pre-auth сессию вытеснил flood (256+ `GET /ui`): обновите страницу. |
| `503 ui_capacity` | Все 256 слотов заняты authenticated-сессиями; перезапуск сбрасывает сессии. |
| `413 payload_too_large` / `408 request_timeout` | Форма login/logout > 64 КБ или JSON API > `min(FP_CONTROL_MAX_BODY_BYTES, FP_MAX_BODY_BYTES)` (512 КБ; `/ui/api/test-chat` — 4 MiB), либо истёк `FP_BODY_READ_TIMEOUT_SECONDS`. |
| Playground: `400 invalid_model`, `422 messages_too_long`, `422 invalid_max_tokens` | Проверьте модель в `GET /v1/models` и правила `messages`/`max_tokens`. |
| Playground: `error` в SSE | Ошибка upstream безопасным текстом; пустой/неполный поток — `upstream_stream_empty`/`upstream_stream_incomplete`, таймаут — `upstream_timeout`, сеть — `upstream_unavailable`. |
| Playground отвечает `503 gateway_paused` | Шлюз на паузе; снимите её в статус-строке dashboard. |
| Логи не обновляются | Polling раз в 2 с; `GET /ui/api/logs` в ring buffer не пишется, максимум 500 записей. |
| Скрипт вёрстки упал без браузера | `uv run playwright install chromium`; без браузера скрипт выходит с кодом 1. |

## Ограничения

- Сессии/ring buffer — в памяти одного процесса, теряются при рестарте; multi-worker не поддерживается. UI не делает clear-all авторизации.
- Логин в провайдеры — CLI `freeproxy-auth login ...`; капча/WAF не автоматизируются, UI не открывает браузерные профили.
- Для публичного доступа — TLS reverse proxy, admin key и rate limit на прокси (throttle считает peer IP). Admin key при не-loopback `FP_HOST` даёт startup warning про HTTP.
- Скриншоты — `docs/images/ui/`, генератор — `scripts/ui_screenshots.py`.

## Известные ограничения / follow-up

- `app.css`/`app.js` не хэшированы (`Cache-Control: no-store`), возможен stale JS; хэширование и долгий cache — follow-up.
- Redaction выполняется write-time и для ring buffer, и для stdout; read-time redaction — возможная оптимизация. `FP_UI_ENABLED`/`FP_UI_ALLOW_INSECURE` и kill switch не добавлены (только startup warning).
