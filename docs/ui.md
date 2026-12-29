# Локальный веб-интерфейс (`/ui`)

`/ui` — локальная панель над `/v1` и `/admin` (сессии/CSRF/CSP, IBM Plex без CDN).
См. [api.md](api.md), [egress-proxy.md](egress-proxy.md), [SECURITY.md](../SECURITY.md).

## Запуск

```bash
uv run freeproxy-up
uv run freeproxy-up --keyless-ui
uv run freeproxy
```

На свежем `.env`/пустом `FP_ADMIN_API_KEY` на безопасном loopback `freeproxy-up` пишет `FP_LOCAL_UI=1` и открывает
UI; реальный ключ сохраняется до `--keyless-ui` (`--force-env` ротирует ключ и сохраняет admin-защиту). Admin-key UI:
`FP_ADMIN_API_KEY` + `FP_LOCAL_UI=false`. UI всегда включён, вне OpenAPI.

## Доступ

Как `/admin/*` ([api.md](api.md#авторизация)):

1. `FP_ADMIN_API_KEY` задан: `GET /ui`; неверный ключ — `401` без эха; throttle 5 ошибок/60с на peer IP
   (`/admin/*`: `429`, scope `admin`).
2. `FP_ADMIN_API_KEY` пуст, `FP_LOCAL_UI=1`: loopback (`127.0.0.1,::1,localhost`); proxy-заголовки/не-loopback
   `Host` → `403`; `X-Forwarded-Proto` игнорируется; `Origin` на safe-методах = `scheme://Host[:port]`
   (чужой/`null` → `403`); `POST login/logout` — CSRF/`Origin`.
3. `FP_ADMIN_API_KEY` пуст, `FP_LOCAL_UI` выключен: `403` даже с loopback.

Keyless — свежий `.env`/пустой ключ на безопасном loopback; иначе admin key. `--keyless-ui` отказывается при непустом
process-env ключе/явно ложном `FP_LOCAL_UI`, без `--force` — на не-loopback/trust-proxy. Proxy —
`FP_TRUST_PROXY_HEADERS`/`FP_TRUSTED_PROXIES` ([configuration.md](configuration.md)).

Сессия — `/ui/*`, `/ui/api/*`, кроме `/ui/static/*` (ассеты без сессии; loopback — `Host`/proxy/`Origin`).

## Сессии, CSRF и cookie

- In-memory: TTL 8ч/idle 30мин/max 256; pre-auth вытесняются, иначе `503 ui_capacity`; multi-worker нет.
- Cookie `fp_ui_session`: `HttpOnly,SameSite=Lax,Path=/ui,Max-Age=28800`, `Secure` при HTTPS (`X-Forwarded-Proto` —
  только доверенный proxy).
- CSRF: `<meta name="csrf-token">`/hidden input, `X-CSRF-Token`/`csrf_token`, constant-time; `Origin`/`Sec-Fetch-Site`
  — same-origin/`none`, иначе `403` (`Origin: null` требует CSRF); `POST /ui/logout` — CSRF + удаление сессии/cookie.
- Форма login/logout: 64КБ, `FP_BODY_READ_TIMEOUT_SECONDS`; >64КБ — `413 payload_too_large`, таймаут — `408 request_timeout`.
- Audit `freeproxy.audit`: `ui.login,ui.logout,ui.rate_limit,ui.provider_reset,ui.provider_check,ui.auth_export,ui.gateway_pause`;
  без секретов/prompt/IP; CSRF/session ID не логируются.

## Заголовки безопасности

Для каждого `/ui`-ответа (вкл. `/ui/static/*`):

```text
Content-Security-Policy:default-src 'none';script-src 'self';style-src 'self';img-src 'self' data:;font-src 'self';connect-src 'self' ipc: http://ipc.localhost;form-action 'self';base-uri 'none';frame-ancestors 'none'
X-Content-Type-Options:nosniff
Referrer-Policy:no-referrer
X-Frame-Options:DENY
Permissions-Policy:camera=(), microphone=(), geolocation=()
Cross-Origin-Opener-Policy:same-origin
Cross-Origin-Resource-Policy:same-origin
Cache-Control:no-store
```

Middleware — ASGI, SSE не буферизуется. CSP нет на `/docs`, `/redoc`, `/openapi.json`, `/v1/*`, `/admin/*`.
500-е `/ui` — заголовки явно, error-страницы с сессией — CSRF-токен. Jinja autoescape без `|safe`; JS —
`textContent`/`createElement`, без `innerHTML`/`eval`/inline-обработчиков.

## Страницы и оболочка

Сайдбар 232px (узкие — выдвижное меню): бренд, **Главная, Сервисы, Модели, Чат, OpenCode, Журнал**,
внизу **Настройки**, блок состояния шлюза и кнопка паузы; сверху — режим доступа и выход. Шаблоны — каркас,
состояния рисуют ES-модули `static/ui/` (`app.js`, `api.js`, `chat.js`,
`chat-format.js`, `dashboard.js`, `logs.js`, `models.js`, `opencode.js`, `providers.js`, `settings.js`, `shell.js`,
`state.js`, `storage.js`, `theme-init.js`, `ui.js`), без сборки и CDN; без JavaScript — предупреждение `<noscript>`.

| Путь | Назначение |
|---|---|
| `/ui` | Главная: статус шлюза, готовность сервисов (`checked`/`healthy`), браузера и OpenCode, адрес API, строка готовности `/health` и `/readyz` с кнопкой «Проверить», паспорт, пауза |
| `/ui/providers` | Сервисы: вход (`freeproxy-auth login <id>`; pending — `freeproxy-verify --provider <id>`; GigaChat — `GIGA_*`; `auth_kind=none` — только проверка связи), сброс счётчиков |
| `/ui/models` | Алиасы/fallback, фильтр прямых моделей (без алиасов/дублей) |
| `/ui/playground` | «Чат» (бывший Playground): многоходовой SSE-чат |
| `/ui/opencode` | Статус OpenCode и `opencode.jsonc` без ключа |
| `/ui/logs` | Журнал: последние записи (`tail=1`), догон страниц, ручное «Обновить» прерывает зависший poll, фильтр ошибок, автообновление, копирование |
| `/ui/settings` | Настройки: тема, диагностика (включая «Браузер»), экспорт входа, «Дополнительно»: пауза, лимиты, egress, проверки входа |
| `/ui/auth` | `303` → `/ui/providers` (вход перенесён в «Сервисы») |
| `/ui/login` | admin key (loopback → `/ui`) |
| `/ui/logout` | `POST` + CSRF, конец сессии |

### Десктопный режим

В Tauri-окне (`html[data-runtime="desktop"]`, см. [desktop.md](desktop.md)) есть блок шлюза в сайдбаре
(старт/стоп/перезапуск; пауза - в «Настройки → Дополнительно»), экран OpenCode с установкой/настройкой/терминалом/ручным
путём, панели «Браузер» и «Данные приложения», фоновый вход в «Сервисах». В браузере атрибут не ставится: `/ui`
сохраняет прежние кнопки и read-only статусы; `desktop-*.js` и CSS по атрибуту в вебе скрыты. `base.html` грузит
`runtime.js` после `theme-init.js` и до `app.js`.

### Чувствительные действия

- «Проверить связь» (`POST /ui/api/providers/{id}/check`) — force-health включённого провайдера, выключенный отдаёт
  кэш; повтор в пределах ~2с — кэш; ответ: `ok/status_code/latency_ms/checked`; аудит `ui.provider_check`.
- «Сбросить счётчики» — breaker/RPM/суточный счётчик и sticky-записи; модели/auth/конфигурацию не трогает.
- «Экспортировать данные входа» — подтверждение перед `POST /ui/api/auth/export`, без значений токенов.
- Egress и проверки входа только читаются (активные сессии + команда `uv run freeproxy-verify`);
  complete/cancel верификаций — `/admin/verifications`/CLI.

### Пауза шлюза

`POST /ui/api/gateway-pause` (`{"paused": true|false}`, strict boolean, CSRF) → `{"paused": bool}`; кнопка в сайдбаре/«Настройки → Дополнительно». Флаг в памяти. Клиентские
`/v1,/v1/*,/models,/chat/completions,/responses` — `503 gateway_paused` (`Retry-After: 30`, `Cache-Control: no-store`),
стримы не рвутся; `/ui`, `/health` (`paused: true`), `/admin/*`, `/docs` доступны; `/readyz` — `503`, «Чат» —
`200 text/event-stream` с `event: error`, code `gateway_paused`.

### Sticky chat

В шапке «Чат» над селектором модели статическая подсказка объясняет, продолжает ли сервис диалог (`chat_reuse` у
модели/алиаса из `/ui/api/models`, не SSE `meta`). `/ui/api/overview` отдаёт `chat_sessions` (только счётчики, без
ключей/ID/salt/пути).

### Egress-прокси

В «Настройки → Дополнительно» — read-only «Прокси для браузера»: режим пула, счётчики
endpoints/healthy/cooldown/unchecked, `safe_url` без userinfo + схема/регион/health/latency/failures/cooldown/ошибка;
источник — `.env`/`config/providers.json`, форм нет. Auth/verification вне пула; SOCKS5 — только HTTP; без здоровых
endpoints fail closed. Детали — [egress-proxy.md](egress-proxy.md).

## Оформление и темы

Токены — `src/freeproxy/static/ui/app.css`; IBM Plex Sans/Mono self-hosted (`src/freeproxy/static/ui/fonts/`,
SIL OFL 1.1). Тема по умолчанию — тёмная (`<html data-theme="dark">`); переключатель тёмная/светлая — в «Настройки →
Тема», выбор в `localStorage["fp-ui-theme"]` (`theme-init.js` до CSS). Адаптив: 1200/1080/1000/900/720/600px;
`:focus-visible`, `prefers-reduced-motion`.

## Скриншоты

Снимки — stub-провайдер: desktop 1440×900/mobile 390×844.

### Главная
![desktop](images/ui/dashboard-desktop.png) ![mobile](images/ui/dashboard-mobile.png) ![dark](images/ui/dashboard-dark.png)
### Вход
![desktop](images/ui/login-desktop.png) ![mobile](images/ui/login-mobile.png)
### Сервисы
![desktop](images/ui/providers-desktop.png) ![mobile](images/ui/providers-mobile.png)
### Модели
![desktop](images/ui/models-desktop.png) ![mobile](images/ui/models-mobile.png)
### Настройки
![desktop](images/ui/settings-desktop.png) ![mobile](images/ui/settings-mobile.png)
### Журнал
![desktop](images/ui/logs-desktop.png) ![mobile](images/ui/logs-mobile.png)
### Чат
![Чат, desktop](images/ui/chat-desktop.png) ![Чат, mobile](images/ui/chat-mobile.png)
### OpenCode
![desktop](images/ui/opencode-desktop.png) ![mobile](images/ui/opencode-mobile.png)

```bash
uv run playwright install chromium  # один раз
uv run python scripts/ui_screenshots.py
```

17 PNG в `docs/images/ui/`.

## Проверка стабильности вёрстки

```bash
uv run python scripts/check_ui_layout.py
```

Падает при сдвиге контролов/колонок или высоты строк; проверяет тему, паузу в сайдбаре, лимиты, детали/сброс провайдера,
экспорт входа, журнал, фильтр моделей, строку готовности главной (`loading`/`ready`/`not_ready`/`paused`/`error`,
включая обновление при паузе/возврате) на 360/600/768/960×640/1180×780/1440px в светлой и тёмной схемах
(`--viewport WxH`, `--scheme`), а десктопные панель браузера, блок шлюза (с `restart` и геометрией меню), главную
(`running`/`stopped`/`paused` и 4 состояния ошибки, заметка статуса в две строки) и fallback OpenCode — на 1180×780,
без `.env`.
Workflow `UI layout` (`.github/workflows/ui-layout.yml`) — не в PR CI; `workflow_dispatch`; без браузера — код 1.

## JSON API

Ответы — JSON, кроме `POST /ui/api/test-chat` (SSE). Ошибки:
`{"error":{"message":"Текст для оператора","code":"machine_code"}}`.

`POST`/`PUT`/`PATCH` `/ui/api/*`, `/admin/*`: `min(FP_CONTROL_MAX_BODY_BYTES, FP_MAX_BODY_BYTES)` (512КБ) →
`413 payload_too_large`/`408 request_timeout`; `/v1/*` — `FP_MAX_BODY_BYTES`. `/ui/api/test-chat` — 4MiB; 256000
CJK/эмодзи → `422 messages_too_long`, >4MiB → `413`. 413/408 `/ui/api` — CSP/no-store, `/admin` — без CSP.
`FP_CORS_ORIGINS` — только клиентский API; `/admin,/admin/*,/ui,/ui/*` без CORS (и `OPTIONS`/ранние 413/408).

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/ui/api/session` | `authenticated,admin_key_required,csrf_token,expires_at`; pre-auth — страница входа |
| `GET` | `/ui/api/overview` | service/version/environment/uptime/alias/limits/`gateway_paused`/`browser`/провайдеры (`checked`/`unchecked`/`auth_required`)/auth/`chat_sessions`/verification/metrics |
| `GET` | `/ui/api/readiness` | готовность для главной: `health` (`/health`), `readyz` (`status` `ready`/`not_ready`/`paused`, `status_code`, `providers` только `{id: {ok}}`), `ready`; без секретов |
| `GET` | `/ui/api/providers` | провайдеры (санитизированы, `chat_reuse`, `auth_kind`)/egress |
| `POST` | `/ui/api/providers/{id}/reset` | сброс breaker/RPM/квоты и sticky-записей |
| `POST` | `/ui/api/providers/{id}/check` | force-health включённого; выключенный — кэш; ok/status_code/latency_ms/checked |
| `GET` | `/ui/api/models` | alias'ы/`available_models()`/`default_alias`/`strict_models`; `chat_reuse` |
| `GET` | `/ui/api/auth` | auth store/профили/GigaChat/безопасный путь store |
| `POST` | `/ui/api/auth/export` | экспорт auth-файлов; только basename |
| `GET` | `/ui/api/logs` | `after` (> `seq`)/`tail` (последние)/`limit` (1..200)/`level`/`provider` |
| `POST` | `/ui/api/rate-limit` | `{"profile": "safe|balanced|max"}`; `202` при pending concurrency |
| `POST` | `/ui/api/gateway-pause` | `{"paused": true\|false}` → `{"paused": bool}` |
| `POST` | `/ui/api/test-chat` | SSE-тест многоходового чата |
| `GET` | `/ui/api/opencode-config` | готовый `opencode.jsonc` |
| `GET` | `/ui/api/opencode/status` | read-only статус (`version=null` в web, `binary` — basename, `settings_error` — общий текст, без запуска процессов/записи) |
| `GET` | `/ui/api/verifications` | read-only `{sessions:[...]}` активных проверок (`pending`/`awaiting_human`/`verifying`); без profile-путей/токенов |

`GET /ui/api/readiness` отвечает `200` для авторизованных валидных запросов (`401` без входа, `422` при неверном
`force`; готовность — в `readyz.status_code`). Кнопка «Проверить» запрашивает `?force=1`: single-flight и кулдаун 2 с
в `/ui/api/readiness` повторяют последний forced-раунд (отдельно от проверки провайдера); сам `/readyz` без
UI-кулдауна (кэш health 30 с). Первичная загрузка и обновление при паузе/возврате идут через non-forced `/readyz`
(опрос upstream только при пустом/истёкшем кэше).

`overview.browser` — `{"available": bool, "channel": "chrome"|"chromium"|"playwright"|"bundled"|null}`: проверка
override/кандидатов/встроенного Chromium без запуска; пути скрыты. `providers.auth_required` — включённые
store/GigaChat; `0` — без входа.

`providers` скрывают `health.detail`, `breaker.last_error`, ключи, cookies; `base_url` → `safe_url`. Auth API:
путь store через `safe_path` (CWD/home/basename); GigaChat — `SET|INCOMPLETE|MISSING`/CA bundle; Yandex —
`has_api_key`/`has_folder_id`, `profile_present: false`, `source` (`env`/`config`/`store`), без значений.
`/ui/api/models` — все enabled-модели, включая `yandex/...`.

`/ui/api/providers` → `egress`: `enabled,mode,endpoints_count,healthy_count,cooldown_count,unchecked_count,regions`,
`endpoints` (`index,safe_url,scheme,region,healthy,latency_ms,failures,cooldown_remaining,last_error`); `safe_url` без
userinfo; `last_error` санитизирован пулом; `egress_auth: "direct"` ([egress-proxy.md](egress-proxy.md)).

## Чат (SSE-тест, бывший Playground)

Раздел «Чат» (`/ui/playground`) — полноэкранный многоходовой чат; шлёт историю и стабильный `conversation_id`, по
умолчанию выбирает `deepseek/deepseek-chat`, если доступна, иначе `default_alias`/первую модель.

### Форматирование ответов

Ответы ассистента — безопасный markdown: `**`/`__` жирный, `*`/`_` курсив, вложенные комбинации/`***` и
fenced code blocks (```` ``` ````/`~~~`); незакрытый fence остаётся текстом. HTML-теги, inline-скрипты и ссылки не
интерпретируются; сообщения пользователя — plain text. Копирование, история и `sessionStorage` хранят исходный текст.

```json
{"model":"deepseek/deepseek-chat","messages":[{"role":"user","content":"Привет"},{"role":"assistant","content":"Здравствуйте!"},{"role":"user","content":"Продолжи"}],"conversation_id":"ui-8f14e45f-ceea-4a7b-9a2d-1b2c3d4e5f60","max_tokens":256}
```

- `model` — alias/ID из `GET /v1/models`, иначе `400 invalid_model`.
- `messages` — 1..100, последнее `user`; `user`/`system` непустые, `assistant` может быть пустым; ≤32000
  симв./сообщение, история ≤256000; `prompt` — устаревший one-shot.
- `conversation_id` — 1–128 символов `[A-Za-z0-9._:-]`; внутренний `/v1/chat/completions` получает как
  `X-FreeProxy-Session` (sticky-chat).
- `max_tokens` — 1..`min(FP_MAX_OUTPUT_TOKENS, 1024)`, дефолт `min(256, лимит)`; превышение — `422 invalid_max_tokens`.

Лимиты 256000/100 — транспортные, не окно контекста; native-провайдеры компактят prompt (~80000). Сервер
зовёт `/v1/chat/completions` со `stream: true` первым ключом `FP_API_KEYS` (анонимно — без заголовка); admin key —
не клиентский ключ.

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

`meta.chat_reused`: `true`/`false`/`null` (продолжен/новый/нет статуса). Sticky — только у провайдеров с `chat_reuse`;
DeepSeek — `deepseek/deepseek-chat`, не `auto`. История/настройки — `sessionStorage` (`freeproxy.playground.*`:
`session`, `conversation`, `history`, `model`, `draft`), очистка при login/logout/истечении сессии, logout
(`fp-ui-session-logout`) и входе (`fp-ui-session-changed`) в другой вкладке; не tenant-граница. «Новый диалог» спрашивает подтверждение при непустой
истории/черновике, чистит transcript, возвращает фокус в поле ввода и даёт `ui-<uuid>`.
«Остановить ответ» удаляет assistant-реплику, убирает последний вопрос из истории/ленты и возвращает его в поле ввода
и `draft`. Ошибка потока удаляет assistant-реплику, оставляет вопрос в истории и показывает ошибку с кнопкой
«Повторить»; при 401 чат очищается и открывается `/ui/login`.

Ровно одно терминальное событие: `done`/`error`. Ошибка upstream → `error`; пустой поток — `upstream_stream_empty`,
без `[DONE]`/`finish_reason` — `upstream_stream_incomplete`, таймаут — `upstream_timeout`, сеть —
`upstream_unavailable`. Таймауты: connect 5с/read 120с/cap 180с; cleanup 10с. Заголовки: `text/event-stream`,
`Cache-Control: no-store`, `X-Accel-Buffering: no`; запрос не логируется.

## Логи

`LogBuffer` в памяти: кольцевой буфер на фиксированном списке из 500 слотов (fixed-slot ring buffer), монотонный `seq`;
запись — `ts,level,logger,message,seq`, allowlisted
extras (`request_id,provider,status_code,route,duration_ms,event,verification_id,reason,action,status,actor,attempt,rate_limit_profile`),
`exception_type` без traceback; тела/промпты/`exc_info` не хранятся. UI: фильтр ошибок, автообновление,
«Обновить», «Скопировать»; self-poll `GET /ui/api/logs` в ring buffer не пишется, но в stdout.

`JsonFormatter`/`TextFormatter` редактируют message/extras/traceback через `redact_text`; `TextFormatter` — ещё
`stack_info` и control-escaping. `redact_text` вырезает `Authorization`/`Cookie`, `Bearer`/токены/секреты/пароли/`sk-...`;
абсолютные пути → `[path]`; API-пути и URL не затрагиваются. Access log `/v1/chat/completions`: метод/путь/статус/
длительность, `request_id,client,provider,model,route,rate_limit_profile`; без prompt/ответа/тела.

## OpenCode

`GET /ui/api/opencode-config` → `opencode.jsonc` без ключа: `model: "freeproxy/<default_alias>"`, `env:
["FREEPROXY_API_KEY"]`, `settings.baseURL` из `FP_HOST/FP_PORT` (`0.0.0.0`/`::` → `127.0.0.1`),
`compatibility.maxTokensField = "max_tokens"`, `streamUsage: false`, `models` по alias'ам. При пустом `FP_API_KEYS` и
`FP_ALLOW_ANONYMOUS=true` — `anonymous_mode: true` и комментарий `FREEPROXY_API_KEY=local`; `.env` не читается.

`/ui/opencode` показывает read-only статус (`GET /ui/api/opencode/status`: `opencode` найден/имя, конфиг/плагин,
`base_url`, ключ/анонимный режим; `settings_error` — общий текст; версия в web не проверяется), конфиг для
копирования/скачивания; поиск OpenCode — в PATH, терминал/установка вручную.

## Если что-то не работает

| Что видите | Что проверить |
|---|---|
| `403` `/ui`/`/admin/*`/форма входа | См. «Доступ»; открытая форма — pre-auth flood, обновить. |
| `401`/`429` вход | Неверный admin key (без эха) или 5 ошибок/60с на peer IP; см. «Доступ». |
| `503 ui_capacity` | 256 слотов заняты; рестарт сбрасывает сессии. |
| `413 payload_too_large`/`408 request_timeout` | См. «Сессии, CSRF и cookie», «JSON API». |
| «Чат»: `400 invalid_model`,`422 messages_too_long`,`422 invalid_max_tokens`, SSE `error` (`gateway_paused` при паузе) | См. «Чат»; пауза — сайдбар или «Настройки → Дополнительно». |
| Скрипт вёрстки | См. «Проверка стабильности вёрстки» (`chromium`, код 1). |

## Ограничения

- Сессии/ring buffer теряются при рестарте; multi-worker нет.
- Логин в провайдеры — CLI `freeproxy-auth login ...` (GigaChat — `GIGA_*` в `.env`); капча/WAF не автоматизируются;
  web UI не открывает браузеры/терминалы/Playwright/OpenCode.
- Завершение/отмена verification-сессий — только `/admin/verifications`/CLI; UI показывает активные сессии и
  `uv run freeproxy-verify` только для чтения.
- Публичный доступ — TLS reverse proxy/admin key/rate limit на прокси. Admin key при не-loopback `FP_HOST` — startup
  warning про HTTP.

## Известные ограничения / follow-up

- `app.css`/JS-модули не хэшированы (`Cache-Control: no-store`) → возможен stale JS.
- Redaction write-time для ring buffer/stdout; read-time — возможная оптимизация; kill switch не добавлен.
