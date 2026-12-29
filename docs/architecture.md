# Архитектура

Шлюз: один FastAPI-процесс: OpenAI-совместимые запросы к GLM/Qwen/DeepSeek/GigaChat/YandexGPT (+ экспериментальный Arena.ai). Внешних bridge/Node.js/Go в runtime нет; протоколы: `src/freeproxy/native/`, контракт Chat Completions прежний.

## Почему один процесс

Пять upstream-протоколов: GLM (подпись/edit-SSE/captcha fail-closed), Qwen (Playwright page для WAF/SSE), DeepSeek (PoW
`wasmtime`/сессии/SSE/tool shim), GigaChat (OAuth/`2xx`/OpenAI JSON+SSE), YandexGPT (OpenAI HTTP/`Api-Key`/model template). Arena.ai
выключен (`enabled: false`), local opt-in: `config/providers.local.json`, нарушает ToS; при непустом `tools` не маршрутизируется
(`supports_tools: false` исключаются, кроме demo с чисткой tools).

## Нативный порт

Native DeepSeek/Qwen/GLM: в одном `uv run freeproxy` на одном порту; сервисы `:3001`/`:3264`/`:9655` не нужны. Публичный OpenAI API/rate limits/алиасы/конфиг OpenCode прежние.

### Что переиспользовано

- `freeproxy-auth`: токены/cookies в `secrets/tokens.json`; клиентские ключи/rate limits/алиасы/маршрутизация/конфиг OpenCode.
- Обвязка SSE/JSON, admin/status, `wasmtime` для PoW DeepSeek.

### Порт по провайдерам

#### DeepSeek

Ядро `FreeDeepseekAPI`: auth-заголовки из `secrets/tokens.json` (`token`/`cookie`/`hif_*`/`wasm_url`); PoW `wasm_solve` (`wasmtime`);
`/api/v0/chat_session/create`; SSE `/api/v0/chat/completion`; форматтер промптов + JSON-шим tool calls; модели
`deepseek-chat`/`deepseek-reasoner`/`deepseek-chat-search`; OpenAI JSON/SSE; внешний base URL удалён.

#### Qwen

Playwright-профиль `freeproxy-auth` (токен/cookies/Baxia); `POST /api/v2/chats/new`; SSE `POST /api/v2/chat/completions?chat_id=...`; токен со страницы; tool calls/reasoning; OpenAI JSON/SSE. Node.js не нужен; браузер шлюза: только Qwen WAF, у GLM: только `login`.

#### GLM

Токены/подпись из референсных Python-скриптов; `captcha_verify_param` не генерируется (captcha не решается, fail-closed); SSE `/api/v2/chat/completions`; prompt-шим agent mode/tool calls. Go не нужен, браузер: только вход; пула прогретых сессий нет, сбои→общий circuit breaker.

### Готовность

- `config/providers.json`: native: синтетические `base_url` (`*.native`); внешних bridge нет (YandexGPT/demo Pollinations: HTTP).
- Остановка трёх upstream-проектов не влияет на `uv run freeproxy`; чат/стриминг/tool calls DeepSeek/Qwen/GLM через `/v1/chat/completions`, в т.ч. `coding`/`auto` OpenCode; README/docs не требуют трёх прокси.

### Текущий статус

- [x] Захват авторизации browser store (GLM/Qwen/DeepSeek/Arena); Yandex вручную (`login yandex`); `wasmtime` для PoW DeepSeek; адаптеры
  DeepSeek (store/сессии/SSE/tool-шим), Qwen (Playwright page, WAF-safe fetch), GLM (HTTP-подпись/fail-closed/SSE/tool-шим);
  конфигурация/документация upstream-шлюза удалены.

### Замечания по Qwen

- `src/freeproxy/native/qwen.py`: одна Playwright-страница на процесс, запросы сериализованы (`max_concurrency: 1`).
- Страница `chat.qwen.ai` берёт `localStorage.token`; API: `page.evaluate`: Aliyun Baxia WAF отклоняет HTTP; `baxia_headers`/cookies, ответ стримит функция страницы.
- Первый round-trip (токен/`chats/new`/completion до заголовков): `FIRST_RESPONSE_TIMEOUT_SECONDS` (90 с)/таймаут провайдера; стрим: idle `timeout_ms`, молчание→`503 upstream_unavailable` (`Qwen stream stalled`), reader отменён, in-page handle сброшен.
- Модели: `GET /api/v2/models` через страницу; `/v1/models` Playwright не запускает (тёплая страница: аккаунт, иначе `MODELS`). Кэш `QwenService.models()`: 300 с, `asyncio.Lock`, повтор ошибки ~30 с, последний удачный список, фон после чата.
- `404 model_not_found`; `unauthorized`/`Token has expired` (401/403)→`401 upstream_auth_error` + `freeproxy-auth login qwen` + HITL
  `503 verification_required`; Aliyun punish→`503 upstream_waf_blocked` (`verification_reason=waf`, срез тела 300 символов); очистка
  `CLEANUP_TIMEOUT_SECONDS` (5 с), ошибки подавлены.
- `release_profile()` ждёт `_request_lock` ≤10 с, закрывает page/context/browser, `_verification_paused`; `resume_profile()` снимает;
  пауза→`_ensure_started()` `503 verification_paused`. Вручную: `uv run freeproxy-verify --provider qwen` или `FP_QWEN_HEADLESS=false` +
  `uv run freeproxy-auth login qwen`.

### Замечания по GLM

- `src/freeproxy/native/glm.py`: HMAC-SHA256-подпись/`/api/v2/chat/completions`/SSE-парсер Z.AI по edit-событиям; контент/reasoning буферизуются до финального кадра.
- Captcha/device-token solver удалён: native GLM fail-closed; captcha-ошибка non-parkable (`captcha`/`none`), следующий target: fallback без HITL.
- Одноразовые chat ID на запрос, пула сессий нет; сбои WAF/HTTP (кроме verification)→общий circuit breaker.

### Известные пробелы

- Vision-изображения не портированы в Qwen/GLM: картинки→`[image]`.
- Qwen: один аккаунт из `secrets/tokens.json`; multi-account round-robin не портирован.
- GLM: нет парсера tool calls для agent ultra/LoRA: общий JSON-шим.

Тесты мокают протоколы через `httpx.MockTransport`/фейковые транспорты; в CI реальный аккаунт не используется.

## Поток запроса

```text
POST /v1/chat/completions   (или /v1/responses)
  ├─ RequestContextMiddleware: X-Request-ID, security headers, access log
  ├─ authenticate: Bearer/X-API-Key→client_id (hash)
  ├─ enforce_client_limits: global RPM→daily→client RPM
  ├─ read_limited_body + JSON validation
  ├─ [/v1/responses] adapter: Responses→chat payload
  ├─ ModelRouter.resolve(model, forced_provider) (alias/namespace/bare)
  ├─ global concurrency slot
  └─ candidates: acquire provider slot (breaker, daily, RPM, semaphore)
       ├─ build OpenAI request (model, max_tokens, session)
       ├─ StreamingASGITransport→native ASGI (or external HTTP provider)
       ├─ 2xx + stream→ProxyStreamingResponse (+ Responses SSE)
       ├─ 2xx + JSON→JSONResponse (+ Responses object)
       ├─ verification→broker: hold/async, release slots, retry
       ├─ 4xx client→relay error
       └─ 429/5xx/net→cooldown + next candidate
```

`/v1/responses` не дублирует routing/лимиты/retry/cleanup: запрос→chat payload→`ProxyService.forward_translated` (как `chat()`). JSON/SSE-конвертация: чистые функции `services/responses.py`.

## Egress-прокси

Транспорт: `ProxyPoolTransport` (`src/freeproxy/egress.py`) при `egress_proxy` и активном `FP_PROXY_*`. Без здоровых прокси: fail closed, direct-fallback нет; пул: только `off|egress|all`, login/captcha/OAuth/верификация мимо.

- HTTP-транспорты: HTTP(S)/SOCKS5 (`socks5`/`socks5h`); browser egress: только HTTP(S): `select(browser_only=True)` исключает SOCKS5, `playwright_proxy` на SOCKS5 падает. `freeproxy-auth`/`freeproxy-verify`: отдельные процессы без пула (`--no-proxy-server`); `login --cdp-url`: вручную.
- `egress_browser`: только браузер шлюза Qwen/Arena (`egress_proxy`: HTTP control/catalog); без него браузер `--no-proxy-server`.
  `egress_allow_hosts`: до выбора прокси: запрещённый хост→`EgressDestinationDenied` (`403 egress_destination_denied`) без
  health/cooldown/breaker; native маппят через `native/common.py`.
- `egress_region`: фильтр endpoints по метке, sticky per `(provider_id, region, browser_only)`; HTTP/Playwright могут выбрать разные endpoints; нет здорового в регионе: fail closed без кросс-регионального fallback. Регион: метка, не GeoIP. [egress-proxy.md](egress-proxy.md).

## Компоненты

|Модуль|Ответственность|
|---|---|
|`config.py`|pydantic-settings/`${ENV}`/валидация|
|`api/dependencies.py`|аутентификация/admin/клиентские лимиты|
|`rate_limit.py`|sliding window/UTC-квоты/клиентский лимитер|
|`services/routing.py`|алиасы/namespace'ы/bare-модели/список|
|`services/proxy.py`|валидация/retry/fallback/SSE/слоты/ошибки|
|`chat_sessions.py`|sticky-ключи/канонизация/registry/leases/JSON|
|`opencode.py`/`opencode_plugin.py`|лаунчер OpenCode: конфиг и управляемый sticky-плагин|
|`providers/base.py`/`providers/http.py`|breaker/RPM/квота/concurrency/health/discovery; auth-заголовки/`/models`/`/health`/URL'ы|
|`egress.py`|пул HTTP(S)/SOCKS5: health-check/sticky/region/scheme/cooldown/fail closed|
|`native/transport.py`|`StreamingASGITransport`: `http.response.start`, поток с back-pressure|
|`native/deepseek.py`/`native/pow.py`|DeepSeek: сессия/completion/SSE/tools/PoW WASM `wasmtime` (`X-DS-PoW-Response`)/OpenAI JSON+SSE|
|`native/qwen.py`|Playwright page context/chat/SSE/tools|
|`native/glm.py`|подпись/completion/edit-SSE/tools; captcha не решается, без `captcha_verify_param` fail-closed|
|`native/giga.py`|OAuth/tools→legacy functions/JSON/SSE/ошибки|
|`native/arena.py`|cookie-сессия/Playwright page fetch/Vercel-поток|
|`verification/`|детектор captcha/WAF/auth, single-flight broker, профили/CLI/audit|
|`middleware.py`/`logging.py`/`sanitize.py`/`metrics.py`|request ID/security headers/access log; redacted JSON/text + bounded `LogBuffer` UI; `safe_url`/`safe_path`/`redact_text`; счётчики попыток/ошибок/токенов|
|`api/admin.py`/`services/admin_ops.py`|состояние/статистика/сброс/auth; операции `/admin`/`/ui`|
|`ui/`/`templates/ui/`/`static/ui/`|`/ui` роутер (сессии/CSRF/CSP, SSE test-chat, `/ui/settings`, `/ui/auth`→`/ui/providers`), Jinja2-каркас + ES-модули/CSS без CDN/сборки|
|`auth/`|Playwright-захват/token store/native export/encrypted profile export/import/audit|

### Авторизация upstream'ов

`freeproxy-auth`: отдельный CLI вне горячего пути: Playwright + persistent-профиль, вход + тестовое сообщение, опрос
localStorage/cookies/заголовков→`secrets/tokens.json` (0600). Native читают store: DeepSeek: PoW/сессии, Qwen: cookies/Baxia, GLM:
JWT/HTTP-подпись, Arena: cookies `arena-auth-prod-v1.*`. GigaChat: OAuth `GIGA_AUTH_KEY`/`GIGA_CLIENT_ID`+`GIGA_CLIENT_SECRET` (TTL 30
минут), без store. `scripts/run_upstreams.py`: deprecated-алиас `freeproxy` (неизвестные аргументы: код `2`). Шлюз браузер не открывает,
пароли не хранит; статус: `/admin/auth`. HITL: native→`verification_reason/action`; `verification/broker.py`: in-memory сессия;
`freeproxy-verify` открывает профиль после подтверждения: [verification.md](verification.md).

## Веб-интерфейс `/ui`

`/ui`: HTML/Jinja2-роутер (`src/freeproxy/ui/`) с JSON API `/ui/api/*`; не меняет `/v1/*`/`/admin/*`. Роуты вне OpenAPI
(`include_in_schema=False`), данные: runtime + `services/admin_ops.py`. Шаблоны — каркас, состояния рисуют ES-модули
`static/ui/`; `/ui/settings` (тема/диагностика/экспорт), `/ui/auth` → `303 /ui/providers`. HTML/JSON/SSE: ASGI middleware с
CSP/security-заголовками только `/ui*`, без буферизации. Сессии/CSRF/throttling: в памяти; cookie `fp_ui_session`
(`HttpOnly`/`SameSite=Lax`/`Path=/ui`/`Secure` на HTTPS): случайный ID, авторизация/CSRF-токен: на сервере. «Чат» (бывший
Playground): `POST /v1/chat/completions` через `StreamingASGITransport` с первым клиентским ключом, SSE→`meta/delta/reasoning/usage/done/error`,
upstream/client закрыты в `finally`; ключи в браузер не попадают. `configure_logging`: ring buffer на фиксированном списке
слотов (500 записей), записи через `sanitize.redact_text`, только `exception_type` без traceback, тела не сохранены. Stdout
`JsonFormatter`/`TextFormatter` редактируют message/extras/traceback (`stack_info`: `TextFormatter`) через `redact_text`;
`request_id`/`verification_id` сохранены. [ui.md](ui.md).

## Слоты и streaming

`ProviderSlot` удерживается весь запрос, включая стрим (долгий SSE не обходит `max_concurrency`). HITL-верификация освобождает слоты на
ожидание и берёт заново перед повтором ([verification.md](verification.md), [rate-limiting.md](rate-limiting.md#verification-и-слоты));
повтор после `complete`: отдельная provider-попытка. `ProxyStreamingResponse`: upstream/slot в ответе; `__call__` в `finally` закрывает
upstream, освобождает slot и общий слот при завершении/отмене клиента.

Native: через `StreamingASGITransport` (`native/transport.py`), не `httpx.ASGITransport`: ответ на `http.response.start`, тело чанками с
back-pressure. Read-таймаут: `timeout_seconds`; connect у in-process нет, `FP_REQUEST_CONNECT_TIMEOUT_SECONDS`: сетевым клиентам.
Health/discovery: свои per-request таймауты. Закрытие upstream-стрима (включая disconnect) отменяет native-задачу. Fallback: только **до**
`http.response.start`, не до первого байта: после старта клиент получил HTTP 200 + событие `error`, повтор через алиас нельзя.

## Sticky chat

`"chat_reuse": true` у native `deepseek`/`qwen`/`glm`: один upstream-чат на `(provider, conversation_key)`; в поставляемых конфигах включён у
`deepseek`, опция по умолчанию выкл.; `true` у остальных: ошибка. Контракт/echo/lease/`chat_busy`/хранилище/probe/изоляция: [sticky-chat.md](providers/sticky-chat.md); перед включением:
probe: DeepSeek/Qwen `reuse_ok=true`/`context_ok=true` (Qwen production-delta `strategy=delta`); GLM fail-closed (`captcha_verify_param` не
выдаётся).

- **Ключ/история:** `X-FreeProxy-Session`/`x-agent-session` приоритет (очистка + хэш с identity), иначе SHA-256(identity + первое
  user-сообщение) **без** модели/алиаса; <8 символов без заголовка→stateless, без lease/`X-FreeProxy-Chat-Key`;
  `X-FreeProxy-Stateless: 1|true`→stateless; анонимные (identity=IP) — только с явным session-заголовком. История без волатильных (`reasoning_content`/`refusal`); `covered_hash`/`reply_hash` с солью; `plan` требует echo assistant
  прошлого хода, иначе новый чат + полный prompt; дельта: только если после echo user/tool-сообщения.
- **Провайдеры/commit/dirty:** DeepSeek: `chat_session_id`/`parent_message_id`; Qwen: `chat_id`/`parent_id`
  (`response.created.response_id`); GLM: `chat_id`/`id`/`current_user_message_id`/`current_user_message_parent_id` (предыдущий `id`, не
  `parser.message_id`). Streaming commit до `[DONE]`, non-streaming: после терминального кадра (без него `502 stream_incomplete` без
  коммита). Ошибка/обрыв/отмена/`stream_incomplete`/сбой открытия или `commit` (пустой `chat_id`)/нет id→dirty→полный prompt. Новый чат
  также: смена auth epoch (только `freeproxy-auth login`; `freeproxy-verify` не меняет), модель/`tools`/system/developer-prompt, расхождение
  истории, legacy без `reply_hash`.
- **Хранилище/lease:** `secrets/chat_sessions.json` (`FP_CHAT_SESSIONS_FILE`): атомарно `0600` под общим advisory lock с token store;
  id/метаданные/salted-хэши без prompt/ответов; salt там же (целостность, не секретность); фоновая запись, `flush` на shutdown;
  process-local (1 worker), >8 MiB игнорируется, лимит `FP_CHAT_SESSION_MAX_ENTRIES`; eviction/reset **не удаляют** upstream-чат. Lease до
  `runtime.acquire()`/global permit, на весь target + retry/streaming (в `hybrid` и HITL), `finally`; занятый диалог→следующий target, на
  последнем `429 chat_busy` (`Retry-After` ≤30 с); busy не штрафует health/breaker/метрики.

## Лимиты и cooldown

- `SlidingWindowLimiter`: deque монотонных timestamp на ключ; `DailyQuota`: `(UTC-дата, счётчик)`; `ClientLimiter`: `preview` слоёв, затем `consume` без `await`.
- `ProviderRuntime.acquire()`: breaker + preview RPM/квот, semaphore с таймаутом, после слота повторная проверка/списание: ожидание concurrency квоту upstream не жжёт.
- `CircuitBreaker`: `429`→`Retry-After` (или 30 с), ≤3600 с (`MAX_RETRY_AFTER_SECONDS`); `401/403`→60 с; `5xx`/сеть→после 3 ошибок 15 с, экспоненциально до 300 с; успех сбрасывает.

## Конфигурация

`config/providers.json`: единственный реестр, загружается раз при старте; изменения: перезапуск. Провайдер с `"native"` (`deepseek`/`giga`/`qwen`/`glm`/`arena`): в процессе; `base_url`: синтетический хост (`http://deepseek.native`/`http://giga.native`).

`Settings` читает `.env` и `FP_*`; GigaChat: `GIGA_*` (принимаются `FP_GIGA_*`). Секреты upstream'ов в JSON не хранятся: `${ENV_VAR}`/`${ENV_VAR:-default}`. Без переменной и default старт падает без вывода значения.

## Модели

- Статические `models`: fallback/гарантия модели в UI при недоступном upstream; discovery в фоне дёргает `/models` (`FP_MODEL_DISCOVERY_TTL_SECONDS`), после успеха `/v1/models`: только найденные, до первого успеха: статические.
- `known_models`: статические + найденные ID; `/v1/models`: алиасы/namespaced ID, bare-модели принимаются, не перечисляются; `FP_STRICT_MODELS=true` запрещает неизвестные bare-модели.

## Деплой

- По умолчанию bind `127.0.0.1`; портов `3001`/`3264`/`9655` нет. Удалённый доступ: только reverse proxy с TLS и отдельной аутентификацией.
- Docker: `config/providers.docker.json`, writable mount `./secrets` для token store; образ содержит Chromium для Qwen. Arena в Docker-конфиге выключена (без видимого Chrome Cloudflare/reCAPTCHA блокирует), Docker для неё не рекомендуется. См. `docker-compose.yml`.
- Один uvicorn-процесс достаточен; несколько воркеров считают in-memory лимиты отдельно. Multi-worker: Redis (`ClientLimiter`/`SlidingWindowLimiter`).

## Точки расширения

- Новый OpenAI-совместимый upstream: объект в `providers`.
- Другой алгоритм лимитов: `ClientLimiter`/`ProviderRuntime`; Redis/БД для квот: `preview/consume`.
- Anthropic Messages: роутер + конвертер по образцу `api/responses.py`/`services/responses.py`; Prometheus: endpoint на `Metrics.snapshot()`.
