# Локальный веб-интерфейс (`/ui`)

`/ui` — HTML-панель над `/v1` и `/admin` (статус/провайдеры/логи/«Чат», бывший Playground):
своя сессия/CSRF/CSP/локальные ассеты/IBM Plex без CDN. См. [api.md](api.md),
[egress-proxy.md](egress-proxy.md), [SECURITY.md](../SECURITY.md).

## Запуск

```bash
uv run freeproxy-up
# свежий/пустой loopback .env: пишет FP_LOCAL_UI=1 (keyless), поднимает шлюз
# и открывает http://127.0.0.1:8080/ui в браузере; существующий реальный
# FP_ADMIN_API_KEY сохраняется; если браузер не открылся — откройте URL вручную

uv run freeproxy-up --keyless-ui
# явно очищает FP_ADMIN_API_KEY с бэкапом и включает keyless loopback UI

uv run freeproxy
# ручной запуск с уже настроенным .env; UI: http://127.0.0.1:8080/ui,
# Swagger: http://127.0.0.1:8080/docs
```

`uv run freeproxy-up` на свежем `.env`/пустом `FP_ADMIN_API_KEY` на безопасном loopback по умолчанию готовит keyless UI: очищает
сгенерированный/пустой admin key (с бэкапом для существующего файла), пишет `FP_LOCAL_UI=1` и после успешного запуска автоматически
открывает `http://127.0.0.1:8080/ui` в браузере; если браузер не открылся — откройте URL вручную. Существующий реальный
`FP_ADMIN_API_KEY` **сохраняется** (UI остаётся защищён, бэкап не создаётся) до явного `uv run freeproxy-up --keyless-ui`, который очищает
ключ с бэкапом и пишет `FP_LOCAL_UI=1`; `--force-env` с существующим реальным admin key ротирует его и сохраняет admin-защиту (keyless не
включает). Admin-key UI: оставьте/задайте `FP_ADMIN_API_KEY` и `FP_LOCAL_UI=false`, можно запускать
`uv run freeproxy` напрямую. UI всегда включён, вне OpenAPI.

## Доступ

Как `/admin/*` ([api.md](api.md#авторизация)); режимы:

1. `FP_ADMIN_API_KEY` задан: `GET /ui`; неверный ключ — `401` без эха; throttle
   5 ошибок/60с на peer IP (`/admin/*`: 5 неверных `X-Admin-Key` → `429`, scope
   `admin`).
2. `FP_ADMIN_API_KEY` пуст, `FP_LOCAL_UI=1`: loopback (`127.0.0.1,::1,localhost`);
   proxy-заголовки/не-loopback `Host` → `403`; `X-Forwarded-Proto` игнорируется;
   `Origin` на safe-методах = `scheme://Host[:port]` (чужой/`null` → `403`);
   `POST login/logout` — CSRF/`Origin`.
3. `FP_ADMIN_API_KEY` пуст, `FP_LOCAL_UI` выключен: `403` даже с loopback.

По умолчанию keyless включается только для свежего `.env`/пустого `FP_ADMIN_API_KEY` на безопасном loopback; существующий реальный
`FP_ADMIN_API_KEY` сохраняется (с `--force-env` ротируется, admin-защита сохраняется), а на небезопасном хосте/при
`FP_TRUST_PROXY_HEADERS=true` keyless не включается (WARNING, настройки
сохраняются). `--keyless-ui` (см. «Запуск») отказывается при непустом `FP_ADMIN_API_KEY` в окружении процесса или там явно заданном ложном
`FP_LOCAL_UI` (`false`/`0`/`no`/`off`); без `--force` — при не-loopback `FP_HOST` (в `.env` или процессе) либо хосте из `--base-url`,
либо при `FP_TRUST_PROXY_HEADERS=true`. `--force` обходит только unsafe host/trust-proxy проверку с предупреждением, не отказы из-за
process environment. Один и тот же хост reverse proxy не определяется и может подставить loopback `Host`: на общем/проксируемом хосте
admin key обязателен (`FP_ADMIN_API_KEY` + `FP_LOCAL_UI=false`, ручной `uv run freeproxy`); доверие proxy —
`FP_TRUST_PROXY_HEADERS`/`FP_TRUSTED_PROXIES` ([configuration.md](configuration.md)).

Сессия — `/ui/*`, `/ui/api/*`, кроме `/ui/static/*` (ассеты без сессии;
loopback-режим — `Host`/proxy-заголовки/`Origin`).

## Сессии, CSRF и cookie

- In-memory: TTL 8ч/idle 30мин/max 256; pre-auth вытесняются (flood 256+
  `GET /ui`), иначе `503 ui_capacity`; multi-worker нет.
- Cookie `fp_ui_session`: `HttpOnly,SameSite=Lax,Path=/ui,Max-Age=28800`, `Secure`
  при HTTPS (`X-Forwarded-Proto` — только доверенный proxy).
- CSRF: `<meta name="csrf-token">`/hidden input, `X-CSRF-Token`/`csrf_token`,
  constant-time; `Origin`/`Sec-Fetch-Site` — same-origin/`none`, иначе `403`
  (`Origin: null` требует CSRF); `POST /ui/logout` — CSRF + удаление сессии/cookie.
- Форма login/logout: 64КБ, `FP_BODY_READ_TIMEOUT_SECONDS`; >64КБ —
  `413 payload_too_large`, таймаут — `408 request_timeout`.
- Audit `freeproxy.audit`:
  `ui.login,ui.logout,ui.rate_limit,ui.provider_reset,ui.auth_export,ui.gateway_pause`;
  без секретов/prompt/IP; CSRF/session ID не логируются.

## Заголовки безопасности

Для каждого `/ui`-ответа (вкл. `/ui/static/*`):

```text
Content-Security-Policy:default-src 'none';script-src 'self';style-src 'self';img-src 'self' data:;font-src 'self';connect-src 'self';form-action 'self';base-uri 'none';frame-ancestors 'none'
X-Content-Type-Options:nosniff
Referrer-Policy:no-referrer
X-Frame-Options:DENY
Permissions-Policy:camera=(), microphone=(), geolocation=()
Cross-Origin-Opener-Policy:same-origin
Cross-Origin-Resource-Policy:same-origin
Cache-Control:no-store
```

Middleware — ASGI, SSE не буферизуется. CSP нет на `/docs`, `/redoc`,
`/openapi.json`, `/v1/*`, `/admin/*`. 500-е `/ui` — заголовки явно,
error-страницы с сессией — CSRF-токен. Jinja autoescape без `|safe`; JS —
`textContent`/`createElement`, без `innerHTML`/`eval`/inline-обработчиков.

## Страницы

| Путь | Назначение |
|---|---|
| `/ui` | статус/пауза/сводка/предупреждения/лимиты |
| `/ui/login` | admin key (loopback → `/ui`) |
| `/ui/logout` | `POST` + CSRF, конец сессии |
| `/ui/providers` | health/breaker/RPM/квоты/concurrency/сброс/read-only egress |
| `/ui/models` | алиасы/fallback-цепочки/модели |
| `/ui/auth` | auth-статус/GigaChat credentials/экспорт auth-файлов |
| `/ui/logs` | ring buffer/фильтры/polling |
| `/ui/playground` | «Чат» (бывший Playground): многоходовой тест-чат через SSE |
| `/ui/opencode` | `opencode.jsonc` без ключа |

В верхнем меню первой идёт акцентная кнопка с иконкой **«Чат»** (маршрут `/ui/playground`, прежнее название «Playground»); остальные
разделы — обычные ссылки. URL, внутренние имена `playground` и ключи `freeproxy.playground.*` не менялись.

Dashboard/providers/models/auth/opencode — серверные, без JS; JS —
ошибки/лимиты/сброс/экспорт/polling логов/SSE-тест/конфиг. Шаблоны получают
`admin_key_required` для бейджа и выхода.

### Чувствительные действия

- «Сбросить breaker и счётчики» — включённый провайдер с открытым breaker;
  чистит breaker/RPM/суточный счётчик; модели/auth/конфигурацию не трогает.
- «Экспортировать auth-файлы» — подтверждение перед `POST`, без значений токенов.

### Пауза шлюза

`POST /ui/api/gateway-pause` (`{"paused": true|false}`, strict boolean, CSRF) →
`{"paused": bool}`; флаг в памяти процесса (worker'ы не разделяют). Клиентские
`/v1,/v1/*,/models,/chat/completions,/responses` — `503 gateway_paused`
(`Retry-After: 30`, `Cache-Control: no-store`), стримы не рвутся; `/ui`,
`/health` (`paused: true`), `/admin/*`, `/docs` доступны; `/readyz` и «Чат»
— `503`. Switch при запросе: disabled с `aria-busy`; ошибка →
возврат/inline-ошибка/toast.

### Sticky chat

При `chat_reuse` статус-строка — `entries / max_entries` и активные lease'ы, иначе
«выключен». Записи/ключи/ID/salt/путь не показываются.

### Egress-прокси

Над провайдерами — **read-only «Egress-прокси»**: режим пула (`off|egress|all`),
счётчики endpoints/badge «активен»/«выключен»; источник — `.env` и
`config/providers.json`, форм нет. Endpoints: `safe_url` без userinfo +
схема/регион/health/latency/failures/cooldown/ошибка. Browser egress проксирует
cookies/localStorage/WAF; auth/verification вне пула; SOCKS5 — только HTTP; без
здоровых endpoints fail closed. Детали — [egress-proxy.md](egress-proxy.md).

## Оформление и темы

Токены — `src/freeproxy/static/ui/app.css`; IBM Plex Sans/Mono self-hosted
(`src/freeproxy/static/ui/fonts/`, SIL OFL 1.1). Тема: `system` (дефолт),
`system → dark → light`, `localStorage["fp-ui-theme"]`. Адаптив:
1000/1024/760px; `:focus-visible`, `prefers-reduced-motion`.

## Скриншоты

Снимки — stub-провайдер (без аккаунтов/`.env`/сети): desktop
1440×900/mobile 390×844 (`providers-mobile` — 390×1400).

### Обзор
![desktop](images/ui/dashboard-desktop.png) ![mobile](images/ui/dashboard-mobile.png) ![dark](images/ui/dashboard-dark.png)
### Вход
![desktop](images/ui/login-desktop.png) ![mobile](images/ui/login-mobile.png)
### Провайдеры
![desktop](images/ui/providers-desktop.png) ![mobile](images/ui/providers-mobile.png)
### Модели
![desktop](images/ui/models-desktop.png) ![mobile](images/ui/models-mobile.png)
### Авторизация
![desktop](images/ui/auth-desktop.png) ![mobile](images/ui/auth-mobile.png)
### Логи
![desktop](images/ui/logs-desktop.png) ![mobile](images/ui/logs-mobile.png)
### Чат (Playground)
![Чат, desktop](images/ui/playground-desktop.png) ![Чат, mobile](images/ui/playground-mobile.png)
### OpenCode
![desktop](images/ui/opencode-desktop.png) ![mobile](images/ui/opencode-mobile.png)

```bash
uv run playwright install chromium  # один раз
uv run python scripts/ui_screenshots.py
```

17 PNG в `docs/images/ui/`; приложение — loopback-порт.

## Проверка стабильности вёрстки

```bash
uv run python scripts/check_ui_layout.py
```

Chromium — выше. Скрипт падает при сдвиге контролов/колонок/высоты строк
статуса; проверяет тему/паузу/лимиты/фильтр провайдеров/сброс
breaker/экспорт auth/счётчик логов на 360/600/768/1440px (`--viewport 1440
--scheme light`), без `.env`. Workflow `UI layout` (`.github/workflows/ui-layout.yml`)
— не в PR CI; перед релизом `workflow_dispatch`; без браузера — код 1.

## JSON API

JSON API — JSON, кроме `POST /ui/api/test-chat` (SSE). Ошибки:
`{"error":{"message":"Текст для оператора","code":"machine_code"}}`.

`POST`/`PUT`/`PATCH` `/ui/api/*`, `/admin/*`:
`min(FP_CONTROL_MAX_BODY_BYTES, FP_MAX_BODY_BYTES)` (512КБ) →
`413 payload_too_large`, таймаут `408 request_timeout`; `/v1/*` —
`FP_MAX_BODY_BYTES`/`read_limited_body`. `/ui/api/test-chat` — 4MiB
(≤ `FP_MAX_BODY_BYTES`): 256000 CJK/эмодзи (до ~1МБ UTF-8) →
`422 messages_too_long`, не `413`; >4MiB → `413`. 413/408 `/ui/api` — CSP и
`no-store`, `/admin` — без UI CSP. `FP_CORS_ORIGINS` — только клиентский API;
`/admin,/admin/*,/ui,/ui/*` CORS не получают (включая `OPTIONS`, ранние
413/408). Early 413/408 — `Connection: close` HTTP/1.x; HTTP/2 терминируется на
proxy.

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/ui/api/session` | `authenticated,admin_key_required,csrf_token,expires_at`; pre-auth — страница входа |
| `GET` | `/ui/api/overview` | service/version/environment/uptime/alias/limits/`gateway_paused`/сводка провайдеров/auth/verification/metrics |
| `GET` | `/ui/api/providers` | провайдеры (санитизированы)/сводка egress |
| `POST` | `/ui/api/providers/{id}/reset` | сброс breaker/RPM/суточной квоты |
| `GET` | `/ui/api/models` | alias'ы/`available_models()`/`default_alias`/`strict_models` |
| `GET` | `/ui/api/auth` | auth store/профили/GigaChat/безопасный путь store |
| `POST` | `/ui/api/auth/export` | экспорт auth-файлов; только basename |
| `GET` | `/ui/api/logs` | `after` (строго > `seq`)/`limit` (1..200)/`level`/`provider` |
| `POST` | `/ui/api/rate-limit` | `{"profile": "safe|balanced|max"}`; `202` при pending concurrency |
| `POST` | `/ui/api/gateway-pause` | `{"paused": true\|false}` → `{"paused": bool}`; пауза клиентов, не процесса |
| `POST` | `/ui/api/test-chat` | SSE-тест многоходового чата |
| `GET` | `/ui/api/opencode-config` | готовый `opencode.jsonc` |

`providers` скрывают `health.detail`, `breaker.last_error`, ключи, cookies;
`base_url` → `safe_url`. Auth API: абсолютный путь store скрыт (CWD —
относительный, home — `~/...`, иначе basename). GigaChat —
`SET|INCOMPLETE|MISSING`/CA bundle; Yandex — `has_api_key`/`has_folder_id`,
`profile_present: false`, `source` (`env`/`config`/`store`), без значений.
`/ui/api/models` — все enabled-модели, включая `yandex/...`; `/readyz` не
фильтрует.

`/ui/api/providers` → `egress`:
`enabled,mode,endpoints_count,healthy_count,cooldown_count,unchecked_count,regions`,
`endpoints` (`index,safe_url,scheme,region,healthy,latency_ms,failures,cooldown_remaining,last_error`);
`safe_url` без userinfo; `last_error` санитизирован пулом; `egress_auth: "direct"`
([egress-proxy.md](egress-proxy.md)).

## Чат (SSE-тест, бывший Playground)

Раздел «Чат» (маршрут `/ui/playground`) — многоходовой чат; он шлёт историю/стабильный `conversation_id`:

### Форматирование ответов

Ответы ассистента в чате рендерят базовый markdown: `**жирный**`, `__жирный__`, `*курсив*` и `_курсив_`, включая вложенные
комбинации и `***`. HTML-теги, inline-скрипты и ссылки не интерпретируются и не выполняются. Сообщения пользователя показываются как
plain text и не форматируются. Копирование ответа и сохранённая в `sessionStorage` история хранят исходный текст с разметкой, а не HTML.

```json
{"model":"deepseek/deepseek-chat","messages":[{"role":"user","content":"Привет"},{"role":"assistant","content":"Здравствуйте!"},{"role":"user","content":"Продолжи"}],"conversation_id":"ui-8f14e45f-ceea-4a7b-9a2d-1b2c3d4e5f60","max_tokens":256}
```

- `model` — alias/ID из `GET /v1/models`, иначе `400 invalid_model`.
- `messages` — 1..100, последнее `user`; `user`/`system` непустые, `assistant`
  может быть пустым; ≤32000 симв./сообщение, история ≤256000; `role` —
  `system`/`user`/`assistant`; `prompt` — устаревший one-shot.
- `conversation_id` — 1–128 символов `[A-Za-z0-9._:-]`; внутренний
  `/v1/chat/completions` получает как `X-FreeProxy-Session` (sticky-chat).
- `max_tokens` — 1..`min(FP_MAX_OUTPUT_TOKENS, 1024)`, дефолт `min(256, лимит)`;
  превышение — `422 invalid_max_tokens` (без clamp).

Лимиты 256000/100 — транспортные, не окно контекста; native-провайдеры компактят
prompt (~80000 символов). Сервер зовёт `/v1/chat/completions` со `stream: true`
первым ключом `FP_API_KEYS` (`FP_ALLOW_ANONYMOUS` без ключей — без заголовка);
admin key — не клиентский ключ, все операторы делят `client_id` и лимиты ключа.

Нормализованный SSE:

```text
event:meta
data:{"provider":"deepseek","model":"deepseek-chat","request_id":"...","max_tokens":256,"chat_reused":true}

event:delta
data:{"content":"..."}

event:reasoning
data:{"content":"..."}

event:usage
data:{"prompt_tokens":1,"completion_tokens":2,"total_tokens":3}

event:done
data:{"finish_reason":"stop"}

event:error
data:{"message":"Безопасный текст","code":"rate_limit_exceeded"}
```

`meta.chat_reused`: `true`/`false`/`null` (продолжен/новый/нет статуса). Sticky —
только у провайдеров с `chat_reuse`; DeepSeek — `deepseek/deepseek-chat`, не
`auto`. История чата/настройки — `sessionStorage` (`freeproxy.playground.*`), очистка
при login/logout/истечении сессии; не tenant-граница. «Новый диалог» чистит
transcript, даёт `ui-<uuid>`; при ошибке/отмене assistant-реплика удаляется,
последняя user возвращается в ввод.

Ровно одно терминальное событие: `done`/`error`. Ошибка upstream → `error`
безопасным текстом; пустой поток — `upstream_stream_empty`, без
`[DONE]`/`finish_reason` — `upstream_stream_incomplete`, таймаут —
`upstream_timeout`, сеть — `upstream_unavailable`; таймаут после полного ответа
`done` не меняет. Таймауты: connect 5с/read 120с/cap 180с; cleanup 10с. Заголовки:
`text/event-stream`, `Cache-Control: no-store`, `X-Accel-Buffering: no`; запрос не
логируется.

## Логи

`LogBuffer` в памяти: `deque(maxlen=500)`, монотонный `seq`; запись —
`ts,level,logger,message,seq`, allowlisted extras
(`request_id,provider,status_code,route,duration_ms,event,verification_id,reason,action,status,actor,attempt,rate_limit_profile`
и др.), `exception_type` **без traceback**; тела/промпты/`exc_info` не хранятся.

Stdout-форматтеры `JsonFormatter`/`TextFormatter` тоже редактируют `message`,
extras, traceback (`exception` в JSON) через `redact_text`; `TextFormatter` — ещё
`stack_info` и control-escaping extras. `request_id`/`verification_id` — как ID;
`LogBuffer` хранит только `exception_type` без traceback.

`redact_text` вырезает `Authorization`/`Cookie`,
`Bearer ...`/токены/секреты/пароли/`sk-...`/длинные токены; абсолютные пути →
`[path]` (`/tmpfoo`/`/homepage` не пути); API-пути и URL не затрагиваются.

Self-poll `GET /ui/api/logs` в ring buffer не пишется (polling раз в 2с), но в
stdout. Access log `/v1/chat/completions`: метод/путь/статус/длительность,
`request_id,client,provider,model,route,rate_limit_profile,provider_rate_limit_profile`;
без prompt/ответа/тела.

## OpenCode-конфиг

`GET /ui/api/opencode-config` → `opencode.jsonc` с комментарием: ключ не включён.
`model: "freeproxy/<default_alias>"` (обычно `freeproxy/auto`),
`env: ["FREEPROXY_API_KEY"]`, `settings.baseURL` из `FP_HOST/FP_PORT`
(`0.0.0.0`/`::` → `127.0.0.1`), `compatibility.maxTokensField = "max_tokens"`,
`streamUsage: false`, `models` по текущим alias'ам.

При пустом `FP_API_KEYS` и `FP_ALLOW_ANONYMOUS=true` — `anonymous_mode: true`,
комментарий про `FREEPROXY_API_KEY=local` (ключ не вставляется). `.env` не
читается.

## Если что-то не работает

| Что видите | Что проверить |
|---|---|
| `403` `/ui`/`/admin/*`/открытая форма входа | См. «Доступ»; открытая форма — pre-auth flood, обновить страницу. |
| `401`/`429` вход | Неверный admin key (без эха значения) или 5 ошибок/60с на peer IP; см. «Доступ». |
| `503 ui_capacity` | 256 слотов заняты; рестарт сбрасывает сессии. |
| `413 payload_too_large`/`408 request_timeout` | См. «Сессии, CSRF и cookie», «JSON API»; `FP_BODY_READ_TIMEOUT_SECONDS`. |
| «Чат»: `400 invalid_model`,`422 messages_too_long`,`422 invalid_max_tokens`, SSE `error`, `503 gateway_paused` | См. «Чат (SSE-тест, бывший Playground)»; пауза — снять в статус-строке dashboard. |
| Логи не обновляются | Polling раз в 2с; см. «Логи». |
| Скрипт вёрстки без браузера | См. «Проверка стабильности вёрстки» (`chromium`, код 1). |

## Ограничения

- Сессии/ring buffer теряются при рестарте; multi-worker нет. UI не делает
  clear-all авторизации.
- Логин в провайдеры — CLI `freeproxy-auth login ...`; капча/WAF не
  автоматизируются; UI не открывает браузерные профили.
- Публичный доступ — TLS reverse proxy/admin key/rate limit на прокси (throttle
  по peer IP). Admin key при не-loopback `FP_HOST` — startup warning про HTTP.
- Скриншоты — `docs/images/ui/`, генератор — `scripts/ui_screenshots.py`.

## Известные ограничения / follow-up

- `app.css`/`app.js` не хэшированы (`Cache-Control: no-store`) → возможен stale
  JS; хэширование/cache — follow-up.
- Redaction write-time для ring buffer/stdout; read-time — возможная оптимизация.
  `FP_UI_ENABLED`/`FP_UI_ALLOW_INSECURE`/kill switch не добавлены (только startup
  warning).
