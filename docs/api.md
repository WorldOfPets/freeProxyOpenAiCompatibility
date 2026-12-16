# API

OpenAI-совместимый API: `/v1/chat/completions` и stateless `/v1/responses` (JSON и SSE), `/v1/models`, `/health`, `/readyz`, `/admin/*`. Base URL: `http://127.0.0.1:8080`.

Все `/v1/*` и `/admin/*` требуют авторизации; `/health` и `/readyz` публичные. Swagger UI — `/docs`, OpenAPI JSON — `/openapi.json`, локальный HTML — `/ui` (admin key или loopback, вне OpenAPI; [ui.md](ui.md)).

## Авторизация

Клиент передаёт один из ключей `FP_API_KEYS` (минимум 16 символов) в заголовке:

```http
Authorization: Bearer <key>
X-API-Key: <key>
```

Требования:

- запрещены placeholder-префиксы (без учёта регистра): `replace-with`, `replace_with`, `replaceme`, `changeme`, `change-me`, `your-`, `your_`, `<`, `sk-your-`, `sk-test-`, `sk-placeholder-`; проверка префиксная (`sk-your-...` отклоняется, `sk-live-...` проходит);
- `FP_ADMIN_API_KEY` подчиняется тем же правилам;
- `Settings` и шлюз проверяют при загрузке: заглушка → старт падает с `FP_API_KEYS contains a public placeholder` без вывода значения;
- `freeproxy-up --force-env` пересоздаёт `.env` с backup, но не исправляет placeholder в process environment; для анонимного loopback оставьте `FP_API_KEYS` пустым и задайте `FP_ALLOW_ANONYMOUS=true`.

Пустой `FP_API_KEYS` + `FP_ALLOW_ANONYMOUS=true`: ключ не проверяется, шлюз только на loopback (`localhost`, `127.0.0.1`, `::1`); для сети задайте `FP_API_KEYS`. Неверный/отсутствующий ключ → `401`:

```json
{"error": {"message": "Invalid or missing API key", "type": "authentication_error", "code": "invalid_api_key", "param": null}}
```

Админка:

- `/admin/*` при `FP_ADMIN_API_KEY` требует `X-Admin-Key` (или Bearer); без admin-ключа отвечает `403`, пока не включён `FP_LOCAL_UI=1` (тогда только loopback);
- без `FP_ADMIN_API_KEY` POST в `FP_LOCAL_UI=1` дополнительно требует `X-FreeProxy-Admin: true` (защита от cross-site POST с loopback);
- запросы с `Forwarded`/`X-Forwarded-For` блокируются, даже если reverse proxy пришёл с loopback;
- keyless loopback: `GET`/`HEAD`/`OPTIONS` только с loopback и loopback `Host`; чужой `Origin` или `Origin: null` → `403`; `Origin` должен совпадать с `scheme://Host[:port]` запроса (`X-Forwarded-Proto` игнорируется);
- за reverse proxy/на общем хосте всегда задавайте `FP_ADMIN_API_KEY`;
- CORS (`FP_CORS_ORIGINS`) только для клиентского API: `/admin`, `/admin/*`, `/ui`, `/ui/*` CORS-заголовков не получают, включая preflight `OPTIONS` и ранние `413`/`408`.

## `POST /v1/chat/completions`

Поддерживаются JSON и SSE (`stream: true`). Минимальный запрос:

```json
{"model": "auto", "messages": [{"role": "user", "content": "Привет!"}]}
```

Поля:

| Поле | Тип | Описание |
|---|---|---|
| `model` | string | alias (`auto`, `coding`, ...) или `provider/model`; по умолчанию `auto` |
| `messages` | array | обязательно, непустой массив OpenAI-сообщений |
| `stream` | bool | `true` → `text/event-stream` |
| `max_tokens` / `max_completion_tokens` | int | не больше `FP_MAX_OUTPUT_TOKENS`; по умолчанию `FP_DEFAULT_MAX_TOKENS` |
| `tools`, `tool_choice` | array/object | принимаются; native используют prompt-shim, **кроме Arena** — с непустым `tools` не выбирается (`tools: []` не фильтрует); демо-провайдер сам вычищает tools |
| `temperature`, `top_p`, `stop`, ... | любые | пробрасываются без изменения |

Шлюз не ограничивает набор полей: неизвестные уходят в upstream; валидируются структура сообщений, `model`, `stream` и лимиты выхода.

### Non-streaming

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <key>" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "coding",
    "messages": [{"role": "user", "content": "Напиши fizzbuzz на Python"}],
    "max_tokens": 512
  }'
```

Успешный ответ — OpenAI JSON; шлюз не переупаковывает `choices`, `tool_calls`, `reasoning_content` и `usage`.

### Streaming

```bash
curl -N http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <key>" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "auto",
    "messages": [{"role": "user", "content": "Расскажи про FastAPI"}],
    "stream": true
  }'
```

```text
data: {"id":"...","object":"chat.completion.chunk",...}

data: {"id":"...","object":"chat.completion.chunk",...}

data: [DONE]
```

Шлюз передаёт SSE-байты без пересборки. Ошибка upstream до первого байта → обычный JSON с ошибкой и статусом; после начала стрима fallback нет.

`200` с не-SSE телом (HTML логина/WAF, текст) или inline error envelope без контента → `401`/`429`/`502` по коду и сообщению, а не пустое успешное завершение. `200` без единого фрейма контента, reasoning и finish → `502 upstream_error`.

Обрыв начатого стрима → терминальное событие и закрытие потока:

```text
event: error
data: {"error":{"message":"Upstream stream was interrupted","type":"upstream_error","code":"stream_interrupted","param":null,"provider":"glm"}}
```

Терминальные коды стрима: `stream_interrupted` (обрыв чтения), `stream_too_large` (лимит `FP_MAX_UPSTREAM_BYTES`), `stream_empty` (200 SSE без данных), `stream_incomplete` (clean EOF без `[DONE]`/`finish_reason`), `stream_error` (inline error-кадр). Валидный `finish_reason` без `[DONE]` — нормальное завершение.

### Принудительный провайдер

```http
X-FreeProxy-Provider: qwen
```

Сужает alias до провайдера. Нет провайдера в alias → `404 model_not_found`; namespaced модель (`glm/...`) с другим провайдером → `400`.

### Сессия и sticky chat

Шлюз принимает `X-FreeProxy-Session` или `x-agent-session`: явное значение приоритетно, очищается до ASCII `[A-Za-z0-9._:-]`, обрезается до 128 символов и хэшируется с identity клиента (одинаковый заголовок не смешивает сессии). Без заголовка вычисляется стабильный `fp-<hash>` из клиента, запрошенной модели и первого user-сообщения.

По умолчанию native stateless: upstream-сессия на каждый запрос, заголовок не пересылается, история — в `messages`.

При `"chat_reuse": true` у native (`deepseek`, `qwen`, `glm`) выводится conversation key и закрепляется один upstream-чат:

- явный `X-FreeProxy-Session`/`x-agent-session` приоритетен; иначе SHA-256 от identity клиента и первого user-сообщения **без** модели/алиаса. Смена алиаса сохраняет чат, только если ведёт к той же upstream-модели; смена модели требует нового чата с полным prompt;
- первое user-сообщение <8 символов без заголовка → stateless;
- anonymous-клиенты (`FP_ALLOW_ANONYMOUS=true`, identity по IP) sticky chat не используют; `X-FreeProxy-Chat-Key` им не отправляется;
- клиент обязан вернуть assistant-ответ прошлого хода: сверяется salted `reply_hash`; без echo/при несовпадении — новый чат с полным prompt. Это проверка целостности, а не секретность (salt в том же файле, hash не скрывает prompt/ответ).

Диалог сериализуется lease на весь target, включая retry и streaming. Занят и есть следующий target → запрос уходит туда; занят последний → `429 chat_busy` с `Retry-After` ≤30 с. Busy не ошибка upstream и не влияет на health/breaker/метрики. `X-FreeProxy-Chat-Key` живёт только между шлюзом и native-приложением.

Sticky chat не изолирует тенантов: один API key — один trust domain. Для shared-key/multi-agent передавайте уникальный `X-Agent-Session` на агента и диалог; fallback по первому сообщению — удобство, не изоляция. `chat_sessions.json` — общий LRU на процесс, сессии одного клиента могут вытеснить чужие; старые upstream-чаты при eviction/replace/reset не удаляются. Salt в том же файле — salted-хэши не дают секретности; защищайте store (`secrets/`, `0600`). `freeproxy-auth clear` store не удаляет.

Жизненный цикл upstream-чата: первый ход создаёт chat с полным prompt, следующий продолжает delta-prompt'ом с `parent_message_id` (Qwen: `parent_id` из `response.created.response_id`; GLM: браузерные `id`/`current_user_message_id` и предыдущий `id` в `current_user_message_parent_id`). Streaming-ход коммитится до `[DONE]`; ошибка/обрыв/отмена/`stream_incomplete` помечают запись dirty. Non-streaming с clean EOF без терминального кадра → `502 stream_incomplete` без коммита. Полный prompt и новый чат также нужны при смене auth epoch (только новый `freeproxy-auth login`; `freeproxy-verify` epoch не меняет), dirty/оборванном ходе, смене модели, `tools` или system/developer-prompt, расхождении истории.

Перед `chat_reuse` прогоните [probe](providers/sticky-chat.md): DeepSeek/Qwen нужны `reuse_ok=true` и `context_ok=true`; для Qwen production-путь подтверждает `strategy=delta` (upstream `t2t` может принять chat без истории). GLM в gateway fail-closed: `captcha_verify_param` не выдаётся, captcha не обходится. По умолчанию (`chat_reuse: false`) поведение прежнее.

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

`X-FreeProxy-Fallback: true` — ответ не от первого кандидата алиаса; `X-FreeProxy-Fallback` и `X-FreeProxy-Provider` считаются по фактическому списку target'ов после фильтрации (например, при непустом `tools` Arena исключается, `arena-ai` начинается с Qwen). `404 model_not_found` от провайдера (например, Arena не нашла модель) → следующий target, пока не начат стрим.

`X-FreeProxy-Chat-Reused: true|false` — только в streaming, если успешный target — native с `"chat_reuse": true` и запрашивался sticky chat; `true` — продолжен существующий чат, `false` — полный prompt. В JSON-ответе заголовка нет. Экспонируется при `FP_CORS_ORIGINS` (`expose_headers`).

## `POST /v1/responses`

Stateless-совместимость с OpenAI Responses API (Codex CLI, `wire_api = "responses"`). Запрос преобразуется в chat completions через обычный routing/лимиты/retry, ответ — обратно в Responses; JSON и SSE (`stream: true`).

```json
{"model": "auto", "input": "Привет!"}
```

| Поле | Тип | Описание |
|---|---|---|
| `model` | string | alias или `provider/model`; по умолчанию `auto` |
| `input` | string \| array | строка или массив items (`message`, `function_call`, `function_call_output`, `custom_tool_call`, `custom_tool_call_output`, `reasoning`) |
| `instructions` | string | добавляется как ведущее system-сообщение |
| `stream` | bool | `true` → SSE с событиями Responses |
| `max_output_tokens` | int | маппится в `max_tokens`; не больше `FP_MAX_OUTPUT_TOKENS` |
| `temperature`, `top_p` | number | пробрасываются |
| `tools` | array | `function` и `custom` конвертируются в chat tools |
| `tool_choice` | string \| object | `auto`/`none`/`required` или конкретная функция |
| `text.format` | object | `json_schema`/`json_object` → `response_format` |

Ответ — `response` (`object: "response"`, `status: "completed"`, `output[]` с `message`/`function_call`/`custom_tool_call`, `usage` с `input_tokens`/`output_tokens`/`total_tokens`).

SSE (`stream: true`) с монотонным `sequence_number`: `response.created`, `response.output_item.added`, `response.output_text.delta`, `response.output_text.done`, `response.output_item.done` (включая `function_call` и `custom_tool_call`), терминальное `response.completed`. Ошибка upstream → событие `error` (flat `code`/`message`/`param` + вложенный `error` для старых клиентов) и терминальное `response.failed` с `response.error`; `response.completed` после ошибки не отправляется.

`include` advisory: `reasoning.encrypted_content` и другие неизвестные значения принимаются и игнорируются — encrypted reasoning не производится и не хранится.

### Ограничения stateless-режима

`400` с `code`:

- `store: true`, `previous_response_id`, `conversation`, `background` — серверное состояние (`unsupported_store`, `unsupported_previous_response_id`, …);
- image/audio/file input (`unsupported_image_input`, …);
- встроенные/серверные инструменты, кроме `function`/`custom` (`unsupported_tool_type`).

Всю историю передавайте в `input`.

## `GET /v1/models`

```bash
curl -H "Authorization: Bearer <key>" http://127.0.0.1:8080/v1/models
```

```json
{
  "object": "list",
  "data": [
    {
      "id": "auto",
      "object": "model",
      "created": 0,
      "owned_by": "freeproxy",
      "provider": "auto",
      "routing": ["glm/glm-5.3-flash", "qwen/qwen3.7-max", "deepseek/deepseek-chat"]
    },
    {
      "id": "glm/glm-4.7",
      "object": "model",
      "created": 0,
      "owned_by": "glm",
      "provider": "glm",
      "root": "glm-4.7"
    }
  ]
}
```

`GET /models` — alias без `/v1`. После успешного фонового discovery провайдер показывает только модели upstream'а; статический список — пока discovery не удался. Alias'ы и маршрутизация продолжают принимать настроенные ID.

Алиасы, провайдеры и список моделей без запуска клиента: `uv run freeproxy-models` (`--json`, `--no-network`, `--provider`, `--aliases`; `--provider` и `--aliases` взаимоисключающие); подробнее — [README](../README.md#модели-и-алиасы). При ошибке `--json` печатает `{"ok": false, "error": ...}` с тем же exit code; без `--json` — человекочитаемый вывод. Вывод `--json` ASCII-safe (`\uXXXX`); на не-UTF консоли непредставимые символы заменяются на `?` в stdout и `\uXXXX` в stderr, `chcp 65001` или `PYTHONIOENCODING=utf-8` дают полный текст.

## Операционные endpoints

### `GET /health`

```json
{"status": "ok", "service": "FreeProxyAPI", "version": "0.1.0", "environment": "local", "uptime_seconds": 42.1, "providers": 7, "paused": false}
```

`providers` — число configured provider runtime'ов, включая выключенные; в стандартном `config/providers.json` их 7.

### `GET /readyz`

Проверяет health URL включённых провайдеров: `200`, если хотя бы один готов, иначе `503`.

```json
{"status": "ready", "rate_limit_profile": "balanced", "providers": {"glm": {"ok": true}, "qwen": {"ok": true}, "deepseek": {"ok": false}}}
```

Перечисляются только включённые провайдеры; публичный `/readyz` не раскрывает коды/латентность/режим upstream'ов (детали — `/admin/status`). При паузе — сразу `503`, `status: paused`, `Cache-Control: no-store`, без карты `providers`, upstream'ы не опрашиваются.

### Пауза шлюза

UI `POST /ui/api/gateway-pause` требует UI-сессию и CSRF: в режиме admin-ключа нужен вход, в loopback — сессия `/ui`, CSRF проверяется всегда. Флаг в памяти процесса: по умолчанию выключен, сбрасывается при перезапуске, не разделяется между worker'ами. Новые клиентские запросы (`/v1`, `/v1/*`, `/chat/completions`, `/responses`, `/models`) получают `503`:

```json
{"error": {"message": "Gateway is paused by the operator", "type": "service_unavailable_error", "code": "gateway_paused", "param": null}}
```

Заголовки `Retry-After: 30`, `Cache-Control: no-store`. Похожие не-клиентские пути (`/v10`, `/v1alpha`) не блокируются; начатые до паузы стримы не обрываются. `/ui`, `/ui/*`, `/health`, `/admin/*`, `/docs` работают; `/health` — `200` с `"paused": true`, `/readyz` — `503` (`{"status": "paused", "paused": true, ...}`, `no-store`, без `providers`).

## Админка

Admin-ключ или `FP_LOCAL_UI=1` с loopback; доступ, CSRF и `Origin` — в разделе [Авторизация](#авторизация).

| Метод | Путь | Что возвращает |
|---|---|---|
| `GET` | `/admin/status` | конфиг без секретов, лимиты, состояние провайдеров, egress-пул |
| `GET` | `/admin/providers` | health, breaker, RPM, concurrency, egress-пул |
| `GET` | `/admin/stats` | счётчики запросов/ошибок/токенов |
| `GET` | `/admin/limits` | использование клиентских лимитов (хэши ключей) |
| `POST` | `/admin/rate-limit-profile` | временно переключить `safe`/`balanced`/`max`; отдаёт `restart_required` |
| `GET` | `/admin/auth` | статус захваченных токенов без токенов и безопасные пути `store`/`repos` |
| `GET` | `/admin/verifications` | сессии ручной верификации (`status`, `provider`, `limit`) |
| `GET` | `/admin/verifications/{id}` | детали сессии, инструкция и команда |
| `POST` | `/admin/verifications/{id}/prepare` | `awaiting_human`, освободить профиль Qwen/Arena |
| `POST` | `/admin/verifications/{id}/complete` | подтвердить завершение и разбудить waiters |
| `POST` | `/admin/verifications/{id}/cancel` | отменить сессию |
| `POST` | `/admin/auth/export` | повторный экспорт native-файлов |
| `POST` | `/admin/providers/{id}/reset` | сброс breaker/RPM/суточной квоты провайдера и sticky-chat записей |
| `POST` | `/admin/limits/reset` | сброс клиентских лимитов |

`GET /admin/auth` отдаёт `store` и `repos` (`deepseek`, `qwen`, `glm`) через `safe_path`: путь относительно CWD, `~/...` под домашним каталогом, иначе basename — без абсолютного префикса. `POST /admin/verifications/{id}/prepare` возвращает `profile_dir` и `store_path` (`profile` и плоскими полями) для CLI верификации.

`GET /admin/status` и `/admin/providers` содержат `egress_proxy`:

```json
{
  "enabled": true,
  "mode": "egress",
  "endpoints": [
    {
      "index": 0,
      "safe_url": "http://proxy.example:8080",
      "scheme": "http",
      "region": "eu",
      "healthy": true,
      "latency_ms": 42.5,
      "failures": 0,
      "cooldown_remaining": 0.0,
      "last_error": null
    }
  ]
}
```

`mode` — `off`, `egress` или `all`. `safe_url` без userinfo, схемы `http://`, `https://`, `socks5://`, `socks5h://`; `scheme` дублирует её явно. `username`, `password`, credential-bearing `httpx_proxy` в ответ не попадают. `region` — метка из `FP_PROXY_REGIONS` или `null`. SOCKS5 только для HTTP-транспортов; browser egress требует HTTP(S). Без активного пула: `enabled=false`, `mode` из настроек, пустой `endpoints`. `last_error` — короткая безопасная причина без URL и traceback.

HTTP admin отдаёт в `egress_proxy` только `enabled`, `mode`, `endpoints`; `configured`, `providers`, `provider_policies`, `regions`, `error` собирает только CLI `freeproxy-status` из `.env` и `config/providers.json`: [«Egress-политика в CLI»](#egress-политика-в-cli). Режимы, регионы, переменные и диагностика: [egress-proxy.md](egress-proxy.md).

В `providers` (`/admin/status`, `/admin/providers`) поля egress-политики:

```json
{
  "egress_proxy": true,
  "egress_browser": false,
  "egress_allow_hosts": ["chat.example.com", "*.example.com"],
  "egress_region": "eu"
}
```

`egress_proxy` — HTTP-трафик через пул; `egress_browser` — только Playwright-контекст native Qwen/Arena, требует `egress_proxy: true` и допустим только для `native: qwen`/`native: arena`; при `false` браузер идёт с `--no-proxy-server`. `egress_allow_hosts` — нормализованный allowlist или `null` (все хосты); пустой список запрещён; несовместим с `egress_browser: true`. `egress_region` — метка региона или `null`: только endpoints с этой меткой, без кросс-регионального fallback. Запрос вне allowlist:

```json
{"error": {"message": "Egress destination 'denied.example' is not allowed by the provider allowlist", "type": "permission_error", "code": "egress_destination_denied", "param": null, "hint": "Add the destination host to the provider's egress_allow_hosts in config/providers.json, or set egress_allow_hosts to null to allow every host."}}
```

Прямого fallback нет, прокси не выбирается и не штрафуется; alias может перейти к следующему target. Подробности: [egress-proxy.md](egress-proxy.md#allowlist-назначений).

```bash
curl http://127.0.0.1:8080/admin/status \
  -H "X-Admin-Key: <admin-key>"
```

## Egress-политика в CLI

`freeproxy-status --json` собирает `egress_proxy` локально из `.env` и `config/providers.json`: `mode` (`off`/`egress`/`all`), `configured` (число валидных proxy URL), `providers` (id opted-in), `provider_policies` (по элементу на opted-in: `id`, `allow_hosts`, `region`, `browser`, `auth`), `regions` (`safe_url -> region`), `error` (безопасная ошибка или `null`). `provider_policies` и `regions` есть только в CLI-выводе `freeproxy-status`; HTTP admin их не отдаёт. `freeproxy-check` использует общие настройки, но egress-объект не печатает.

`provider_policies[]`:

```json
{"id": "glm", "allow_hosts": null, "region": "eu", "browser": false, "auth": "direct"}
```

`auth` всегда `"direct"`: `freeproxy-auth` и `freeproxy-verify` — отдельные CLI-процессы без управляемого пула, при самостоятельном запуске браузера передают `--no-proxy-server`; `freeproxy-auth login <provider> --cdp-url` — ручное исключение. `browser` относится только к gateway-браузеру Qwen/Arena и `egress_browser`.

## Ошибки

```json
{"error": {"message": "Human readable message", "type": "invalid_request_error", "code": "invalid_request_error", "param": null, "provider": "glm", "hint": "Optional actionable suggestion"}}
```

`hint` опционален: шлюз добавляет следующее действие (`401` → ключ из `FP_API_KEYS`; `404` → `GET /v1/models`; `429` → повторить после `retry_after`; `503` → проверить auth и `freeproxy-doctor`). Незнающие клиенты его игнорируют.

| HTTP | `code` | Когда |
|---:|---|---|
| 400 | `invalid_request_error` | пустые `messages`, неверный JSON, `Content-Type` не JSON, конфликт provider-заголовка |
| 400 | `max_tokens_too_large` | `max_tokens` выше лимита шлюза |
| 401 | `invalid_api_key` | ключ отсутствует/неверен |
| 402 | `quota_exhausted` | исчерпана бесплатная квота upstream (код upstream'а, обычно `quota_exhausted`) |
| 403 | `admin_forbidden` | нет доступа к `/admin/*` |
| 404 | `model_not_found` | неизвестный namespace/model |
| 404 | `provider_not_found` | неизвестный provider в admin reset |
| 408 | `request_timeout` | истёк `FP_BODY_READ_TIMEOUT_SECONDS` при чтении тела |
| 413 | `payload_too_large` | тело больше `FP_MAX_BODY_BYTES` |
| 422 | `validation_error` | ошибка FastAPI-валидации служебных endpoint'ов |
| 429 | `rate_limit_exceeded` | клиентский/провайдерский лимит |
| 429 | `chat_busy` | диалог `(provider, conversation_key)` занят; `Retry-After` до 30 с, busy не ошибка upstream |
| 500 | `internal_error` | непредвиденная ошибка (детали только в логе) |
| 502 | `upstream_error` | upstream вернул не-JSON/сломанный ответ |
| 503 | `verification_required` | нужна ручная captcha/WAF/auth-проверка (`code`: `captcha_required`, `waf_challenge`, `auth_required`) |
| 503 | `provider_unavailable` | все кандидаты недоступны/в cooldown |
| 503 | `provider_busy` | не дождались слота concurrency |
| 503 | `gateway_busy` | не дождались общего слота |
| 503 | `gateway_paused` | оператор поставил паузу; новые клиентские запросы отклоняются |

`408 request_timeout` — только таймаут чтения тела; для HTTP/1.x ответ закрывает соединение (`Connection: close`), HTTP/2 терминируется на reverse proxy (stream закрывается/reset).

`4xx` upstream (кроме 401/403/408/429) → статус и тело ошибки upstream'а; для `402`/`429` `Retry-After` сохраняется. При `401/403`, captcha/WAF в режиме `hybrid`/`async` — `503 verification_required` с `verification.id` и `X-FreeProxy-Verification*`; в `off` — legacy `provider_unavailable`/fallback.

Non-parkable сигналы (`waf_ip`, `env_config`, `wait`, `none`) сессию не создают. При следующем target шлюз пишет реальный upstream-статус в breaker/metrics и продолжает fallback (для `429` cooldown по `Retry-After`), поэтому 401/403/captcha/WAF с non-parkable action могут раствориться в успешном ответе другого провайдера. На последнем target — `503 verification_required` без `verification.id`.

Пример `verification_required`:

```json
{
  "error": {
    "message": "Provider 'qwen' requires manual verification: captcha challenge",
    "type": "verification_required",
    "code": "captcha_required",
    "param": null,
    "provider": "qwen",
    "hint": "Run `uv run freeproxy-verify --provider qwen` and complete the challenge manually in the opened browser profile.",
    "verification": {
      "id": "ver_abc123",
      "reason": "captcha",
      "action": "browser_captcha",
      "status": "pending",
      "expires_at": "2026-12-04T19:10:00Z",
      "command": "uv run freeproxy-verify --session ver_abc123",
      "instruction": "Откройте профиль ..."
    }
  }
}
```

Клиент повторяет запрос после завершения сессии; `Retry-After` — минимальная пауза. Для `waf_ip` и GigaChat `command`/`id` могут быть `null`: сессия не создаётся. Подробно: [verification.md](verification.md).

## OpenAI SDK

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8080/v1",
    api_key="<key>",
)

response = client.chat.completions.create(
    model="auto",
    messages=[{"role": "user", "content": "Привет!"}],
    max_tokens=256,
)
print(response.choices[0].message.content)

for chunk in client.chat.completions.create(
    model="coding",
    messages=[{"role": "user", "content": "Напиши тест"}],
    stream=True,
):
    delta = chunk.choices[0].delta.content
    if delta:
        print(delta, end="")
```

## Не поддерживается

- Anthropic Messages `/v1/messages` (используйте `/v1/chat/completions` или `/v1/responses`).
- Stateful Responses API (`store`, `previous_response_id`, `conversation`, `background`) и встроенные инструменты — шлюз stateless.
- Qwen image/video endpoints — остаются на Qwen-прокси.
- Эмбеддинги, аудио, батчи.
