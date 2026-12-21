# API

OpenAI-совместимый API: `/v1/chat/completions`, stateless `/v1/responses` (JSON/SSE), `/v1/models`, `/health`, `/readyz`, `/admin/*`. Base URL: `http://127.0.0.1:8080`.

Авторизация: `/v1/*`, `/admin/*`; публичные — `/health`, `/readyz`. Swagger — `/docs`, OpenAPI — `/openapi.json`, UI — `/ui` (admin key/loopback, вне OpenAPI; [ui.md](ui.md)).

## Авторизация

Ключ `FP_API_KEYS` (≥16 символов): `Authorization: Bearer <key>` или `X-API-Key: <key>`.
Запрещены placeholder-префиксы (регистронезависимо): `replace-with`, `replace_with`, `replaceme`, `changeme`,
`change-me`, `your-`, `your_`, `<`, `sk-your-`, `sk-test-`, `sk-placeholder-`; префиксно (`sk-your-...` отклоняется,
`sk-live-...` проходит); `FP_ADMIN_API_KEY` — то же.
Заглушка → `Settings`/шлюз падает с `FP_API_KEYS contains a public placeholder` без вывода значения.
`freeproxy-up --force-env` пересоздаёт `.env` с backup, не чиня placeholder в process environment; существующий реальный
`FP_ADMIN_API_KEY` при этом ротируется (новый сгенерированный ключ, admin-защита сохраняется, keyless не включается).

Пустой `FP_API_KEYS` + `FP_ALLOW_ANONYMOUS=true`: без проверки ключа, только loopback (`localhost`, `127.0.0.1`, `::1`);
сеть — `FP_API_KEYS`. Неверный/нет ключа → `401`:

```json
{"error":{"message":"Invalid or missing API key","type":"authentication_error","code":"invalid_api_key","param":null}}
```

Админка: `/admin/*` при `FP_ADMIN_API_KEY` — `X-Admin-Key`/Bearer; без ключа `403`, пока не `FP_LOCAL_UI=1` (тогда
loopback); без `FP_ADMIN_API_KEY` POST при `FP_LOCAL_UI=1` требует `X-FreeProxy-Admin: true`. `uv run freeproxy-up` на свежем `.env`/пустом
`FP_ADMIN_API_KEY` на безопасном loopback по умолчанию включает keyless UI (`FP_LOCAL_UI=1`) и открывает его в браузере; существующий
реальный `FP_ADMIN_API_KEY` сохраняется, а `--keyless-ui` явно очищает его с бэкапом и пишет `FP_LOCAL_UI=1` (отказ при непустом ключе в process
env или явном ложном `FP_LOCAL_UI`, без `--force` — на не-loopback/trust-proxy); `--force-env` с существующим реальным admin key ротирует
его и сохраняет admin-защиту, keyless не включает. Для admin-key UI оставьте/задайте ключ и
`FP_LOCAL_UI=false`, запускайте `uv run freeproxy` напрямую. `Forwarded`/`X-Forwarded-For`
→ блок даже от reverse proxy с loopback; reverse proxy/общий хост — всегда `FP_ADMIN_API_KEY` и `FP_LOCAL_UI=false`. Keyless loopback:
`GET`/`HEAD`/`OPTIONS` только loopback и loopback `Host`; чужой `Origin`/`Origin: null` → `403`; `Origin` =
`scheme://Host[:port]` запроса (`X-Forwarded-Proto` игнорируется). CORS (`FP_CORS_ORIGINS`) — только клиентский API:
`/admin`, `/admin/*`, `/ui`, `/ui/*` без CORS-заголовков, включая preflight `OPTIONS` и ранние `413`/`408`.

## `POST /v1/chat/completions`

JSON/SSE (`stream: true`). Минимальный запрос:

```json
{"model":"auto","messages":[{"role":"user","content":"Привет!"}]}
```

| Поле | Тип | Описание |
|---|---|---|
| `model` | string | alias (`auto`, `coding`, ...) или `provider/model`; default `auto` |
| `messages` | array | обязателен: непустой массив OpenAI-сообщений |
| `stream` | bool | `true` → `text/event-stream` |
| `max_tokens` / `max_completion_tokens` | int | ≤ `FP_MAX_OUTPUT_TOKENS`; default `FP_DEFAULT_MAX_TOKENS` |
| `tools`, `tool_choice` | array/object | принимаются; native — prompt-shim, **кроме Arena** (непустой `tools` исключает; `tools: []` не фильтрует); демо-провайдер вычищает tools |
| `temperature`, `top_p`, `stop`, ... | любые | пробрасываются без изменения |

Неизвестные поля — в upstream; валидируются сообщения, `model`, `stream`, лимиты выхода.

### Non-streaming

```bash
curl http://127.0.0.1:8080/v1/chat/completions -H "Authorization: Bearer <key>" -H "Content-Type: application/json" -d '{"model":"coding","messages":[{"role":"user","content":"Напиши fizzbuzz на Python"}],"max_tokens":512}'
```

Ответ — OpenAI JSON; `choices`, `tool_calls`, `reasoning_content`, `usage` не переупаковываются.

### Streaming

```bash
curl -N http://127.0.0.1:8080/v1/chat/completions -H "Authorization: Bearer <key>" -H "Content-Type: application/json" -d '{"model":"auto","messages":[{"role":"user","content":"Расскажи про FastAPI"}],"stream":true}'
```

```text
data: {"id":"...","object":"chat.completion.chunk",...}

data: [DONE]
```

SSE-байты без пересборки. Ошибка upstream до первого байта → JSON ошибки со статусом; после старта fallback нет.

`200` с не-SSE телом (HTML логина/WAF, текст) или inline error envelope без контента → `401`/`429`/`502` по
коду/сообщению, не пустой успех; `200` без фреймов контента, reasoning/finish → `502 upstream_error`.

Обрыв стрима → терминальное событие и закрытие:

```text
event: error
data: {"error":{"message":"Upstream stream was interrupted","type":"upstream_error","code":"stream_interrupted","param":null,"provider":"glm"}}
```

Коды: `stream_interrupted` (обрыв чтения), `stream_too_large` (`FP_MAX_UPSTREAM_BYTES`), `stream_empty` (200 SSE без
данных), `stream_incomplete` (clean EOF без `[DONE]`/`finish_reason`), `stream_error` (inline error-кадр). Валидный
`finish_reason` без `[DONE]` — норма.

### Принудительный провайдер

`X-FreeProxy-Provider: qwen` сужает alias до провайдера: нет в alias → `404 model_not_found`; namespaced (`glm/...`) с
другим провайдером → `400`.

### Сессия и Sticky chat

`X-FreeProxy-Session`/`x-agent-session`: явный приоритет, ASCII-очистка `[A-Za-z0-9._:-]`, обрезка до 128, хэш с identity
клиента (одинаковый заголовок не смешивает). Без заголовка session id для провайдерского `session_header`
(`derive_session_id`) — `fp-<hash>` из client_id, requested model/alias и первого user-сообщения (смена `auto`/`coding` даёт другой id);
conversation key Sticky chat считается отдельно и модели/алиас не включает (см. ниже).

`X-FreeProxy-Stateless: 1|true` (case-insensitive) — принудительно stateless на запрос: без conversation key, lease,
`X-FreeProxy-Chat-Key` и reuse; клиентский заголовок, upstream не пересылается.

`chat_reuse: false` (default опции; в поставляемых конфигах `true` у native `deepseek`): native stateless, новая upstream-сессия на запрос, заголовок не пересылается, история — в `messages`.

`"chat_reuse": true` (`deepseek`, `qwen`, `glm`): conversation key, один закреплённый upstream-чат:

- SHA-256(identity клиента + первое user-сообщение) **без** модели/алиаса; смена алиаса сохраняет чат при той же
  upstream-модели, смена модели — новый чат с полным prompt.
- первое user-сообщение <8 символов без заголовка → stateless; anonymous (`FP_ALLOW_ANONYMOUS=true`, identity по IP)
  Sticky chat используют только с явным `X-FreeProxy-Session`/`X-Agent-Session`; без него — stateless и без `X-FreeProxy-Chat-Key`.
- клиент возвращает assistant-ответ прошлого хода (salted `reply_hash`); без echo/несовпадение → новый чат с полным prompt.

Lease сериализует диалог на target (retry, streaming): занят + следующий target → туда; занят последний → `429 chat_busy`,
`Retry-After` ≤30 с. Busy не влияет на health/breaker/метрики. `X-FreeProxy-Chat-Key` — только шлюз↔native.

Sticky chat не изолирует тенантов (один API key — один trust domain); shared-key/multi-agent — уникальный `X-Agent-Session`
на агента/диалог (fallback по первому сообщению — удобство, не изоляция). `chat_sessions.json` — общий LRU на процесс;
один клиент вытесняет чужие, старые upstream-чаты при eviction/replace/reset не удаляются. Salted-хэши — целостность, не
секретность: salt в том же файле, prompt/ответ не скрыты; защищайте store (`secrets/`, `0600`). `freeproxy-auth clear`
store не удаляет.

Жизненный цикл: первый ход — полный prompt, следующий — delta-prompt с `parent_message_id` (Qwen: `parent_id` из
`response.created.response_id`; GLM: браузерные `id`/`current_user_message_id`, предыдущий `id` в
`current_user_message_parent_id`). Streaming коммитится до `[DONE]`; ошибка/обрыв/отмена/`stream_incomplete` → dirty.
Non-streaming clean EOF без терминального кадра → `502 stream_incomplete` без коммита. Полный prompt — при смене auth
epoch (только новый `freeproxy-auth login`; `freeproxy-verify` epoch не меняет), dirty/оборванном ходе, смене модели,
`tools`, system/developer-prompt, расхождении истории.

Перед `chat_reuse` — [probe](providers/sticky-chat.md): DeepSeek/Qwen требуют `reuse_ok=true`/`context_ok=true`; Qwen
production: `strategy=delta` (upstream `t2t` может принять chat без истории). GLM fail-closed: `captcha_verify_param` не
выдаётся, captcha не обходится.

### Заголовки ответа

```text
X-Request-ID: 5f0c...
X-FreeProxy-Provider: glm
X-FreeProxy-Model: glm-4.7
X-FreeProxy-Route: glm/glm-4.7
X-FreeProxy-Requested-Model: auto
X-FreeProxy-Fallback: false
X-FreeProxy-Chat-Reused: true      # native + chat_reuse, только streaming
X-RateLimit-Profile: balanced
X-FreeProxy-Verification: ver_abc123        # только при verification_required
X-FreeProxy-Verification-Reason: captcha  # captcha|waf|auth|waf_ip
X-RateLimit-Limit: 30
X-RateLimit-Remaining: 29
Retry-After: 60          # 429/503
```

В streaming дополнительно `Cache-Control: no-cache`, `X-Accel-Buffering: no`.

`X-FreeProxy-Fallback: true` — не первый кандидат alias; `X-FreeProxy-Fallback`/`X-FreeProxy-Provider` — по фактическому
списку target'ов после фильтрации (Arena исключается с непустым `tools`; `arena-ai` начинается с Qwen).
`404 model_not_found` провайдера → следующий target до старта стрима.

`X-FreeProxy-Chat-Reused: true|false` — только streaming, успешный native target с `"chat_reuse": true` для Sticky chat;
`true` — продолжен чат, `false` — полный prompt. В JSON нет; экспонируется при `FP_CORS_ORIGINS` (`expose_headers`).

## `POST /v1/responses`

Stateless OpenAI Responses API (Codex CLI, `wire_api = "responses"`): запрос → chat completions (routing/лимиты/retry),
ответ → Responses; JSON/SSE (`stream: true`).

```json
{"model":"auto","input":"Привет!"}
```

| Поле | Тип | Описание |
|---|---|---|
| `model` | string | alias или `provider/model`; default `auto` |
| `input` | string \| array | строка или массив items (`message`, `function_call`, `function_call_output`, `custom_tool_call`, `custom_tool_call_output`, `reasoning`) |
| `instructions` | string | ведущее system-сообщение |
| `stream` | bool | `true` → SSE с событиями Responses |
| `max_output_tokens` | int | маппится в `max_tokens`; ≤ `FP_MAX_OUTPUT_TOKENS` |
| `temperature`, `top_p` | number | пробрасываются |
| `tools` | array | `function`/`custom` → chat tools |
| `tool_choice` | string \| object | `auto`/`none`/`required` или конкретная функция |
| `text.format` | object | `json_schema`/`json_object` → `response_format` |

Ответ — `response` (`object: "response"`, `status: "completed"`, `output[]`: `message`/`function_call`/`custom_tool_call`;
`usage`: `input_tokens`/`output_tokens`/`total_tokens`).

SSE (`stream: true`), монотонный `sequence_number`: `response.created`, `response.output_item.added`,
`response.output_text.delta`, `response.output_text.done`, `response.output_item.done` (включая
`function_call`/`custom_tool_call`), терминальное `response.completed`. Ошибка upstream → `error` (flat
`code`/`message`/`param` + вложенный `error` для старых клиентов) и `response.failed` с `response.error`; после ошибки
`response.completed` нет. `include` advisory: `reasoning.encrypted_content` и неизвестные значения игнорируются; encrypted
reasoning не создаётся/не хранится.

### Ограничения stateless-режима

`400` с `code`: `store: true`, `previous_response_id`, `conversation`, `background` — серверное состояние
(`unsupported_store`, `unsupported_previous_response_id`, …); image/audio/file input (`unsupported_image_input`, …);
встроенные/серверные инструменты, кроме `function`/`custom` (`unsupported_tool_type`). История — в `input`.

## `GET /v1/models`

Пример: `curl -H "Authorization: Bearer <key>" http://127.0.0.1:8080/v1/models`.

```json
{"object":"list","data":[
  {"id":"auto","object":"model","created":0,"owned_by":"freeproxy","provider":"auto","routing":["deepseek/deepseek-chat","qwen/qwen3.7-max","glm/glm-5.3-flash"]},
  {"id":"glm/glm-4.7","object":"model","created":0,"owned_by":"glm","provider":"glm","root":"glm-4.7"}
]}
```

`GET /models` — alias без `/v1`. После успешного фонового discovery — только модели upstream'а, до успеха — статический список.
Alias'ы и маршрутизация принимают настроенные ID.

Алиасы, провайдеры и модели без клиента: `uv run freeproxy-models` (`--json`, `--no-network`, `--provider`, `--aliases`;
`--provider`/`--aliases` взаимоисключающие); подробнее — [README](../README.md#модели-и-алиасы). Ошибка: `--json` →
`{"ok": false, "error": ...}` с тем же exit code, без `--json` — текст. `--json` ASCII-safe (`\uXXXX`); на не-UTF консоли
непредставимые символы → `?` в stdout, `\uXXXX` в stderr; полный текст — с `chcp 65001` или `PYTHONIOENCODING=utf-8`.

## Операционные endpoints

### `GET /health`

```json
{"status":"ok","service":"FreeProxyAPI","version":"0.1.0","environment":"local","uptime_seconds":42.1,"providers":7,"paused":false}
```

`providers` — число configured provider runtime'ов, включая выключенные; в стандартном `config/providers.json` их 7.

### `GET /readyz`

Health URL включённых провайдеров: `200`, если готов хотя бы один, иначе `503`.

```json
{"status":"ready","rate_limit_profile":"balanced","providers":{"glm":{"ok":true},"qwen":{"ok":true},"deepseek":{"ok":false},"giga":{"ok":false}}}
```

Публичный `/readyz`: только включённые, без кодов/латентности/режима upstream'ов (детали — `/admin/status`). Пауза →
`503`, `status: paused`, `Cache-Control: no-store`, без `providers`; upstream'ы не опрашиваются.

### Пауза шлюза

UI `POST /ui/api/gateway-pause`: UI-сессия + CSRF (admin-ключ — вход; loopback — сессия `/ui`; CSRF всегда). Флаг в памяти
процесса: по умолчанию off, сброс при перезапуске, не общий для worker'ов. Новые клиентские запросы (`/v1`, `/v1/*`,
`/chat/completions`, `/responses`, `/models`) → `503`, `Retry-After: 30`, `Cache-Control: no-store`:

```json
{"error":{"message":"Gateway is paused by the operator","type":"service_unavailable_error","code":"gateway_paused","param":null}}
```

Похожие не-клиентские (`/v10`, `/v1alpha`) не блокируются; начатые стримы не обрываются. Работают `/ui`, `/ui/*`,
`/health`, `/admin/*`, `/docs`; `/health` — `200` (`"paused": true`), `/readyz` — `503` (`status: paused`, `no-store`, без `providers`).

## Админка

Admin-ключ или `FP_LOCAL_UI=1` с loopback; доступ/CSRF/`Origin` — в [Авторизация](#авторизация).

| Метод | Путь | Что возвращает |
|---|---|---|
| `GET` | `/admin/status` | конфиг без секретов, лимиты, провайдеры, egress |
| `GET` | `/admin/providers` | health, breaker, RPM, concurrency, egress |
| `GET` | `/admin/stats` | счётчики запросов/ошибок/токенов |
| `GET` | `/admin/limits` | клиентские лимиты (хэши ключей) |
| `POST` | `/admin/rate-limit-profile` | временно `safe`/`balanced`/`max`; `restart_required` |
| `GET` | `/admin/auth` | токены без значений; пути `store`/`repos` |
| `GET` | `/admin/verifications` | сессии ручной верификации (`status`, `provider`, `limit`) |
| `GET` | `/admin/verifications/{id}` | детали, инструкция, команда |
| `POST` | `/admin/verifications/{id}/prepare` | `awaiting_human`; освободить профиль Qwen/Arena |
| `POST` | `/admin/verifications/{id}/complete` | завершить, разбудить waiters |
| `POST` | `/admin/verifications/{id}/cancel` | отменить сессию |
| `POST` | `/admin/auth/export` | повторный экспорт native-файлов |
| `POST` | `/admin/providers/{id}/reset` | сброс breaker/RPM/суточной квоты и sticky-chat записей |
| `POST` | `/admin/limits/reset` | сброс клиентских лимитов |

`GET /admin/auth` отдаёт `store` и `repos` (`deepseek`, `qwen`, `glm`) через `safe_path` (CWD, `~/...` под home, иначе
basename — без абсолютного префикса); `POST /admin/verifications/{id}/prepare` возвращает `profile_dir`/`store_path`
(`profile` и плоскими полями) для CLI.

`GET /admin/status` и `/admin/providers` содержат `egress_proxy`:

```json
{"enabled":true,"mode":"egress","endpoints":[
  {"index":0,"safe_url":"http://proxy.example:8080","scheme":"http","region":"eu","healthy":true,"latency_ms":42.5,"failures":0,"cooldown_remaining":0.0,"last_error":null}
]}
```

`mode`: `off`/`egress`/`all`; `safe_url` без userinfo (`http://`, `https://`, `socks5://`, `socks5h://`), `scheme` дублирует
её; `username`/`password`/credential-bearing `httpx_proxy` не попадают; `region` — метка `FP_PROXY_REGIONS` или `null`;
SOCKS5 — только HTTP, browser egress требует HTTP(S). Без пула: `enabled=false`, `mode` из настроек, пустые `endpoints`;
`last_error` — безопасная причина без URL/traceback.

HTTP admin отдаёт в `egress_proxy` только `enabled`/`mode`/`endpoints`; остальное (`configured`/`providers`/`provider_policies`/`regions`/`error`)
— CLI `freeproxy-status` из `.env` и `config/providers.json` ([«Egress-политика в CLI»](#egress-политика-в-cli)); режимы,
регионы, переменные, диагностика — [egress-proxy.md](egress-proxy.md).

В `providers` (`/admin/status`, `/admin/providers`) поля egress-политики:

```json
{"egress_proxy":true,"egress_browser":false,"egress_allow_hosts":["chat.example.com","*.example.com"],"egress_region":"eu"}
```

`egress_proxy` — HTTP через пул; `egress_browser` — Playwright native Qwen/Arena требует `egress_proxy: true`, только
`native: qwen`/`native: arena`; при `false` браузер идёт с `--no-proxy-server`. `egress_allow_hosts` — allowlist или
`null` (все хосты); пустой запрещён; несовместим с `egress_browser: true`. `egress_region` — регион или `null`: только
endpoints с меткой, без кросс-регионального fallback. Вне allowlist:

```json
{"error":{"message":"Egress destination 'denied.example' is not allowed by the provider allowlist","type":"permission_error","code":"egress_destination_denied","param":null,"hint":"Add the destination host to the provider's egress_allow_hosts in config/providers.json, or set egress_allow_hosts to null to allow every host."}}
```

Прямого fallback нет, прокси не выбирается/не штрафуется; alias может перейти к следующему target. Подробности:
[egress-proxy.md](egress-proxy.md#allowlist-назначений). Пример: `curl http://127.0.0.1:8080/admin/status -H "X-Admin-Key: <admin-key>"`.

## Egress-политика в CLI

`freeproxy-status --json` локально собирает `egress_proxy` из `.env`/`config/providers.json`: `mode` (`off`/`egress`/`all`),
`configured` (валидные proxy URL), `providers` (opted-in id), `provider_policies` (`id`, `allow_hosts`, `region`, `browser`,
`auth`), `regions` (`safe_url -> region`), `error` (ошибка/`null`). `freeproxy-check` использует общие настройки, egress не печатает.

Формат `provider_policies`: `{"id": "glm", "allow_hosts": null, "region": "eu", "browser": false, "auth": "direct"}`.

`auth` всегда `"direct"`: `freeproxy-auth`/`freeproxy-verify` — отдельные CLI без пула, свой браузер с `--no-proxy-server`;
`freeproxy-auth login <provider> --cdp-url` — ручное исключение. `browser` — только браузер шлюза Qwen/Arena и `egress_browser`.

## Ошибки

```json
{"error":{"message":"Human readable message","type":"invalid_request_error","code":"invalid_request_error","param":null,"provider":"glm","hint":"Optional actionable suggestion"}}
```

`hint` опционален (`401` → ключ из `FP_API_KEYS`; `404` → `GET /v1/models`; `429` → повторить после `retry_after`; `503` →
auth и `freeproxy-doctor`); клиенты могут его игнорировать.

| HTTP | `code` | Когда |
|---:|---|---|
| 400 | `invalid_request_error` | пустые `messages`, невалидный JSON, `Content-Type` не JSON, конфликт provider-заголовка |
| 400 | `max_tokens_too_large` | `max_tokens` выше лимита шлюза |
| 401 | `invalid_api_key` | ключ отсутствует/неверен |
| 402 | код upstream (например, `quota_exhausted`) | upstream сообщил об исчерпании квоты/нужен платный тариф; шлюз добавляет `hint`, `Retry-After` сохраняется |
| 403 | `admin_forbidden` | нет доступа к `/admin/*` |
| 404 | `model_not_found` | неизвестный namespace/model |
| 404 | `provider_not_found` | неизвестный provider в admin reset |
| 408 | `request_timeout` | истёк `FP_BODY_READ_TIMEOUT_SECONDS` при чтении тела |
| 413 | `payload_too_large` | тело > `FP_MAX_BODY_BYTES` |
| 413 | `request_too_many_chunks` | chunked-тело >10 000 фрагментов |
| 422 | `validation_error` | FastAPI-валидация служебных endpoint'ов |
| 429 | `rate_limit_exceeded` | клиентский/провайдерский лимит |
| 429 | `chat_busy` | диалог `(provider, conversation_key)` занят; `Retry-After` ≤30 с; не ошибка upstream |
| 500 | `internal_error` | непредвиденная ошибка (детали в логе) |
| 502 | `upstream_error` | upstream вернул не-JSON/битый ответ |
| 503 | `verification_required` | ручная captcha/WAF/auth-проверка (`code`: `captcha_required`, `waf_challenge`, `auth_required`) |
| 503 | `browser_unavailable` | локальный браузер/Playwright не запустился (Qwen); подсказка `uv run playwright install chromium`, без HITL-сессии |
| 503 | `provider_unavailable` | кандидаты недоступны/в cooldown |
| 503 | `provider_busy` | нет слота concurrency |
| 503 | `gateway_busy` | нет общего слота |
| 503 | `gateway_paused` | пауза оператора; новые клиентские запросы — `503` |

`408`: HTTP/1.x закрывает соединение (`Connection: close`), HTTP/2 терминируется на reverse proxy (stream закрывается/reset).

`4xx` upstream (кроме 401/403/408/429) → его статус/тело; для `402`/`429` сохраняется `Retry-After`. `401/403`,
captcha/WAF в `hybrid`/`async` → `503 verification_required` с `verification.id` и `X-FreeProxy-Verification*`; в `off` —
legacy `provider_unavailable`/fallback.

Non-parkable (`provider_not_configured`, `waf_ip`, `env_config`, `wait`, `none`) сессию не создают и не удерживают запрос
на `FP_VERIFICATION_HOLD_SECONDS`: `provider_not_configured` (нет токена/кредов) сразу даёт fallback или `503` без
HITL-сессии и без 90-секундного ожидания. На следующем target шлюз пишет реальный
upstream-статус в breaker/metrics и продолжает fallback (`429` cooldown по `Retry-After`), поэтому 401/403/captcha/WAF
могут раствориться в успехе другого провайдера; на последнем target — `503 verification_required` без `verification.id`.
`browser_unavailable` (Qwen) — не verification-сигнал: запрос не паркуется, возвращается `503` с подсказкой
`uv run playwright install chromium` или выполняется fallback.

Пример `verification_required`:

```json
{"error":{"message":"Provider 'qwen' requires manual verification: captcha challenge","type":"verification_required","code":"captcha_required","param":null,"provider":"qwen","hint":"Run `uv run freeproxy-verify --provider qwen` and complete the challenge manually in the opened browser profile.","verification":{"id":"ver_abc123","reason":"captcha","action":"browser_captcha","status":"pending","expires_at":"2026-12-04T19:10:00Z","command":"uv run freeproxy-verify --session ver_abc123","instruction":"Откройте профиль ..."}}}
```

Повторите запрос после сессии; `Retry-After` — минимальная пауза. Для `waf_ip`, `provider_not_configured` и GigaChat
`command`/`id` могут быть `null` (сессии нет). Подробно: [verification.md](verification.md).

## OpenAI SDK

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key="<key>")
r = client.chat.completions.create(
    model="auto", messages=[{"role": "user", "content": "Привет!"}], max_tokens=256
)
print(r.choices[0].message.content)
for chunk in client.chat.completions.create(
    model="coding", messages=[{"role": "user", "content": "Напиши тест"}], stream=True
):
    if chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="")
```

## Не поддерживается

- Anthropic Messages `/v1/messages` (используйте `/v1/chat/completions` или `/v1/responses`).
- Stateful Responses API (`store`, `previous_response_id`, `conversation`, `background`) и встроенные инструменты — шлюз stateless.
- Qwen image/video endpoints — остаются на Qwen-прокси.
- Эмбеддинги, аудио, батчи.
