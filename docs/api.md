# API

Base URL: `http://127.0.0.1:8080`

Все `/v1/*` и `/admin/*` требуют авторизации. `/health` и `/readyz` — публичные.
Swagger UI: `/docs`, OpenAPI JSON: `/openapi.json`. Локальный HTML-интерфейс:
`/ui` (admin key или loopback, вне OpenAPI; см. [ui.md](ui.md)).

## Авторизация

Клиент передаёт один из ключей `FP_API_KEYS` (каждый ключ — минимум 16
символов). Публичные placeholder-значения запрещены: ключ не должен
начинаться (без учёта регистра) с `replace-with`, `replace_with`, `replaceme`,
`changeme`, `change-me`, `your-`, `your_`, `<`, `sk-your-`, `sk-test-` или
`sk-placeholder-`. Проверка префиксная: например, `sk-your-...` отклоняется, а
`sk-live-...` проходит. `FP_ADMIN_API_KEY`, если задан, подчиняется тем же
правилам. `Settings` и шлюз проверяют это при загрузке: при найденной заглушке
старт завершается ошибкой `FP_API_KEYS contains a public placeholder` без
вывода значения ключа. `freeproxy-up --force-env` пересоздаёт `.env` с backup,
но не исправляет placeholder в process environment; для явного анонимного
loopback оставьте `FP_API_KEYS` пустым и задайте `FP_ALLOW_ANONYMOUS=true`:

```http
Authorization: Bearer <key>
```

или

```http
X-API-Key: <key>
```

Если `FP_API_KEYS` пуст и `FP_ALLOW_ANONYMOUS=true`, ключ не проверяется, но
шлюз запустится только на loopback (`localhost`, `127.0.0.1` или `::1`).
Для доступа из сети задайте `FP_API_KEYS`. Если ключи заданы, неверный или
отсутствующий ключ даёт `401`:

```json
{
  "error": {
    "message": "Invalid or missing API key",
    "type": "authentication_error",
    "code": "invalid_api_key",
    "param": null
  }
}
```

Админка (`/admin/*`) дополнительно требует `X-Admin-Key` (или Bearer) при
заданном `FP_ADMIN_API_KEY`. Без admin-ключа она отвечает `403`, пока не
включён `FP_LOCAL_UI=1`; в этом режиме она доступна только с loopback.
`uv run freeproxy-up` по умолчанию очищает `FP_ADMIN_API_KEY` и записывает
`FP_LOCAL_UI=1` для keyless loopback UI и открывает UI в браузере; для
admin-key-protected UI задайте ключ и `FP_LOCAL_UI=false` и запускайте
`uv run freeproxy` напрямую. Запросы с `Forwarded`/`X-Forwarded-For` блокируются, даже если reverse proxy
сам пришёл с loopback. В keyless loopback-режиме safe-запросы
(`GET`/`HEAD`/`OPTIONS`) с чужим `Origin` или `Origin: null` получают `403`;
`Origin` должен совпадать с `scheme://Host[:port]` запроса (схема берётся из
самого запроса, `X-Forwarded-Proto` игнорируется). Один и тот же хост reverse
proxy не определяется, поэтому за любым прокси или на общем хосте всегда
задавайте `FP_ADMIN_API_KEY` и `FP_LOCAL_UI=false`. CORS (`FP_CORS_ORIGINS`) действует только на
клиентский API: `/admin`, `/admin/*`, `/ui` и `/ui/*` CORS-заголовки не
получают, включая preflight `OPTIONS` и ранние `413`/`408`.

## `POST /v1/chat/completions`

OpenAI-совместимый chat completions. Поддерживаются JSON и SSE (`stream: true`).

Минимальный запрос:

```json
{
  "model": "auto",
  "messages": [
    {"role": "user", "content": "Привет!"}
  ]
}
```

Поля:

| Поле | Тип | Описание |
|---|---|---|
| `model` | string | alias (`auto`, `coding`, ...) или `provider/model`; по умолчанию `auto` |
| `messages` | array | обязательно, непустой массив OpenAI-сообщений |
| `stream` | bool | `true` → `text/event-stream` |
| `max_tokens` / `max_completion_tokens` | int | не больше `FP_MAX_OUTPUT_TOKENS`; если не указано, подставляется `FP_DEFAULT_MAX_TOKENS` |
| `tools`, `tool_choice` | array/object | принимаются; нативные провайдеры используют prompt-shim, **кроме Arena** — с непустым `tools` она не выбирается (`tools: []` не фильтрует); демо-провайдер сам вычищает tools |
| `temperature`, `top_p`, `stop`, ... | любые | пробрасываются без изменения |

Шлюз не ограничивает набор полей: неизвестные поля уходят в upstream. Он
валидирует только структуру сообщений, `model`, `stream` и лимиты выхода.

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

Успешный ответ — обычный OpenAI JSON. Шлюз не переупаковывает `choices`,
`tool_calls`, `reasoning_content` и `usage`.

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

Ответ:

```text
data: {"id":"...","object":"chat.completion.chunk",...}

data: {"id":"...","object":"chat.completion.chunk",...}

data: [DONE]
```

Шлюз передаёт SSE-байты без пересборки. Если upstream вернул ошибку до первого
байта, клиент получает обычный JSON с ошибкой и соответствующим статусом.
После начала стрима fallback на другого провайдера не делается.

Если upstream ответил `200`, но тело не является SSE (HTML-страница логина/WAF,
обычный текст) или содержит inline error envelope без контента, шлюз возвращает
`401`/`429`/`502` в зависимости от кода и сообщения, а не пустое успешное
завершение. Ответ `200` без единого фрейма контента, reasoning и finish также
считается ошибкой `502 upstream_error`.

Если upstream оборвал уже начатый стрим, шлюз отправляет терминальное событие
и закрывает поток, чтобы клиент не принял обрезанный ответ за успешный:

```text
event: error
data: {"error":{"message":"Upstream stream was interrupted","type":"upstream_error","code":"stream_interrupted","param":null,"provider":"glm"}}
```

Терминальные коды стрима: `stream_interrupted` (обрыв чтения),
`stream_too_large` (лимит `FP_MAX_UPSTREAM_BYTES`), `stream_empty` (200 SSE без
данных), `stream_incomplete` (clean EOF без `[DONE]`/`finish_reason`) и
`stream_error` (inline error-кадр). Валидный `finish_reason` без `[DONE]`
считается нормальным завершением.

### Принудительный провайдер

```http
X-FreeProxy-Provider: qwen
```

Сужает alias до указанного провайдера. Если alias не содержит этого
провайдера — `404 model_not_found`. Если модель уже namespaced
(`glm/...`) и заголовок указывает другого провайдера — `400`.

### Сессия и sticky chat

Шлюз принимает `X-FreeProxy-Session` или `x-agent-session`. Явное значение
приоритетно, очищается до ASCII `[A-Za-z0-9._:-]`, обрезается до 128 символов и
хэшируется вместе с identity клиента; одинаковый заголовок у двух клиентов не
смешивает их сессии. Без заголовка шлюз по-прежнему вычисляет стабильный
`fp-<hash>` из клиента, запрошенной модели и первого user-сообщения.

По умолчанию native-провайдеры stateless: создают upstream-сессию на каждый
запрос, заголовок не пересылают upstream, а история идёт в `messages`.

При `"chat_reuse": true` у native-провайдера (`deepseek`, `qwen`, `glm`) шлюз
дополнительно выводит conversation key и закрепляет за ним один upstream-чат:

- явный `X-FreeProxy-Session`/`x-agent-session` приоритетен; иначе ключ —
  SHA-256 от identity клиента и первого user-сообщения, **без** модели/алиаса.
  Смена алиаса сохраняет чат, только если новый алиас ведёт к той же
  upstream-модели; смена модели (`model`, в том числе другой алиас с другой
  моделью) требует новый чат с полным prompt;
- первое user-сообщение короче 8 символов без явного заголовка делает запрос
  stateless (sticky не включается);
- anonymous-клиенты (`FP_ALLOW_ANONYMOUS=true`, без API key, identity по IP)
  sticky chat не используют: за NAT/proxy один IP может обслуживать разных
  людей. Для них `X-FreeProxy-Chat-Key` не отправляется;
- клиент обязан вернуть assistant-ответ предыдущего хода. Шлюз сверяет
  salted `reply_hash`; без echo или при несовпадении начинает новый чат с полным
  prompt. Это проверка целостности диалога, а не секретности: salt хранится в
  том же файле, а hash не скрывает prompt или ответ. Защита нужна от
  смешивания диалогов с одинаковым первым сообщением.

Один диалог сериализуется lease на весь target, включая retry и streaming. Если
диалог занят и в алиасе есть следующий target, запрос уходит на него; если
занят последний — клиент получает `429 chat_busy` с `Retry-After` не больше
30 секунд. Busy не считается ошибкой upstream и не влияет на
health/breaker/метрики. Внутренний `X-FreeProxy-Chat-Key` живёт только между
шлюзом и native-приложением и никогда не форвардится upstream или клиенту.

Sticky chat не изолирует тенантов: один API key — один trust domain, все агенты
с ним делят namespace диалогов. Для shared-key/multi-agent передавайте
уникальный `X-Agent-Session` на агента и диалог; fallback по первому сообщению —
удобство, не изоляция. `chat_sessions.json` — общий LRU на процесс, уникальные
сессии одного клиента могут вытеснить записи других; старые upstream-чаты при
eviction/replace/reset не удаляются. Salt хранится в том же файле, поэтому
salted-хэши не дают секретности и не скрывают prompt; fallback-ключ — хэш
первого user-сообщения. Защищайте store как чувствительный файл (`secrets/`,
`0600`); для изоляции используйте отдельный API key на агента или
loopback/single-user. `freeproxy-auth clear` store не удаляет (только вручную).

У DeepSeek, Qwen и GLM флаг меняет жизненный цикл upstream-чата: первый ход
создаёт chat и отправляет полный prompt, следующий — продолжает его
delta-prompt'ом с `parent_message_id` (Qwen: `parent_id` из
`response.created.response_id`; GLM: браузерные `id`/`current_user_message_id` и
предыдущий `id` в `current_user_message_parent_id`). Успешный streaming-ход
коммитится до `[DONE]`, а ошибка/обрыв/отмена/`stream_incomplete` помечают
запись dirty. Non-streaming-запрос с clean EOF без терминального кадра не
возвращает OpenAI JSON: native-провайдер отвечает `502` с кодом
`stream_incomplete`, а ход не коммитится. Смена auth epoch (только новый
`freeproxy-auth login`; ручная `freeproxy-verify` epoch не меняет),
dirty/оборванный ход, смена модели, `tools` или system/developer-prompt, а
также расхождение истории снова требуют полного prompt'а и нового чата.

Перед включением `chat_reuse` прогоните
[probe](providers/sticky-chat.md) на своём аккаунте. Для DeepSeek и Qwen нужны
`reuse_ok=true` и `context_ok=true`; для Qwen production-путь подтверждает
`strategy=delta`, потому что upstream `t2t` может принять chat, не подмешивая
историю. GLM в gateway остаётся fail-closed, потому что
`captcha_verify_param` не выдаётся и captcha не обходится. По умолчанию
(`chat_reuse: false`) поведение всех провайдеров прежнее.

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

В streaming дополнительно:

```text
Cache-Control: no-cache
X-Accel-Buffering: no
```

`X-FreeProxy-Fallback: true` означает, что ответ пришёл не от первого
кандидата алиаса. Заголовки `X-FreeProxy-Fallback` и `X-FreeProxy-Provider`
считаются по фактическому списку target'ов после фильтрации: например, при
непустом `tools` Arena исключается, а `arena-ai` начинается с Qwen. Если provider
вернул `404 model_not_found` (например, Arena не нашла модель в каталоге),
шлюз переходит к следующему target'у, пока не начал стрим.

`X-FreeProxy-Chat-Reused: true|false` появляется в streaming-ответе, только
если успешный target — native-провайдер с `"chat_reuse": true`, и шлюз
запрашивал sticky chat. `true` — ход продолжил существующий upstream-чат,
`false` — отправлен полный prompt (новая сессия). В JSON-ответе
(`stream: false`) заголовка нет. Заголовок экспонируется браузеру при
настроенном `FP_CORS_ORIGINS` (`expose_headers`).

## `POST /v1/responses`

Stateless-совместимость с OpenAI Responses API. Используется современным Codex
CLI (`wire_api = "responses"`). Шлюз преобразует запрос в chat completions,
прогоняет через обычный routing/лимиты/retry и переводит ответ обратно в
формат Responses. Поддерживаются JSON и SSE (`stream: true`).

Минимальный запрос:

```json
{
  "model": "auto",
  "input": "Привет!"
}
```

Поля:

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

Ответ — объект `response` (`object: "response"`, `status: "completed"`,
`output[]` с `message`/`function_call`/`custom_tool_call`, `usage` с
`input_tokens`/`output_tokens`/`total_tokens`).

При `stream: true` шлюз отдаёт последовательность событий с монотонным
`sequence_number`: `response.created`, `response.output_item.added`,
`response.output_text.delta`, `response.output_text.done`,
`response.output_item.done` (включая `function_call` и `custom_tool_call`) и
терминальное `response.completed`. При ошибке апстрима отдаются событие
`error` (flat-поля `code`/`message`/`param` плюс вложенный `error` для старых
клиентов) и терминальное `response.failed` с `response.error`; после ошибки
`response.completed` не отправляется.

Поле `include` считается advisory: `reasoning.encrypted_content` и другие
неизвестные значения принимаются и игнорируются — шлюз не производит и не
хранит encrypted reasoning.

### Ограничения stateless-режима

Не поддерживаются и возвращают `400` с понятным `code`:

- `store: true`, `previous_response_id`, `conversation`, `background` —
  серверное состояние (`unsupported_store`, `unsupported_previous_response_id`,
  …);
- image/audio/file input (`unsupported_image_input`, …);
- встроенные/серверные инструменты, кроме `function`/`custom`
  (`unsupported_tool_type`).

Всю историю передавайте в `input` (полный stateless-конверт).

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
      "routing": ["deepseek/deepseek-chat", "qwen/qwen3.7-max", "glm/glm-5.3-flash"]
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

`GET /models` — недокументированный alias без `/v1` для клиентов, которые
добавляют `/models` к base URL.

После успешного фонового discovery провайдер показывает только модели из
upstream'а; статический список из конфига используется, пока discovery не удался.
Alias'ы и маршрутизация при этом продолжают принимать настроенные ID.

Посмотреть алиасы, провайдеров и тот же список моделей без запуска клиента:
`uv run freeproxy-models` (`--json`, `--no-network`, `--provider`, `--aliases`;
`--provider` и `--aliases` взаимоисключающие); подробнее —
[README](../README.md#модели-и-алиасы). При ошибке команда с
`--json` печатает в stdout `{"ok": false, "error": ...}` и сохраняет exit code;
без `--json` остаётся человекочитаемый вывод. Вывод `--json` у CLI-команд
ASCII-safe: не-ASCII символы экранируются как `\uXXXX`. На не-UTF консоли обычный
вывод продолжает работать: символы, которые не может закодировать её кодовая
страница, заменяются на `?` в stdout и на `\uXXXX` в stderr, а JSON остаётся
валидным. Потоки UTF-16 и UTF-32 не трогаются. Для полного текста используйте
`chcp 65001` или `PYTHONIOENCODING=utf-8`. Отдельно: поток UTF-8 с
`errors="strict"` по-прежнему падает на одиночном суррогате (например, в битом
имени файла); это было и до исправления и в него не входит.

## Операционные endpoints

### `GET /health`

```json
{
  "status": "ok",
  "service": "FreeProxyAPI",
  "version": "0.1.0",
  "environment": "local",
  "uptime_seconds": 42.1,
  "providers": 7,
  "paused": false
}
```

`providers` — число configured provider runtime'ов, включая выключенные; в
стандартном `config/providers.json` их 7.

### `GET /readyz`

Проверяет health URL всех включённых провайдеров. `200`, если хотя бы один
готов; иначе `503`.

```json
{
  "status": "ready",
  "rate_limit_profile": "balanced",
  "providers": {
    "glm": {"ok": true},
    "qwen": {"ok": true},
    "deepseek": {"ok": false}
  }
}
```

Пример сокращён: `/readyz` перечисляет только включённых провайдеров.
Публичный `/readyz` не раскрывает коды/латентность/режим upstream'ов.
Детали доступны в `/admin/status`. При включённой паузе `/readyz` сразу
отвечает `503` со `status: paused` и `Cache-Control: no-store`, намеренно без
карты `providers`, и не опрашивает провайдеров.

### Пауза шлюза

Оператор может поставить шлюз на паузу из UI (`POST /ui/api/gateway-pause`).
Endpoint требует UI-сессию и CSRF-заголовок: в режиме admin-ключа нужен вход,
в loopback-режиме достаточно сессии, которую выдаёт `/ui`, но CSRF всё равно
проверяется. Флаг живёт в памяти процесса: по умолчанию выключен, сбрасывается
при перезапуске и не разделяется между несколькими worker'ами или процессами.
Пока пауза включена, новые клиентские запросы ко всем клиентским путям
(`/v1`, `/v1/*`, `/chat/completions`, `/responses`, `/models`) получают `503`:

```json
{
  "error": {
    "message": "Gateway is paused by the operator",
    "type": "service_unavailable_error",
    "code": "gateway_paused",
    "param": null
  }
}
```

Заголовки `Retry-After: 30` и `Cache-Control: no-store`. Похожие, но не
клиентские пути (`/v10`, `/v1alpha`) не блокируются. Блокируются только новые
запросы; стримы, начатые до паузы, не обрываются. `/ui`, `/ui/*`, `/health`,
`/admin/*` и `/docs` продолжают работать, `/health` отвечает `200` с
`"paused": true`, а `/readyz` отвечает `503` с телом
`{"status": "paused", "paused": true, ...}`, `Cache-Control: no-store` и без
карты `providers`; upstream'ы при этом не опрашиваются.

## Админка

Требует admin-ключ/loopback.

| Метод | Путь | Что возвращает |
|---|---|---|
| `GET` | `/admin/status` | конфиг без секретов, лимиты, состояние провайдеров, egress-пул |
| `GET` | `/admin/providers` | health, breaker, RPM, concurrency, egress-пул |
| `GET` | `/admin/stats` | счётчики запросов/ошибок/токенов |
| `GET` | `/admin/limits` | использование клиентских лимитов (хэши ключей) |
| `POST` | `/admin/rate-limit-profile` | временно переключить `safe`/`balanced`/`max`; отдаёт `restart_required` |
| `GET` | `/admin/auth` | статус захваченных токенов без самих токенов и безопасные пути `store`/`repos` |
| `GET` | `/admin/verifications` | сессии ручной верификации (`status`, `provider`, `limit`) |
| `GET` | `/admin/verifications/{id}` | детали сессии, инструкция и команда |
| `POST` | `/admin/verifications/{id}/prepare` | `awaiting_human`, освободить профиль Qwen/Arena |
| `POST` | `/admin/verifications/{id}/complete` | подтвердить завершение и разбудить waiters |
| `POST` | `/admin/verifications/{id}/cancel` | отменить сессию |
| `POST` | `/admin/auth/export` | повторный экспорт native-файлов |
| `POST` | `/admin/providers/{id}/reset` | сброс breaker/RPM/суточной квоты провайдера и его записей sticky-chat |
| `POST` | `/admin/limits/reset` | сброс клиентских лимитов |

`GET /admin/auth` отдаёт `store` и `repos` (`deepseek`, `qwen`, `glm`) через
`safe_path`: путь относительно CWD, `~/...` под домашним каталогом, иначе
basename — без абсолютного префикса. `POST /admin/verifications/{id}/prepare`
по-прежнему возвращает `profile_dir` и `store_path` (в `profile` и плоскими
полями), нужные CLI верификации.

`GET /admin/status` и `GET /admin/providers` содержат `egress_proxy`:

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

`mode` — `off`, `egress` или `all`. `safe_url` не содержит userinfo и может
начинаться с `http://`, `https://`, `socks5://` или `socks5h://`; `scheme`
дублирует её явно. `username`, `password` и credential-bearing `httpx_proxy` в
ответ не попадают. `region` — операторская метка endpoint'а из
`FP_PROXY_REGIONS` или `null`. SOCKS5 используется только для HTTP-транспортов;
browser egress требует HTTP(S). Без активного пула возвращается `enabled=false`,
`mode` из настроек и пустой `endpoints`. `last_error` — короткая безопасная
причина сбоя, без URL и traceback.

HTTP admin endpoints отдают `egress_proxy` только с полями `enabled`, `mode` и
`endpoints`; `configured`, `providers`, `provider_policies`, `regions` и
`error` в HTTP-ответ не входят. Их собирает только CLI `freeproxy-status`
локально из `.env` и `config/providers.json`: см.
[«Egress-политика в CLI»](#egress-политика-в-cli).
Полное описание режимов, регионов, переменных и диагностики:
[egress-proxy.md](egress-proxy.md).

В массиве `providers` (в `GET /admin/status` и `GET /admin/providers`) у
каждого провайдера есть поля egress-политики:

```json
{
  "egress_proxy": true,
  "egress_browser": false,
  "egress_allow_hosts": ["chat.example.com", "*.example.com"],
  "egress_region": "eu"
}
```

`egress_proxy` — HTTP-трафик провайдера через пул; `egress_browser` — только
Playwright-контекст native Qwen/Arena. `egress_browser: true` требует
`egress_proxy: true` и допустим только для `native: qwen`/`native: arena`;
при `egress_browser: false` браузер идёт напрямую (`--no-proxy-server`).
`egress_allow_hosts` — нормализованный allowlist назначений или `null`
(разрешены все хосты). Пустой список в конфигурации запрещён; allowlist
несовместим с `egress_browser: true`. `egress_region` — операторская метка
региона или `null`; провайдер с регионом использует только endpoints с этой
меткой (без кросс-регионального fallback). Запрос на хост вне allowlist
завершается ошибкой:

```json
{
  "error": {
    "message": "Egress destination 'denied.example' is not allowed by the provider allowlist",
    "type": "permission_error",
    "code": "egress_destination_denied",
    "param": null,
    "hint": "Add the destination host to the provider's egress_allow_hosts in config/providers.json, or set egress_allow_hosts to null to allow every host."
  }
}
```

Прямого fallback при этом нет, прокси не выбирается и не штрафуется, а alias
может перейти к следующему target. Подробности:
[egress-proxy.md](egress-proxy.md#allowlist-назначений).

Без `FP_ADMIN_API_KEY` изменяющие запросы (POST) в режиме `FP_LOCAL_UI=1`
дополнительно требуют `X-FreeProxy-Admin: true`, чтобы браузер не мог отправить
их простым cross-site POST с loopback. Safe-запросы (`GET`/`HEAD`/`OPTIONS`)
доступны только с loopback и только при loopback `Host`; если передан
`Origin`, он должен совпадать с `scheme://Host[:port]` запроса (схема — из
самого запроса, `X-Forwarded-Proto` игнорируется), иначе `403`, включая
`Origin: null`. CORS-заголовки к `/admin/*` и `/ui/*` не добавляются, даже при
настроенном `FP_CORS_ORIGINS`.

Пример:

```bash
curl http://127.0.0.1:8080/admin/status \
  -H "X-Admin-Key: <admin-key>"
```

## Egress-политика в CLI

`freeproxy-status --json` собирает объект `egress_proxy` локально из `.env` и
`config/providers.json` и отдаёт расширенный набор полей:

- `mode` — `off`, `egress` или `all`;
- `configured` — число валидных proxy URL;
- `providers` — id opted-in провайдеров;
- `provider_policies` — по элементу на opted-in провайдера: `id`,
  `allow_hosts`, `region`, `browser`, `auth`;
- `regions` — карта `safe_url -> region`;
- `error` — безопасная ошибка конфигурации или `null`.

`provider_policies` и `regions` есть только в CLI-выводе `freeproxy-status`;
HTTP admin endpoints их не отдают. `freeproxy-check` использует общие
настройки, но egress-объект не печатает.

`provider_policies[]`:

```json
{
  "id": "glm",
  "allow_hosts": null,
  "region": "eu",
  "browser": false,
  "auth": "direct"
}
```

`auth` всегда равен `"direct"`: `freeproxy-auth` и `freeproxy-verify` —
отдельные CLI-процессы, которые не используют управляемый пул. При
самостоятельном запуске браузера они передают `--no-proxy-server`;
`freeproxy-auth login <provider> --cdp-url` подключается к внешнему Chrome и
является ручным исключением. `browser` относится только к gateway-браузеру
Qwen/Arena и `egress_browser`.

## Ошибки

Формат:

```json
{
  "error": {
    "message": "Human readable message",
    "type": "invalid_request_error",
    "code": "invalid_request_error",
    "param": null,
    "provider": "glm",
    "hint": "Optional actionable suggestion"
  }
}
```

Поле `hint` опционально: шлюз добавляет его, когда знает следующее действие.
Например: `401` → отправить client key из `FP_API_KEYS`; `404` → посмотреть
`GET /v1/models`; `429` → повторить после `retry_after`; `503` → проверить
auth и запустить `freeproxy-doctor`. Клиенты, не знающие поле, могут его
игнорировать.

| HTTP | `code` | Когда |
|---:|---|---|
| 400 | `invalid_request_error` | пустые `messages`, неверный JSON, `Content-Type` не JSON, конфликт provider-заголовка |
| 400 | `max_tokens_too_large` | `max_tokens` выше лимита шлюза |
| 401 | `invalid_api_key` | ключ отсутствует/неверен |
| 403 | `admin_forbidden` | нет доступа к `/admin/*` |
| 402 | `quota_exhausted` | исчерпана бесплатная квота upstream (код upstream'а, обычно `quota_exhausted`) |
| 404 | `model_not_found` | неизвестный namespace/model |
| 404 | `provider_not_found` | неизвестный provider в admin reset |
| 408 | `request_timeout` | истёк `FP_BODY_READ_TIMEOUT_SECONDS` при чтении тела |
| 413 | `payload_too_large` | тело больше `FP_MAX_BODY_BYTES` |
| 422 | `validation_error` | ошибка FastAPI-валидации служебных endpoint'ов |
| 429 | `rate_limit_exceeded` | клиентский/провайдерский лимит |
| 429 | `chat_busy` | диалог `(provider, conversation_key)` занят другим запросом; `Retry-After` до 30 с, busy не считается ошибкой upstream |
| 502 | `upstream_error` | upstream вернул не-JSON/сломанный ответ |
| 503 | `verification_required` | нужна ручная captcha/WAF/auth-проверка (`code`: `captcha_required`, `waf_challenge`, `auth_required`) |
| 503 | `browser_unavailable` | локальный браузер/Playwright не запустился (Qwen); подсказка `uv run playwright install chromium`, без HITL-сессии |
| 503 | `provider_unavailable` | все кандидаты недоступны/в cooldown |
| 503 | `provider_busy` | не дождались слота concurrency |
| 503 | `gateway_busy` | не дождались общего слота |
| 503 | `gateway_paused` | оператор поставил шлюз на паузу; новые клиентские запросы отклоняются |
| 500 | `internal_error` | непредвиденная ошибка (детали только в логе) |

`408 request_timeout` возвращается только при таймауте чтения тела запроса;
для HTTP/1.x ответ закрывает соединение (`Connection: close`), чтобы клиент не
переиспользовал незавершённый запрос. HTTP/2 терминируется на reverse proxy,
который должен закрыть/reset stream.

При `4xx` от upstream (кроме 401/403/408/429) шлюз возвращает статус и тело
ошибки upstream'а, чтобы клиент видел причину. Для `402` и `429` заголовок
`Retry-After` upstream сохраняется в ответе шлюза. При `401/403`, captcha/WAF
в режиме `hybrid`/`async` шлюз возвращает `503 verification_required` с
`verification.id` и заголовками `X-FreeProxy-Verification*`; в режиме `off`
остаётся legacy-`provider_unavailable`/fallback.

Non-parkable сигналы (`provider_not_configured`, `waf_ip`, `env_config`, `wait`,
`none`) не создают сессию и не удерживают запрос на
`FP_VERIFICATION_HOLD_SECONDS`. `provider_not_configured` (нет токена/кредов)
сразу даёт fallback или `503` без HITL-сессии и без 90-секундного ожидания.
Если у alias есть следующий target, шлюз записывает реальный upstream-статус в
breaker/metrics и продолжает fallback; для `429` cooldown считается по
`Retry-After`. Поэтому 401/403/captcha/WAF с non-parkable action и следующим
target могут не попасть в ответ и раствориться в успешном ответе другого
провайдера. Только на последнем target возвращается `503 verification_required`
без `verification.id`. `browser_unavailable` (Qwen) — не verification-сигнал:
запрос не паркуется, возвращается `503` с подсказкой
`uv run playwright install chromium` или выполняется fallback.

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

Клиент должен повторить запрос после завершения сессии. `Retry-After` задаёт
минимальную паузу. Для `waf_ip`, `provider_not_configured` и GigaChat
`command`/`id` могут быть `null`: сессия не создаётся, действие невозможно в
браузере. Подробно: [verification.md](verification.md).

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

- Anthropic Messages `/v1/messages` (используйте `/v1/chat/completions` или
  `/v1/responses`).
- Stateful-возможности Responses API (`store`, `previous_response_id`,
  `conversation`, `background`) и встроенные инструменты — шлюз stateless,
  обслуживает только подмножество `/v1/responses`.
- Qwen image/video endpoints — они остаются на Qwen-прокси.
- Эмбеддинги, аудио, батчи.
