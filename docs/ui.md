# Локальный веб-интерфейс (`/ui`)

`/ui` — HTML-панель FreeProxyAPI над `/v1` и `/admin` (статус, провайдеры, логи,
Playground): своя сессия, CSRF, CSP, локальные ассеты и IBM Plex без CDN.

## Запуск

```bash
uv run freeproxy
# UI:      http://127.0.0.1:8080/ui
# Swagger: http://127.0.0.1:8080/docs
```

Admin key — `FP_ADMIN_API_KEY` из `.env`. Keyless-режим на этой машине:
`uv run freeproxy-up --local-ui` очищает `FP_ADMIN_API_KEY` в `.env` (бэкап),
пишет `FP_LOCAL_UI=1`; перезапустите gateway. UI включён всегда, отдельного
флага нет, в OpenAPI не попадает.

## Доступ

Правила те же, что у `/admin/*`. Режимов три:

1. **`FP_ADMIN_API_KEY` задан.** Форма входа на `GET /ui`; ключ через
   `secrets.compare_digest`, session ID ротируется, cookie `fp_ui_session`
   заново. Неверный ключ — `401` без эха значения; throttle 5 ошибок за 60 с на
   peer IP. При `FP_TRUST_PROXY_HEADERS=true`, ключе и peer из
   `FP_TRUSTED_PROXIES` throttle берёт правый непустой `X-Forwarded-For`
   (`X-Real-IP` — только без XFF; невалидный XFF → прямой peer). `/admin/*`:
   5 неверных `X-Admin-Key` → `429`, scope `admin`; успешный ключ сбрасывает
   счётчик.
2. **`FP_ADMIN_API_KEY` пуст и `FP_LOCAL_UI=1`.** Только loopback (`127.0.0.1`,
   `::1`, `localhost`). Proxy-заголовки (`Forwarded`, `X-Forwarded-For`,
   `X-Real-IP`, `CF-Connecting-IP`, `True-Client-IP`, `X-Client-IP`) и
   не-loopback `Host` → `403`; `X-Forwarded-Proto` игнорируется. Safe-методы:
   переданный `Origin` должен совпадать с `scheme://Host[:port]` (чужой и
   `Origin: null` — `403`); `POST login/logout` — прежняя CSRF/`Origin`-политика.
3. **`FP_ADMIN_API_KEY` пуст и `FP_LOCAL_UI` выключен.** `403` даже с loopback.

`--local-ui` отказывается работать, если `FP_ADMIN_API_KEY` задан в окружении
процесса; без `--force` — если `FP_HOST` в `.env`/окружении или хост
`--base-url` не loopback либо при `FP_TRUST_PROXY_HEADERS=true`;
`FP_LOCAL_UI=false/0/no/off` в окружении — тоже отказ. Reverse proxy может
подставить loopback `Host`: на общем/проксируемом хосте admin key обязателен.

Сессия нужна для `/ui/*` и `/ui/api/*`, кроме `/ui/static/*`: CSS/JS идут без
сессии, но в loopback-режиме подчиняются проверке `Host`, proxy-заголовков и
`Origin` для safe-методов; при admin key ассеты доступны до входа.

## Сессии, CSRF и cookie

- Сессии in-memory: TTL 8 ч, idle 30 мин, максимум 256; вытесняются только
  pre-auth, иначе `503 ui_capacity`. Multi-worker не поддерживается.
- Cookie `fp_ui_session`: `HttpOnly`, `SameSite=Lax`, `Path=/ui`,
  `Max-Age=28800`, `Secure` при HTTPS. `X-Forwarded-Proto: https` в admin-key
  режиме — только при `FP_TRUST_PROXY_HEADERS=true` и peer из
  `FP_TRUSTED_PROXIES` (правый непустой хоп `http|https`; loopback входит в
  `127.0.0.0/8,::1/128`), флаг — только для доверенного очищающего proxy.
- CSRF-токен на сервере (`<meta name="csrf-token">` + hidden input):
  `X-CSRF-Token` или `csrf_token`, constant-time. `Origin` и `Sec-Fetch-Site`:
  только same-origin/`none`, чужой `Origin`/`cross-site`/`same-site` — `403`;
  `Origin: null` = нет origin, но CSRF обязателен. `POST /ui/logout` требует
  CSRF и удаляет сессию и cookie.
- Форма login/logout: 64 КБ и `FP_BODY_READ_TIMEOUT_SECONDS`; превышение —
  `413 payload_too_large`, таймаут — `408 request_timeout`.
- Audit `freeproxy.audit`: `ui.login`, `ui.logout`, `ui.rate_limit`,
  `ui.provider_reset`, `ui.auth_export`, `ui.gateway_pause` — только `event`,
  `status`, `state`, `actor="ui"`, profile/provider, `request_id`, без секретов,
  prompt и IP; `provider=invalid` для плохого ID, управляющие символы
  экранируются; CSRF-токен и session ID в логи не пишутся.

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

Dashboard/providers/models/auth/opencode рендерятся сервером и полезны без JS;
login/logout — нативные формы. JS нужен для ошибок, профиля лимитов, сброса,
экспорта, polling логов, SSE-теста и копирования/скачивания конфига. Шаблоны
получают `admin_key_required` (из `FP_ADMIN_API_KEY`) для бейджа и кнопки выхода.

### Чувствительные действия

- «Сбросить breaker и счётчики» — для включённого провайдера с открытым breaker;
  очищает breaker, RPM и суточный счётчик, не меняя модели/auth/конфигурацию.
  «Экспортировать auth-файлы» — подтверждение перед `POST`, без значений токенов.

### Пауза шлюза

Переключатель в статус-строке — пауза клиентского API, не процесса.
`POST /ui/api/gateway-pause` (`{"paused": true|false}`, strict boolean, CSRF) →
`{"paused": bool}`; флаг только в памяти процесса (worker'ы не разделяют).
Клиентские `/v1`, `/v1/*`, `/models`, `/chat/completions`, `/responses` получают
`503 gateway_paused` (`Retry-After: 30`, `Cache-Control: no-store`), текущие
стримы не обрываются; `/ui`, `/health` (`paused: true`), `/admin/*`, `/docs`
доступны, `/readyz` и Playground — `503`. Статус «Шлюз работает»/«Шлюз на паузе»,
предупреждения dashboard — списком в строке; во время запроса switch disabled с
`aria-busy`, при ошибке — возврат, inline-ошибка и toast.

### Sticky chat

Если у native-провайдера включён `chat_reuse`, статус-строка показывает
`entries / max_entries` и активные lease'ы, иначе «выключен». Список записей,
conversation key, upstream chat ID, salt и путь хранилища не показываются.

### Egress-прокси

Над списком провайдеров — **read-only карточка «Egress-прокси»**:

- режим пула (`off|egress|all`), счётчики endpoints, badge
  «активен»/«выключен»; при выключенном пуле — запросы напрямую, настройка в
  `FP_PROXY_MODE` и `egress_proxy`/`egress_browser` в `config/providers.json`;
- endpoints: `safe_url` без userinfo, схема, регион, health, latency, failures,
  cooldown, санитизированная ошибка (`title` — полный текст); opted-in:
  Qwen/Arena — HTTP `control/catalog` + Browser `через пул`/`direct`, остальные —
  HTTP `через пул`; регион, allowlist, `Auth = direct`, хосты в `title`;
- предупреждения: browser egress (cookies/localStorage/WAF через прокси),
  auth/verification вне пула (`--no-proxy-server`; `login --cdp-url` — внешний
  Chrome; login IP может отличаться от chat), SOCKS5 только для HTTP, fail
  closed без здоровых endpoints; карточка ничего не меняет. Форм нет: источник
  истины — `.env` и `config/providers.json`.

## Оформление и темы

Токены — `src/freeproxy/static/ui/app.css`; IBM Plex Sans/Mono self-hosted в
`src/freeproxy/static/ui/fonts/` (SIL OFL 1.1), CSP `font-src 'self'`. Тема:
`system` по умолчанию, переключатель `system → dark → light`,
`localStorage["fp-ui-theme"]`, `theme-init.js` до CSS. Адаптив: 1000/1024/760 px;
`:focus-visible`, `prefers-reduced-motion`.

## Скриншоты

Снимки — с локальным stub-провайдером (без аккаунтов, `.env` и сети): desktop
1440×900, mobile 390×844 (`providers-mobile` — 390×1400).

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

Скрипт падает при сдвиге контролов/колонок или изменении высоты строк статуса;
проверяет тему, паузу шлюза, профиль лимитов, фильтр провайдеров, сброс breaker,
экспорт auth-файлов и счётчик логов на 360, 600, 768, 1440 px (`--viewport 1440
--scheme light`), без `.env`/реальных auth-файлов. Запуск вручную и по
расписанию в workflow `UI layout` (`.github/workflows/ui-layout.yml`), не в PR
CI; перед релизом — `workflow_dispatch`; без браузера — код 1 и команда установки.

## JSON API

JSON API отвечает JSON; исключение — `POST /ui/api/test-chat` (SSE). Ошибки:

```json
{"error": {"message": "Текст для оператора", "code": "machine_code"}}
```

`POST`/`PUT`/`PATCH` на `/ui/api/*` и `/admin/*` — ASGI body-limit
`min(FP_CONTROL_MAX_BODY_BYTES, FP_MAX_BODY_BYTES)` (512 КБ): превышение —
`413 payload_too_large`, таймаут чтения — `408 request_timeout`; `/v1/*`
использует `FP_MAX_BODY_BYTES`/`read_limited_body`. `/ui/api/test-chat` — лимит
4 MiB (ограничен `FP_MAX_BODY_BYTES`), чтобы 256 000 CJK/эмодзи-символов (до
~1 МБ UTF-8) вернули `422 messages_too_long`, а не `413`; больше 4 MiB — `413`.
413/408 для `/ui/api` получают CSP и `no-store`, для `/admin` — без UI CSP.
`FP_CORS_ORIGINS` — только к клиентскому API: `/admin`, `/admin/*`, `/ui`,
`/ui/*` CORS не получают (включая `OPTIONS` и ранние 413/408). Early 413/408
отдают `Connection: close` для HTTP/1.x; HTTP/2 терминируется на proxy.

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

`providers` не отдают `health.detail`, `breaker.last_error`, ключи и cookies;
`base_url` проходит `safe_url`. Auth API скрывает абсолютный путь store
(относительный под CWD, `~/...` под home, иначе basename). GigaChat — только
`SET|INCOMPLETE|MISSING` и CA bundle; Yandex — `has_api_key`/`has_folder_id`,
`profile_present: false`, `source` (`env`/`config`/`store`), без значений.
`/ui/api/models` показывает все enabled-модели, включая `yandex/...`; `/readyz`
список не фильтрует.

`/ui/api/providers` содержит `egress`: `enabled`, `mode`, `endpoints_count`,
`healthy_count`, `cooldown_count`, `unchecked_count`, `regions` (`safe_url ->
region`), `endpoints` (`index`, `safe_url`, `scheme`, `region`, `healthy`,
`latency_ms`, `failures`, `cooldown_remaining`, `last_error`); `safe_url` без
userinfo, `last_error` санитизирован пулом. У провайдеров
`egress_auth: "direct"` (auth/verification вне пула; CLI — `--no-proxy-server`,
`login --cdp-url` — внешний Chrome).

## SSE-тест чата (Playground)

Playground шлёт полную историю и стабильный `conversation_id`:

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

- `model` — alias или ID из `GET /v1/models`, иначе `400 invalid_model`;
- `messages` — 1..100, последнее `user`; `user`/`system` не пустые, `assistant`
  может быть пустым; одно сообщение до 32 000 символов, история до 256 000;
- `role` — `system`/`user`/`assistant` (UI шлёт только `user`/`assistant`);
  `prompt` — устаревший one-shot fallback: ровно одно из `prompt`/`messages`;
- `conversation_id` — 1–128 символов `[A-Za-z0-9._:-]`; передаётся во
  внутренний `/v1/chat/completions` как `X-FreeProxy-Session`, gateway выводит
  sticky-chat ключ и не шлёт заголовок upstream;
- `max_tokens` — 1..`min(FP_MAX_OUTPUT_TOKENS, 1024)`, по умолчанию
  `min(256, лимит)`; превышение — `422 invalid_max_tokens` (без clamp).

Лимиты 256 000/100 — транспортные, не окно контекста модели. Native-провайдеры
могут компактить prompt (ориентир ~80 000 символов). Сервер вызывает
`POST /v1/chat/completions` с `stream: true` через `StreamingASGITransport` с
первым ключом `FP_API_KEYS` (при `FP_ALLOW_ANONYMOUS` без ключей — без
заголовка). Admin key клиентским ключом не служит и в браузер не попадает; все
операторы делят `client_id` (sha256 первого ключа) и лимиты ключа (для
изоляции — отдельный инстанс).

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

`meta.chat_reused`: `true` — продолжен upstream-чат, `false` — новый, `null` —
нет статуса (UI: «продолжение»/«новый чат»/«sticky: —»). Sticky — только у
провайдеров с `chat_reuse`; для DeepSeek выбирайте `deepseek/deepseek-chat`, а
не `auto`. История и настройки — в `sessionStorage` (`freeproxy.playground.*`),
очищаются при login/logout/истечении сессии; это не tenant-граница. «Новый
диалог» (и смена модели при истории) очищает transcript и даёт `ui-<uuid>`; при
ошибке/отмене assistant-реплика удаляется, последняя user возвращается в ввод.

Ровно одно терминальное событие: `done` или `error`. `done` — после EOF
inner-gateway и cleanup (sticky commit, `chat_session/delete`, `aclose()`),
поэтому после upstream `[DONE]` стрим может ждать конца cleanup. Ошибка
upstream → `error` безопасным текстом; пустой поток — `upstream_stream_empty`,
без `[DONE]`/`finish_reason` — `upstream_stream_incomplete`, таймаут —
`upstream_timeout`, сеть — `upstream_unavailable`. In-stream error не закрывает
поток сразу: сервер дочитывает inner-ответ до EOF. Таймаут после полного ответа
не меняет `done` (`status="completed"`). Таймауты: connect 5 с, read 120 с, cap
180 с; cleanup — 10 с. Заголовки: `text/event-stream`, `Cache-Control: no-store`,
`X-Accel-Buffering: no`. `UITestChatResponse` в `finally` вызывает
`UITestChatStream.aclose()`: response и inner `httpx.AsyncClient` закрываются
при завершении и обрыве клиента. Запрос не логируется (ни prompt, ни ответ).

## Логи

`configure_logging` создаёт `LogBuffer`: `deque(maxlen=500)`, монотонный `seq`,
`threading.Lock`, root handler. Запись: `ts`, `level`, `logger`, redacted
`message`, `seq`, allowlisted extras (`request_id`, `provider`, `status_code`,
`route`, `duration_ms`, `event`, `verification_id`, `reason`, `action`, `status`,
`actor`, `attempt`, `rate_limit_profile` и др.) и `exception_type` **без
traceback**; тела, промпты и `exc_info` не сохраняются.

`redact_text` редактирует `Authorization`/`Cookie`, `Bearer ...`, `token=`,
`cookie=`, `api_key=`, `client_key=`, `access_token`/`refresh_token`/`id_token`,
JSON `{"token":"..."}`, `secret=`, `password=`, `sk-...`, длинные токены;
абсолютные пути → `[path]` (`/tmpfoo`, `/homepage` не пути), API-пути и URL не
затрагиваются, `request_id`/`verification_id` сохраняются. `LogBuffer.page`
возвращает entries, `next_after` и `size` из одного snapshot.

Self-poll `GET /ui/api/logs` не пишется в ring buffer (polling раз в 2 с), но
остаётся в stdout. Access log `/v1/chat/completions`: метод, путь, статус,
длительность, `request_id`, `client`, `provider`, `model`, `route`,
`rate_limit_profile`, `provider_rate_limit_profile` — без prompt/ответа/тела.

## OpenCode-конфиг

`GET /ui/api/opencode-config` возвращает `opencode.jsonc` с комментарием, что
ключ не включён:

- `model: "freeproxy/<default_alias>"` (обычно `freeproxy/auto`);
- `env: ["FREEPROXY_API_KEY"]`;
- `settings.baseURL` из `FP_HOST/FP_PORT`; `0.0.0.0`/`::` → `127.0.0.1`;
- `compatibility.maxTokensField = "max_tokens"`, `streamUsage: false`;
- `models` по текущим alias'ам.

В анонимном режиме — комментарий про `FREEPROXY_API_KEY=local` (ключ не
вставляется) и `anonymous_mode: true` при пустом `FP_API_KEYS` и
`FP_ALLOW_ANONYMOUS=true`. `.env` не читается.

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

- Сессии/ring buffer — в памяти одного процесса, теряются при рестарте;
  multi-worker не поддерживается. UI не делает clear-all авторизации.
- Логин в провайдеры — CLI `freeproxy-auth login ...`; капча/WAF не
  автоматизируются, UI не открывает браузерные профили.
- Для публичного доступа — TLS reverse proxy, admin key и rate limit на прокси
  (throttle считает peer IP; доверие forwarding — см. «Доступ»). Admin key при
  не-loopback `FP_HOST` даёт startup warning про HTTP.
- Скриншоты — `docs/images/ui/`, генератор — `scripts/ui_screenshots.py`.

## Известные ограничения / follow-up

- `app.css`/`app.js` не хэшированы (`Cache-Control: no-store`), возможен stale
  JS; хэширование и долгий cache — follow-up.
- Redaction только write-time; `FP_UI_ENABLED`/`FP_UI_ALLOW_INSECURE` и kill
  switch не добавлены (только startup warning); stdout-форматтеры не редактируют
  секреты.
