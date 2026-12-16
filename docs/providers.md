# Провайдеры

Все провайдеры работают **внутри `uv run freeproxy`**. Отдельные bridge'и,
Node.js и Go в runtime не нужны.

| Провайдер | Транспорт | Порт | Что требуется |
|---|---|---:|---|
| GLM / Z.AI | прямой HTTP + подпись; captcha не решается (fail-closed) | — | `freeproxy-auth login glm`, но запросы отвечают `captcha_failed`; нужен DeepSeek/Qwen |
| Qwen Chat | встроенный Playwright-сеанс | — | Chrome/Chromium и `freeproxy-auth login qwen` |
| DeepSeek Web | прямой HTTP + PoW (`wasmtime`) | — | `freeproxy-auth login deepseek` |
| GigaChat (Sber) | прямой HTTP + OAuth, OpenAI-compatible | — | `GIGA_AUTH_KEY` или `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET`, `GIGA_CA_BUNDLE` |
| YandexGPT (Yandex AI Studio) | прямой HTTP, OpenAI-compatible | — | `YANDEX_API_KEY`, `YANDEX_FOLDER_ID`; выключен по умолчанию |
| Arena.ai (эксперим.) | браузер Playwright + cookies | — | `freeproxy-auth login arena`; выключен по умолчанию, локальный opt-in, нарушает ToS |
| Pollinations Classic | обычный HTTP-провайдер, OpenAI-compatible | — | **opt-in**: `FP_DEMO_PROVIDER=true`, без ключа; локальный лимит 60/мин, 1000/день |

## Быстрый старт

```bash
uv sync
uv run playwright install chromium   # если нет Google Chrome
uv run freeproxy-auth login all
uv run python scripts/check_upstreams.py
uv run freeproxy
```

`freeproxy-auth` открывает обычный Chrome, ждёт вашего входа и **Enter** как
подтверждения, затем сохраняет токены/cookies в `secrets/tokens.json`. Подробно:
[auth.md](auth.md).

## Egress-прокси (opt-in)

По умолчанию провайдеры работают напрямую, а `HTTP_PROXY`/`HTTPS_PROXY` из
окружения игнорируются. Флаг `"egress_proxy": true` в записи провайдера
направляет его HTTP-трафик через доверенный пул HTTP(S)- или SOCKS5-прокси
(`FP_PROXY_*`). SOCKS5 (`socks5`/`socks5h`) используется только для
HTTP-транспортов; browser egress Playwright требует HTTP(S) endpoint.
Для native-провайдеров это работает так: GLM/DeepSeek/GigaChat проксируют
chat-транспорт, Arena — ещё catalog HTTP в режиме `all`. Qwen/Arena chat
выполняет Playwright-страница, поэтому их браузер проксируется только при
отдельном флаге `"egress_browser": true` (требует `egress_proxy` и разрешён
только для этих двух native-провайдеров); без него браузер идёт напрямую с
`--no-proxy-server`. При `egress_browser=true` в пуле (и в регионе) должен
быть HTTP(S) endpoint: socks-only пул — ошибка старта. Login
(`freeproxy-auth`), verification (`freeproxy-verify`), captcha, OAuth GigaChat
и установка CA не используют управляемый пул. Когда auth/verification CLI
сами запускают браузер, они передают `--no-proxy-server`;
`freeproxy-auth login <provider> --cdp-url` — ручное подключение к внешнему
Chrome. Egress их не покрывает. При отсутствии здоровых прокси провайдер не переключается на
direct.

Необязательный `"egress_allow_hosts": ["chat.example.com"]` ограничивает
назначения HTTP-трафика через пул (default deny для непустого списка; `null`
или отсутствие поля разрешает всё; `[]` — ошибка). Запрос на хост вне
allowlist возвращает `403 egress_destination_denied` без direct-fallback.
Комбинация с `egress_browser: true` запрещена: browser-трафик Qwen/Arena
gateway не видит, для него нужен ACL на прокси. Для `native: qwen` allowlist
запрещён (chat browser-only). Для `native: arena` он действует только на
catalog HTTP в `all`, а browser chat остаётся direct.

Регион выбирается операторской меткой:

```json
{
  "id": "glm",
  "egress_proxy": true,
  "egress_region": "eu"
}
```

Метки задаются в `FP_PROXY_REGIONS` как JSON `safe_url -> region` (не GeoIP).
Провайдер с `egress_region` использует только прокси этого региона; без
здорового endpoint'а в регионе запрос fail closed без кросс-регионального
fallback. Регион сочетается с allowlist и `egress_browser`.

Ограничения native-провайдеров:

- Qwen: `egress_region` требует `egress_browser: true`; без browser egress
  чат полностью browser-only, и регион был бы no-op — шлюз не стартует.
- Arena: без browser egress регион действует только на catalog HTTP в
  `FP_PROXY_MODE=all`; в `egress` он no-op, а browser chat всегда direct.
  Doctor предупреждает; при `egress_browser: true` регион применяется к
  браузеру.

Настройка, режимы и ограничения:
[egress-proxy.md](egress-proxy.md#регионы).

## Модели и алиасы

Список моделей, префиксов и алиасов без догадок:

```bash
uv run freeproxy-models              # локальный конфиг + /v1/models шлюза
uv run freeproxy-models --json       # для скриптов
uv run freeproxy-models --no-network # без HTTP
uv run freeproxy-models --provider glm
uv run freeproxy-models --aliases
```

Команда не печатает значения ключей. Если шлюз недоступен, она показывает
локальный конфиг и примечание. Exit code: `0` — успех, `1` — ошибка
настроек/`config/providers.json`, `2` — неверные аргументы. `--json` отдаёт
`aliases`, `providers` (`id`, `prefix`, `enabled`, `models`, `default_model`),
`advertised`, `source` (`gateway`/`local`) и `default_alias`.

`--aliases` влияет только на человекочитаемый вывод: в режиме `--json` он
игнорируется, потому что JSON уже содержит `aliases`. `--provider` фильтрует
секцию провайдеров, но не список alias'ов (alias'ы в конфиге общие). При
ошибке с `--json` команда печатает `{"ok": false, "error": ...}`.

Список моделей обновляется из upstream'ов в фоне (`/models`), TTL задаётся
`FP_MODEL_DISCOVERY_TTL_SECONDS`. После успешного discovery `/v1/models`
показывает только модели upstream'а; если он недоступен, используются
статически прописанные модели из конфига. Для Qwen список аккаунта появляется
только после первого чата, который запускает браузер: до этого `/v1/models`
отдаёт статический список. Подробнее:
[README](../README.md#модели-и-алиасы).

## GLM / Z.AI

Нативный провайдер (`native/glm.py`) ходит напрямую в `chat.z.ai`: HMAC-подпись
и edit-SSE. Автоматическое решение captcha не поддерживается, и gateway не
выдаёт `captcha_verify_param`. С настроенным токеном GLM отвечает нативно
`503 captcha_failed`, а через шлюз тем же `503 captcha_required`
(`error.verification.action=none`); с следующим target алиаса запрос уходит в
fallback. Для работы используйте DeepSeek/Qwen/другого провайдера.

Устройство адаптера, fail-closed и модели:
[providers/glm.md](providers/glm.md).

## Qwen Chat

Нативный провайдер (`native/qwen.py`) держит один Playwright-page на процесс и
выполняет запросы из реальной страницы `chat.qwen.ai`: Qwen WAF не пропускает
обычный HTTP. Нужны Chrome/Chromium и `freeproxy-auth login qwen`; при
WAF-challenge помогает `freeproxy-verify --provider qwen`.

Транспорт, discovery моделей и cleanup чата:
[providers/qwen.md](providers/qwen.md).

## DeepSeek Web

`src/freeproxy/native/deepseek.py` + `pow.py`:

- PoW `DeepSeekHashV1` через официальный WASM и `wasmtime`;
- `POST /api/v0/chat_session/create`, `POST /api/v0/chat_completion`;
- разбор `THINK`/`REASONING`, `RESPONSE`/`SEARCH`, patch-операций;
- tool-call prompt shim, разбор нативного DSML DeepSeek с полноширинными
  вертикальными чертами: блоки `invoke`/`parameter` превращаются в OpenAI
  `tool_calls`, несколько `invoke` в одном ответе поддерживаются, а сломанная
  разметка возвращает `malformed_tool_call`.

Модели: `deepseek-chat`, `deepseek-default`, `deepseek-v4-flash`,
`deepseek-v4.1-flash`, `deepseek-reasoner`, `deepseek-r1`,
`deepseek-chat-search` и search/expert-варианты.

## GigaChat (Sber)

Нативный провайдер (`native/giga.py`) с официальным OpenAI-совместимым API:
OAuth по кредам `GIGA_*`, российский CA bundle, `tools` транслируются в legacy
`functions`. Настройка доступа и CA: [gigachat.md](gigachat.md).

OAuth, трансляция tools, потоки и лимиты, TLS и переменные адаптера:
[providers/gigachat-adapter.md](providers/gigachat-adapter.md).

## YandexGPT (Yandex AI Studio)

Официальный OpenAI-совместимый HTTP-провайдер `yandex`, без native-адаптера и
браузера: `auth_mode: "api-key"` отправляет `Authorization: Api-Key`, folder ID
уходит в `gpt://<folder_id>/<model>` (`model_template`), используется
`max_completion_tokens`, `supports_vision: false`, `discover_models: false`.
Ключ и folder ID храните через `freeproxy-auth login yandex` (или `login all`).
Провайдер выключен по умолчанию: `auto_enable` включает его при старте, когда
креды есть в token store или `YANDEX_*`; env/config важнее token store.

Полный гайд: [providers/yandexgpt.md](providers/yandexgpt.md).
Исследование: [research/new-providers-research.md](research/new-providers-research.md#yandexgpt-yandex-ai-studio).

## Pollinations Classic (демо-провайдер)

Опциональный провайдер без авторизации для проверки установки: включается
явным `FP_DEMO_PROVIDER=true` или демо-лаунчерами, которые сами ставят
`FP_DEMO_ONLY=1`; модель `pollinations/openai-fast`, лимиты 60/мин, 1000/день и
один одновременный запрос на уровне провайдера. Промпты уходят третьей стороне:
не передавайте через него секреты, ключи и персональные данные.

Включение, демо-лаунчеры, ошибки и исследование кандидатов:
[providers/pollinations.md](providers/pollinations.md).

## Исследованные кандидаты

### Arena.ai — экспериментальный провайдер

Arena.ai — платформа сравнения и рейтинга моделей, а не официальный
inference-провайдер. В upstream-проекте решение по issue #14 — `not planned`:
ToS запрещают автоматизированный доступ. В этом форке добавлен экспериментальный
браузерный провайдер `native: "arena"`, но в `config/providers.json` и
`config/providers.docker.json` он **выключен по умолчанию**
(`"enabled": false`), поэтому репозиторий остаётся safe-by-default.
Локальный opt-in — через gitignored `config/providers.local.json`
(`FP_PROVIDERS_FILE`); подробности в
[providers/arena-experimental.md](providers/arena-experimental.md#локальный-opt-in).
При непустом `tools` Arena исключается из target'ов и не выбирается даже
после opt-in; пустой `tools: []` и `tool_choice` без `tools` фильтр не
включают. Демо-провайдер tools принимает и вычищает сам. `/health` и
`/readyz` Arena проверяют только наличие cookies, без проверки валидности.

- [providers/arena-experimental.md](providers/arena-experimental.md) — запуск,
  ограничения и предупреждение о ToS.
- [research/arena-research.md](research/arena-research.md) — исследование,
  ссылки и обоснование решения для upstream.

## Конфигурация

```json
{
  "id": "glm",
  "base_url": "http://glm.native",
  "api_key": "",
  "auth_mode": "none",
  "auth_required": false,
  "native": "glm",
  "prefix": "glm",
  "models": ["glm-5.3-flash"],
  "default_model": "glm-5.3-flash",
  "models_path": "/v1/models",
  "chat_path": "/v1/chat/completions",
  "max_rpm": 6,
  "max_requests_per_day": 300,
  "max_concurrency": 1,
  "timeout_seconds": 600
}
```

- `native`: `glm`, `qwen`, `deepseek`, `giga` или `arena`.
- `base_url`: синтетический хост для внутреннего `StreamingASGITransport`
  (`http://glm.native`, `http://qwen.native`, `http://deepseek.native`,
  `http://giga.native`, `http://arena.native`). Сетевых запросов на него нет.
- `allow_insecure_http`: явный opt-in (`false` по умолчанию) для `http://` в
  `base_url`/`health_url` при непустом `api_key`. Без него такой конфиг
  отклоняется при загрузке; `https://`, пустой или placeholder-ключ и
  синтетические `http://*.native` допустимы. Проверка действует и на
  `base_url` из token store при `auto_enable`; ключ в тексте ошибки не
  выводится.
- `models_path`/`chat_path`: `/v1/models` и `/v1/chat/completions`.
- `timeout_seconds`: таймаут чтения ответа; для нативных провайдеров это
  read-таймаут внутреннего клиента. `FP_REQUEST_CONNECT_TIMEOUT_SECONDS`
  относится к сетевым клиентам; у in-process `StreamingASGITransport` нет фазы
  connect, поэтому действует только read-таймаут.
- `max_concurrency`: для Qwen и Arena рекомендуется `1` (браузер/WAF); GLM —
  direct HTTP и по умолчанию fail-closed.
- `health_url` не нужен: health нативного провайдера проверяет token store
  (для `giga` — наличие `GIGA_*` креденшелов).
- `demo`: `true` только у демо-провайдера (Pollinations); такие провайдеры не
  считаются нативными и включаются только явным opt-in.
- `verification`: `true` разрешает HITL-сессию при captcha/WAF/auth-ошибке.
  Включено для `glm`, `qwen`, `deepseek`, `arena`; для
  `giga`/`yandex`/`pollinations` — `false`. Даже с `false` GigaChat
  возвращает actionable `env_config`-ошибку. Подробно:
  [verification.md](verification.md).
- `auth_mode`: `bearer`, `x-api-key`, `api-key` (Yandex: `Api-Key <key>`) или
  `none`.
- `auto_enable`: `true` только у Yandex; при старте включает провайдера, если
  token store (или env/config) содержит API-ключ и folder ID. Неполные
  credentials оставляют провайдера disabled. Явный `"enabled": false` в JSON
  или local config важнее `auto_enable`; `"enabled": true` без credentials
  тоже не активирует его.
- `folder_id`: ID каталога/проекта для `model_template`; не выводится в
  статусе, логах и ответах. Обязателен, если включённый провайдер использует
  `{folder}` в шаблоне.
- `model_template`: шаблон upstream-модели, по умолчанию `"{model}"`.
  Поддерживаются только `{model}` (ровно один раз) и `{folder}`;
  подстановка идёт без `str.format`, поэтому имя модели не интерпретируется
  как форматная строка. Пробелы и control-символы запрещены. Если есть
  `{folder}`, `discover_models` должен быть `false`, а
  `rewrite_response_model` — `true`, иначе загрузка конфига падает.
- `max_tokens_field`: `max_tokens` (по умолчанию) или
  `max_completion_tokens`; второй вариант переносит клиентский `max_tokens`.
- `discover_models`: `true` по умолчанию; `false` отключает фоновый
  `GET /models` и оставляет статический список (Yandex).
- `supports_vision`: `true` по умолчанию; `false` исключает провайдера из
  запросов с image-частями.
- `rewrite_response_model`: `true` заменяет upstream model URI на публичный
  ID в JSON, SSE и error body (Yandex, чтобы не утекал folder ID).

## Как шлюз общается с провайдерами

Для нативного провайдера создаётся внутреннее FastAPI-приложение и
подключается через `StreamingASGITransport`
(`src/freeproxy/native/transport.py`). Снаружи порт не открывается, но
сохраняются все преимущества `ProviderRuntime`: RPM, суточная квота,
concurrency, circuit breaker и fallback до `http.response.start`.

Транспорт возвращает ответ сразу после `http.response.start` и передаёт чанки
тела по мере того, как native-приложение их создаёт, поэтому SSE-дельты доходят
до клиента без ожидания полного ответа. Буферизация ограничена небольшой
очередью, которая создаёт back-pressure. Read-таймаут на один запрос берётся из
`timeout_seconds` провайдера. `FP_REQUEST_CONNECT_TIMEOUT_SECONDS` относится к
сетевым клиентам; у in-process ASGI-транспорта нет фазы connect, поэтому
health/discovery передают собственный per-request таймаут. При отключении
клиента задача native-приложения отменяется, а слоты и upstream-ресурсы
освобождаются. `FP_MAX_UPSTREAM_BYTES`
проверяется во время чтения потока, а не после полной буферизации: превышение
завершает стрим событием `error` с кодом `stream_too_large`.

Клиентский `Authorization`/`X-API-Key` **никогда** не пересылается провайдеру.
Веб-адаптеры сами читают токены из `secrets/tokens.json`; GigaChat берёт
OAuth-креденшелы из окружения (`GIGA_*`) и не использует token store.

## Sticky chat (opt-in)

`"chat_reuse": true` у native `deepseek`/`qwen`/`glm` закрепляет один upstream-чат
за парой `(provider, conversation_key)`; по умолчанию выключено. Ключ диалога,
assistant echo, lease/`chat_busy`, хранилище, probe и ограничения изоляции:
[providers/sticky-chat.md](providers/sticky-chat.md).

## Добавить свой OpenAI-совместимый провайдер

Можно добавить обычный HTTP-провайдер без `native`:

```json
{
  "id": "local",
  "name": "My local model",
  "base_url": "http://127.0.0.1:9000/v1",
  "allow_insecure_http": true,
  "api_key": "${LOCAL_UPSTREAM_KEY:-}",
  "auth_mode": "bearer",
  "prefix": "local",
  "models": ["my-coder"],
  "default_model": "my-coder",
  "health_url": "http://127.0.0.1:9000/health",
  "max_rpm": 10,
  "max_requests_per_day": 0,
  "max_concurrency": 2,
  "timeout_seconds": 300
}
```

`auth_mode`: `bearer`, `x-api-key`, `api-key` или `none`. Секреты храните через
`${ENV_VAR}` / `${ENV_VAR:-default}`, не в JSON. `"allow_insecure_http": true`
нужен для `http://` в `base_url`/`health_url`, если `api_key` непустой; для
удалённого провайдера используйте `https://` вместо этого флага. Провайдер без
ключа (`api_key: ""`, `auth_mode: "none"`) может использовать `http://` без
флага.

## Research

- [Новые провайдеры: доступность в России](research/new-providers-research.md) —
  YandexGPT, Cloudflare Workers AI, OpenRouter, Hugging Face, DuckDuckGo,
  Pollinations и Arena: решения и причины.
- [YandexGPT (Yandex AI Studio)](providers/yandexgpt.md) — HTTP-провайдер:
  ключ/folder ID, model URI, `max_completion_tokens`, tools, лимиты и ошибки.
- [arena.ai](research/arena-research.md) — upstream `not planned`; в этом форке
  реализован экспериментальный opt-in (`native: "arena"`), но ToS по-прежнему
  запрещают автоматизацию и прокси-доступ третьих лиц.
- [Pollinations Classic](research/demo-research.md) — сравнение демо-провайдеров
  без авторизации.

## Проверка

```bash
uv run freeproxy-auth status
uv run python scripts/check_upstreams.py
curl http://127.0.0.1:8080/health
curl -H "Authorization: Bearer <ключ>" http://127.0.0.1:8080/v1/models
```

`check_upstreams.py` проверяет веб-провайдеры по token store, Arena — по
cookies `arena-auth-prod-v1` или числовым чанкам `arena-auth-prod-v1.0`,
`.1`, ...; GigaChat — по наличию `GIGA_*` креденшелов, Yandex — по
`GET /models` с `Api-Key` и project-заголовками, а остальные внешние — по
health URL. Ключи и токены не печатаются.
