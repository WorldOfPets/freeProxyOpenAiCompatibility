# Архитектура

Шлюз — один FastAPI-процесс: принимает OpenAI-совместимые запросы и сам общается с GLM, Qwen, DeepSeek, GigaChat и
YandexGPT (плюс экспериментальный Arena.ai). Внешних bridge-процессов, Node.js и Go в runtime нет; протоколы изолированы
в `src/freeproxy/native/`, контракт OpenAI Chat Completions прежний.

## Почему один процесс

Пять upstream-протоколов в одном процессе: GLM (подпись, edit-SSE, captcha fail-closed), Qwen (Playwright page для WAF, SSE), DeepSeek (PoW `wasmtime`, сессии, SSE, tool shim), GigaChat (OAuth, валидация `2xx`, OpenAI JSON/SSE), YandexGPT (официальный OpenAI HTTP, `Api-Key`, model template).

Arena.ai выключен в общих конфигах (`enabled: false`) и включается локальным opt-in (`config/providers.local.json`); нарушает ToS. Запросы с непустым `tools` в Arena не маршрутизируются: шлюз исключает провайдеров с `supports_tools: false`, кроме демо-провайдера, который вычищает tools сам.

## Нативный порт

Нативные адаптеры DeepSeek, Qwen и GLM перенесены из отдельных upstream-проектов в один процесс `uv run freeproxy` на одном порту; сервисы на `:3001`, `:3264` и `:9655` не нужны. Публичный OpenAI API, rate limits, алиасы и конфиг OpenCode не менялись.

### Что переиспользовано

- `freeproxy-auth`: браузерные токены/cookies в `secrets/tokens.json`; клиентские API-ключи, rate limits, алиасы, маршрутизация моделей и конфиг OpenCode.
- Обвязка SSE/JSON-ответов, admin/status-эндпоинты и `wasmtime` для PoW DeepSeek.

### Порт по провайдерам

#### DeepSeek

Ядро `FreeDeepseekAPI`: auth-заголовки из `secrets/tokens.json` (`token`, `cookie`, `hif_*`, `wasm_url`); PoW
`wasm_solve` через `wasmtime`; `/api/v0/chat_session/create`; SSE `/api/v0/chat/completion`; форматтер промптов и
JSON-шим tool calls; модели `deepseek-chat`, `deepseek-reasoner`, `deepseek-chat-search`; OpenAI JSON/SSE. Внешний base
URL удалён.

#### Qwen

Профиль Playwright от `freeproxy-auth` (токен, cookies, Baxia); `POST /api/v2/chats/new`; SSE `POST /api/v2/chat/completions?chat_id=...`; обновление токена со страницы; tool calls и reasoning; OpenAI JSON/SSE. Node.js не нужен; браузер шлюза нужен только для Qwen WAF, у GLM — только для `login`.

#### GLM

Токены и подпись из референсных Python-скриптов; `captcha_verify_param` не генерируется
(captcha не решается, fail-closed); SSE `/api/v2/chat/completions`; prompt-шим для agent mode/tool calls. Go-процесс не
нужен, браузер — только вход; пула прогретых сессий нет, сбои уходят в общий circuit breaker.

### Готовность

- в `config/providers.json` нативные провайдеры используют синтетические `base_url` (`*.native`); внешних bridge-прокси нет (YandexGPT и demo Pollinations — обычные HTTP-провайдеры);
- остановка трёх upstream-проектов не влияет на `uv run freeproxy`; чат, стриминг и tool calls DeepSeek/Qwen/GLM работают через `/v1/chat/completions`, в т.ч. `coding`/`auto` из OpenCode; README/docs не требуют запускать три прокси-сервера.

### Текущий статус

- [x] Захват авторизации для browser store-провайдеров (GLM, Qwen, DeepSeek, Arena); Yandex вручную (`login yandex`);
  `wasmtime` для PoW DeepSeek; адаптеры DeepSeek (auth store, сессии, SSE, tool-шим), Qwen
  (Playwright page, WAF-safe fetch), GLM (HTTP-подпись, fail-closed, SSE, tool-шим); удалены конфигурация upstream-шлюза
  и её документация.

### Замечания по Qwen

- `src/freeproxy/native/qwen.py` держит одну страницу Playwright на процесс и сериализует запросы (`max_concurrency: 1`).
- Страница загружает `chat.qwen.ai`, получает `localStorage.token` и вызывает API через `page.evaluate`: Aliyun Baxia WAF отклоняет обычный HTTP; подставляются `baxia_headers` и cookies, ответ стримится экспортированной функцией страницы.
- Первый round-trip (токен, `chats/new`, completion до заголовков) ограничен `FIRST_RESPONSE_TIMEOUT_SECONDS` (90 с) или
  таймаутом провайдера; стрим использует idle-таймаут `timeout_ms`, при молчании — `503 upstream_unavailable`
  (`Qwen stream stalled`), reader отменяется, in-page handle сбрасывается.
- Модели — `GET /api/v2/models` только через запущенную страницу; `/v1/models` Playwright не запускает
  (тёплая страница — список аккаунта, иначе статический `MODELS`). Кэш `QwenService.models()` — 300 с под
  `asyncio.Lock`, повтор ошибки через ~30 с, последний удачный список сохраняется, фоновое обновление после чата.
- `404 model_not_found`; `unauthorized`/`Token has expired` (401/403) → `401 upstream_auth_error` с подсказкой
  `freeproxy-auth login qwen` и HITL `503 verification_required`; Aliyun punish → `503 upstream_waf_blocked`
  (`verification_reason=waf`, срез тела 300 символов). Очистка ограничена `CLEANUP_TIMEOUT_SECONDS` (5 с), ошибки
  подавляются.
- `release_profile()` ждёт `_request_lock` до 10 с, закрывает page/context/browser и ставит `_verification_paused`;
  `resume_profile()` снимает паузу, на паузе `_ensure_started()` отдаёт `503 verification_paused`. Ручная проверка:
  `uv run freeproxy-verify --provider qwen` или `FP_QWEN_HEADLESS=false` + `uv run freeproxy-auth login qwen`.

### Замечания по GLM

- `src/freeproxy/native/glm.py`: HMAC-SHA256-подпись, `/api/v2/chat/completions`, SSE-парсер Z.AI по edit-событиям; контент и reasoning буферизуются до финального кадра.
- Captcha/device-token solver удалён: native GLM fail-closed; captcha-ошибка non-parkable (`captcha`/`none`), следующий target уходит в fallback без HITL.
- Одноразовые chat ID на запрос, пула сессий нет; сбои WAF/HTTP, кроме verification, идут в общий circuit breaker.

### Известные пробелы

- Vision-изображения не портированы в Qwen/GLM: части с картинками сворачиваются в `[image]`.
- Qwen использует один аккаунт из `secrets/tokens.json`; multi-account round-robin не портирован.
- У GLM нет парсера tool calls для agent ultra/LoRA — общий JSON-шим.

Тесты мокают протоколы через `httpx.MockTransport`/фейковые транспорты; в CI реальный аккаунт не используется.

## Поток запроса

```text
POST /v1/chat/completions   (или /v1/responses)
  ├─ RequestContextMiddleware: X-Request-ID, security headers, access log
  ├─ authenticate: Bearer/X-API-Key → client_id (hash)
  ├─ enforce_client_limits: global RPM → daily → client RPM
  ├─ read_limited_body + JSON validation
  ├─ [/v1/responses] adapter: Responses → chat payload
  ├─ ModelRouter.resolve(model, forced_provider) (alias/namespace/bare)
  ├─ global concurrency slot
  └─ for each candidate:
       ├─ acquire provider slot (breaker, daily, RPM, semaphore)
       ├─ build OpenAI request (model, max_tokens, session)
       ├─ StreamingASGITransport → native ASGI (or external HTTP provider)
       ├─ 2xx + stream → ProxyStreamingResponse (+ Responses SSE)
       ├─ 2xx + JSON   → JSONResponse (+ Responses object)
       ├─ verification → broker: hold/async, release slots, retry
       ├─ 4xx client   → relay error
       └─ 429/5xx/net  → cooldown + next candidate
```

`/v1/responses` не дублирует routing, лимиты, retry и cleanup: он преобразует запрос в chat payload и передаёт его в `ProxyService.forward_translated` (как `chat()`). Конвертация JSON/SSE — чистые функции в `services/responses.py`.

## Egress-прокси

Транспорт провайдера может быть `ProxyPoolTransport` (`src/freeproxy/egress.py`), если включён `egress_proxy` и пул `FP_PROXY_*` активен. Без здоровых прокси — fail closed, direct-fallback нет; пул обслуживает только режим `off|egress|all`, login/captcha/OAuth/верификация идут мимо.

- HTTP-транспорты принимают HTTP(S) и SOCKS5 (`socks5`/`socks5h`); browser egress — только HTTP(S):
  `select(browser_only=True)` исключает SOCKS5, `playwright_proxy` на SOCKS5 падает. `freeproxy-auth`/`freeproxy-verify`
  — отдельные процессы без пула (`--no-proxy-server`); `login --cdp-url` — ручное исключение.
- `egress_browser` — только браузер шлюза Qwen/Arena (`egress_proxy` — HTTP control/catalog); без него браузер стартует
  с `--no-proxy-server`. `egress_allow_hosts` проверяется до выбора прокси: запрещённый хост → `EgressDestinationDenied`
  (`403 egress_destination_denied`) без изменения health/cooldown/breaker; native маппят через `native/common.py`.
- `egress_region` фильтрует endpoints по метке и sticky per `(provider_id, region, browser_only)`; HTTP и Playwright
  могут выбрать разные endpoints. Нет здорового endpoint'а в регионе — fail closed, без кросс-регионального fallback.
  Регион — операторская метка, не GeoIP. Детали: [egress-proxy.md](egress-proxy.md).

## Компоненты

| Модуль | Ответственность |
|---|---|
| `config.py` | pydantic-settings, `${ENV}`-подстановка, валидация провайдеров |
| `api/dependencies.py` | аутентификация, admin-доступ, клиентские лимиты |
| `rate_limit.py` | sliding window, UTC-квоты, композитный клиентский лимитер |
| `services/routing.py` | алиасы, namespace'ы, bare-модели, список моделей |
| `services/proxy.py` | валидация, retry/fallback, SSE, слоты, ошибки |
| `chat_sessions.py` | sticky-chat ключи, канонизация истории, registry/leases, JSON-хранилище |
| `providers/base.py`, `providers/http.py` | breaker, RPM/квота/concurrency, health, discovery; auth-заголовки, `/models`, `/health`, URL'ы |
| `egress.py` | opt-in пул HTTP(S)/SOCKS5-прокси: health-check, sticky, region/scheme-фильтр, cooldown, fail closed |
| `native/transport.py` | `StreamingASGITransport`: ответ на `http.response.start`, потоковая передача тела с back-pressure |
| `native/deepseek.py`, `native/pow.py` | DeepSeek: сессия, completion, SSE, tools, PoW WASM через `wasmtime` (`X-DS-PoW-Response`), OpenAI JSON/SSE |
| `native/qwen.py` | Qwen: Playwright page context, chat/SSE, tools |
| `native/glm.py` | GLM: подпись, completion, edit-SSE, tools; captcha не решается, без `captcha_verify_param` fail-closed |
| `native/giga.py` | GigaChat: OAuth-токен, tools→legacy functions, JSON/SSE translation, маппинг ошибок |
| `native/arena.py` | Arena.ai experimental: cookie-сессия, Playwright page fetch, Vercel-поток |
| `verification/` | детектор captcha/WAF/auth, single-flight broker, профили, CLI, audit |
| `middleware.py`, `logging.py`, `sanitize.py`, `metrics.py` | request ID, security headers, structured access log; redacted JSON/text formatters + bounded redacted `LogBuffer` для UI; `safe_url`/`safe_path`/`redact_text`; счётчики попыток/ошибок/токенов |
| `api/admin.py`, `services/admin_ops.py` | состояние, статистика, сброс, статус auth; общие операции `/admin` и `/ui` |
| `ui/`, `templates/ui/`, `static/ui/` | `/ui` роутер (сессии/CSRF/CSP, SSE test-chat), Jinja2-страницы и локальные CSS/JS без CDN и сборки |
| `auth/` | Playwright-захват токенов, token store, native export, encrypted profile export/import и audit log |

### Авторизация upstream'ов

`freeproxy-auth` — отдельный CLI, не часть горячего пути: Playwright открывает persistent-профиль, пользователь входит и
отправляет тестовое сообщение, CLI опрашивает localStorage/cookies/заголовки и пишет токены в `secrets/tokens.json`
(0600). Native читают store напрямую: DeepSeek — PoW/сессии, Qwen — cookies/Baxia, GLM — JWT и HTTP-подпись, Arena —
cookies `arena-auth-prod-v1.*`. GigaChat store не использует: OAuth по `GIGA_AUTH_KEY` /
`GIGA_CLIENT_ID`+`GIGA_CLIENT_SECRET` (TTL 30 минут). `scripts/run_upstreams.py` — deprecated-алиас, запускает
`freeproxy` (неизвестные аргументы — код `2`). Шлюз браузер не открывает и пароли не хранит; статус — `/admin/auth`.

HITL: native возвращает `verification_reason/action`, `verification/broker.py` создаёт in-memory сессию, `freeproxy-verify` открывает профиль после подтверждения. Детали: [verification.md](verification.md).

## Веб-интерфейс `/ui`

`/ui` — отдельный HTML/Jinja2-роутер (`src/freeproxy/ui/`) с JSON API `/ui/api/*`; не меняет `/v1/*` и `/admin/*`. Роуты
исключены из OpenAPI (`include_in_schema=False`), данные — из runtime-объектов и `services/admin_ops.py`. HTML/JSON/SSE
проходят ASGI middleware с CSP и security-заголовками только для `/ui*`, без буферизации потока. Сессии, CSRF и
throttling — в памяти процесса; cookie `fp_ui_session` (`HttpOnly`, `SameSite=Lax`, `Path=/ui`, `Secure` на HTTPS) несёт
случайный ID, авторизация и CSRF-токен — на сервере. Playground вызывает `POST /v1/chat/completions` через
`StreamingASGITransport` с первым клиентским ключом, нормализует SSE в `meta/delta/reasoning/usage/done/error`,
закрывает upstream/client в `finally`; ключи в браузер не попадают. `configure_logging` создаёт ограниченный ring buffer
(`deque(maxlen=500)`) для страницы логов: записи редактируются `sanitize.redact_text`, хранится только
`exception_type` без traceback, тела запросов не сохраняются. Stdout-форматтеры `JsonFormatter`/`TextFormatter` тоже
редактируют message, extras и traceback (`stack_info` — в `TextFormatter`) через `redact_text`; структурированные
`request_id`/`verification_id` сохраняются. Детали: [ui.md](ui.md).

## Слоты и streaming

`ProviderSlot` удерживается на всё время запроса, включая стрим, чтобы долгий SSE не обходил `max_concurrency`. При
HITL-верификации слоты освобождаются на время ожидания и берутся заново перед повтором
([verification.md](verification.md), [rate-limiting.md](rate-limiting.md#verification-и-слоты)); повтор после `complete`
— отдельная provider-попытка.

`ProxyStreamingResponse`: upstream-соединение и slot передаются в объект ответа; `__call__` в `finally` закрывает upstream и освобождает slot и общий слот при нормальном завершении и отмене клиентом.

Переход от шлюза к native идёт через `StreamingASGITransport` (`native/transport.py`), а не `httpx.ASGITransport`: ответ
возвращается на `http.response.start`, тело — чанками с back-pressure. Read-таймаут — `timeout_seconds` провайдера; фазы
connect у in-process транспорта нет, `FP_REQUEST_CONNECT_TIMEOUT_SECONDS` относится к сетевым клиентам. Health/discovery
используют свои per-request таймауты. Закрытие upstream-стрима (включая disconnect) отменяет задачу native-приложения.

Fallback возможен только **до** `http.response.start`, не до первого байта тела: после старта клиент получил HTTP 200 и терминальное событие `error`, повторять запрос через алиас нельзя.

## Sticky chat (opt-in)

`"chat_reuse": true` у native-провайдера `deepseek`, `qwen` или `glm` включает один upstream-чат на
`(provider, conversation_key)`. По умолчанию выключен; `true` у остальных провайдеров — ошибка конфигурации. Контракт,
echo, lease/`chat_busy`, хранилище, probe и изоляция — [providers/sticky-chat.md](providers/sticky-chat.md). Перед
включением — [probe](providers/sticky-chat.md): DeepSeek/Qwen `reuse_ok=true` и `context_ok=true`
(Qwen production-delta ещё `strategy=delta`); GLM fail-closed (`captcha_verify_param` не выдаётся).

- **Ключ/история:** явный `X-FreeProxy-Session`/`x-agent-session` приоритетен (очистка + хэш с identity клиента), иначе
  SHA-256 от identity и первого user-сообщения **без** модели/алиаса; сообщение <8 символов без заголовка → stateless
  без lease и `X-FreeProxy-Chat-Key`; анонимные клиенты Sticky chat не используют (identity — IP). История
  канонизируется без волатильных полей (`reasoning_content`, `refusal`); `covered_hash`/`reply_hash` — с солью; `plan`
  требует echo assistant-ответа прошлого хода, иначе новый чат и полный prompt; дельта — только если после echo идут
  user/tool-сообщения.
- **Провайдеры/commit/dirty:** DeepSeek — `chat_session_id`/`parent_message_id`; Qwen — `chat_id`/`parent_id`
  (`response.created.response_id`); GLM — `chat_id`, `id`/`current_user_message_id`/`current_user_message_parent_id`
  (предыдущий `id`, не `parser.message_id`). Streaming коммитится до `[DONE]`, non-streaming — после терминального кадра
  (без него `502 stream_incomplete` без коммита). Ошибка/обрыв/отмена, `stream_incomplete`, сбой открытия/`commit`
  (например, пустой `chat_id`), нет id продолжения → dirty → полный prompt. Новый чат также после смены auth epoch
  (только `freeproxy-auth login`; `freeproxy-verify` epoch не меняет), модели, `tools`, system/developer-prompt,
  расхождения истории и для legacy без `reply_hash`.
- **Хранилище/lease:** `secrets/chat_sessions.json` (`FP_CHAT_SESSIONS_FILE`), атомарно `0600` под общим advisory lock с
  token store; id, метаданные, salted-хэши, без prompt'ов/ответов; salt там же (целостность, не секретность); фоновая
  запись, `flush` на shutdown; process-local (1 worker), файл >8 MiB игнорируется, лимит `FP_CHAT_SESSION_MAX_ENTRIES`;
  eviction/reset **не удаляют** upstream-чат. Lease раньше `runtime.acquire()` и global permit, держится на весь target
  + retry/streaming (в `hybrid` — и HITL), освобождается в `finally`; занятый диалог → следующий target, на последнем
  `429 chat_busy` (`Retry-After` ≤30 с); busy не штрафует health/breaker/метрики.

## Лимиты и cooldown

- `SlidingWindowLimiter` — deque монотонных timestamp'ов на ключ; `DailyQuota` — `(UTC-дата, счётчик)`; `ClientLimiter` делает `preview` всех слоёв, затем `consume` без `await` между ними.
- `ProviderRuntime.acquire()` проверяет breaker и preview RPM/квоты, ждёт semaphore с таймаутом, после слота повторно проверяет и списывает лимиты: ожидание concurrency не сжигает квоту upstream'а.
- `CircuitBreaker`: `429` → cooldown по `Retry-After` (или 30 с), максимум 3600 с (`MAX_RETRY_AFTER_SECONDS`); `401/403` → 60 с; `5xx`/сеть → после 3 ошибок 15 с, затем экспоненциально до 300 с; успех сбрасывает.

## Конфигурация

`config/providers.json` — единственный реестр провайдеров, загружается один раз при старте; изменения требуют
перезапуска. Провайдер с `"native"` (`deepseek`, `giga`, `qwen`, `glm`, `arena`) обслуживается в процессе; `base_url` у
него — синтетический хост (`http://deepseek.native`, `http://giga.native`).

`Settings` читает `.env` и `FP_*`; GigaChat — `GIGA_*` (принимаются и `FP_GIGA_*`). Секреты upstream'ов в JSON не хранятся: `${ENV_VAR}` / `${ENV_VAR:-default}`. Без переменной и default старт падает без вывода значения.

## Модели

- Статические `models` — fallback и гарантия появления модели в UI при недоступном upstream; discovery в фоне дергает `/models` (`FP_MODEL_DISCOVERY_TTL_SECONDS`), после успеха `/v1/models` показывает только найденные модели, до первого успеха — статические.
- `known_models` — объединение статических и найденных ID; `/v1/models` показывает алиасы и namespaced ID, bare-модели принимаются, но не перечисляются; `FP_STRICT_MODELS=true` запрещает неизвестные bare-модели.

## Деплой

- По умолчанию bind `127.0.0.1`; портов `3001/3264/9655` нет. Удалённый доступ — только через reverse proxy с TLS и отдельной аутентификацией.
- Docker: `config/providers.docker.json`, writable mount `./secrets` для token store; образ содержит Chromium для Qwen. Arena в Docker-конфиге выключена (без видимого Chrome Cloudflare/reCAPTCHA блокирует запросы), Docker для неё не рекомендуется. См. `docker-compose.yml`.
- Один uvicorn-процесс достаточен; несколько воркеров считают in-memory лимиты отдельно. Для multi-worker нужен Redis (точка расширения — `ClientLimiter`/`SlidingWindowLimiter`).

## Точки расширения

- Новый OpenAI-совместимый upstream — объект в `providers`.
- Другой алгоритм лимитов — заменить `ClientLimiter`/`ProviderRuntime`; Redis/БД для квот — интерфейс `preview/consume`.
- Anthropic Messages — отдельный роутер и конвертер по образцу `api/responses.py` + `services/responses.py`; метрики Prometheus — endpoint на `Metrics.snapshot()`.
