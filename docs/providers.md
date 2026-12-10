# Провайдеры

Все провайдеры работают **внутри `uv run freeproxy`**. Отдельные bridge'и,
Node.js и Go в runtime не нужны.

| Провайдер | Транспорт | Порт | Что требуется |
|---|---|---:|---|
| GLM / Z.AI | прямой HTTP + подпись + legacy Aliyun captcha (opt-in) | — | `freeproxy-auth login glm`, при risk-отказе — `tokens.sqlite` |
| Qwen Chat | встроенный Playwright-сеанс | — | Chrome/Chromium и `freeproxy-auth login qwen` |
| DeepSeek Web | прямой HTTP + PoW (`wasmtime`) | — | `freeproxy-auth login deepseek` |
| GigaChat (Sber) | прямой HTTP + OAuth, OpenAI-compatible | — | `GIGA_AUTH_KEY` или `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET`, `GIGA_CA_BUNDLE` |
| YandexGPT (Yandex AI Studio) | прямой HTTP, OpenAI-compatible | — | `YANDEX_API_KEY`, `YANDEX_FOLDER_ID`; выключен по умолчанию |
| Arena.ai (эксперим.) | браузер Playwright + cookies | — | `freeproxy-auth login arena`; выключен по умолчанию, локальный opt-in, нарушает ToS |
| Pollinations Classic | обычный HTTP-провайдер, OpenAI-compatible | — | **только opt-in**: `FP_DEMO_PROVIDER=true`, без ключа; локальный лимит 60/мин, 1000/день |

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

Список моделей обновляется из upstream'ов в фоне (`/models`), TTL задаётся
`FP_MODEL_DISCOVERY_TTL_SECONDS`. После успешного discovery `/v1/models`
показывает только модели upstream'а; если он недоступен, используются
статически прописанные модели из конфига. Для Qwen список аккаунта появляется
только после первого чата, который запускает браузер: до этого `/v1/models`
отдаёт статический список. Подробнее:
[README](../README.md#модели-и-алиасы).

## GLM / Z.AI

`src/freeproxy/native/glm.py`:

- читает `ZAI_TOKEN` из `secrets/tokens.json` и `user_id` из JWT;
- подписывает запрос HMAC-SHA256 с salt key;
- по умолчанию **не** получает `captcha_verify_param`: автоматический solver
  выключен, и запрос завершается `503 captcha_failed` (см. ниже). Только при
  явном `FP_GLM_CAPTCHA_SOLVER=1` legacy solver:
  - берёт токен из `tokens.sqlite`, если задан `FP_GLM_TOKENS_DB` (значение из
    `.env` применяется к работающему gateway и имеет приоритет) или файл найден
    в `../GLM-Free-API/tokens.sqlite` / `secrets/glm-tokens.sqlite`;
  - иначе генерирует device-token и проходит Aliyun `InitCaptchaV3` →
    `VerifyCaptchaV3` через портированные скрипты в
    `src/freeproxy/native/glm_captcha/`;
- вызывает `POST https://chat.z.ai/api/v2/chat/completions`;
- разбирает edit-based SSE (`content`, `delta_content`, `edit_content`,
  `<details>` → reasoning);
- без `chat_reuse` удаляет одноразовый chat после ответа; при активном
  sticky-turn успешный commit оставляет его для продолжения диалога.

### Captcha и risk-отказ

Автоматический solver **выключен по умолчанию**. `AGENTS.md` запрещает обходить
captcha без человека, а рабочего HITL-пути, который выдаёт
`captcha_verify_param`, нет. При настроенном GLM-токене и
`FP_VERIFICATION_MODE != off` без флага GLM отвечает `503` с
`error.code=captcha_failed`, `verification_reason=captcha` и
`verification_action=env_config`: включить legacy solver можно только явным
операторским исключением `FP_GLM_CAPTCHA_SOLVER=1`. Через gateway та же ошибка
выглядит как `503 captcha_required` с `error.verification.action=env_config`.
Без GLM-токена native отвечает `provider_not_configured`
(`auth`/`browser_login`), а в `mode=off` gateway отдаёт обычный
`provider_unavailable`/fallback. Non-parkable сигнал с следующим target может
уйти в alias fallback, и ошибка GLM будет не видна клиенту.
Режим `FP_VERIFICATION_MODE` управляет HITL отдельно и solver не включает.

Включение solver может нарушать условия upstream и привести к ограничению
аккаунта. Используйте только собственный Aliyun-аккаунт, не берите и не
передавайте чужие credentials. `tokens.sqlite` содержит живые токены аккаунта:
храните его вне репозитория, ограничьте доступ и ротируйте токены после любого
подозрения на утечку.

При включённом legacy solver для обоих путей (пул токенов и встроенный
генератор) нужны креденшелы Aliyun captcha SDK. Они читаются только из
окружения и никогда не хранятся в репозитории:

```dotenv
FP_GLM_CAPTCHA_SOLVER=1
FP_ALIYUN_CAPTCHA_ACCESS_KEY=...
FP_ALIYUN_CAPTCHA_SECRET_KEY=...
```

Без них GLM отвечает `503` с `error.verification_reason=captcha` и
`verification_action=env_config`: исправьте `.env` и перезапустите шлюз.
`FP_VERIFICATION_MODE=off` оставляет legacy-поведение без HITL-сессий.

Встроенный генератор воспроизводит reverse-engineered pipeline, но Aliyun может
ответить `F001` (risk policy) на синтетическую/чужую device-сессию. Это не
ошибка подписи. Синтетический fixture из `replay_template.py` — только
best-effort fallback: его device-bound поля синтетические, поэтому Aliyun
вправе отклонить их. Production-развёртывание должно иметь непустой пул
`tokens.sqlite`; отсутствие пула не считается гарантированно рабочим путём.
При `F001`/risk шлюз может предложить ручной проход через
`freeproxy-verify` (action `browser_captcha`) или ожидание. Надёжный путь —
один раз собрать пул device-токенов на том же аккаунте/IP:

```bash
# legacy-коллектор GLM-Free-API
cd ../GLM-Free-API
go run ./cmd/token-collector
```

Затем укажите путь к базе:

```dotenv
FP_GLM_TOKENS_DB=D:/proxies/GLM-Free-API/tokens.sqlite
```

Go-код в runtime не используется: Python читает таблицу `tokens` и удаляет
израсходованную строку.

`tokens.sqlite`, а также JSON для
`freeproxy.native.glm_captcha.device_token_gen --mint` содержат секреты.
Храните их вне репозитория, не коммитьте и не прикладывайте к issue/PR.
Синтетический fixture в репозитории не заменяет локальный operator-owned
capture при проверке реального Aliyun-прохождения.

### Модели

`glm-5.3-flash`, `glm-5.3`, `glm-5.2`, `GLM-5.1`, `GLM-5-Turbo`,
`GLM-5v-Turbo`, `glm-4.7`. Неизвестное имя передаётся upstream как есть.

## Qwen Chat

`src/freeproxy/native/qwen.py` держит один Playwright-page на процесс:

- страница `https://chat.qwen.ai/` загружается с cookies и `localStorage.token`
  из auth-store;
- `POST /api/v2/chats/new` и `POST /api/v2/chat/completions?chat_id=...`
  выполняются через `page.evaluate` — Qwen WAF (Baxia) не пропускает обычный
  HTTP и Node-streaming;
- `baxia_headers` из auth-store добавляются к запросу;
- SSE читается внутри страницы и передаётся в Python через exposed function,
  поэтому ответ стримится в реальном времени;
- запросы сериализуются; в конфиге `max_concurrency: 1`.

Токен Qwen короткоживущий. Провайдер читает актуальный `localStorage.token`
перед запросом; если сессия истекла — `401`, повторите
`uv run freeproxy-auth login qwen`.

Если Qwen показывает Access Verification внутри сервиса, запустите его с
`FP_QWEN_HEADLESS=false`, пройдите проверку в открывшемся окне и повторите
запрос; либо используйте профиль, авторизованный `freeproxy-auth`. WAF-challenge
(`_____tmd_____`, `punish`, Cloudflare-подобные ответы) теперь классифицируется
как `upstream_waf_blocked` и может создать HITL-сессию
(`reason=waf`, `action=browser_captcha`): `uv run freeproxy-verify --provider qwen`
освободит профиль Qwen и даст пройти проверку вручную.

### Модели

Пока браузерная страница Qwen не запущена, `/v1/models` отдаёт статический
список ниже. После первого чата (страница «прогрета») провайдер читает список
моделей аккаунта из `GET /api/v2/models` и кэширует его на
`FP_MODEL_DISCOVERY_TTL_SECONDS` секунд (по умолчанию 300).
Неудачное обновление сохраняет предыдущий список и повторяется примерно через
30 секунд; если дискавери не удался ни разу, используется статический список.
Сам листинг браузер не запускает — `/v1/models` никогда не стартует Playwright.
Шлюз подхватывает обновлённый список фоновым discovery
(`FP_MODEL_DISCOVERY_TTL_SECONDS`), после чего `/v1/models` показывает только
модели аккаунта; статический список остаётся fallback'ом до успешного
discovery.

Явно запрошенная модель, которой нет ни в статическом списке, ни в списке
аккаунта, передаётся upstream как есть и проверяется уже после старта браузера.
Если её нет в списке моделей аккаунта, возвращается `404 model_not_found` с
именем модели в сообщении — без молчаливой подмены на `DEFAULT_MODEL`. Если
discovery недоступен, запрос всё равно уходит upstream (best effort), и
окончательное решение принимает Qwen.

На холодном старте, пока список аккаунта ещё не получен, явно запрошенная
account-only модель сохраняется и не заменяется дефолтной; алиасы при этом
разрешаются как обычно, а пустое/отсутствующее имя даёт `DEFAULT_MODEL`.

Источник истины — список моделей аккаунта из discovery; он же наполняет
`/v1/models` после первого успешного обновления. Статический fallback (только
до discovery, для холодного старта): `qwen3.8-max`, `qwen3.7-max`,
`qwen3.7-plus`.

Без `chat_reuse` созданный на сервере чат удаляется при штатном завершении,
ошибке, таймауте и обрыве соединения клиентом. При активном sticky-turn
успешный ход коммитится и чат сохраняется; новый чат, не дошедший до commit,
удаляется как обычно, а переиспользованный чат транспорт не удаляет. Удаление
ограничено по времени (bounded cleanup), чтобы зависшая страница не блокировала
освобождение слота; если создать чат не удалось, удалять нечего. Если ответ
create-chat потерян по first-response таймауту, `chat_id` неизвестен и удаление
невозможно; если DELETE вернул non-2xx/сетевую ошибку, чат может остаться. Оба
случая — best-effort: они логируются, но не подменяют исходную ошибку запроса.

Qwen присылает phase-scoped `status=finished` для `thinking_summary` и других
не-answer фаз; провайдер не завершает на них весь стрим и продолжает ждать
answer. Inline-ошибки в 200-кадре (`Unauthorized`, `Not_Found`, WAF, rate limit)
маппятся в 401/404/503/429, а пустой SSE без content/reasoning/finish даёт
`502 Qwen empty upstream response`. Если после summary-finish upstream держит
соединение открытым и молчит, действует обычный idle timeout (до
`timeout_seconds` провайдера); это ограничение upstream, а не отдельный
десятиминутный дедлайн.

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

`src/freeproxy/native/giga.py` — единственный провайдер с официальным
OpenAI-совместимым API. Валидный OpenAI JSON/SSE пересылается без изменений;
помимо OAuth-токена адаптер валидирует `2xx` (non-SSE, HTML/пустое тело,
inline-конверты ошибок) и маппит их в ошибки. Браузерный вход не нужен:
креденшелы задаются в окружении.

Подробный гайд: [gigachat.md](gigachat.md).

### OAuth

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

### Chat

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

### Tools → legacy functions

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

### Потоки и лимиты

- Физлицам (`GIGACHAT_API_PERS`) GigaChat разрешает **1 одновременный поток**,
  поэтому в конфиге `max_concurrency: 1`, а лишние запросы ждут в очереди
  (`queue_timeout_seconds: 120`).
- Юрлицам и ИП (`GIGACHAT_API_B2B` / `GIGACHAT_API_CORP`) по умолчанию доступно
  10 потоков — `max_concurrency` можно поднять в `config/providers.json`.
- `max_rpm: 30` — клиентский предохранитель; фактические квоты GigaChat
  определяются тарифом (токены и потоки).

### TLS и CA bundle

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

Если `GIGA_CA_BUNDLE` указывает на отсутствующий или нечитаемый файл, шлюз
всё равно стартует: GigaChat `/health` отдаёт `503` с detail, chat отвечает
`503 provider_not_configured`, а OAuth-запросы не отправляются. TLS-проверка
при этом **не** отключается молча. `GIGA_VERIFY_SSL=false` — явный opt-out:
он снимает требование к CA bundle, пишет предупреждение в лог и оставляет
соединение без проверки сертификата (только для локальной отладки).

`GIGA_MODEL` переопределяет `default_model` native-провайдера, если указанная
модель есть в его списке (`config/providers.json` → `models`). Неизвестное имя
не применяется: остаётся прежняя модель, а в лог пишется warning со списком
доступных моделей.

### Переменные окружения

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

### Ошибки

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
- Без креденшелов chat отвечает `503 provider_not_configured`, health — `503`.

### Ограничения

- Официальный API платный и квотируется аккаунтом; `max_rpm`/суточная квота в
  `providers.json` — только локальный предохранитель.
- Требуется CA bundle (см. выше); без него TLS-проверка падает.
- Список моделей статический: адаптер не запрашивает каталог у upstream.
- Vision/файлы не конвертируются: тело уходит как есть, поэтому поддержка
  зависит от модели и формата запроса.

## YandexGPT (Yandex AI Studio)

Официальный OpenAI-совместимый HTTP-провайдер `yandex`. Работает без
native-адаптера, браузера и OAuth:

- `auth_mode: "api-key"` → `Authorization: Api-Key <key>`; ключ и folder ID
  предпочтительно сохранять через `freeproxy-auth login yandex` (или
  `login all`) в token store. `auth_required: true` не даёт включённому
  провайдеру остаться без значений; при неполных кредах `auto_enable` оставляет
  его disabled;
- folder ID задаётся через `folder_id` и заголовки `OpenAI-Project` /
  `x-project` в `extra_headers`;
- клиент видит `yandex/<model>`, наверх уходит
  `gpt://<folder_id>/<model>` (`model_template`);
- используется `max_completion_tokens`, `max_tokens` переносится;
- `discover_models: false`: `/v1/models` отдаёт статический список без
  folder ID;
- `rewrite_response_model: true`: upstream model URI заменяется на публичный
  ID в JSON/SSE/error body;
- `supports_vision: false`: запросы с изображениями в Yandex не уходят,
  explicit `yandex/...` + image даёт `400 unsupported_image_input`;
- провайдер **выключен по умолчанию** и не входит в алиасы; `auto_enable`
  включает его при старте, если креды есть в token store или
  `YANDEX_*`/локальном реестре. Env/config важнее token store.

Полный гайд: [providers/yandexgpt.md](providers/yandexgpt.md).
Исследование: [research/new-providers-research.md](research/new-providers-research.md#yandexgpt-yandex-ai-studio).

## Pollinations Classic (демо-провайдер)

Опциональный провайдер **без авторизации** для проверки установки: 60 запросов
в минуту, 1000 запросов в сутки на уровне провайдера и один одновременный
запрос. Демо-лаунчеры для своего процесса принудительно ставят квоту
анонимного клиента пять (`FP_ANONYMOUS_DAILY_REQUESTS=5`), очищают
`FP_API_KEYS` и CORS и включают `FP_DEMO_ONLY=1`, поэтому реальные
GLM/Qwen/DeepSeek/GigaChat в этом процессе отключены, а любое значение
`FP_DEMO_PROVIDER`, кроме `1`/`true`/`yes`/`on`/`t`/`y`, заставляет лаунчер
отказаться от запуска. Порт (`FP_PORT`) и файл реестра (`FP_PROVIDERS_FILE`)
лаунчер намеренно не переопределяет: значения из `.env` дочерний шлюз
использует как обычно. При обычном запуске без явной настройки анонимная квота
остаётся `1000`. В реестре провайдер сохранён с `"enabled": false`, поэтому обычный
запуск шлюза его не использует.

> [!WARNING]
> Это публичный best-effort сервис без SLA. Промпты уходят третьей стороне и
> могут логироваться или кэшироваться. **Не передавайте через него секреты,
> пароли, ключи и персональные данные** и не используйте как основной провайдер.
> ToS/privacy: https://pollinations.ai/terms и https://pollinations.ai/privacy.

Включение — явный opt-in в `.env`:

```dotenv
FP_DEMO_PROVIDER=true
```

`FP_DEMO_ONLY=1` оставляет включённым только демо-провайдера; демо-лаунчеры
ставят его автоматически.

После перезапуска шлюза модель доступна как `pollinations/openai-fast`:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <клиентский ключ>" \
  -H "Content-Type: application/json" \
  -d '{"model":"pollinations/openai-fast","messages":[{"role":"user","content":"ping"}]}'
```

Ключ в заголовке выше — **клиентский ключ шлюза** (`FP_API_KEYS`); на upstream
он не пересылается. Настроек upstream-секретов нет: `api_key` пуст,
`auth_mode: none`, `auth_required: false`.

Endpoint upstream: `POST https://text.pollinations.ai/openai`, каталог моделей —
`GET https://text.pollinations.ai/models`. Модель по умолчанию — `openai-fast`;
`tools` и принудительный `max_tokens` для демо отключены. Модель
`pollinations/openai-fast` доступна напрямую и **не входит** в алиас `auto`.
Перед отправкой в Pollinations шлюз убирает `tools` и обрезает длинные
системные промпты/историю демо-запроса, чтобы не получать `413` от публичного
API с лимитом 16 000 символов.

Ошибки: `402` (и `429`) приходят клиенту с сохранённым `Retry-After` и
OpenAI-совместимым телом; `401` upstream не даёт утечки заголовков клиента и
обрабатывается как недоступность провайдера с fallback. При включении демо
`freeproxy-doctor` показывает отдельное предупреждение, а статус провайдера в
`/admin/status` содержит `"demo": true`.

Исследование кандидатов (DuckDuckGo AI Chat, AI Horde и другие):
[demo-research.md](research/demo-research.md).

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
- `models_path`/`chat_path`: `/v1/models` и `/v1/chat/completions`.
- `timeout_seconds`: таймаут чтения ответа; для нативных провайдеров это
  read-таймаут внутреннего клиента. `FP_REQUEST_CONNECT_TIMEOUT_SECONDS`
  относится к сетевым клиентам; у in-process `StreamingASGITransport` нет фазы
  connect, поэтому действует только read-таймаут.
- `max_concurrency`: для Qwen, GLM и Arena рекомендуется `1` (браузер/captcha).
- `health_url` не нужен: health нативного провайдера проверяет token store
  (для `giga` — наличие `GIGA_*` креденшелов).
- `demo`: `true` только у демо-провайдера (Pollinations); такие провайдеры не
  считаются нативными и включаются только явным opt-in.
- `verification`: `true` разрешает HITL-сессию при captcha/WAF/auth-ошибке.
  Включено для `glm`, `qwen`, `deepseek`, `arena`; для
  `giga`/`yandex`/`pollinations` — `false`. Даже с `false` GigaChat
  возвращает actionable `env_config`-ошибку. Подробно:
  [verification.md](verification.md).
- `chat_reuse`: opt-in, по умолчанию `false`. Разрешён только для `native`
  `deepseek`, `qwen` и `glm`; для `arena`, `giga`, Yandex и обычных
  HTTP-провайдеров значение `true` — ошибка конфигурации. Один upstream-чат
  закрепляется за парой `(provider, conversation_key)`; lease диалога,
  assistant echo и условия нового чата описаны в
  [Sticky chat](#sticky-chat). Перед включением прогоните probe на своём
  аккаунте: реальные upstream-аккаунты в тестах не проверяются.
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

## Sticky chat

Sticky chat — opt-in: `"chat_reuse": true` у native-провайдера `deepseek`,
`qwen` или `glm`. По умолчанию `false`. Один upstream-чат закрепляется за парой
`(provider, conversation_key)` и переиспользуется только после успешного хода;
без флага, без ключа или без assistant echo переиспользования нет: запрос
уходит с полной историей в `messages`.

### Ключ диалога

Conversation key вычисляется перед запросом к провайдеру:

- явный `X-FreeProxy-Session` или `x-agent-session` приоритетен. Значение
  очищается до ASCII `[A-Za-z0-9._:-]`, обрезается до 128 символов и хэшируется
  вместе с identity клиента, поэтому одинаковый заголовок у двух клиентов не
  смешивает их диалоги. Эти заголовки, а также внутренние
  `X-FreeProxy-Chat-Key` и `X-FreeProxy-Request-ID`, зарезервированы: задать их
  через `extra_headers` провайдера нельзя — шлюз выставляет их сам;
- без заголовка ключ — SHA-256 от identity клиента и первого user-сообщения,
  **без** запрошенной модели/алиаса. Смена алиаса сохраняет чат, только если
  новый алиас ведёт к той же upstream-модели; смена модели (`model`, в том числе
  другой алиас с другой моделью) — новый чат с полным prompt;
- если первое user-сообщение короче 8 символов после `strip()`, ключ пуст:
  запрос остаётся stateless, lease не берётся, `X-FreeProxy-Chat-Key` не
  отправляется. Короткие «hi»/«ok» не являются стабильным якорем;
- anonymous-клиенты (`FP_ALLOW_ANONYMOUS=true`, без API key, identity по IP)
  sticky chat не используют: за NAT/proxy один IP может обслуживать разных
  людей, и общий upstream-чат смешал бы их контекст.

Для агентов рекомендуется передавать стабильный `X-Agent-Session` на весь
диалог: fallback по первому сообщению зависит от того, что клиент каждый раз
присылает ту же историю.

### Assistant echo

Клиент обязан вернуть в следующем запросе assistant-ответ предыдущего хода
(`role: "assistant"`, `content` и/или `tool_calls`). При commit шлюз сохраняет
salted `reply_hash`; при plan он требует, чтобы сообщение сразу после уже
покрытой истории совпадало с этим hash. Без echo (клиент прислал только новое
user-сообщение) или при несовпадении шлюз начинает новый чат и отправляет
полный prompt. Это защищает от смешивания диалогов, у которых совпал первый
якорь.

`reasoning_content`, `refusal` и прочие волатильные поля в hash не входят;
`None` content эквивалентен `""`; аргументы `tool_calls` канонизируются, поэтому
порядок ключей JSON не важен. Записи старого формата без `reply_hash` не
переиспользуются.

### Провайдеры

- **DeepSeek.** Первый ход создаёт `chat_session_id`, продолжение отправляет
  `chat_session_id` + `parent_message_id` (id ответа upstream) и delta-prompt.
  Перед включением обязательно прогнать probe и получить `reuse_ok=true` и
  `context_ok=true`; реальный аккаунт в CI не проверяется.
- **Qwen.** Продолжение использует `chat_id` + `parent_id` из
  `response.created.response_id` и delta-prompt. Включать только после probe с
  `reuse_ok=true` и `context_ok=true`: upstream `t2t` может принять chat, не
  подмешивая историю в контекст модели. Production отправляет delta, поэтому
  подтверждением считается `strategy=delta`; `strategy=full` означает, что
  контекст держится только при полной истории, и delta-путь не проверен.
- **GLM.** Продолжение использует `chat_id` и браузерные поля `id`,
  `current_user_message_id`, `current_user_message_parent_id` (предыдущий `id`,
  не `parser.message_id`). Включать только если extended-вариант probe
  (`strategy=extended`) дал `reuse_ok=true` и `context_ok=true`; `minimal` —
  дифференциальная проверка, production-путь она не подтверждает. Без
  `FP_GLM_CAPTCHA_SOLVER=1` GLM остаётся fail-closed, captcha не обходится.

### Жизненный цикл

- `plan` перед запросом выбирает delta только при совпадении провайдера,
  `auth_epoch`, модели, fingerprint `tools`, покрытой истории и assistant echo.
  Иначе отправляется полный prompt и создаётся новый upstream-чат.
- После успешного терминального кадра native-провайдер делает `commit`:
  сохраняет `chat_id`, id продолжения, покрытую историю и `reply_hash`.
  Streaming-ход коммитится **до** `[DONE]`, чтобы закрытие ответа не отменило
  commit.
- Ошибка, обрыв, отмена, `stream_incomplete` (clean EOF без терминального
  кадра; для non-streaming native-провайдер отвечает `502 stream_incomplete`
  вместо OpenAI JSON), неудачное открытие переиспользуемого чата, ошибка
  сохранения или отсутствие id продолжения помечают запись `dirty` (best
  effort). Следующий ход идёт с полным prompt; сама запись и upstream-чат при
  этом не удаляются.
- Новый чат также требуется после смены модели, `tools` или
  system/developer-prompt, при расхождении истории, непустом `dirty` и для
  legacy-записи без `reply_hash`. `auth_epoch` меняет только реальный
  `freeproxy-auth login`; ручной `freeproxy-verify` epoch не меняет.

### Хранилище и lease

Записи лежат в `secrets/chat_sessions.json` (или `FP_CHAT_SESSIONS_FILE`) и
пишутся атомарно с правами `0600` через тот же механизм advisory
cross-process lock, что и token store. Проверяется эффективный путь хранилища —
явный `FP_CHAT_SESSIONS_FILE` или выведенный `chat_sessions.json` рядом с token
store: он не может совпадать с token store, `.env`, реестром провайдеров или
`FP_GLM_TOKENS_DB`, иначе шлюз отказывает на старте, чтобы не перезаписать
credentials. Сравнение регистронезависимое (для существующих файлов — по inode,
для отсутствующих — casefold), поэтому на case-sensitive FS пути, отличающиеся
только регистром, тоже отклоняются. В файле хранятся
upstream chat/message id, метаданные записи и salted-хэши истории и ответа;
prompt'ы и тексты ответов не сохраняются. Файл больше 8 MiB при чтении игнорируется (стартует пустым),
число записей ограничено `FP_CHAT_SESSION_MAX_ENTRIES`, самые старые
вытесняются, активные lease не трогаются. Без `chat_reuse` файл не создаётся;
первая запись появляется только после успешного commit. Замена записи,
eviction и reset **не удаляют** старые upstream-чаты — чистите их вручную или
средствами провайдера.

Шлюз берёт lease диалога до провайдерского слота и держит его на весь target:
включая retry и streaming (до disconnect); в `hybrid`-режиме — также на время
HITL-ожидания. Если диалог занят и в алиасе есть следующий target, запрос уходит
на него; если занят последний — клиент получает `429 chat_busy` с `Retry-After`
не больше 30 секунд. Busy не считается ошибкой upstream и не влияет на
health/breaker/метрики провайдера.

### Изоляция и общий store

Sticky chat не является границей изоляции тенантов:

- один API key — один trust domain: conversation key включает identity клиента
  (хэш ключа), поэтому все агенты с одним ключом делят namespace диалогов;
- для shared-key/multi-agent развёртываний передавайте уникальный
  `X-Agent-Session` на агента и диалог. Fallback по первому сообщению — это
  удобство, не изоляция: он не различает агентов с одинаковым началом истории;
- `chat_sessions.json` — общий LRU на процесс: множество уникальных сессий
  одного клиента может вытеснить записи других. При eviction/replace/reset
  старые upstream-чаты не удаляются;
- для изоляции используйте отдельный API key на агента или loopback/
  single-user сценарий;
- `freeproxy-auth clear` удаляет credentials, но не `chat_sessions.json`. Для
  полного сброса остановите шлюз и удалите файл вручную (`secrets/`, `0600`,
  либо `FP_CHAT_SESSIONS_FILE`).

### Probe

```bash
uv run python scripts/probe_chat_reuse.py --provider all
uv run python scripts/probe_chat_reuse.py --provider deepseek --confirm --cleanup
```

Скрипт без `--confirm` ничего не отправляет. С `--confirm` он тратит реальную
квоту upstream, делает два хода («ALPHA» → «какое слово?») и печатает JSON
только с `provider`, `reuse_ok`, `context_ok`, `strategy`, `fields_required`,
`error_code`, `notes`; промпты, токены, cookies, chat ID и ответы не выводятся,
а `notes` содержит только факты (например, `create_calls=2`). `reuse_ok`
означает, что провайдер действительно продолжил тот же чат, и проверяется по
фактическому апстриму, а не по аргументам probe: у DeepSeek за оба хода должно
быть ровно одно `POST /api/v0/chat_session/create` и одинаковый
`chat_session_id` в телах completion; у Qwen и GLM второй ход должен вернуть тот
же непустой `chat_id`. Пустой `chat_id` даёт `reuse_ok=false`, ошибка до второго
хода — `null`. `context_ok` означает, что модель вспомнила `ALPHA` на втором
ходе, то есть история действительно попала в контекст.

`strategy` показывает, какой вариант продолжения проверялся: `delta` (у
DeepSeek — единственный; у Qwen — контекст сохранился на delta-prompt), `full`
(Qwen повторил полную историю в том же чате), `minimal`/`extended` (GLM
проверил минимальное тело и production-вариант с браузерными полями), `none` —
контекст не сохранился.
`--cleanup` удаляет тестовые чаты best-effort, не маскируя результат probe.
Captcha/WAF/auth не обходятся: при таком сигнале probe возвращает
`verification_required` или `captcha_failed`. Для Qwen остановите шлюз перед
probe: persistent Chrome-профиль может быть занят запущенным gateway. GLM без
`FP_GLM_CAPTCHA_SOLVER=1` не решает captcha; это operator opt-in, а не
поддерживаемый default.

## Добавить свой OpenAI-совместимый провайдер

Можно добавить обычный HTTP-провайдер без `native`:

```json
{
  "id": "local",
  "name": "My local model",
  "base_url": "http://127.0.0.1:9000/v1",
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
`${ENV_VAR}` / `${ENV_VAR:-default}`, не в JSON.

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

Sticky-chat probe не входит в pytest/CI и не должен запускаться без явного
`--confirm`: команды и условия включения — в [Sticky chat](#sticky-chat).
