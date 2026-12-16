# Подключение GigaChat (Сбер)

GigaChat — единственный провайдер с официальным OpenAI-совместимым API.
Браузерный вход и token store не нужны: адаптер
`src/freeproxy/native/giga.py` берёт OAuth-токен по ключу из консоли и
проксирует `POST /chat/completions` (JSON и SSE). Главная сложность —
российская цепочка TLS. `freeproxy-up` создаёт `.env`, запускает
`freeproxy-doctor`, при необходимости ставит CA Минцифры и поднимает шлюз;
`freeproxy-ca` управляет bundle. Общий порядок — [README.md](../README.md),
остальные провайдеры — [auth.md](auth.md).

## 1. Получение доступа

1. Войдите через **Sber ID** в
   [Sber Studio](https://developers.sber.ru/studio/workspaces/my-space/get/gigachat-api),
   создайте проект (workspace) и выберите **GigaChat API**.
2. Сгенерируйте **ключ авторизации** (Authorization key) — строку вида
   `base64(client_id:client_secret)`. Это `GIGA_AUTH_KEY`; пара
   `GIGA_CLIENT_ID` + `GIGA_CLIENT_SECRET` — эквивалент.
3. Выберите **scope**: `GIGACHAT_API_PERS` — физлицо (по умолчанию),
   `GIGACHAT_API_B2B` — юрлицо/ИП, `GIGACHAT_API_CORP` — корпоративный.
4. Freemium: физлицам — бесплатный пул токенов и **один** одновременный
   поток; юрлицам и ИП — платные тарифы. Квоты определяет аккаунт GigaChat;
   шлюз их не увеличивает.

## 2. CA Минцифры

Цепочки Russian Trusted (Минцифры) нет в публичных trust store: TLS падает с
`unable to get local issuer certificate` или `self-signed certificate in
certificate chain`.

Поставьте и проверьте bundle (после `uv sync`, нужен доступ к
<https://gu-st.ru>):

```bash
uv run freeproxy-ca install
uv run freeproxy-ca check
```

`install` скачивает и валидирует сертификаты, атомарно пишет
`russian_trusted_root_ca.pem`, `russian_trusted_sub_ca.pem`,
`giga-ca-bundle.pem` (`600`) и печатает `GIGA_CA_BUNDLE=<путь>`. Без
`--force` существующие файлы/симлинки не перезаписываются; с ним остаётся
бэкап `.bak-YYYYmmdd-HHMMSS` (симлинк сохраняется как `.bak-*`, его цель не
трогается, путь заменяется файлом `600`; занятое `.bak-*` пропускается через
`-1`, `-2`, ...). `check --json` → `{ok, path, size}` или
`{"ok": false, "error": ...}`.

Ручной путь: Root CA и Sub CA с <https://gu-st.ru> в один PEM (root первым,
sub вторым); шлюз грузит его в `ssl.SSLContext` (`secrets/` исключён из
git). Путь: `GIGA_CA_BUNDLE` из `.env` → из окружения → `secrets/certs`
(относительный путь в `.env` — от текущего каталога); `--dir`/`--path`
важнее. Только в `freeproxy-ca` `.env` важнее процесса; `freeproxy-up`,
`freeproxy-status` и doctor — процесс важнее `.env`.

`GIGA_VERIFY_SSL=false` отключает проверку TLS (предупреждение в лог, CA
bundle игнорируется). Только для локальной отладки.

## 3. `.env`

`freeproxy-up` создаёт `.env` с правами `0600`; вручную:
`cp -n .env.example .env`, затем `chmod 600 .env`.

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

Переменные без префикса `FP_`; `FP_GIGA_*` — псевдонимы везде (включая
`freeproxy-up`, `freeproxy-status`, doctor). Нужен `GIGA_AUTH_KEY` либо пара
`GIGA_CLIENT_ID` + `GIGA_CLIENT_SECRET`. Приоритет: процесс > `.env`;
`GIGA_*` > `FP_GIGA_*`; пустое в `.env` = «не задано» (берётся псевдоним);
пустое в процессе — явное и важнее `.env` (так провайдера выключают в
systemd/Docker): для `GIGA_AUTH_KEY`/`GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET`
это «не настроено», для `GIGA_CA_BUNDLE` — «своего CA bundle нет», а
`GIGA_VERIFY_SSL`/`GIGA_TIMEOUT_SECONDS`/`GIGA_MODEL` дают ошибку
конфигурации. Пустой `GIGA_TIMEOUT_SECONDS=` в `.env` даёт `120`; пустые
`GIGA_SCOPE`/`GIGA_BASE_URL`/`GIGA_TOKEN_URL` — значения по умолчанию.

Если `GIGA_CA_BUNDLE` отсутствует, не читается или не грузится как PEM,
шлюз стартует без молчаливого отключения TLS: native `/health` → `503`
(detail про `GIGA_CA_BUNDLE`), native chat → `503 provider_not_configured`,
gateway (если нет следующего кандидата в алиасе) → `503
verification_required` (`code=auth_required`,
`verification_action=env_config`); OAuth не отправляется.

`freeproxy-up` проверяет непустой `GIGA_CA_BUNDLE`/`FP_GIGA_CA_BUNDLE` из
процесса до установки и записи CA-пути: невалидный PEM — ошибка и выход
(включая `--dry-run`); валидный — как есть; пустой — «своего CA bundle нет».
При наличии `GIGA_*` и отсутствующем/незагружаемом bundle `freeproxy-up`
ставит CA автоматически (при `GIGA_VERIFY_SSL=false` пропускается).

## 4. Запуск и проверка

```bash
uv run freeproxy-up
```

Флаги: `--dry-run` (план), `--no-start` (настроить без запуска), `--yes` (без
вопросов), `--force-env` (пересоздать `.env` с бэкапом), `--local-ui`
(очистить admin key с бэкапом, записать `FP_LOCAL_UI=1`; без `--force`
откажется на не-loopback хосте), `--opencode` (запустить OpenCode; по
умолчанию и в не-TTY не стартует). Остановка — `uv run freeproxy-down`, логи —
`uv run freeproxy-logs`.

`.env` должен быть обычным файлом: симлинк без `--force-env` отклоняется, с
флагом сохраняется как `.env.bak-*` (цель не меняется), новый `.env` — `0600`;
занятое `.bak-*` пропускается (`-1`, `-2`, ...). Ручной путь: `uv sync`,
`uv run freeproxy`.

```bash
curl -s http://127.0.0.1:8080/readyz
curl -s -H "Authorization: Bearer $FP_KEY" http://127.0.0.1:8080/v1/models
uv run python scripts/check_upstreams.py
```

Модели в `/v1/models` — с префиксом `giga/`. `check_upstreams.py`: `native
giga` → `OK` при креденшелах и читаемом CA bundle, иначе `FAIL` с detail.
`freeproxy-doctor` проверяет ключ/пару и CA bundle (не token store): при
включённом провайдере без креденшелов — WARN, при выключенном —
`not configured`. Chat (стриминг — то же с `"stream": true` и `curl -N`):

```bash
curl -s http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $FP_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"giga/GigaChat-3-Ultra","messages":[{"role":"user","content":"Привет"}]}'
```

### Ответы `2xx` и ошибки стриминга

Валидный JSON и SSE проходят без изменений (кроме `function_call`, раздел 7),
но `2xx` от GigaChat не считается успехом автоматически.

- Без `stream`: JSON с `choices` как есть; inline-ошибка без `choices` →
  OpenAI-ошибка, не пустой успех; `40003`/`401`/`403` → `upstream_auth_error`
  (`verification_reason=auth`, `verification_action=env_config`), `429` →
  `upstream_rate_limited`, остальное → `502 upstream_error`; пустое тело,
  `204`, не-JSON/HTML → `502 upstream_error` (HTML не выводится).
- С `stream: true`: ответ не с `text/event-stream` или `204` → JSON-ошибка до
  потока; SSE без кадра `data:` → data-кадр с `error` (`code=upstream_error`)
  и `data: [DONE]`; upstream закрывается.

## 5. Модели

Статический список из `config/providers.json`: `GigaChat-3-Ultra` (по
умолчанию, `default_model`/`GIGA_MODEL`), `GigaChat-3-Pro`,
`GigaChat-3-Lightning` (быстрая и дешёвая), `GigaChat-2-Max` (предыдущее
поколение), `GigaChat-2-Pro`, `GigaChat-2`. В запросах — `giga/...`
(например, `giga/GigaChat-3-Pro`); неизвестное имя уходит upstream как есть.
`GIGA_MODEL` переопределяет `default_model`, только если имя есть в `models`;
иначе остаётся прежняя модель и warning со списком доступных.

## 6. Потоки и лимиты

- `GIGACHAT_API_PERS`: **1 одновременный поток** (`max_concurrency: 1`);
  лишние ждут в очереди (`queue_timeout_seconds: 120`), затем `429`.
  `GIGACHAT_API_B2B` / `GIGACHAT_API_CORP`: по умолчанию 10 потоков —
  `max_concurrency` можно поднять вручную.
- `max_rpm: 30`, `max_requests_per_day: 400` — клиентские предохранители;
  фактические квоты определяет тариф.
- OAuth-токен живёт ~30 минут; адаптер обновляет его за 60 секунд до истечения
  и один раз после `401` (детали — [GigaChat: адаптер](#gigachat-адаптер)).

## 7. Tools

OpenAI-совместимый endpoint GigaChat **не** понимает `tools` (возвращает
XML-текст с `finish_reason="stop"`); legacy `functions`/`function_call`
работают, адаптер переводит обе стороны. Трансляция, ограничения и ошибки:
[GigaChat: адаптер](#gigachat-адаптер).

## GigaChat: адаптер

`src/freeproxy/native/giga.py` — единственный провайдер с официальным OpenAI-совместимым API: валидный OpenAI JSON/SSE пересылается без изменений; адаптер валидирует `2xx` (non-SSE, HTML/пустое тело, inline-конверты ошибок) и маппит в ошибки. Браузер не нужен: креды в окружении.

**OAuth.**

- `POST https://ngw.devices.sberbank.ru:9443/api/v2/oauth` (`GIGA_TOKEN_URL`), заголовок `RqUID` — новый UUID на запрос; `Authorization: Bearer <GIGA_AUTH_KEY>` или `Basic base64(<GIGA_CLIENT_ID>:<GIGA_CLIENT_SECRET>)`; тело `scope=<GIGA_SCOPE>` (`GIGACHAT_API_PERS`, `GIGACHAT_API_B2B`, `GIGACHAT_API_CORP`).
- Токен ~30 минут (`expires_at` в мс epoch, fallback — 1800 с); обновление за **60 секунд** до истечения и один раз принудительно после `401` от chat с повтором; обновления сериализованы, параллельные запросы делят один токен.

**Chat.**

- `POST https://api.giga.chat/v1/chat/completions` (`GIGA_BASE_URL` + `/chat/completions`); без tool-полей запрос идёт байт-в-байт; `tools`/`tool_calls` → legacy `functions`; `reasoning_content` и usage не переписываются.
- `stream: true`: валидный SSE без изменений, кроме `function_call` → `tool_calls`; не-SSE `2xx`/`204` отклоняется до старта; SSE без `data:` завершается OpenAI-shaped error event и `[DONE]`, как и сетевая ошибка в середине.
- Модели: список статический (discovery возвращает его же), неизвестное имя уходит как есть. Официальный API платный и квотируется аккаунтом, лимиты в `providers.json` — локальные предохранители; vision/файлы не конвертируются (тело как есть).

**Tools → legacy functions.** GigaChat **не** понимает `tools`: возвращает XML-текст с `finish_reason="stop"`. Legacy `functions`/`function_call` работают, адаптер переводит обе стороны.

- **Запрос:** непустой `tools` → `functions` (`name`, `description`, `parameters`), `tools` удаляется; невалидные записи (не объект, нет `function.name`) отбрасываются; если функций не осталось — удаляются оба поля (пустой `functions` GigaChat не принимает; `tools: []` так же).
- `tool_choice` → `function_call`: `"auto"`/`"none"` без изменений, `{"type":"function","function":{"name":X}}` → `{"name":X}`, `"required"` → `{"name":X}` при одной функции, иначе `"auto"` + warning.
- assistant `tool_calls` → `function_call`: `arguments` из JSON-строки в объект, `tool_call_id` запоминается; пустой `tool_calls: []` удаляется (`content` сохраняется, `function_call` не добавляется); `role:"tool"` → `role:"function"`, `name` восстанавливается по `tool_call_id` (иначе warning и без `name`), `tool_call_id` удаляется.
- `content` функции обязан быть валидным JSON (`422 INVALID_PARAMS: invalid function result`): не-JSON оборачивается в JSON-строку, валидный JSON как есть, `null` → `""`, dict/list сериализуются, `content` не удаляется; legacy `function`-сообщения так же; остальные роли не меняются; запросы без tools идут байт-в-байт.
- **Ответ:** `message.function_call` → `message.tool_calls` (`id`, `type:"function"`, `name`, `arguments` JSON-строкой), `finish_reason:"tool_calls"`; `function_call` и `functions_state_id` удаляются; `function_call` без `name` в JSON → `502 upstream_error` («GigaChat returned a function_call without a name»).
- SSE: `delta.function_call` → `delta.tool_calls` (`index: 0`), `finish_reason:"tool_calls"`; прочие чанки, `[DONE]` и рамки сохраняются, не-JSON `data:` проходит как есть; без `name` чанк остаётся legacy с warning (заголовки уже отправлены).
- Ограничения: один вызов на assistant-сообщение (остальные отбрасываются с warning); `"required"` приближается; `function_call` приходит одним чанком (фрагментированные `tool_calls` не поддерживаются); `functions_state_id` клиенту не пробрасывается; непарсящийся `arguments` идёт строкой (warning).

**Ошибки.**

- `401`/`403` после обновления токена → `upstream_auth_error` с исходным статусом (`verification_reason=auth`, `verification_action=env_config`, без HITL): проверьте ключ, client id/secret и scope.
- `429` от OAuth/chat → `upstream_rate_limited` с `Retry-After`, без verification-полей; `5xx`: OAuth → `upstream_unavailable`, chat → `upstream_error` (fallback/breaker, не `auth_required`); через gateway `5xx` → `502 upstream_error`; сеть/таймаут → `503 upstream_unavailable`.
- Без кредов/валидного CA native chat/health → `503 provider_not_configured`/`503`; через gateway → `503 verification_required` (`code=auth_required`).
- TLS/CA и env — разделы 2–3; лимиты — раздел 6.

## 8. Troubleshooting

| Симптом | Причина и действие |
|---|---|
| `CERTIFICATE_VERIFY_FAILED`, `unable to get local issuer certificate`, `self-signed certificate in certificate chain` | Нет российского корневого УЦ. Быстро: `uv run freeproxy-ca install`, `uv run freeproxy-ca check --json`, `export GIGA_CA_BUNDLE="$PWD/secrets/certs/giga-ca-bundle.pem"` (или в `.env`), перезапуск шлюза. Сертификат на <https://gu-st.ru> обновился — `install --force` (бэкап `.bak-YYYYmmdd-HHMMSS`). `freeproxy-doctor` тоже проверяет `GIGA_CA_BUNDLE`; ручной PEM — [CA Минцифры](#2-ca-минцифры); `GIGA_VERIFY_SSL=false` снимает ошибку, но отключает TLS-проверку — только локально. |
| `GIGA_CA_BUNDLE` не найден или невалиден | Путь отсутствует, файл не читается или не грузится как PEM (пустой/повреждён). Шлюз не падает и не отключает TLS молча: native `/health` и `native giga` в `uv run python scripts/check_upstreams.py` → `FAIL`/`503` с detail про `GIGA_CA_BUNDLE`; native chat → `503 provider_not_configured`; через gateway (если следующего кандидата в алиасе нет) → `503 verification_required` (`code=auth_required`, `verification_action=env_config`), `verification.instruction` просит проверить `GIGA_AUTH_KEY`/`GIGA_CLIENT_ID`+`GIGA_CLIENT_SECRET` и `GIGA_CA_BUNDLE`; OAuth-запрос не отправляется. Исправьте путь, выполните `uv run freeproxy-ca install --force` или соберите PEM из Root CA и Sub CA. `GIGA_VERIFY_SSL=false` (предупреждение в лог; CA bundle игнорируется) — только локально; подробнее — [`.env`](#3-env). |
| `.env` или CA-путь — симлинк | `freeproxy-up` без `--force-env` и `freeproxy-ca install` без `--force` отказываются; с флагом ссылка сохраняется как `.bak-*`, пишется обычный файл. |
| `401` после обновления токена | Адаптер уже обновил OAuth-токен → отклонены креденшелы или scope. Проверьте `GIGA_AUTH_KEY` (или пару `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET`) и `GIGA_SCOPE` (`GIGACHAT_API_PERS`, `GIGACHAT_API_B2B`, `GIGACHAT_API_CORP`), перевыпустите authorization key в консоли и перезапустите шлюз. HITL-сессия не создаётся; подробнее — [`.env`](#3-env). |
| `429 upstream_rate_limited` | Квота аккаунта, не клиентский лимит. Шлюз пробрасывает `Retry-After`; уменьшите `max_rpm`/параллелизм в `config/providers.json`, для `GIGACHAT_API_PERS` держите один поток — [Потоки и лимиты](#6-потоки-и-лимиты). |
| `2xx` с inline-ошибкой или пустым/HTML телом | См. [Ответы `2xx` и ошибки стриминга](#ответы-2xx-и-ошибки-стриминга). |
| `5xx upstream_unavailable`/`upstream_error` | Временная ошибка OAuth/chat; verification-полей нет, работают fallback/breaker. |
| `404 model_not_found` / ошибка модели | Возьмите имя из `GET /v1/models` (`giga/...`) или проверьте `GIGA_MODEL`. |
| `503 provider_not_configured` | Не задан ни `GIGA_AUTH_KEY`, ни пара `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET` (или при `GIGA_VERIFY_SSL=true` нет валидного CA bundle). native chat и native health → `503`; через gateway → `503 verification_required` (`code=auth_required`); `uv run python scripts/check_upstreams.py` — `native giga` с detail. |
| `502 upstream_error` про `function_call without a name` | Legacy-вызов без имени. Повторите запрос; если повторяется — проверьте описание функции. |

## 9. Безопасность

Ключи — только в `.env` (`0600`, не коммитьте); CA — в `secrets/certs/`.
Держите шлюз на loopback с `FP_API_KEYS`; логи редактируют секреты, `GIGA_*`
не попадают в `/admin/*`; `GIGA_VERIFY_SSL=false` — только локально.

## 10. Отзыв доступа и очистка

1. **Отзовите или перегенерируйте ключ** в Sber Studio (карточка проекта →
   GigaChat API → ключ авторизации).
2. **Удалите локальные креденшелы** из `.env`:

   ```bash
   uv run freeproxy-auth clear --provider giga
   ```

   Удаляет только `GIGA_AUTH_KEY`, `GIGA_CLIENT_ID`, `GIGA_CLIENT_SECRET`,
   `GIGA_CA_BUNDLE`, создаёт бэкап `.env.bak-<время>` (`0600`). Флаги:
   `--yes`, `--dry-run`, `--env-file path/to/.env`.
3. **Удалите CA bundle**, если не нужен:

   ```bash
   uv run freeproxy-ca remove --dry-run   # что будет удалено
   uv run freeproxy-ca remove --yes       # удалить bundle
   uv run freeproxy-ca remove --all --yes # bundle + root/sub в том же каталоге
   ```

   Без `--yes` — `y/N`; `EOF`/другой ответ отменяет. `--all` удаляет только
   `russian_trusted_root_ca.pem`, `russian_trusted_sub_ca.pem` и bundle, не
   каталог и не чужие файлы; отсутствующие — `not found` (код `0`). `.env`,
   token store и auth-файлы не трогаются. `freeproxy-auth clear --provider
   giga --include-ca` делает то же для `GIGA_CA_BUNDLE`; лучше
   `freeproxy-ca remove`.
4. **Проверьте результат**:

   ```bash
   uv run freeproxy-auth status
   uv run freeproxy-doctor
   curl -s http://127.0.0.1:8080/health
   ```

   `status` не показывает GigaChat; health после удаления ключа вернёт `503
   provider_not_configured` до нового ключа или отключения провайдера.
5. **Остальные провайдеры**: `uv run freeproxy-auth clear --provider
   glm|qwen|deepseek|arena|yandex`; `--provider all` удаляет токены/cookies,
   профили и экспорты пятерых store-провайдеров и `GIGA_*` из `.env`.
   Детали (включая token-only Yandex и приоритет `YANDEX_*`) —
   [auth.md](auth.md). GigaChat не в token store: `all` удаляет его только из
   `.env`.
