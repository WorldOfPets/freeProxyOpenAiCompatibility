# Архитектура

## Почему один процесс

Пять основных upstream-протоколов работают внутри одного FastAPI-сервиса:

- GLM: подпись, completion, edit-SSE, WAF-ошибки; captcha не решается и не
  выдаётся (fail-closed);
- Qwen: встроенный Playwright-page для WAF-защищённых запросов, SSE;
- DeepSeek: PoW через `wasmtime`, сессии, SSE, tool shim;
- GigaChat: OAuth-токен, валидация `2xx` и проброс валидных OpenAI JSON/SSE;
- YandexGPT: официальный OpenAI HTTP, `Api-Key`, model template, JSON/SSE.

Дополнительно в форке есть экспериментальный браузерный провайдер Arena.ai:
в общих конфигах он выключен (`enabled: false`) и включается только локальным
opt-in (`config/providers.local.json`); нарушает ToS. Cookie-сессия,
`page.evaluate(fetch)`, парсер Vercel AI SDK. Запросы с непустым `tools` в Arena
не маршрутизируются: gateway исключает провайдеров с `supports_tools: false`,
кроме демо-провайдера, который вычищает tools сам.

Внешние bridge-процессы, Node.js и Go в runtime не используются. Стабильный
контракт (OpenAI Chat Completions) остаётся прежним, а хрупкая часть изолирована
в `src/freeproxy/native/`.

## Поток запроса

```text
POST /v1/chat/completions   (или /v1/responses)
  │
  ├─ RequestContextMiddleware: X-Request-ID, security headers, access log
  ├─ authenticate: Bearer/X-API-Key → client_id (hash)
  ├─ enforce_client_limits: global RPM → daily → client RPM
  ├─ read_limited_body + JSON validation
  ├─ [/v1/responses] adapter: Responses → chat payload (input, tools, text.format)
  ├─ ModelRouter.resolve(model, forced_provider)
  │    ├─ alias → [deepseek/..., qwen/..., glm/..., arena/...]
  │    ├─ namespace → provider + model
  │    └─ bare → known model / default provider
  ├─ global concurrency slot
  └─ for each candidate:
       ├─ acquire provider slot (breaker, daily, RPM, semaphore)
       ├─ build OpenAI request (model, max_tokens, session)
       ├─ send to native ASGI app via StreamingASGITransport (or external HTTP provider)
       ├─ 2xx + stream → ProxyStreamingResponse (+ Responses SSE translation)
       ├─ 2xx + JSON   → JSONResponse (+ Responses object translation)
       ├─ verification → broker: hold/async, release slots, retry on complete
       ├─ 4xx client   → relay error
       └─ 429/5xx/net  → cooldown + next candidate
```

`/v1/responses` не дублирует routing, лимиты, retry и cleanup: он лишь
преобразует запрос в chat payload и передаёт его в тот же
`ProxyService.forward_translated`, который использует `chat()`. Конвертация
тела ответа (JSON и SSE) выполняется чистыми функциями в
`services/responses.py`.

Сетевой транспорт провайдера может быть `ProxyPoolTransport`
(`src/freeproxy/egress.py`), если у провайдера включён `egress_proxy` и пул
`FP_PROXY_*` активен. Пул принимает HTTP(S) и SOCKS5 (`socks5`/`socks5h`)
endpoints для HTTP-транспортов. Browser egress шлюза в phase 2 сознательно
использует только HTTP(S): Playwright умеет SOCKSv5, но browser SOCKS5 не
реализован (trusted-proxy/cookies policy), поэтому `select(browser_only=True)`
исключает SOCKS5, а `playwright_proxy` на SOCKS5 явно падает. Через пул идут
только запросы,
разрешённые режимом `off|egress|all`; login, captcha, OAuth и верификация
не используют управляемый пул. `freeproxy-auth` и `freeproxy-verify` —
отдельные CLI-процессы, которые не видят пул: при самостоятельном запуске
браузера они передают `--no-proxy-server`, а
`freeproxy-auth login <provider> --cdp-url` — ручное подключение к внешнему
Chrome. `egress_browser` применяется только к gateway-браузеру Qwen/Arena.
Для native Qwen/Arena HTTP- и browser-egress разделены: `egress_proxy`
управляет HTTP control/catalog, а `egress_browser` — Playwright-контекстом.
Без `egress_browser` браузер запускается с `--no-proxy-server`, поэтому
cookies/localStorage не пересекают прокси. Playwright не умеет выбирать прокси
на отдельный запрос, поэтому при включённом `egress_browser` проксируется весь
контекст. При отсутствии здоровых прокси транспорт fail closed и не делает
direct-fallback. Если у провайдера задан `egress_allow_hosts`,
`ProxyPoolTransport` проверяет `request.url.host` **до** выбора прокси и до
попытки соединения: запрещённый хост даёт `EgressDestinationDenied`
(`403 egress_destination_denied`), не меняет health/cooldown прокси и не
штрафует breaker. Native-провайдеры маппят эту ошибку в свой 403 через
`native/common.py`, чтобы gateway не принял policy deny за auth/WAF-сигнал.
`egress_region` добавляет второй фильтр: `ProxyPool.select` получает
`(provider_id, region)`, оставляет только endpoints с этой меткой и хранит
sticky per `(provider_id, region, browser_only)`; HTTP-транспорт и Playwright-селектор
могут выбрать разные endpoints в mixed-пуле, потому что browser исключает
SOCKS5. Если в регионе нет здорового endpoint'а (или нет HTTP(S) для browser),
транспорт fail closed без кросс-регионального fallback. Регион — операторская
метка, не GeoIP. Детали: [egress-proxy.md](egress-proxy.md).

## Компоненты

| Модуль | Ответственность |
|---|---|
| `config.py` | pydantic-settings, `${ENV}`-подстановка, валидация провайдеров |
| `api/dependencies.py` | аутентификация, admin-доступ, клиентские лимиты |
| `rate_limit.py` | sliding window, UTC-квоты, композитный клиентский лимитер |
| `services/routing.py` | алиасы, namespace'ы, bare-модели, список моделей |
| `services/proxy.py` | валидация, retry/fallback, SSE, слоты, ошибки |
| `chat_sessions.py` | sticky-chat ключи, канонизация истории, registry/leases, JSON-хранилище |
| `providers/base.py` | breaker, RPM/квота/concurrency, health, discovery |
| `providers/http.py` | auth-заголовки, `/models`, `/health`, URL'ы |
| `egress.py` | opt-in пул HTTP(S)/SOCKS5-прокси для HTTP: health-check, sticky, region/scheme-фильтр, cooldown, fail closed |
| `native/transport.py` | `StreamingASGITransport`: ответ на `http.response.start`, потоковая передача тела с back-pressure |
| `native/deepseek.py` | DeepSeek: сессия, completion, SSE, tools, OpenAI JSON/SSE |
| `native/pow.py` | DeepSeek PoW: WASM через `wasmtime`, `X-DS-PoW-Response` |
| `native/qwen.py` | Qwen: Playwright page context, chat/SSE, tools |
| `native/glm.py` | GLM: подпись, completion, edit-SSE, tools; captcha не решается, без `captcha_verify_param` fail-closed |
| `native/giga.py` | GigaChat: OAuth-токен, tools→legacy functions, JSON/SSE translation, маппинг ошибок |
| `native/arena.py` | Arena.ai experimental: cookie-сессия, Playwright page fetch, Vercel-поток |
| `verification/` | детектор captcha/WAF/auth, single-flight broker, профили, CLI, audit |
| `middleware.py` | request ID, security headers, structured access log |
| `logging.py` | redacted JSON/text formatters + bounded redacted `LogBuffer` для UI |
| `sanitize.py` | `safe_url`, `safe_path`, `redact_text` для логов и UI-ответов |
| `metrics.py` | счётчики попыток/ошибок/токенов |
| `api/admin.py` | состояние, статистика, сброс, статус auth |
| `services/admin_ops.py` | общие операции `/admin` и `/ui`: status/providers/auth, rate-limit, reset, export |
| `ui/` | `/ui` роутер, серверные сессии/CSRF/CSP, санитизированные payloads, SSE test-chat |
| `templates/ui/`, `static/ui/` | Jinja2-страницы и локальные CSS/JS без CDN и сборки |
| `auth/` | Playwright-захват токенов, token store, native export, encrypted profile export/import и audit log |

### Авторизация upstream'ов

`freeproxy-auth` — отдельный CLI, не часть горячего пути запросов:

1. Playwright открывает persistent-профиль провайдера.
2. Пользователь входит и отправляет тестовое сообщение.
3. CLI опрашивает localStorage/cookies/заголовки, пока не появится валидный токен.
4. Токен пишется в `secrets/tokens.json` (0600).
5. Нативные провайдеры читают store напрямую: DeepSeek — PoW/сессии, Qwen —
   cookies/Baxia для встроенного browser-page, GLM — JWT и HTTP-подпись,
   Arena — cookies `arena-auth-prod-v1.*`.
   GigaChat — исключение: он не использует store, а получает OAuth-токен по
   `GIGA_AUTH_KEY` / `GIGA_CLIENT_ID`+`GIGA_CLIENT_SECRET` (TTL 30 минут).
6. `scripts/run_upstreams.py` — deprecated-алиас: bridge-процессов и портов
   `3001`/`3264`/`9655` больше нет, скрипт просто запускает `freeproxy`.
   `--help` ничего не запускает, неизвестные аргументы отклоняются с кодом `2`.

Сам шлюз не открывает браузер и не хранит пароли; он только читает статус
через `/admin/auth`. Для captcha/WAF/истёкшей авторизации есть HITL-поток:
native-провайдер возвращает структурированный `verification_reason/action`,
`verification/broker.py` создаёт in-memory сессию, а `freeproxy-verify`
открывает профиль после явного подтверждения. Детали:
[verification.md](verification.md).

## Веб-интерфейс `/ui`

`/ui` — отдельный HTML/Jinja2-роутер (`src/freeproxy/ui/`) с JSON API
`/ui/api/*`. Он не меняет ни `/v1/*`, ни `/admin/*`:

- UI-роуты исключены из OpenAPI (`include_in_schema=False`), `/v1` и `/admin`
  сохраняют свои схемы и заголовки;
- данные берутся из тех же runtime-объектов и `services/admin_ops.py`, без
  копирования логики `ProxyService`/`ClientLimiter`;
- HTML/JSON/SSE проходят через чистый ASGI middleware, который добавляет CSP и
  остальные security-заголовки только для `/ui*`, не буферизуя поток;
- сессии, CSRF и throttling живут в памяти процесса; cookie `fp_ui_session`
  (`HttpOnly`, `SameSite=Lax`, `Path=/ui`, `Secure` на HTTPS) несёт только
  случайный ID, а флаг авторизации и CSRF-токен хранятся на сервере;
- playground вызывает `POST /v1/chat/completions` через
  `StreamingASGITransport` с первым клиентским ключом, нормализует SSE в
  события `meta/delta/reasoning/usage/done/error` и закрывает upstream/client
  в `finally`. Admin key и client key в браузер не попадают.

`configure_logging` создаёт ring buffer (`deque(maxlen=500)`) для страницы
логов; записи редактируются `sanitize.redact_text`, в буфере хранится только
тип исключения (`exception_type`) без traceback, тела запросов не сохраняются.
Stdout-форматтеры (`JsonFormatter`/`TextFormatter`) также редактируют message,
extras и traceback (`stack_info` — в `TextFormatter`) через `redact_text`;
структурированные `request_id`/`verification_id` сохраняются. Детали и
ограничения: [ui.md](ui.md).

## Слоты и streaming

Провайдерский слот (`ProviderSlot`) удерживается на всё время запроса, включая
стрим. Это не даёт одному долгому SSE-ответу обойти `max_concurrency`.

При HITL-верификации слоты освобождаются на время ожидания человека и берутся
заново перед повтором; см. [verification.md](verification.md) и
[rate-limiting.md](rate-limiting.md#verification-и-слоты). Это не нарушает
инвариант «один upstream attempt = один provider request»: повтор после
`complete` — отдельная provider-попытка.

Для streaming используется `ProxyStreamingResponse`:

- upstream-соединение и slot передаются в объект ответа;
- `__call__` в `finally` закрывает upstream, освобождает slot и общий слот;
- это работает и при нормальном завершении, и при отмене клиентом.

Внутренний переход gateway → native-приложение идёт через
`StreamingASGITransport` (`native/transport.py`), а не через
`httpx.ASGITransport`: ответ возвращается на `http.response.start`, тело
передаётся чанками с back-pressure. Read-таймаут — `timeout_seconds` провайдера;
у in-process ASGI-транспорта фазы connect нет, а
`FP_REQUEST_CONNECT_TIMEOUT_SECONDS` относится к сетевым клиентам.
Health/discovery используют свои per-request таймауты. Закрытие upstream-стрима
(включая disconnect клиента) отменяет задачу native-приложения.

Fallback возможен только **до** `http.response.start` (заголовков ответа), а не
до первого байта тела. После старта клиент уже получил HTTP 200 и терминальное
событие `error`; повторять запрос через алиас нельзя.

## Sticky chat (opt-in)

`"chat_reuse": true` у native-провайдера `deepseek`, `qwen` или `glm` включает
один upstream-чат на пару `(provider, conversation_key)`. По умолчанию флаг
выключен; для остальных провайдеров значение `true` — ошибка конфигурации.
`chat_sessions.py` выводит ключ диалога так: явный
`X-FreeProxy-Session`/`x-agent-session` приоритетен (очищается и хэшируется с
identity клиента), иначе используется SHA-256 от identity клиента и первого
user-сообщения **без** модели/алиаса. Если первое сообщение короче 8 символов
без явного заголовка, ключ пуст: запрос stateless, lease и внутренний
`X-FreeProxy-Chat-Key` не создаются. Anonymous-клиенты sticky chat не
используют, потому что их identity — IP, общий за NAT/proxy.

История канонизируется без волатильных полей (`reasoning_content`, `refusal` и
т.п.); `covered_hash` и `reply_hash` хранятся с солью. `commit` сохраняет hash
assistant-ответа хода, а следующий `plan` требует, чтобы клиент вернул ровно это
assistant-сообщение (echo). Без echo или при несовпадении hash шлюз не
переиспользует чат: создаётся новый и отправляется полный prompt. Это защита от
смешивания двух диалогов с одинаковым первым сообщением. Дельта разрешена,
только если после echo идут user/tool-сообщения; новый system/developer или
лишний assistant означает полный prompt.

DeepSeek, Qwen и GLM выполняют `plan` перед запросом и `commit` после успешного
хода:

- DeepSeek продолжает чат через `chat_session_id`/`parent_message_id`, Qwen —
  через `chat_id`/`parent_id` (`response.created.response_id`), GLM — через
  `chat_id` и браузерные `id`/`current_user_message_id`/
  `current_user_message_parent_id` (предыдущий `id`, не `parser.message_id`);
- streaming-ход коммитится **до** `[DONE]`, чтобы закрытие ответа не отменило
  commit; non-streaming — после терминального кадра, а без него запрос
  завершается `502 stream_incomplete` и не коммитится;
- ошибка/обрыв/отмена, `stream_incomplete`, неудачное открытие
  переиспользуемого чата, ошибка `commit` (например, пустой `chat_id`) или
  отсутствие id продолжения помечают запись dirty (best effort); следующий ход
  снова шлёт полный prompt;
- новый чат также требуется после смены auth epoch (только реальный
  `freeproxy-auth login`; ручная `freeproxy-verify` epoch не меняет), модели,
  `tools`, system/developer-prompt, при расхождении истории, dirty и для
  legacy-записи без `reply_hash`.

Записи `(provider, conversation_key)` лежат в `secrets/chat_sessions.json`
(`FP_CHAT_SESSIONS_FILE`) и пишутся атомарно с `0600` через тот же механизм
advisory cross-process lock, что и token store; в файле upstream chat/message
id, метаданные записи и salted-хэши, без prompt'ов и текстов ответов. Salt
лежит в том же файле, поэтому хэши — проверка целостности, а не граница
секретности. Память обновляется под registry lock, а запись коалесцируется в
фоновой задаче: `commit`/`mark_dirty`/`reset` не ждут диск, `flush` (вызывается
`aclose` на shutdown) дожидается её и дописывает dirty state; ошибка фоновой
записи логируется. Store process-local: поддерживается ровно один worker шлюза.
Хранилище больше 8 MiB при чтении игнорируется, число записей ограничено
`FP_CHAT_SESSION_MAX_ENTRIES`, самые старые вытесняются без активных lease.
Без `chat_reuse` файл не создаётся.
Замена записи, eviction и reset **не удаляют** старый upstream-чат: чистить его
нужно вручную или средствами провайдера.

Шлюз берёт lease диалога раньше `runtime.acquire()` и глобального
concurrency-permit'а и держит его на весь target, включая retry и streaming до
disconnect; в `hybrid`-режиме lease удерживается и на время HITL-ожидания.
Ожидание занятого диалога не расходует global semaphore.
`ProxyStreamingResponse` освобождает lease синхронно в `finally`.
Если диалог занят и есть следующий alias-target, запрос уходит туда; если занят
последний — клиент получает `429 chat_busy` с `Retry-After`, посчитанным от
остатка ожидания (не больше 30 секунд). Busy не считается provider failure:
health, breaker и метрики не штрафуются.

Перед включением `chat_reuse` нужен реальный
[probe](providers/sticky-chat.md) на своём аккаунте: для DeepSeek и Qwen —
`reuse_ok=true` и `context_ok=true` (для production-delta у Qwen ещё
`strategy=delta`). Upstream `t2t` у Qwen может принять chat, не подмешивая
историю; GLM в gateway остаётся fail-closed: `captcha_verify_param` не выдаётся
и captcha не обходится. Без `chat_reuse` или без внутреннего ключа поведение
провайдеров прежнее.

## Лимиты и cooldown

- `SlidingWindowLimiter` хранит deque монотонных timestamp'ов на ключ.
  Периодически чистит пустые ключи.
- `DailyQuota` хранит `(UTC-дата, счётчик)`.
- `ClientLimiter` сначала делает `preview` всех слоёв, затем `consume`; между
  ними нет `await`, поэтому нет гонки.
- `ProviderRuntime.acquire()` проверяет breaker и делает быстрый preview
  RPM/квоты, затем ждёт semaphore с таймаутом и только после слота повторно
  проверяет и списывает лимиты. Поэтому запрос, не дождавшийся concurrency-слота,
  не сжигает квоту upstream'а.
- `CircuitBreaker`:
  - `429` → cooldown по `Retry-After` (или 30 с), но не больше 3600 с
    (`MAX_RETRY_AFTER_SECONDS`);
  - `401/403` → 60 с (нет смысла долбить сломанную авторизацию);
  - `5xx`/сеть → после 3 ошибок 15 с, затем экспоненциально до 300 с;
  - успех сбрасывает.

## Конфигурация

`config/providers.json` — единственный реестр провайдеров. Он загружается один
раз при старте. Чтобы применить изменения, перезапустите шлюз. Провайдер с
native-полем (`"native": "deepseek"`, `"giga"`, `"qwen"`, `"glm"`, `"arena"`)
обслуживается внутри процесса; для него `base_url` — синтетический хост
(`http://deepseek.native`, `http://giga.native`), а не сетевой адрес.

`Settings` читает `.env` и переменные `FP_*`; GigaChat использует свои имена
`GIGA_*` (алиасы `FP_GIGA_*` тоже принимаются). Секреты upstream'ов не хранятся в
JSON: используются `${ENV_VAR}` / `${ENV_VAR:-default}`. При отсутствии
переменной без default старт падает с ошибкой, но без вывода значения.

## Модели

- Статические `models` — fallback и гарантия, что модель появится в UI даже при
  недоступном upstream.
- Discovery в фоне дергает `/models` (TTL — `FP_MODEL_DISCOVERY_TTL_SECONDS`);
  после успешного ответа `/v1/models` показывает только найденные модели.
  Статические `models` остаются fallback'ом, пока discovery ни разу не удался.
- Для маршрутизации и валидации алиасов `known_models` — объединение
  статических и найденных ID.
- `/v1/models` показывает алиасы и namespaced ID. Bare-модели принимаются, но
  не перечисляются, чтобы не было коллизий.
- `FP_STRICT_MODELS=true` запрещает неизвестные bare-модели (полезно, чтобы
  опечатка не уходила в upstream).

## Деплой

- По умолчанию bind `127.0.0.1`.
- Все провайдеры работают внутри процесса; портов `3001/3264/9655` больше нет.
- Для Docker используйте `config/providers.docker.json` и mount `./secrets`
  (writable для token store); образ содержит Chromium для Qwen.
  Arena в Docker-конфиге выключена: без видимого Chrome Cloudflare/reCAPTCHA
  блокирует запросы, поэтому Docker не рекомендуется для её opt-in.
  См. `docker-compose.yml`.
- Для удалённого доступа ставьте reverse proxy с TLS и отдельной
  аутентификацией; не открывайте порт шлюза напрямую.
- Один процесс uvicorn достаточен для локального использования. Не запускайте
  несколько воркеров с in-memory лимитами: каждый воркер будет считать лимиты
  отдельно. Если нужен multi-worker, вынесите счётчики в Redis (точка
  расширения — `ClientLimiter`/`SlidingWindowLimiter`).

## Точки расширения

- Новый OpenAI-совместимый upstream — добавить объект в `providers`.
- Другой алгоритм лимитов — заменить `ClientLimiter`/`ProviderRuntime`.
- Redis/БД для квот — реализовать интерфейс `preview/consume`.
- Anthropic Messages — добавить отдельный роутер и конвертер по образцу
  `api/responses.py` + `services/responses.py`, не трогая текущий
  `/v1/chat/completions`.
- Responses API — реализован в `api/responses.py` (роутер) и
  `services/responses.py` (конвертация JSON/SSE); расширяйте там при поддержке
  новых item-типов или событий.
- Метрики Prometheus — добавить endpoint, читающий `Metrics.snapshot()`.
