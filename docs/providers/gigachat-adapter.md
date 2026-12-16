# GigaChat: адаптер

`src/freeproxy/native/giga.py` — единственный провайдер с официальным OpenAI-совместимым API. Валидный OpenAI JSON/SSE пересылается без изменений; адаптер валидирует `2xx` (non-SSE, HTML/пустое тело, inline-конверты ошибок) и маппит в ошибки. Браузер не нужен: креды в окружении. Гайд: [gigachat.md](../gigachat.md).

## OAuth

- `POST https://ngw.devices.sberbank.ru:9443/api/v2/oauth` (`GIGA_TOKEN_URL`), заголовок `RqUID` — новый UUID на запрос.
- Авторизация: `Authorization: Bearer <GIGA_AUTH_KEY>` **или** `Authorization: Basic base64(<GIGA_CLIENT_ID>:<GIGA_CLIENT_SECRET>)`.
- Тело: `scope=<GIGA_SCOPE>` (`GIGACHAT_API_PERS`, `GIGACHAT_API_B2B`, `GIGACHAT_API_CORP`); токен ~30 минут (`expires_at` в мс epoch), обновление за 60 секунд до истечения и один раз принудительно после `401` от chat с повтором; обновления сериализованы.

## Chat

- `POST https://api.giga.chat/v1/chat/completions` (`GIGA_BASE_URL` + `/chat/completions`). Без tool-полей запрос идёт как есть; `tools`/`tool_calls` → legacy `functions`; `reasoning_content` и usage не переписываются.
- `stream: true`: валидный SSE без изменений, кроме `function_call` → `tool_calls`. Не-SSE `2xx`/`204` отклоняется до старта; SSE без `data:` завершается OpenAI-shaped error event и `[DONE]`, как и сетевая ошибка в середине.
- Модели: `GigaChat-3-Ultra`, `GigaChat-3-Pro`, `GigaChat-3-Lightning`, `GigaChat-2-Max`, `GigaChat-2-Pro`, `GigaChat-2`; неизвестное имя уходит как есть; `/v1/models` — статический список (discovery возвращает его же).

## Tools → legacy functions

GigaChat **не** понимает `tools`: возвращает XML-текст с `finish_reason="stop"`. Legacy `functions`/`function_call` работают, поэтому адаптер переводит обе стороны.

- **Запрос:** непустой `tools` → `functions` (`name`, `description`, `parameters`), `tools` удаляется; невалидные записи (не объект, нет `function.name`) отбрасываются; если функций не осталось — удаляются оба поля (пустой `functions` GigaChat не принимает; `tools: []` так же);
- `tool_choice` → `function_call`: `"auto"`/`"none"` без изменений, `{"type":"function","function":{"name":X}}` → `{"name":X}`, `"required"` → `{"name":X}` при одной функции, иначе `"auto"` + warning;
- assistant `tool_calls` → `function_call`: `arguments` из JSON-строки в объект, `tool_call_id` запоминается; пустой `tool_calls: []` удаляется (`content` сохраняется, `function_call` не добавляется);
- `role:"tool"` → `role:"function"`; `name` восстанавливается по `tool_call_id`, иначе warning и без `name`; `tool_call_id` удаляется;
- `content` функции обязан быть валидным JSON (`422 INVALID_PARAMS: invalid function result`): не-JSON оборачивается в JSON-строку, валидный JSON как есть, `null` → `""`, dict/list сериализуются, `content` не удаляется; legacy `function`-сообщения так же; остальные роли не меняются; запросы без tools идут байт-в-байт.

- **Ответ:** `message.function_call` → `message.tool_calls` (`id`, `type:"function"`, `name`, `arguments` JSON-строка), `finish_reason:"tool_calls"`; `function_call` и `functions_state_id` удаляются; `function_call` без `name` → `502 upstream_error` («GigaChat returned a function_call without a name»);
- SSE `delta.function_call` → `delta.tool_calls` (`index: 0`), `finish_reason:"tool_calls"`; прочие чанки, `[DONE]` и рамки сохраняются, не-JSON `data:` проходит как есть; без `name` чанк остаётся legacy с warning (заголовки уже отправлены).

Ограничения: legacy API принимает один вызов на assistant-сообщение (остальные отбрасываются с warning); `"required"` приближается; `function_call` приходит одним чанком (фрагментированные `tool_calls` не поддерживаются); `functions_state_id` клиенту не пробрасывается; непарсящийся `arguments` идёт строкой (warning).

## Потоки и лимиты

- `GIGACHAT_API_PERS` — 1 одновременный поток (`max_concurrency: 1`, лишние ждут `queue_timeout_seconds: 120`); `GIGACHAT_API_B2B`/`GIGACHAT_API_CORP` — 10 потоков, `max_concurrency` можно поднять в `config/providers.json`. `max_rpm: 30` — локальный предохранитель; фактические квоты определяет тариф.

## TLS и CA bundle

Нужен российский УЦ: соберите PEM (root, затем sub) и укажите `GIGA_CA_BUNDLE=/path/to/russian-trusted-ca-bundle.pem`. Быстро:

```bash
uv run freeproxy-ca install
uv run freeproxy-ca check --json
export GIGA_CA_BUNDLE="$PWD/secrets/certs/giga-ca-bundle.pem"
```

`install` скачивает Russian Trusted Root CA и Sub CA с `gu-st.ru`, валидирует PEM через `ssl.create_default_context`, пишет атомарно с правами `600`, печатает `GIGA_CA_BUNDLE=...`; без `--force` существующие файлы не перезаписываются, с `--force` остаётся `.bak-YYYYmmdd-HHMMSS`. `freeproxy-up` делает это автоматически при наличии `GIGA_*`, если bundle отсутствует/не загружается (при `GIGA_VERIFY_SSL=false` пропускается). `GIGA_VERIFY_SSL=false` снимает требование CA, пишет предупреждение и отключает проверку сертификата (небезопасно, только для локальной отладки). CA-файл держите вне репозитория. `GIGA_MODEL` переопределяет `default_model`, только если модель есть в `models` провайдера (иначе warning со списком моделей).

Отсутствующий/нечитаемый/повреждённый `GIGA_CA_BUNDLE`: шлюз стартует, native `/health` — `503` с detail про `GIGA_CA_BUNDLE`, chat — `503 provider_not_configured`, OAuth не отправляется; TLS не отключается молча. Через gateway (без следующего target) — `503 verification_required` (`code=auth_required`, `verification_reason=auth`, `verification_action=env_config`) с инструкцией проверить `GIGA_AUTH_KEY`/`GIGA_CLIENT_ID`+`GIGA_CLIENT_SECRET` и `GIGA_CA_BUNDLE`.

## Переменные окружения

| Переменная | По умолчанию | Описание |
|---|---|---|
| `GIGA_AUTH_KEY` | пусто | authorization key из консоли GigaChat |
| `GIGA_CLIENT_ID` | пусто | client id (альтернатива ключу) |
| `GIGA_CLIENT_SECRET` | пусто | client secret к `GIGA_CLIENT_ID` |
| `GIGA_SCOPE` | `GIGACHAT_API_PERS` | OAuth scope |
| `GIGA_MODEL` | `GigaChat-3-Ultra` | модель по умолчанию, если есть в `models` |
| `GIGA_BASE_URL` | `https://api.giga.chat/v1` | OpenAI-compatible base URL |
| `GIGA_TOKEN_URL` | `https://ngw.devices.sberbank.ru:9443/api/v2/oauth` | OAuth endpoint |
| `GIGA_CA_BUNDLE` | пусто | объединённый PEM с российскими CA |
| `GIGA_VERIFY_SSL` | `true` | `false` отключает проверку TLS |
| `GIGA_TIMEOUT_SECONDS` | `120` | таймаут HTTP-клиента |

Префикс `FP_` не используется; `FP_GIGA_*` — псевдонимы. Переменная процесса важнее `.env`; в одном источнике `GIGA_*` важнее `FP_GIGA_*`. Пустое значение в `.env` = «не задано» и не скрывает псевдоним; пустое в процессе — явное пустое и важнее `.env`. `GIGA_TIMEOUT_SECONDS=` в `.env` даёт `120`. Исключение: `freeproxy-ca` (`check`/`install`/`remove`) читает `GIGA_CA_BUNDLE` сначала из `.env` (важнее процесса).

## Ошибки

- `401`/`403` после обновления токена → `upstream_auth_error` с исходным статусом (`verification_reason=auth`, `verification_action=env_config`, без HITL); проверьте ключ, client id/secret и scope.
- `429` от OAuth/chat → `upstream_rate_limited` с `Retry-After`, без verification-полей; `5xx`: OAuth → `upstream_unavailable`, chat → `upstream_error` (fallback/breaker, не `auth_required`); через gateway `5xx` → `502 upstream_error`; сеть/таймаут → `503 upstream_unavailable`.
- Без кредов native chat/health — `503 provider_not_configured`/`503`; через gateway — `503 verification_required` (`code=auth_required`).

## Ограничения

- Официальный API платный и квотируется аккаунтом, лимиты в `providers.json` — локальные предохранители; нужен CA bundle; список моделей статический; vision/файлы не конвертируются (тело как есть).
