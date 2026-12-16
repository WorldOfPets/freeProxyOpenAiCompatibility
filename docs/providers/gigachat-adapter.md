# GigaChat: адаптер

`src/freeproxy/native/giga.py` — единственный провайдер с официальным
OpenAI-совместимым API. Валидный OpenAI JSON/SSE пересылается без изменений;
помимо OAuth-токена адаптер валидирует `2xx` (non-SSE, HTML/пустое тело,
inline-конверты ошибок) и маппит их в ошибки. Браузерный вход не нужен:
креденшелы задаются в окружении.

Подробный гайд: [gigachat.md](../gigachat.md).

## OAuth

- `POST https://ngw.devices.sberbank.ru:9443/api/v2/oauth` (переопределяется
  `GIGA_TOKEN_URL`), заголовок `RqUID` — новый UUID на каждый запрос.
- Авторизация: `Authorization: Bearer <GIGA_AUTH_KEY>` (ключ из консоли
  GigaChat) **или** `Authorization: Basic base64(<GIGA_CLIENT_ID>:<GIGA_CLIENT_SECRET>)`.
- Тело: `scope=<GIGA_SCOPE>` (`GIGACHAT_API_PERS`, `GIGACHAT_API_B2B` или
  `GIGACHAT_API_CORP`).
- Токен живёт ~30 минут (`expires_at` приходит в миллисекундах epoch). Адаптер
  обновляет его за 60 секунд до истечения, а после `401` от chat endpoint —
  один раз принудительно обновляет и повторяет запрос. Обновления
  сериализованы, поэтому параллельные запросы делят один токен.

## Chat

- `POST https://api.giga.chat/v1/chat/completions` (`GIGA_BASE_URL` +
  `/chat/completions`). Запросы без tool-полей пересылаются как есть; `tools`
  и `tool_calls` транслируются в legacy `functions` (см. ниже).
  `reasoning_content` и usage не переписываются.
- `stream: true` — валидный SSE проходит без изменений, кроме чанков с legacy
  `function_call`, которые переводятся в OpenAI `tool_calls`; не-SSE `2xx` или
  `204` отклоняется до старта потока, SSE без `data:` завершается OpenAI-shaped
  error event и `[DONE]`, как и сетевая ошибка в середине потока.
- Модели: `GigaChat-3-Ultra`, `GigaChat-3-Pro`, `GigaChat-3-Lightning`,
  `GigaChat-2-Max`, `GigaChat-2-Pro`, `GigaChat-2`. Неизвестное имя уходит
  upstream как есть; `/v1/models` отдаёт этот статический список (discovery
  возвращает его же).

## Tools → legacy functions

OpenAI-совместимый endpoint GigaChat **не** понимает `tools`: в ответ приходит
XML-текст с `finish_reason="stop"`, а не `tool_calls`. Legacy-поля `functions` и
`function_call` работают и структурированы, поэтому адаптер переводит их в обе
стороны.

Запрос:

- непустой `tools` разворачивается в `functions` (`name`, `description`,
  `parameters`), `tools` удаляется;
- невалидные tool-записи (не объект, нет `function.name`) отбрасываются; если
  после фильтрации функций не осталось, `tools` и `functions` удаляются —
  пустой массив `functions` наверх не уходит (GigaChat его не принимает);
  пустой `tools: []` ведёт себя так же;
- `tool_choice` → `function_call`: `"auto"`/`"none"` без изменений,
  `{"type":"function","function":{"name":X}}` → `{"name":X}`,
  `"required"` → `{"name":X}` при единственной функции, иначе `"auto"` +
  warning (в legacy API нет режима «обязательно»);
- assistant `tool_calls` → legacy `function_call`: `arguments` парсится из
  JSON-строки в объект, `tool_call_id` запоминается для связи с результатом;
- пустой `tool_calls: []` считается отсутствующим: поле удаляется, `content`
  сохраняется как есть, `function_call` не добавляется;
- `role:"tool"` → `role:"function"`; `name` восстанавливается по
  `tool_call_id` из предыдущего assistant-сообщения, `tool_call_id` удаляется;
  если имя не найдено — warning, сообщение уходит без `name`;
- GigaChat требует, чтобы `content` у `role:"function"` был валидным JSON
  (`422 INVALID_PARAMS: invalid function result` иначе): не-JSON текст
  оборачивается в JSON-строку (`"# code_test"`), уже валидный JSON
  (`{"temp": 5}`) уходит как есть, `null` → `""`, dict/list сериализуются,
  `content` никогда не удаляется;
- legacy `function`-сообщения получают такой же JSON-`content`; остальные роли
  не меняются; запросы без `tools`/`tool_choice`/tool-сообщений уходят
  байт-в-байт как есть.

Ответ:

- `message.function_call` → `message.tool_calls` (`id`, `type:"function"`,
  `name`, `arguments` как JSON-строка), `finish_reason:"tool_calls"`;
  `function_call` и `functions_state_id` удаляются;
- `function_call` без `name` не транслируется: возвращается
  `502 upstream_error` («GigaChat returned a function_call without a name»),
  потому что OpenAI-клиент не может использовать legacy-форму;
- в SSE чанк с `delta.function_call` → `delta.tool_calls` (`index: 0`) с тем же
  `finish_reason:"tool_calls"`; остальные чанки, `[DONE]` и SSE-рамки
  сохраняются, не-JSON `data:` строки проходят без изменений. Если `name` нет,
  заголовки потока уже отправлены, поэтому чанк остаётся legacy-формой с
  warning в лог (502 в этот момент вернуть нельзя).

Ограничения трансляции:

- legacy API принимает **один** вызов на assistant-сообщение: при нескольких
  отправляется первый, остальные отбрасываются с warning;
- `"required"` приближается через `{"name":X}`/`"auto"`, а не отдельным
  режимом;
- GigaChat отдаёт function_call одним чанком; фрагментированные стриминговые
  `tool_calls` не поддерживаются;
- `functions_state_id` не пробрасывается клиенту — он нужен только upstream;
- `arguments`, который не парсится как JSON, передаётся строкой как есть
  (warning в лог).

## Потоки и лимиты

- Физлицам (`GIGACHAT_API_PERS`) GigaChat разрешает **1 одновременный поток**,
  поэтому в конфиге `max_concurrency: 1`, а лишние запросы ждут в очереди
  (`queue_timeout_seconds: 120`).
- Юрлицам и ИП (`GIGACHAT_API_B2B` / `GIGACHAT_API_CORP`) по умолчанию доступно
  10 потоков — `max_concurrency` можно поднять в `config/providers.json`.
- `max_rpm: 30` — клиентский предохранитель; фактические квоты GigaChat
  определяются тарифом (токены и потоки).

## TLS и CA bundle

GigaChat использует цепочку российского УЦ, которой нет в публичных trust
store. Скачайте Russian Trusted Root CA и Sub CA, соберите один PEM (сначала
root, затем sub) и укажите путь:

```dotenv
GIGA_CA_BUNDLE=/path/to/russian-trusted-ca-bundle.pem
```

Быстрый путь через UX-команды:

```bash
uv run freeproxy-ca install
uv run freeproxy-ca check --json
export GIGA_CA_BUNDLE="$PWD/secrets/certs/giga-ca-bundle.pem"
```

`install` скачивает root и sub CA с `gu-st.ru`, валидирует каждый PEM через
`ssl.create_default_context`, пишет файлы атомарно с правами `600` и печатает
готовую строку `GIGA_CA_BUNDLE=...`. Без `--force` существующие файлы не
перезаписываются; с `--force` рядом остаётся бэкап `.bak-YYYYmmdd-HHMMSS`.
`freeproxy-up` делает это автоматически, если GigaChat-креды заданы, а bundle
отсутствует или не загружается; при `GIGA_VERIFY_SSL=false` установка
пропускается.

`GIGA_VERIFY_SSL=false` отключает проверку сертификата (адаптер пишет
предупреждение), но это небезопасно и не рекомендуется. Файл CA держите вне
репозитория.

Если `GIGA_CA_BUNDLE` указывает на отсутствующий или нечитаемый файл, либо
файл читается, но не загружается как PEM bundle (пустой или повреждённый),
шлюз всё равно стартует: native-приложение GigaChat отдаёт `/health` `503` с
detail про `GIGA_CA_BUNDLE`, chat — `503 provider_not_configured`, а
OAuth-запросы не отправляются. TLS-проверка при этом **не** отключается молча.
Через gateway это non-parkable `provider_not_configured`: запрос не ждёт 90
секунд и не создаёт HITL-сессию; при следующем кандидате alias он сразу уходит
в fallback, а без него ошибка с
`verification_reason=auth`/`verification_action=env_config` приходит как
`503 verification_required` (`code=auth_required`, `id=null`), а
`verification.instruction` подсказывает проверить
`GIGA_AUTH_KEY`/`GIGA_CLIENT_ID`+`GIGA_CLIENT_SECRET` и `GIGA_CA_BUNDLE`.

`GIGA_VERIFY_SSL=false` — явный opt-out:
он снимает требование к CA bundle, пишет предупреждение в лог и оставляет
соединение без проверки сертификата (только для локальной отладки).

`GIGA_MODEL` переопределяет `default_model` native-провайдера, если указанная
модель есть в его списке (`config/providers.json` → `models`). Неизвестное имя
не применяется: остаётся прежняя модель, а в лог пишется warning со списком
доступных моделей.

## Переменные окружения

| Переменная | По умолчанию | Описание |
|---|---|---|
| `GIGA_AUTH_KEY` | пусто | authorization key из консоли GigaChat |
| `GIGA_CLIENT_ID` | пусто | client id (альтернатива ключу) |
| `GIGA_CLIENT_SECRET` | пусто | client secret (пара к `GIGA_CLIENT_ID`) |
| `GIGA_SCOPE` | `GIGACHAT_API_PERS` | OAuth scope |
| `GIGA_MODEL` | `GigaChat-3-Ultra` | модель по умолчанию; применяется, только если есть в `models` провайдера |
| `GIGA_BASE_URL` | `https://api.giga.chat/v1` | OpenAI-compatible base URL |
| `GIGA_TOKEN_URL` | `https://ngw.devices.sberbank.ru:9443/api/v2/oauth` | OAuth endpoint |
| `GIGA_CA_BUNDLE` | пусто | объединённый PEM с российскими CA |
| `GIGA_VERIFY_SSL` | `true` | `false` отключает проверку TLS |
| `GIGA_TIMEOUT_SECONDS` | `120` | таймаут HTTP-клиента |

Эти переменные **не используют префикс `FP_`**; написания `FP_GIGA_*`
принимаются как псевдонимы.

Приоритет: переменная процесса важнее `.env`; внутри одного источника
каноническое `GIGA_*` важнее `FP_GIGA_*`. Пустое значение в `.env` означает
«не задано» и не скрывает псевдоним, а пустое значение в окружении процесса это
явное пустое значение и оно важнее `.env`. Пустой `GIGA_TIMEOUT_SECONDS=` в
`.env` даёт значение по умолчанию `120`.

Исключение: команды `freeproxy-ca` (`check`, `install`, `remove`) исторически
читают `GIGA_CA_BUNDLE` сначала из `.env`, и это значение важнее переменной
процесса. Остальные команды используют обычный порядок.

## Ошибки

- `401`/`403` после обновления токена → `upstream_auth_error` с исходным
  статусом; проверьте ключ, пару client id/secret и scope. Для GigaChat это
  `verification_reason=auth`, `verification_action=env_config`; HITL-сессия не
  создаётся, потому что браузерного профиля нет.
- `429` от OAuth/chat → `upstream_rate_limited` с `Retry-After`, без
  verification-полей.
- `5xx` от OAuth → `upstream_unavailable`, от chat → `upstream_error`; это
  обычные ошибки fallback/breaker, не `auth_required`.
- `5xx` → `502 upstream_error`; сетевые ошибки и таймауты → `503
  upstream_unavailable`.
- Без креденшелов native chat отвечает `503 provider_not_configured`, native
  health — `503`. `provider_not_configured` — non-parkable: запрос не ждёт
  90 секунд и не создаёт HITL-сессию; через gateway это fallback к следующему
  кандидату alias или `503 verification_required` (`code=auth_required`) без
  `verification.id`.

## Ограничения

- Официальный API платный и квотируется аккаунтом; `max_rpm`/суточная квота в
  `providers.json` — только локальный предохранитель.
- Требуется CA bundle (см. выше); без него TLS-проверка падает.
- Список моделей статический: адаптер не запрашивает каталог у upstream.
- Vision/файлы не конвертируются: тело уходит как есть, поэтому поддержка
  зависит от модели и формата запроса.
