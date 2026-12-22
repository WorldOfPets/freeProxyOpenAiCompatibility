# YandexGPT (Yandex AI Studio)

Официальный OpenAI-совместимый API Yandex AI Studio. `yandex`: HTTP-провайдер без браузера, OAuth, native-адаптера; общий routing, alias-fallback, лимиты, breaker, streaming.

> **Отключён по умолчанию** (`config/providers.json`, `config/providers.docker.json`), вне alias. Включение: token store (`freeproxy-auth login yandex`), env, `config/providers.local.json`.

## Что нужно
Yandex Cloud с AI Studio; API-ключ сервисного аккаунта с ролью на AI Studio; Folder ID каталога с включённым
сервисом. Создаются в консоли Yandex Cloud; не коммитьте/не публикуйте.

## Авторизация (предпочтительно)
`uv run freeproxy-auth login yandex`: открывает `https://console.yandex.cloud/`, скрыто спрашивает API-ключ
(`getpass`) и folder ID (`input`), пишет `secrets/tokens.json` (`yandex`), значения не печатает.
Браузер/cookies/captcha не нужны. Yandex не входит в `login all` (там только DeepSeek, Qwen и GLM) — нужен явный
`login yandex`; `login yandex --headless` спрашивает ключ/folder ID без браузера.

`"auto_enable": true`: старт включает провайдера при ключе и folder ID (env/config важнее store); после
`login yandex` перезапуск. `/ui/models` и раздел «Чат» (бывший Playground) показывают `yandex/...`; «Сервисы»
(`/ui/providers`) показывают статус входа и команду `uv run freeproxy-auth login yandex` (поля `has_api_key`/`has_folder_id`/`source` — только в `/ui/api/auth`, не в экране). `"enabled": false` перебивает `auto_enable`; без
полных credentials выключен.

## Настройка через `.env` (альтернатива)
Env важнее store; systemd/Docker без `login`; `YANDEX_BASE_URL` по умолчанию `https://llm.api.cloud.yandex.net/v1`:

```dotenv
YANDEX_API_KEY=<API-ключ>
YANDEX_FOLDER_ID=<folder-id>
YANDEX_BASE_URL=
```

Реестр не нужен: `config/providers.json` уже содержит `auto_enable: true`; `config/providers.local.json` — только переопределение полей/лимитов (`FP_PROVIDERS_FILE`). Запись:

```json
{
  "id": "yandex", "base_url": "${YANDEX_BASE_URL:-https://llm.api.cloud.yandex.net/v1}",
  "api_key": "${YANDEX_API_KEY:-}", "auth_mode": "api-key", "auth_required": true,
  "auto_enable": true, "folder_id": "${YANDEX_FOLDER_ID:-}", "model_template": "gpt://{folder}/{model}",
  "max_tokens_field": "max_completion_tokens", "discover_models": false,
  "supports_vision": false, "rewrite_response_model": true
}
```

`${ENV}`/`${ENV:-default}` раскрываются по всему дереву (`folder_id`, `extra_headers`, `base_url`, `health_url`); хвостовой `/` в
`YANDEX_BASE_URL` нормализуется (health не идёт на `/v1//models`). Если `YANDEX_BASE_URL` (или `base_url` из token store при
`auto_enable`) — `http://` с ключом, нужен `https://` или `"allow_insecure_http": true`.

## Endpoint и модели
- По умолчанию `https://llm.api.cloud.yandex.net/v1`; `https://ai.api.cloud.yandex.net/v1` из консоли — тот же API (`YANDEX_BASE_URL` переопределяет). Chat `POST /chat/completions`; каталог `GET /models`.
- ID: `yandex/yandexgpt-5.1`, `yandex/yandexgpt-5-pro`, `yandex/aliceai-llm`, `yandex/aliceai-llm-flash`; наверх `gpt://<folder_id>/<model>`, folder ID скрыт.
- Список статический (`discover_models: false`): upstream `GET /v1/models` отдаёт `gpt://`/`emb://` URI с
  folder ID, поэтому discovery выключен, `/v1/models` только ID реестра. `discover_models: true` с `{folder}`
  запрещён; discovery отбрасывает ID с `://`. Доступность по каталогу; отсутствующая модель — ошибка upstream.
- `/readyz`: `GET /models` с `Api-Key` и project-заголовками; без роли `ai.models.viewer`/`yc.ai.models.viewer`
  возможен `503`; `/v1/models` и раздел «Чат» Yandex не скрывают, chat покажет ошибку upstream. Health кэш 30 с.

## Авторизация и заголовки
- `auth_mode: "api-key"` → `Authorization: Api-Key <key>` (store/`YANDEX_API_KEY`); folder ID: `OpenAI-Project`,
  `x-project` из `extra_headers`/model URI; клиентские `Authorization`/`X-API-Key` не пересылаются.
- `auth_required: true`: без `YANDEX_API_KEY`/`YANDEX_FOLDER_ID` провайдер disabled, конфиг не падает (ранний
  `503` вместо запроса без авторизации).

## max_completion_tokens
Yandex ждёт `max_completion_tokens` (`"max_tokens_field": "max_completion_tokens"`): без полей шлюз подставляет
`FP_DEFAULT_MAX_TOKENS`; только `max_tokens` переносится в `max_completion_tokens` и удаляется;
`max_completion_tokens` не перезаписывается; при обоих остаётся явный `max_completion_tokens`, `max_tokens`
удаляется. Перенос и при `inject_max_tokens: false` (флаг только для `FP_DEFAULT_MAX_TOKENS`); прочие —
`max_tokens`.

## Tools и streaming
`supports_tools: true`: `tools`, `tool_choice`, `tool_calls`, tool-сообщения без переписывания. Streaming —
обычный OpenAI SSE (`data:`, `[DONE]`).

`rewrite_response_model: true` заменяет `gpt://<folder_id>/<model>` на публичный ID в JSON, SSE, error body
(включая escaped `gpt:\\/\\/...` и ключи JSON). Redaction: `folder_id` и точный API-ключ в content/ключах,
plain-text error body, SSE `event: error`/`data:` (включая ключ, разбитый между чанками); ключ/folder ID не
попадают в ответы, `X-FreeProxy-Model`, `/v1/models`, `/admin/*`, логи. Глубина/число узлов ограничены
(огромное тело — остаточный риск); коллизия ключей: побеждает публичный/first, лог без значений.

## Изображения
Текстовая модель (`supports_vision: false`): image-часть (`image_url`, `input_image`, `image`) в Yandex не
маршрутизируется. Детектор обходит все сообщения и части без узлового бюджета (тело ограничено размером):
изображение после многих текстовых частей находится, большой текст не считается image-запросом.
Vision-провайдер в alias — туда; иначе `400 unsupported_image_input`. Текст как обычно.

## Лимиты
Реестр: `max_rpm: 10`, `max_requests_per_day: 400`, `max_concurrency: 2`, `queue_timeout_seconds: 30`,
`timeout_seconds: 300`, `max_retries: 0` — локальные предохранители, не квоты Yandex. Квоты от
модели/тарифа; сверх квоты upstream `429`, шлюз сохраняет `Retry-After`, открывает breaker.

## Ошибки
- `400` upstream → OpenAI-shape с rewrite модели; `429` → `429 rate_limit_exceeded` с `Retry-After`.
- `401`/`403`: fallback на следующий target, затем `503 provider_unavailable`; `5xx`/сеть: fallback/breaker, затем `503 provider_unavailable`.
- HITL нет: `verification: false`, браузера/captcha нет.

## Проверка
```bash
uv run python scripts/check_upstreams.py --config config/providers.local.json
curl -H "Authorization: Bearer <клиентский ключ>" http://127.0.0.1:8080/v1/models | grep yandex/
curl http://127.0.0.1:8080/v1/chat/completions -H "Authorization: Bearer <клиентский ключ>" -H "Content-Type: application/json" -d '{"model":"yandex/yandexgpt-5.1","messages":[{"role":"user","content":"Привет"}]}'
```

`check_upstreams.py` и `/readyz` дёргают `GET /models` с `Api-Key` и project-заголовками; ключи/folder ID не печатаются.

## Ограничения
- API платный, бесплатного тарифа нет; список моделей статический, вручную; unit-тесты без реального API (`httpx.MockTransport`).
- Изображения, `reasoning_effort` и др. от модели; шлюз переписывает только `model` и `max_completion_tokens`.

Исследование: [research.md](../research.md#yandexgpt-yandex-ai-studio).
