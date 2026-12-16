# YandexGPT (Yandex AI Studio)

Официальный OpenAI-совместимый API Yandex AI Studio. Провайдер `yandex` — обычный HTTP-провайдер без браузера, OAuth и native-адаптера; работают общий routing, alias-fallback, лимиты, breaker и streaming.

> **Отключён по умолчанию** в `config/providers.json` и `config/providers.docker.json`, не входит в alias. Включение — через token store (`freeproxy-auth login yandex`), env или локальный `config/providers.local.json`.

## Что нужно
Нужны аккаунт Yandex Cloud с доступом к AI Studio, API-ключ сервисного аккаунта с ролью на AI Studio и Folder ID каталога с включённым сервисом. Ключ и folder ID создаются в консоли Yandex Cloud; не коммитьте их и не передавайте в issue/PR.

## Авторизация (предпочтительно)
Вход: `uv run freeproxy-auth login yandex`. Команда открывает `https://console.yandex.cloud/`, скрыто спрашивает
API-ключ (`getpass`) и folder ID (`input`), сохраняет в `secrets/tokens.json` под `yandex`; значения не печатаются.
Браузерная сессия, cookies и captcha не используются. `login all` тоже включает Yandex
(пустой ввод пропускает без ошибки); `login yandex --headless` не открывает браузер, но спрашивает ключ/folder ID.

`"auto_enable": true`: при старте шлюз включает провайдера, если есть и API-ключ, и folder ID (env/config важнее store).
После `login yandex` перезапустите шлюз. `/ui/models` и playground показывают `yandex/...`; `/ui/auth` —
`API key: есть/нет`, `Folder ID: есть/нет` и `Источник` (`env`/`config`/`store`). Явный `"enabled": false` перебивает
`auto_enable`; без полных credentials не включается.

## Настройка через `.env` (альтернатива)
Env важнее token store; путь для systemd/Docker без `login`; `YANDEX_BASE_URL` по умолчанию `https://llm.api.cloud.yandex.net/v1`:

```dotenv
YANDEX_API_KEY=<API-ключ>
YANDEX_FOLDER_ID=<folder-id>
YANDEX_BASE_URL=
```

Отдельный реестр не нужен: `config/providers.json` уже содержит `auto_enable: true`. Локальный `config/providers.local.json` нужен только для переопределения полей/лимитов (`FP_PROVIDERS_FILE`). Запись в реестре:

```json
{
  "id": "yandex", "base_url": "${YANDEX_BASE_URL:-https://llm.api.cloud.yandex.net/v1}",
  "api_key": "${YANDEX_API_KEY:-}", "auth_mode": "api-key", "auth_required": true,
  "auto_enable": true, "folder_id": "${YANDEX_FOLDER_ID:-}", "model_template": "gpt://{folder}/{model}",
  "max_tokens_field": "max_completion_tokens", "discover_models": false,
  "supports_vision": false, "rewrite_response_model": true
}
```

`${ENV}`/`${ENV:-default}` раскрываются по всему дереву реестра (`folder_id`, `extra_headers`, `base_url`, `health_url`). Хвостовой `/` в `YANDEX_BASE_URL` нормализуется (health не уходит на `/v1//models`).

## Endpoint и модели
- По умолчанию `https://llm.api.cloud.yandex.net/v1`; `https://ai.api.cloud.yandex.net/v1` из консоли — тот же API (переопределяется `YANDEX_BASE_URL`). Chat: `POST /chat/completions`; каталог: `GET /models`.
- Публичные ID: `yandex/yandexgpt-5.1`, `yandex/yandexgpt-5-pro`, `yandex/aliceai-llm`, `yandex/aliceai-llm-flash`; наверх уходит `gpt://<folder_id>/<model>`, folder ID клиент не видит.
- Список статический (`discover_models: false`): upstream `GET /v1/models` отдаёт `gpt://`/`emb://` URI с folder ID,
  поэтому discovery выключен, `/v1/models` показывает только ID из реестра. Конфиг запрещает `discover_models: true` с
  `{folder}`; discovery отбрасывает ID с `://`. Доступность моделей зависит от каталога; отсутствующая модель — ошибка
  upstream.
- `/readyz` — `GET /models` с `Api-Key` и project-заголовками; без роли `ai.models.viewer`/`yc.ai.models.viewer` возможен `503`; `/v1/models` и playground Yandex не скрывают, chat покажет ошибку upstream. Health кэшируется на 30 секунд.

## Авторизация и заголовки
- `auth_mode: "api-key"` → `Authorization: Api-Key <key>` (token store или `YANDEX_API_KEY`); folder ID — `OpenAI-Project` и `x-project` из `extra_headers` и model URI; клиентские `Authorization`/`X-API-Key` не пересылаются.
- `auth_required: true`: без `YANDEX_API_KEY` и `YANDEX_FOLDER_ID` провайдер disabled, конфиг не падает (ранний `503` вместо запроса без авторизации).

## max_completion_tokens
Yandex ожидает `max_completion_tokens` (`"max_tokens_field": "max_completion_tokens"`): без полей шлюз подставляет
`FP_DEFAULT_MAX_TOKENS`; только `max_tokens` переносится в `max_completion_tokens` и удаляется; `max_completion_tokens`
не перезаписывается; при обоих остаётся явный `max_completion_tokens`, `max_tokens` удаляется. Перенос работает и при
`inject_max_tokens: false` (флаг управляет только подстановкой `FP_DEFAULT_MAX_TOKENS`); остальные провайдеры используют
`max_tokens`.

## Tools и streaming
`supports_tools: true`: `tools`, `tool_choice`, `tool_calls`, tool-сообщения проходят без переписывания. Streaming — обычный OpenAI SSE (`data:` и `[DONE]`).

`rewrite_response_model: true` заменяет `gpt://<folder_id>/<model>` на публичный ID в JSON, SSE и error body, включая
escaped `gpt:\\/\\/...` и ключи JSON. Redaction покрывает `folder_id` и точное значение API-ключа в content/ключах,
plain-text error body, SSE `event: error`/`data:` (включая ключ, разбитый между чанками): ключ и folder ID не попадают в
ответы, `X-FreeProxy-Model`, `/v1/models`, `/admin/*` и логи. Замена ограничена по глубине/числу узлов
(экстремально большое тело — теоретический остаточный риск); при коллизии ключей побеждает публичный/first, коллизия
логируется без значений.

## Изображения
Текстовая модель, `supports_vision: false`: запрос с image-частью (`image_url`, `input_image`, `image`) в Yandex не
маршрутизируется. Детектор просматривает все сообщения и части без узлового бюджета (тело запроса уже ограничено
по размеру): изображение после большого числа текстовых частей находится, а большой текстовый запрос не считается
image-запросом. Если в alias есть vision-провайдер — запрос уходит ему; иначе `400 unsupported_image_input`. Текст
работает как обычно.

## Лимиты
В реестре: `max_rpm: 10`, `max_requests_per_day: 400`, `max_concurrency: 2`, `queue_timeout_seconds: 30`,
`timeout_seconds: 300`, `max_retries: 0` — локальные предохранители, не квоты Yandex. Квоты зависят от модели/тарифа;
сверх квоты upstream `429`, шлюз сохраняет `Retry-After` и открывает breaker.

## Ошибки
- `400` upstream → клиенту в OpenAI-shape с rewrite модели; `429` → `429 rate_limit_exceeded` с `Retry-After`.
- `401`/`403` — обычный HTTP-путь: fallback на следующий target, затем `503 provider_unavailable`; `5xx`/сеть — fallback/breaker, затем `503 provider_unavailable`.
- HITL не используется: `verification: false`, браузера и captcha нет.

## Проверка
```bash
uv run python scripts/check_upstreams.py --config config/providers.local.json
curl -H "Authorization: Bearer <клиентский ключ>" http://127.0.0.1:8080/v1/models | grep yandex/
curl http://127.0.0.1:8080/v1/chat/completions -H "Authorization: Bearer <клиентский ключ>" -H "Content-Type: application/json" -d '{"model":"yandex/yandexgpt-5.1","messages":[{"role":"user","content":"Привет"}]}'
```

`check_upstreams.py` и `/readyz` дёргают `GET /models` с `Api-Key` и project-заголовками; ключи и folder ID не печатаются.

## Ограничения
- API платный, постоянного бесплатного тарифа нет; список моделей статический, поддерживается вручную; unit-тесты не вызывают реальный API (`httpx.MockTransport`).
- Изображения, `reasoning_effort` и др. зависят от модели; шлюз переписывает только `model` и `max_completion_tokens`.

Исследование: [research.md](../research.md#yandexgpt-yandex-ai-studio).
