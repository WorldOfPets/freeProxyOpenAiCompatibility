# YandexGPT (Yandex AI Studio)

YandexGPT — официальный OpenAI-совместимый API Yandex AI Studio. Провайдер
`yandex` работает как обычный HTTP-провайдер: без браузера, без OAuth и без
native-адаптера. Шлюз переиспользует общий routing, alias-fallback, лимиты,
circuit breaker и streaming.

> Провайдер **отключён по умолчанию** в `config/providers.json` и
> `config/providers.docker.json` и не входит ни в один alias. Включите его
> через token store (`freeproxy-auth login yandex`) или локальный
> `config/providers.local.json`.

## Что нужно

1. Аккаунт Yandex Cloud с доступом к AI Studio.
2. API-ключ сервисного аккаунта с ролью на AI Studio.
3. Folder ID каталога, в котором включён сервис.

Ключ и folder ID создаются в консоли Yandex Cloud. Не коммитьте их и не
передавайте в issue/PR.

## Авторизация (предпочтительно)

```bash
uv run freeproxy-auth login yandex
```

Команда открывает `https://console.yandex.cloud/` для ручного входа, скрыто
спрашивает API-ключ (`getpass`) и folder ID (`input`) и сохраняет их в
`secrets/tokens.json` под `yandex`. Значения не печатаются. Браузерная сессия,
cookies и captcha не используются: это официальный API-ключ сервисного
аккаунта, а не login в веб-чат.

`login all` тоже включает Yandex; пустой ввод в `login all` пропускает
провайдера без ошибки. `login yandex --headless` не открывает браузер, но
ключ/folder ID всё равно запрашивает.

В реестре у Yandex стоит `"auto_enable": true`: при старте шлюз читает
`secrets/tokens.json` и включает провайдера, если есть и API-ключ, и folder ID.
После `login yandex` перезапустите работающий шлюз. UI покажет
`yandex/...` в `/ui/models` и playground сразу после включения; `/ui/auth`
показывает `API key: есть/нет`, `Folder ID: есть/нет` и `Источник`
(`env`/`config`/`store`).
Явный `"enabled": false` в JSON/local config перебивает `auto_enable`; без
явного флага провайдер включается только при полных credentials.

## Настройка через `.env` (альтернатива)

Переменные окружения имеют приоритет над token store. Этот путь полезен для
systemd/Docker и не требует `login`:

```dotenv
YANDEX_API_KEY=<API-ключ>
YANDEX_FOLDER_ID=<folder-id>
# Необязательно; по умолчанию https://llm.api.cloud.yandex.net/v1
YANDEX_BASE_URL=
```

Для env-пути отдельный реестр не обязателен: `config/providers.json` уже содержит
`auto_enable: true`, поэтому при наличии `YANDEX_API_KEY` и `YANDEX_FOLDER_ID`
провайдер включится при старте. Локальный `config/providers.local.json` нужен
только чтобы переопределить поля/лимиты и указать его через
`FP_PROVIDERS_FILE`:

Запись в реестре уже содержит все нужные поля:

```json
{
  "id": "yandex",
  "base_url": "${YANDEX_BASE_URL:-https://llm.api.cloud.yandex.net/v1}",
  "api_key": "${YANDEX_API_KEY:-}",
  "auth_mode": "api-key",
  "auth_required": true,
  "auto_enable": true,
  "folder_id": "${YANDEX_FOLDER_ID:-}",
  "model_template": "gpt://{folder}/{model}",
  "max_tokens_field": "max_completion_tokens",
  "discover_models": false,
  "supports_vision": false,
  "rewrite_response_model": true
}
```

`${ENV}` и `${ENV:-default}` раскрываются по всему дереву реестра, поэтому
`folder_id`, `extra_headers`, `base_url` и `health_url` можно задавать через
окружение, не храня секреты в JSON. Хвостовой `/` в `YANDEX_BASE_URL`
нормализуется: health-запрос не уходит на `/v1//models`. Если
`YANDEX_BASE_URL` (или `base_url` из token store, подставляемый при
`auto_enable`) использует `http://` при непустом ключе, загрузка конфига
отклоняется: нужен `https://` или явный `"allow_insecure_http": true` в записи
провайдера.

## Endpoint и модели

- По умолчанию: `https://llm.api.cloud.yandex.net/v1`.
- В консоли AI Studio может показываться `https://ai.api.cloud.yandex.net/v1`;
  это тот же API. Переопределите `YANDEX_BASE_URL`, если ваш каталог/пример
  использует другой хост.
- Chat: `POST /chat/completions`; каталог: `GET /models`.
- Публичные ID клиента: `yandex/yandexgpt-5.1`, `yandex/yandexgpt-5-pro`,
  `yandex/aliceai-llm`, `yandex/aliceai-llm-flash`.
- Наверх уходит model URI `gpt://<folder_id>/<model>`; клиент folder ID не
  видит.

Список моделей статический: `discover_models: false`. Yandex `GET /v1/models`
отдаёт `gpt://...` и `emb://...` URI вместе с folder ID, поэтому discovery
выключен, а `/v1/models` показывает только публичные ID из реестра. Конфиг
запрещает `discover_models: true` вместе с `{folder}` в `model_template`, а
discovery дополнительно отбрасывает ID, содержащие `://`. Каталог моделей и
доступность зависят от аккаунта; если модели нет в вашем каталоге, upstream
вернёт ошибку.

`/readyz` проверяет `GET /models` с `Api-Key` и project-заголовками. Если у
сервисного аккаунта нет роли `ai.models.viewer`/`yc.ai.models.viewer`,
readiness может вернуть `503`; `/v1/models` и playground при этом не скрывают
Yandex, а chat-запрос покажет реальную ошибку upstream. Результат health
кэшируется на 30 секунд, поэтому повторные `/readyz` не дёргают `/models`
каждый раз.

## Авторизация и заголовки

- `auth_mode: "api-key"` → `Authorization: Api-Key <key>`, где key берётся из
  token store или `YANDEX_API_KEY`.
- Folder ID передаётся заголовками `OpenAI-Project` и `x-project` из
  `extra_headers`, а также в model URI.
- Клиентские `Authorization`/`X-API-Key` upstream не пересылаются; шлюз
  использует только ключ провайдера.
- В реестре `auto_enable: true`: при старте provider включается, если есть
  API-ключ и folder ID из env/config или token store. Env/config важнее store.
- В реестре `auth_required: true`: если итоговых `YANDEX_API_KEY` и
  `YANDEX_FOLDER_ID` нет, провайдер остаётся disabled, а не роняет загрузку
  конфига. Это не даёт отправить prompt наверх без авторизации и получить
  только поздний `503`.

## max_completion_tokens

Yandex ожидает `max_completion_tokens`. Провайдер объявляет:

```json
"max_tokens_field": "max_completion_tokens"
```

- клиент не указал ни одного поля — шлюз подставляет
  `FP_DEFAULT_MAX_TOKENS` в `max_completion_tokens`;
- клиент указал только `max_tokens` — значение переносится в
  `max_completion_tokens`, `max_tokens` удаляется;
- клиент указал `max_completion_tokens` — значение не перезаписывается;
- если указаны оба, явный `max_completion_tokens` сохраняется, `max_tokens`
  удаляется.

Конверсия поля работает и при `inject_max_tokens: false`: флаг управляет
только подстановкой `FP_DEFAULT_MAX_TOKENS`, а не переносом явного значения.

Для остальных провайдеров поведение не изменилось: используется
`max_tokens`.

## Tools и streaming

`supports_tools: true`: `tools`, `tool_choice`, `tool_calls` и tool-сообщения
проходят без переписывания. Streaming — обычный OpenAI SSE (`data:`-чанки и
`[DONE]`).

`rewrite_response_model: true` заменяет upstream-строку
`gpt://<folder_id>/<model>` на публичный ID в JSON-ответе, SSE-чанках и теле
ошибки. Заменяются и ключи JSON, и escaped-форма `gpt:\\/\\/<folder>\\/<model>`
в SSE. Redaction также покрывает `folder_id` и точное значение API-ключа в
content/ключах, plain-text error body и SSE `event: error`/`data:` — включая
ключ, разбитый между чанками. Поэтому ключ и folder ID не появляются в ответах,
`X-FreeProxy-Model`, `/v1/models`, `/admin/*` и логах шлюза. Замена ограничена
по глубине и количеству узлов, чтобы не разбирать бесконечно вложенный JSON;
для экстремально большого или глубокого тела остаётся теоретический остаточный
риск, что часть строк не будет переписана. На практике ответы Yandex далеко
ниже этого бюджета. При коллизии ключей JSON policy — «public/first wins»:
исходный публичный ключ важнее переписанного upstream-ключа, а коллизия
логируется без значений.

## Изображения

YandexGPT — текстовая модель, `supports_vision: false`. Запрос с image-частью
(`image_url`, `input_image`, `image`) не маршрутизируется в Yandex:

- детектор просматривает все сообщения и части в пределах общего бюджета; при
  исчерпании бюджета он fail closed — считает, что изображение есть;
- если в alias есть провайдер с поддержкой изображений, запрос уходит ему;
- если image-кандидатов не осталось, шлюз возвращает
  `400 unsupported_image_input`;
- текстовые запросы к Yandex работают как обычно.

## Лимиты

В реестре: `max_rpm: 10`, `max_requests_per_day: 400`,
`max_concurrency: 2`, `queue_timeout_seconds: 30`, `timeout_seconds: 300`,
`max_retries: 0`. Это локальные предохранители шлюза, а не квоты Yandex.
Фактические квоты зависят от модели и тарифа; сверх квоты upstream отвечает
`429`, шлюз сохраняет `Retry-After` и открывает breaker.

## Ошибки

- `400` от upstream возвращается клиенту в OpenAI-shape с rewrite модели.
- `401`/`403` — обычный HTTP-путь: fallback на следующий target, затем
  `503 provider_unavailable`. Отдельного native error path нет.
- `429` — `429 rate_limit_exceeded` с `Retry-After`.
- `5xx` и сетевые ошибки — fallback/breaker, затем `503 provider_unavailable`.
- HITL-верификация не используется: `verification: false`, браузерного входа
  и captcha у официального API нет.

## Проверка

```bash
uv run python scripts/check_upstreams.py --config config/providers.local.json
curl -H "Authorization: Bearer <клиентский ключ>" \
  http://127.0.0.1:8080/v1/models | grep yandex/
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <клиентский ключ>" \
  -H "Content-Type: application/json" \
  -d '{"model":"yandex/yandexgpt-5.1","messages":[{"role":"user","content":"Привет"}]}'
```

`scripts/check_upstreams.py` дергает `GET /models` с `Api-Key` и project
заголовками; ключи и folder ID не печатаются. `/readyz` проверяет тот же
endpoint.

## Ограничения

- API платный; постоянного бесплатного тарифа нет.
- Список моделей статический и должен поддерживаться вручную.
- Поддержка изображений, `reasoning_effort` и других полей зависит от
  выбранной модели; шлюз не переписывает тело запроса, кроме `model` и
  `max_completion_tokens`.
- Реальный Yandex API в unit-тестах не вызывается: тесты используют
  `httpx.MockTransport`.

Исследование и решение: [new-providers-research.md](../research/new-providers-research.md#yandexgpt-yandex-ai-studio).
