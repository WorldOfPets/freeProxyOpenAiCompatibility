# Подключение GigaChat (Sber)

GigaChat — единственный провайдер FreeProxyAPI с официальным
OpenAI-совместимым API. Браузерный вход и token store ему не нужны: адаптер
`src/freeproxy/native/giga.py` получает OAuth-токен по ключу из консоли и
проксирует `POST /chat/completions` (JSON и SSE). Единственная внешняя
сложность — российская цепочка TLS-сертификатов, которой нет в публичных trust
store.

Команды управления уже доступны в `master`: `freeproxy-up` поднимает шлюз
(создаёт `.env`, запускает `freeproxy-doctor`, при необходимости ставит CA
Минцифры), а `freeproxy-ca` управляет bundle сертификатов. Шаги 2 и 4 ниже
используют их; ручной путь сохранён как альтернатива. Общий порядок запуска —
в [README.md](../README.md), браузерная авторизация остальных провайдеров —
в [auth.md](auth.md) (GigaChat token store и браузерный вход не использует).

## 1. Получение доступа

1. Войдите через **Sber ID** в Sber Studio:
   <https://developers.sber.ru/studio/workspaces/my-space/get/gigachat-api>.
2. Создайте проект (workspace) и выберите **GigaChat API**.
3. В карточке проекта сгенерируйте **ключ авторизации** (Authorization key).
   Это строка вида `base64(client_id:client_secret)`; она и есть значение
   `GIGA_AUTH_KEY`. Пара `GIGA_CLIENT_ID` + `GIGA_CLIENT_SECRET` — эквивалент,
   если консоль показывает их отдельно.
4. Выберите **scope** под свой тип аккаунта:

   | Scope | Кому |
   |---|---|
   | `GIGACHAT_API_PERS` | физлицо (по умолчанию) |
   | `GIGACHAT_API_B2B` | юрлицо / ИП |
   | `GIGACHAT_API_CORP` | корпоративный доступ |

5. Freemium: физлицам ежемесячно выдаётся бесплатный пул токенов и доступен
   **один** одновременный поток. Юрлицам и ИП — платные тарифы с бо́льшим числом
   потоков. Точные квоты и биллинг определяет аккаунт GigaChat; шлюз их не
   увеличивает.

## 2. CA Минцифры

GigaChat использует цепочку Russian Trusted (Минцифры), поэтому проверка TLS
падает на стандартном наборе корневых сертификатов:
`unable to get local issuer certificate` или
`self-signed certificate in certificate chain`.

Поставьте и проверьте bundle одной командой (после `uv sync`, нужен доступ к
<https://gu-st.ru>):

```bash
uv run freeproxy-ca install
uv run freeproxy-ca check
```

`install` скачивает оба сертификата, валидирует их через `ssl`, атомарно пишет
`russian_trusted_root_ca.pem`, `russian_trusted_sub_ca.pem` и
`giga-ca-bundle.pem` с правами `600` и в конце печатает
`GIGA_CA_BUNDLE=<путь>`. Повторный запуск без `--force` существующие файлы не
перезаписывает; с `--force` рядом остаётся бэкап `.bak-YYYYmmdd-HHMMSS`.
Симлинк в целевом пути (висячий или рабочий) считается существующим: без
`--force` установка отказывается, с `--force` сохраняет саму ссылку как
`.bak-*`, не читая и не меняя её цель, и заменяет путь обычным файлом `600`.
Занятое висячее `.bak-*` имя пропускается (`-1`, `-2`, ...).
`check --json` при успехе возвращает `{ok, path, size}`, а при ошибке —
`{"ok": false, "error": ...}`.

Ручная сборка возможна, но обычно не нужна: Root CA и Sub CA с
<https://gu-st.ru> кладутся в один PEM (root первым, sub вторым).

Зачем: шлюз загружает этот файл в `ssl.SSLContext`
(`ssl.create_default_context(cafile=...)`) и передаёт готовый контекст прямым
клиентам и egress-транспорту; строковый `verify=<путь>` в httpx 0.28
устарел. Только после этого `api.giga.chat` и `ngw.devices.sberbank.ru`
проходят проверку. Каталог `secrets/` исключён из git — bundle не попадёт в
коммит.

Путь разрешается одинаково для `install`, `check` и `remove`: сначала
`GIGA_CA_BUNDLE` из `.env` в текущем каталоге (относительный путь считается от
него), затем из окружения, иначе `secrets/certs`. Явные `--dir`/`--path` важнее
`.env`. Укажите напечатанный `install` путь в `.env` как `GIGA_CA_BUNDLE`
(шаг 3); удаление bundle — `freeproxy-ca remove` (шаг 10).

Это историческое исключение работает только в `freeproxy-ca`: здесь значение
CA-пути из `.env` важнее переменной процесса. `freeproxy-up`,
`freeproxy-status` и doctor используют обычный порядок, где переменная
процесса важнее `.env`.

`GIGA_VERIFY_SSL=false` отключает проверку сертификата. Это **только для
локальной отладки**: адаптер пишет предупреждение в лог, CA bundle в этом
режиме игнорируется.

## 3. `.env`

Команда `freeproxy-up` (шаг 4) создаёт `.env` сама, с правами `0600`; если вы
её уже запустили, просто добавьте блок GigaChat ниже. При ручной настройке
скопируйте пример и ограничьте права:

```bash
cp -n .env.example .env
chmod 600 .env
```

```dotenv
# Ключ авторизации из консоли GigaChat (или пара CLIENT_ID + CLIENT_SECRET).
GIGA_AUTH_KEY=<authorization-key>
GIGA_CLIENT_ID=
GIGA_CLIENT_SECRET=
GIGA_SCOPE=GIGACHAT_API_PERS
GIGA_MODEL=GigaChat-3-Ultra
GIGA_BASE_URL=https://api.giga.chat/v1
GIGA_CA_BUNDLE=secrets/certs/giga-ca-bundle.pem
GIGA_VERIFY_SSL=true
GIGA_TIMEOUT_SECONDS=120
```

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `GIGA_AUTH_KEY` | пусто | authorization key из консоли |
| `GIGA_CLIENT_ID` | пусто | client id (альтернатива ключу) |
| `GIGA_CLIENT_SECRET` | пусто | client secret (пара к `GIGA_CLIENT_ID`) |
| `GIGA_SCOPE` | `GIGACHAT_API_PERS` | OAuth scope |
| `GIGA_MODEL` | `GigaChat-3-Ultra` | модель по умолчанию; применяется, только если есть в `models` провайдера |
| `GIGA_BASE_URL` | `https://api.giga.chat/v1` | OpenAI-compatible base URL |
| `GIGA_TOKEN_URL` | `https://ngw.devices.sberbank.ru:9443/api/v2/oauth` | OAuth endpoint |
| `GIGA_CA_BUNDLE` | пусто | объединённый PEM с российскими CA |
| `GIGA_VERIFY_SSL` | `true` | `false` отключает проверку TLS (небезопасно) |
| `GIGA_TIMEOUT_SECONDS` | `120` | таймаут HTTP-клиента |

Переменные используют собственное пространство `GIGA_*` без префикса `FP_`;
написания `FP_GIGA_*` принимаются как псевдонимы везде, включая `freeproxy-up`,
`freeproxy-status` и doctor. Достаточно либо `GIGA_AUTH_KEY`, либо пары
`GIGA_CLIENT_ID` + `GIGA_CLIENT_SECRET`.

Приоритет:

1. переменная процесса важнее `.env`;
2. внутри одного источника каноническое `GIGA_*` важнее `FP_GIGA_*`;
3. пустое значение в `.env` значит «не задано»: используется псевдоним, затем
   следующий источник;
4. пустое значение в окружении процесса это явное пустое значение и оно важнее
   `.env` (способ выключить провайдера в systemd или Docker);
5. пустое значение переменной процесса важно само по себе: для
   `GIGA_AUTH_KEY`, `GIGA_CLIENT_ID` и `GIGA_CLIENT_SECRET` это значит «не
   настроено» (GigaChat выключен), для `GIGA_CA_BUNDLE` — «своего CA bundle
   нет», а для `GIGA_VERIFY_SSL`, `GIGA_TIMEOUT_SECONDS` и `GIGA_MODEL` —
   ошибка конфигурации, в тексте которой названо имя переменной.

Пустая строка `GIGA_TIMEOUT_SECONDS=` в `.env` даёт значение по умолчанию
`120`, а не ошибку валидации.

Пустое значение `GIGA_SCOPE`, `GIGA_BASE_URL` или `GIGA_TOKEN_URL` (и в `.env`,
и в окружении процесса) заменяется значением по умолчанию из таблицы выше.

Если `GIGA_CA_BUNDLE` указывает на отсутствующий или нечитаемый файл, либо
файл читается, но не загружается как PEM bundle (пустой или повреждённый),
шлюз не падает и не выключает TLS молча. Что при этом видит клиент:

- native `/health` → `503` с detail про `GIGA_CA_BUNDLE`;
- native chat → `503 provider_not_configured`;
- через gateway `provider_not_configured` — non-parkable: запрос не ждёт 90
  секунд и не создаёт HITL-сессию; при следующем кандидате alias он сразу
  уходит в fallback, а без него клиент получает `503 verification_required`
  (`code=auth_required`, `verification_action=env_config`, `id=null`);
  `verification.instruction` подсказывает
  проверить `GIGA_AUTH_KEY`/`GIGA_CLIENT_ID`+`GIGA_CLIENT_SECRET` и
  `GIGA_CA_BUNDLE`;
- OAuth-запрос не отправляется.

`freeproxy-up` учитывает, что значение из процесса важнее `.env` и в дочернем
шлюзе. Если в окружении процесса задан непустой `GIGA_CA_BUNDLE` (или
`FP_GIGA_CA_BUNDLE`) и он указывает на отсутствующий, нечитаемый или
невалидный PEM (не загружается через `ssl.create_default_context`), команда
останавливается до вопроса об установке и записи CA-пути в `.env`: установленный
bundle всё равно был бы проигнорирован. Снимите переменную или укажите путь к
загружаемому PEM bundle и повторите запуск; `--dry-run` завершается той же
ошибкой. Валидный bundle из процесса используется как есть — установка не
предлагается и CA-путь в `.env` не записывается. Пустое значение процесса
по-прежнему значит «своего CA bundle нет» (см. приоритет выше).

## 4. Запуск и проверка

Одна команда делает всё: создаёт `.env`, прогоняет `freeproxy-doctor`, при
необходимости ставит CA Минцифры и поднимает шлюз:

```bash
uv run freeproxy-up
```

По умолчанию команда готовит keyless loopback UI: очищает `FP_ADMIN_API_KEY`
в `.env` (для существующего файла — с бэкапом), записывает `FP_LOCAL_UI=1` и
после успешного запуска автоматически открывает UI `http://127.0.0.1:8080/ui`
в браузере; если браузер не открылся, откройте URL вручную. Для
admin-key-protected UI задайте ключ и `FP_LOCAL_UI=false` и запускайте
`uv run freeproxy` напрямую; на общем/проксируемом хосте admin key обязателен.
Полезные режимы: `--dry-run` (только план), `--no-start` (настроить, но не
запускать шлюз), `--yes` (без вопросов), `--force-env` (пересоздать `.env` с
бэкапом), `--force` (продолжить при ERROR doctor и разрешить keyless-режим на
не-loopback/trust-proxy хосте с предупреждением), `--opencode` (запустить
OpenCode). OpenCode по умолчанию **не**
запускается, а в не-TTY терминале не стартует даже с `--opencode`. Остановка —
`uv run freeproxy-down`, логи — `uv run freeproxy-logs`.
`.env` должен быть обычным файлом: симлинк (висячий или рабочий) отклоняется
без `--force-env`. С флагом сама ссылка сохраняется как `.env.bak-*`, а новый
обычный `.env` пишется с правами `0600`, без чтения и изменения цели ссылки;
висячее имя `.env.bak-*` пропускается в пользу `-1`, `-2`, ....

Если нужен полный контроль, остаётся ручной путь:

```bash
uv sync
uv run freeproxy
```

Проверка health и моделей:

```bash
curl -s http://127.0.0.1:8080/readyz
curl -s -H "Authorization: Bearer $FP_KEY" http://127.0.0.1:8080/v1/models
uv run python scripts/check_upstreams.py
```

В `/v1/models` модели GigaChat идут с префиксом `giga/`. `check_upstreams.py`
печатает строку `native giga`: `OK` при настроенных креденшелах и читаемом CA
bundle, иначе `FAIL` с detail.

`freeproxy-doctor` не ждёт токена GigaChat в token store: он проверяет
`GIGA_AUTH_KEY` (или полную пару `GIGA_CLIENT_ID` + `GIGA_CLIENT_SECRET`) и CA
bundle. Если провайдер `giga` включён в `config/providers.json`, а креденшелов
нет, doctor выдаёт WARN с подсказкой задать их или выключить провайдер; при
выключенном провайдере это информационное `not configured`, без WARN.

Обычный chat-запрос:

```bash
curl -s http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $FP_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "giga/GigaChat-3-Ultra",
    "messages": [{"role": "user", "content": "Привет"}]
  }'
```

Стриминг (`-N` отключает буферизацию curl):

```bash
curl -N http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $FP_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "giga/GigaChat-3-Ultra",
    "stream": true,
    "messages": [{"role": "user", "content": "Считай до пяти"}]
  }'
```

### Ответы `2xx` и ошибки стриминга

Валидный JSON и SSE по-прежнему проходят без изменений (кроме перевода
legacy `function_call` из раздела 7), но `2xx` от GigaChat больше не считается
успехом автоматически.

Без `stream`:

- JSON с пригодными `choices` отдаётся как есть;
- inline-ошибка (`error`/`message`/`code` без пригодных `choices`) возвращается
  OpenAI-совместимой ошибкой, а не пустым успешным completion;
- коды авторизации `40003`/`401`/`403` → `upstream_auth_error` с
  `verification_reason=auth` и `verification_action=env_config`; `429` →
  `upstream_rate_limited`; остальные inline-ошибки → `502 upstream_error`;
- пустое тело, `204`, не-JSON и HTML отклоняются как `502 upstream_error`;
  HTML-разметка в ответ не попадает, остаётся короткий фрагмент без тегов.

С `stream: true`:

- ответ не с `text/event-stream` (JSON, HTML, plain text) или `204` даёт
  обычную JSON-ошибку до начала потока, а не пустой успешный стрим;
- SSE без единого кадра `data:` завершается data-кадром с `error`
  (`code=upstream_error`) и `data: [DONE]`, а не пустым успехом;
- upstream-ответ закрывается в обоих случаях.

## 5. Модели

Провайдер отдаёт статический список из `config/providers.json`:

| Модель | Примечание |
|---|---|
| `GigaChat-3-Ultra` | модель по умолчанию (`default_model`, `GIGA_MODEL`) |
| `GigaChat-3-Pro` | |
| `GigaChat-3-Lightning` | быстрая и дешёвая |
| `GigaChat-2-Max` | предыдущее поколение |
| `GigaChat-2-Pro` | |
| `GigaChat-2` | |

В запросах используйте пространство имён `giga/...`, например
`giga/GigaChat-3-Pro`. Неизвестное имя уходит upstream как есть — GigaChat
вернёт ошибку. `GIGA_MODEL` переопределяет `default_model`, только если имя есть
в списке `models`; иначе остаётся прежняя модель и в лог пишется warning со
списком доступных моделей.

## 6. Потоки и лимиты

- `GIGACHAT_API_PERS`: **1 одновременный поток**. В `config/providers.json` у
  провайдера `max_concurrency: 1`, лишние запросы ждут в очереди
  (`queue_timeout_seconds: 120`), затем получают `429`.
- `GIGACHAT_API_B2B` / `GIGACHAT_API_CORP`: по умолчанию доступно 10 потоков —
  `max_concurrency` можно поднять вручную.
- `max_rpm: 30` и `max_requests_per_day: 400` — клиентские предохранители
  шлюза; фактические квоты GigaChat определяются тарифом.
- OAuth-токен живёт ~30 минут (`expires_at` приходит в миллисекундах epoch,
  fallback — 1800 секунд). Адаптер обновляет его за **60 секунд** до истечения и
  один раз принудительно после `401` от chat endpoint. Параллельные запросы
  делят один токен, обновление сериализовано.

## 7. Tools

OpenAI-совместимый endpoint GigaChat **не** понимает `tools`: он вернёт XML-текст
с `finish_reason="stop"`. Legacy-поля `functions`/`function_call` работают,
поэтому адаптер переводит их в обе стороны. Запросы без tool-полей уходят
байт-в-байт.

Запрос:

- непустой `tools` разворачивается в `functions` (`name`, `description`,
  `parameters`), поле `tools` удаляется;
- `tool_choice` → `function_call`: `"auto"`/`"none"` без изменений,
  `{"type":"function","function":{"name":X}}` → `{"name":X}`;
- assistant `tool_calls` → legacy `function_call` (аргументы из JSON-строки в
  объект), `tool_call_id` используется, чтобы найти имя функции;
- `role:"tool"` → `role:"function"`; `content` всегда валидный JSON: уже
  валидный JSON уходит как есть, обычный текст оборачивается в JSON-строку
  (`"# code_test"`), `null` → `""`.

Ответ:

- `message.function_call` → `message.tool_calls`
  (`id`, `type:"function"`, `name`, `arguments` как JSON-строка),
  `finish_reason:"tool_calls"`;
- в SSE чанк с `delta.function_call` → `delta.tool_calls` с `index: 0`;
- `function_call` без `name` в JSON-ответе → `502 upstream_error`; в уже
  открытом потоке чанк остаётся legacy-формой с warning в лог.

Ограничения:

- legacy API принимает **один** вызов на assistant-сообщение: лишние
  отбрасываются с warning;
- `tool_choice: "required"` приближается через `{"name":X}` (единственная
  функция) или `"auto"` — отдельного режима «обязательно» нет;
- GigaChat отдаёт function_call **одним чанком**; фрагментированные
  стриминговые `tool_calls` не поддерживаются;
- `functions_state_id` клиенту не пробрасывается.

Пример:

```bash
curl -s http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $FP_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "giga/GigaChat-3-Ultra",
    "messages": [{"role": "user", "content": "Какая погода в Москве?"}],
    "tools": [{
      "type": "function",
      "function": {
        "name": "get_weather",
        "description": "Текущая погода в городе",
        "parameters": {
          "type": "object",
          "properties": {"city": {"type": "string"}},
          "required": ["city"]
        }
      }
    }]
  }'
```

## 8. Troubleshooting

| Симптом | Причина и действие |
|---|---|
| `CERTIFICATE_VERIFY_FAILED`, `unable to get local issuer certificate` | Нет российского CA. Соберите `giga-ca-bundle.pem` (шаг 2) и укажите `GIGA_CA_BUNDLE`. `GIGA_VERIFY_SSL=false` — только для отладки. |
| `GIGA_CA_BUNDLE` не найден или невалиден | Путь не существует, файл не читается, либо он не загружается как PEM bundle (пустой или повреждённый). Шлюз стартует, но провайдер unhealthy: native `/health` → `503`, native chat → `503 provider_not_configured`; через gateway возможен `503 verification_required` (`code=auth_required`), OAuth-запросы не отправляются. Проверка TLS не отключается молча. Исправьте путь или пересоберите bundle и перезапустите. |
| `.env` или CA-путь — симлинк | `freeproxy-up` без `--force-env` и `freeproxy-ca install` без `--force` отказываются. Флаг сохраняет саму ссылку как `.bak-*` и пишет обычный файл, не трогая цель. |
| `401` после обновления токена | Адаптер уже обновил OAuth-токен, значит отклонены креденшелы или scope. Проверьте `GIGA_AUTH_KEY` (или пару `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET`) и `GIGA_SCOPE`; при необходимости перевыпустите ключ и перезапустите шлюз. Шлюз отдаёт `verification_reason=auth`, `verification_action=env_config`, но HITL-сессию не создаёт. |
| `429 upstream_rate_limited` | Квота аккаунта, а не клиентский лимит. Смотрите `Retry-After`, держите один поток для `GIGACHAT_API_PERS`, уменьшите `max_rpm`/параллелизм. Это обычная ошибка fallback, не `auth_required`. |
| `2xx` с inline-ошибкой или пустым/HTML телом (без `stream`) | Inline-ошибка без `choices` не считается успехом: `40003`/`401`/`403` → `upstream_auth_error` (`verification_reason=auth`, `verification_action=env_config`), `429` → `upstream_rate_limited`, остальное → `502 upstream_error`. Пустое тело, `204`, не-JSON и HTML — `502 upstream_error`; HTML-разметка не выводится. |
| `2xx`, но стрим не начинается или пустой | Ответ не с `text/event-stream` или `204` даёт обычную JSON-ошибку до старта потока; SSE без кадров `data:` отдаёт data-кадр с `error` (`upstream_error`) и `data: [DONE]`. Upstream-ответ закрывается. |
| `5xx upstream_unavailable`/`upstream_error` | Временная ошибка OAuth/chat; verification-полей нет. Работает обычный fallback/breaker. |
| `404 model_not_found` / ошибка модели | Возьмите имя из `GET /v1/models` (`giga/...`) или проверьте `GIGA_MODEL`. |
| `503 provider_not_configured` | Native-ответ. Не задан ни `GIGA_AUTH_KEY`, ни пара `GIGA_CLIENT_ID` + `GIGA_CLIENT_SECRET`; либо при `GIGA_VERIFY_SSL=true` CA bundle отсутствует, не читается или не загружается как PEM. Non-parkable: запрос не ждёт 90 c и не создаёт HITL-сессию; через gateway это fallback к следующему кандидату alias или `503 verification_required` с `code=auth_required` без `verification.id`. |
| `502 upstream_error` про `function_call without a name` | GigaChat вернул legacy-вызов без имени; OpenAI-клиент такую форму использовать не может. Повторите запрос; если повторяется — проверьте описание функции. |

Подробнее по остальным ошибкам: [providers/gigachat-adapter.md](providers/gigachat-adapter.md).

## 9. Безопасность

- Ключи GigaChat храните только в `.env` с правами `0600`; не коммитьте `.env`.
- CA bundle держите в `secrets/certs/` — `secrets/` исключён из git.
- Не публикуйте шлюз в интернет: держите его на loopback и задавайте
  `FP_API_KEYS`.
- Логи не содержат ключей: адаптер редактирует секреты в сообщениях upstream,
  а `GIGA_AUTH_KEY`, `GIGA_CLIENT_ID` и `GIGA_CLIENT_SECRET` не попадают в
  `/admin/*`.
- `GIGA_VERIFY_SSL=false` допустим только на локальной машине и только на время
  отладки.

## 10. Отзыв доступа и очистка

Когда ключ скомпрометирован или доступ больше не нужен, удаляйте его в два
шага: сначала в кабинете, потом локально.

1. **Отзовите или перегенерируйте ключ** в Sber Studio: карточка проекта →
   GigaChat API → ключ авторизации. Старый `GIGA_AUTH_KEY` (или пара
   `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET`) после этого перестаёт работать, даже
   если остался в файле.
2. **Удалите локальные креденшелы** из `.env` (в текущем каталоге):

   ```bash
   uv run freeproxy-auth clear --provider giga
   ```

   Команда покажет план и попросит ввести `yes`. Она удаляет только строки
   `GIGA_AUTH_KEY`, `GIGA_CLIENT_ID`, `GIGA_CLIENT_SECRET` и
   `GIGA_CA_BUNDLE`; остальные переменные не трогает. Перед записью рядом
   создаётся резервная копия `.env.bak-<время>` с правами `0600`.

   Неинтерактивный вариант — `--yes`; предпросмотр без изменений —
   `--dry-run`. Другой файл задаётся через `--env-file path/to/.env`.
3. **Удалите CA bundle**, если он больше не нужен:

   ```bash
   uv run freeproxy-ca remove --dry-run   # что будет удалено
   uv run freeproxy-ca remove --yes       # удалить bundle
   uv run freeproxy-ca remove --all --yes # bundle + root/sub в том же каталоге
   ```

   Без `--yes` команда печатает пути и спрашивает подтверждение (`y/N`);
   `EOF` или любой другой ответ отменяет операцию без изменений. `--all`
   удаляет только известные `russian_trusted_root_ca.pem`,
   `russian_trusted_sub_ca.pem` и bundle, но не каталог и не чужие файлы.
   Отсутствующие файлы отмечаются как `not found` (код `0`). Каталоги,
   `.env`, token store и auth-файлы команда не удаляет.

   `freeproxy-auth clear --provider giga --include-ca` делает то же самое для
   файла из `GIGA_CA_BUNDLE`; для очистки CA предпочтительнее
   `freeproxy-ca remove`.
4. **Проверьте результат**:

   ```bash
   uv run freeproxy-auth status
   uv run freeproxy-doctor
   curl -s http://127.0.0.1:8080/health
   ```

   `status` не показывает GigaChat (он не использует token store), а health
   после удаления ключа ожидаемо вернёт `503 provider_not_configured` до
   настройки нового ключа или отключения провайдера в
   `config/providers.json`.
5. **Остальные провайдеры** очищаются так же:
   `uv run freeproxy-auth clear --provider glm|qwen|deepseek|arena|yandex`, а
   `--provider all` удаляет токены/cookies, браузерные профили и экспорты всех
   пяти store-провайдеров (`glm`, `qwen`, `deepseek`, `arena`, `yandex`) и
   `GIGA_*` из `.env`. У Yandex нет браузерного профиля/экспортов, но есть
   token-only запись `api_key`/`folder_id`; `YANDEX_*` в `.env` имеют приоритет
   и вручную не удаляются. GigaChat не хранится в token store, поэтому `all`
   удаляет его только из `.env`.
