# Нативный порт на Python (один процесс, без внешних сервисов)

Документ описывает миграцию с текущей архитектуры шлюза на один процесс
FastAPI, который напрямую общается с DeepSeek, Qwen и GLM.

## Цель

Один процесс `uv run freeproxy`, один порт, без отдельных сервисов на `:3001`,
`:3264` или `:9655`. Публичный OpenAI-совместимый API, первичная авторизация
(onboarding), rate limits, алиасы и конфиг OpenCode остаются прежними.

## Что уже можно переиспользовать

- `freeproxy-auth`: сохраняет браузерные токены/cookies в `secrets/tokens.json`.
- Клиентские API-ключи, rate limits, алиасы, маршрутизация моделей и конфиг
  OpenCode.
- Обвязка SSE/JSON-ответов и admin/status-эндпоинты.
- `wasmtime` для WASM-решателя PoW в DeepSeek.

## Стадия 1 — нативный DeepSeek

Переносим ядро `FreeDeepseekAPI`:

- auth-заголовки из `secrets/tokens.json` (`token`, `cookie`, `hif_*`,
  `wasm_url`);
- WASM-решатель PoW (`wasm_solve` через `wasmtime`);
- `/api/v0/chat_session/create`;
- SSE-парсер `/api/v0/chat/completion` (фрагменты, reasoning, finish reason);
- форматтер промптов и JSON-шим для tool calls;
- `deepseek-chat`, `deepseek-reasoner`, `deepseek-chat-search`;
- вывод OpenAI JSON и SSE.

После этой стадии внешний base URL DeepSeek удаляется.

## Стадия 2 — нативный Qwen

Переносим путь запроса Qwen на Python:

- постоянный профиль Playwright от `freeproxy-auth` (токен + cookies + Baxia);
- `POST /api/v2/chats/new`;
- `POST /api/v2/chat/completions?chat_id=...` SSE;
- обновление токена со страницы, когда он истекает;
- проброс tool calls и reasoning;
- вывод OpenAI JSON/SSE.

Процесс Node.js не нужен. Браузер работает внутри Python-сервиса и
используется только для сессий Qwen/GLM, которым нужен контекст web WAF.

## Стадия 3 — нативный GLM

Самая сложная стадия:

- переносим обработку токенов/device-сессий из Go-коллектора токенов и
  референсных Python-скриптов (`captcha_param_gen.py`, `device_token_gen.py`,
  `signature_gen.py`);
- генерация параметров captcha Aliyun и подпись запроса (legacy solver выключен
  по умолчанию, `FP_GLM_CAPTCHA_SOLVER=1`);
- `/api/v2/chat/completions` SSE;
- prompt-шим для agent mode/tool calls;
- пул сессий и cooldown на WAF.

В рантайме процесс Go не нужен. Сбор токенов может остаться разовым шагом в
браузере, но собранные данные использует Python-сервис.

## Определение готовности

- В `config/providers.json` только нативные провайдеры; нет `base_url` на
  внешние прокси.
- Остановка трёх upstream-проектов не влияет на `uv run freeproxy`.
- Чат и стриминг DeepSeek/Qwen/GLM работают через `/v1/chat/completions`.
- Tool calls работают из OpenCode хотя бы для алиасов `coding`/`auto`.
- Тесты мокают протоколы upstream; проверки на реальном аккаунте
  документируются отдельно.
- README/docs больше не предлагают пользователю запускать три прокси-сервера.

## Текущий статус

- [x] Захват авторизации в браузере для всех browser store-провайдеров
      (GLM, Qwen, DeepSeek, Arena); Yandex вводится вручную (`login yandex`).
- [x] Зависимость `wasmtime` для PoW в DeepSeek.
- [x] Нативный адаптер DeepSeek (хранилище auth, PoW, создание сессии и
      удаление её после completion, bounded SSE/error bodies, SSE-парсер, шим
      для tool calls, OpenAI JSON/SSE, in-process ASGI провайдер).
- [x] Нативный адаптер Qwen (in-process контекст страницы Playwright,
      WAF-safe fetch, создание чата, SSE-парсер, шим для tool calls).
- [x] Нативный адаптер GLM (прямая HTTP-подпись, legacy captcha Aliyun только
      при `FP_GLM_CAPTCHA_SOLVER=1`, fallback на пул device-токенов, SSE-парсер,
      шим для tool calls).
- [x] Удалена конфигурация upstream-шлюза и посвящённая ей документация.
- [x] `scripts/run_upstreams.py` оставлен deprecated-алиасом: bridge-портов
      больше нет, `--help` не запускает gateway, неизвестные аргументы
      отклоняются с кодом `2`.
- [x] Native SSE проходит через gateway без полной буферизации:
      `StreamingASGITransport` отдаёт ответ после `http.response.start`, а
      disconnect клиента отменяет задачу native-приложения.

### Замечания по стадии 2 (Qwen)

- `src/freeproxy/native/qwen.py` держит одну страницу Playwright на процесс и
  сериализует запросы (`max_concurrency: 1`).
- Страница загружает `chat.qwen.ai`, получает короткоживущий
  `localStorage.token` и выполняет `/api/v2/chats/new` +
  `/api/v2/chat/completions` через `page.evaluate`. Это необходимо, потому что
  Aliyun Baxia WAF у Qwen отклоняет обычный HTTP и стриминг со стороны Node.
  Захваченные `baxia_headers` и cookies подставляются.
- Ответ стримится обратно через экспортированную функцию страницы, чтобы
  Python мог отдавать дельты OpenAI SSE в реальном времени.
- Круговые обращения к браузеру ограничены по времени. **Первый** round-trip
  (получение токена, `POST /api/v2/chats/new` и completion POST, возвращающий
  заголовки ответа) ограничен `FIRST_RESPONSE_TIMEOUT_SECONDS` (90s) или
  таймаутом провайдера, если он меньше, — так challenge Aliyun WAF падает
  быстро, а не выжидает 600-секундный таймаут провайдера.
- Для стриминга используется **idle**-таймаут: полный `timeout_ms` применяется
  к каждому событию с момента последнего полученного чанка, а не ко всему
  завершению, поэтому долгий, но живой ответ не обрывается. Молчащий стрим
  быстро падает с `503 upstream_unavailable` (`Qwen stream stalled`), отменяет
  reader страницы и сбрасывает in-page handle.
- Модели обнаруживаются через единственный веб-эндпоинт Qwen,
  `GET /api/v2/models`, только через **уже запущенную** страницу. Принимаются
  обе наблюдаемые формы payload — вложенный конверт `data.data` и список
  `data` верхнего уровня. `/v1/models` никогда не запускает Playwright: пока
  страница «тёплая», отдаётся список аккаунта, иначе — статический кортеж
  `MODELS`. Обнаружение ограничено `FIRST_RESPONSE_TIMEOUT_SECONDS`, поэтому
  challenge WAF не может подвесить листинг.
- `QwenService.models()` кэширует найденные ID на `300s` под `asyncio.Lock`.
  Неудачное обнаружение повторяется через ~`30s`, а не при каждом вызове;
  неудачное обновление сохраняет последний удачный список, а если списка нет
  вовсе — используется статический кортеж `MODELS`. Завершённый чат планирует
  фоновое «тёплое» обновление; этой задачей владеет сервис, и при закрытии она
  отменяется (`QwenService.aclose`). Имена, явно запрошенные из найденного
  списка, передаются в upstream-вызов как есть, а не сворачиваются к дефолтной
  модели.
- Upstream-ответы `Not_Found` / `Model_Not_Found` / `Model not found` на
  create-chat или completion POST мапятся в `404 model_not_found` с сообщением,
  называющим модель. `unauthorized` / `Token has expired` (или HTTP 401/403)
  мапятся в `401 upstream_auth_error` с подсказкой `freeproxy-auth login qwen`.
  Шлюз классифицирует это как `verification_reason=auth` и в HITL-режиме
  возвращает `503 verification_required` (legacy `off` — прежний `503`).
- Очистка (снятие response-handle, перечитывание токена, удаление чата)
  ограничена `CLEANUP_TIMEOUT_SECONDS` (5s) на шаг, а её ошибки подавляются,
  поэтому teardown не может упасть или зависнуть при нормальном завершении, на
  путях ошибок или при отключении клиента. Блокировку запроса освобождает
  только владеющий ею запрос.
- Тела punish-ответов Aliyun (`_____tmd_____/punish`) распознаются в не-SSE и
  ошибочных ответах и отдаются как `503 upstream_waf_blocked` с
  `verification_reason=waf`, `verification_action=browser_captcha` (раньше было
  `502 upstream_error`); срезы тела по-прежнему ограничены 300 символами.
- `QwenBrowserTransport.release_profile()` ждёт `_request_lock` до 10 секунд,
  закрывает page/context/browser/Playwright и ставит `_verification_paused`,
  чтобы `freeproxy-verify` мог открыть тот же профиль. `resume_profile()` снимает
  паузу; браузер стартует лениво при следующем запросе. Пока профиль на паузе,
  `_ensure_started()` возвращает `503 verification_paused`, а не открывает второй
  Chrome.
- Чтобы пройти ручную проверку Access Verification (слайдер), запустите
  `uv run freeproxy-verify --provider qwen` (профиль освобождается через admin
  `prepare`) или `FP_QWEN_HEADLESS=false` + `uv run freeproxy-auth login qwen`;
  сам сервис никогда не пытается решать captcha.

### Замечания по стадии 3 (GLM)

- `src/freeproxy/native/glm.py` реализует HMAC-SHA256-подпись запроса, прямые
  вызовы `/api/v2/chat/completions` и SSE-парсер Z.AI на основе edit-событий.
  Контент и reasoning буферизуются до финального кадра: edit-события могут
  переписать уже отправленный текст, а SSE не умеет откатывать дельты. Плата —
  длинная генерация не отдаёт клиенту байты до финала.
- `src/freeproxy/native/glm_captcha/` — Python-порт референсных скриптов
  device-token/captcha с указанием лицензии MIT. Он может выпустить device-токен
  из свежей сессии `InitCaptchaV3` или использовать `tokens.sqlite`, собранный
  legacy-коллектором (`FP_GLM_TOKENS_DB`).
- Одноразовые chat ID генерируются на каждый запрос; пула предварительно
  прогретых сессий нет. Сбои WAF/HTTP, кроме verification-сигналов, попадают в
  существующий circuit breaker провайдера, а не в отдельный цикл cooldown для
  GLM. Verification-ошибки breaker не открывают; вместо этого создаётся HITL-
  сессия или возвращается actionable-ошибка.
- Risk-движок Aliyun всё ещё может ответить `F001` для синтетических/чужих
  device-сессий. Это решение risk-движка, а не ошибка криптографии; надёжный
  путь — пул токенов, собранный с того же аккаунта/IP.

### Известные пробелы

- Загрузка изображений для vision не портирована в нативные Qwen/GLM; части с
  изображениями сворачиваются в текст `[image]` в промпте.
- Qwen использует единственный аккаунт из `secrets/tokens.json`;
  multi-account пул с round-robin из FreeQwenApi не портирован.
- У GLM нет парсера tool calls для agent ultra/LoRA; используется общий
  JSON-шим для tool calls.

Тесты мокают все протоколы провайдеров через `httpx.MockTransport` / фейковые
транспорты; в CI реальный аккаунт не используется.
