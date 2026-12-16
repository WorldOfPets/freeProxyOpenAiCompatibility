# Нативный порт на Python: один процесс без внешних сервисов

FreeProxyAPI — один процесс `uv run freeproxy` на одном порту. Нативные адаптеры DeepSeek, Qwen и GLM работают внутри него; отдельные сервисы на `:3001`, `:3264` и `:9655` не нужны. Публичный OpenAI API, rate limits, алиасы и конфиг OpenCode прежние.

## Что переиспользовано

- `freeproxy-auth`: браузерные токены/cookies в `secrets/tokens.json`.
- Клиентские API-ключи, rate limits, алиасы, маршрутизация моделей и конфиг OpenCode.
- Обвязка SSE/JSON-ответов и admin/status-эндпоинты.
- `wasmtime` для WASM-решателя PoW в DeepSeek.

## Порт по провайдерам

### DeepSeek

Ядро `FreeDeepseekAPI`: auth-заголовки из `secrets/tokens.json` (`token`, `cookie`, `hif_*`, `wasm_url`); PoW `wasm_solve` через `wasmtime`; `/api/v0/chat_session/create`; SSE-парсер `/api/v0/chat/completion` (фрагменты, reasoning, finish reason); форматтер промптов и JSON-шим для tool calls; `deepseek-chat`, `deepseek-reasoner`, `deepseek-chat-search`; OpenAI JSON/SSE. Внешний base URL DeepSeek удалён.

### Qwen

Постоянный профиль Playwright от `freeproxy-auth` (токен, cookies, Baxia); `POST /api/v2/chats/new`; `POST /api/v2/chat/completions?chat_id=...` SSE; обновление токена со страницы при истечении; проброс tool calls и reasoning; OpenAI JSON/SSE. Процесс Node.js не нужен. Gateway-браузер используется только для Qwen WAF; у GLM браузер нужен только для обычного login (`freeproxy-auth`).

### GLM

Токены и подпись запроса перенесены из референсных Python-скриптов; `captcha_verify_param` не генерируется — автоматическое решение captcha не поддерживается, native GLM отвечает fail-closed; `/api/v2/chat/completions` SSE; prompt-шим для agent mode/tool calls. Go-процесс в рантайме не нужен; браузерный шаг остаётся только входом в аккаунт. Пул прогретых сессий не реализован: сбои уходят в общий circuit breaker.

## Готовность

- в `config/providers.json` только нативные провайдеры; нет `base_url` на внешние прокси;
- остановка трёх upstream-проектов не влияет на `uv run freeproxy`;
- чат, стриминг и tool calls DeepSeek/Qwen/GLM работают через `/v1/chat/completions`, в т.ч. `coding`/`auto` из OpenCode;
- тесты мокают протоколы upstream; реальный аккаунт не используется;
- README/docs больше не требуют запускать три прокси-сервера.

## Текущий статус

- [x] Захват авторизации для browser store-провайдеров (GLM, Qwen, DeepSeek, Arena); Yandex вручную (`login yandex`).
- [x] `wasmtime` для PoW DeepSeek.
- [x] Адаптер DeepSeek: auth store, PoW, create/delete chat session, bounded SSE/error bodies, SSE-парсер, tool-шим, OpenAI JSON/SSE, in-process ASGI-провайдер.
- [x] Адаптер Qwen: in-process Playwright page context, WAF-safe fetch, создание чата, SSE, tool-шим.
- [x] Адаптер GLM: HTTP-подпись, fail-closed без `captcha_verify_param`, SSE, tool-шим.
- [x] Удалены конфигурация upstream-шлюза и её документация.
- [x] `scripts/run_upstreams.py` — deprecated-алиас: `--help` не запускает gateway, неизвестные аргументы — код `2`.
- [x] Native SSE без полной буферизации: `StreamingASGITransport` отдаёт ответ после `http.response.start`, disconnect клиента отменяет задачу приложения.

### Замечания по Qwen

- `src/freeproxy/native/qwen.py` держит одну страницу Playwright на процесс и сериализует запросы (`max_concurrency: 1`).
- Страница загружает `chat.qwen.ai`, получает короткоживущий `localStorage.token` и вызывает `/api/v2/chats/new` + `/api/v2/chat/completions` через `page.evaluate`: Aliyun Baxia WAF отклоняет обычный HTTP. Подставляются захваченные `baxia_headers` и cookies; ответ стримится через экспортированную функцию страницы.
- **Первый** round-trip (токен, `POST /api/v2/chats/new`, completion POST до заголовков) ограничен `FIRST_RESPONSE_TIMEOUT_SECONDS` (90 с) или таймаутом провайдера, если он меньше: challenge WAF падает быстро.
- Стриминг использует **idle**-таймаут: полный `timeout_ms` применяется к каждому событию от последнего чанка. Молчащий стрим падает с `503 upstream_unavailable` (`Qwen stream stalled`), отменяет reader страницы и сбрасывает in-page handle.
- Модели — `GET /api/v2/models` только через уже запущенную страницу; принимаются вложенный `data.data` и список `data`. `/v1/models` никогда не запускает Playwright: пока страница тёплая — список аккаунта, иначе статический `MODELS`. Обнаружение ограничено `FIRST_RESPONSE_TIMEOUT_SECONDS`.
- `QwenService.models()` кэширует ID на `300s` под `asyncio.Lock`; неудача повторяется через ~`30s`, сохраняет последний удачный список, иначе используется `MODELS`. Завершённый чат планирует фоновое обновление; при закрытии оно отменяется (`QwenService.aclose`). Найденные имена передаются в upstream как есть.
- `Not_Found`/`Model_Not_Found`/`Model not found` → `404 model_not_found` с именем модели. `unauthorized`/`Token has expired` (или 401/403) → `401 upstream_auth_error` с подсказкой `freeproxy-auth login qwen`; шлюз классифицирует как `verification_reason=auth` → `503 verification_required` в HITL, legacy `off` — прежний `503`.
- Очистка (response-handle, перечитывание токена, удаление чата) ограничена `CLEANUP_TIMEOUT_SECONDS` (5 с) на шаг; ошибки подавляются. Lock освобождает только владеющий запрос.
- Aliyun punish-ответы (`_____tmd_____/punish`) в не-SSE и ошибочных ответах → `503 upstream_waf_blocked` с `verification_reason=waf`, `verification_action=browser_captcha`; срез тела — 300 символов.
- `QwenBrowserTransport.release_profile()` ждёт `_request_lock` до 10 с, закрывает page/context/browser/Playwright и ставит `_verification_paused`; `resume_profile()` снимает паузу, браузер стартует лениво. На паузе `_ensure_started()` отдаёт `503 verification_paused`.
- Ручная проверка: `uv run freeproxy-verify --provider qwen` (профиль освобождается через admin `prepare`) или `FP_QWEN_HEADLESS=false` + `uv run freeproxy-auth login qwen`; сервис captcha не решает.

### Замечания по GLM

- `src/freeproxy/native/glm.py`: HMAC-SHA256-подпись, `/api/v2/chat/completions`, SSE-парсер Z.AI по edit-событиям. Контент и reasoning буферизуются до финального кадра (edit может переписать текст), поэтому длинная генерация не отдаёт байты до финала.
- Captcha/device-token solver удалён: `captcha_verify_param` не выпускается, native GLM fail-closed.
- Одноразовые chat ID на каждый запрос; пула прогретых сессий нет. Сбои WAF/HTTP, кроме verification, идут в общий circuit breaker. Verification breaker не открывают: HITL-сессия или actionable-ошибка.
- Captcha-ошибка GLM — non-parkable `captcha`/`none`; при следующем target запрос уходит в fallback без HITL.

### Известные пробелы

- Vision-изображения не портированы в Qwen/GLM: части с картинками сворачиваются в `[image]`.
- Qwen использует один аккаунт из `secrets/tokens.json`; multi-account round-robin не портирован.
- У GLM нет парсера tool calls для agent ultra/LoRA — общий JSON-шим.

Тесты мокают протоколы через `httpx.MockTransport`/фейковые транспорты; в CI реальный аккаунт не используется.
