# Подключение GigaChat (Сбер)

GigaChat — официальный OpenAI-совместимый API (как YandexGPT). Браузерный вход и token store не нужны:
`src/freeproxy/native/giga.py` получает OAuth-токен по ключу из консоли и проксирует `POST /chat/completions` (JSON/SSE). Главная сложность
— российская цепочка TLS: `freeproxy-up` создаёт `.env`, запускает `freeproxy-doctor`, при необходимости ставит CA Минцифры и поднимает
шлюз; `freeproxy-ca` управляет bundle. Порядок — [README.md](../README.md), провайдеры — [auth.md](auth.md).

## 1. Получение доступа

1. **Sber ID** → [Sber Studio](https://developers.sber.ru/studio/workspaces/my-space/get/gigachat-api): проект (workspace) → **GigaChat API**.
2. **Ключ авторизации** вида `base64(client_id:client_secret)` = `GIGA_AUTH_KEY`; пара `GIGA_CLIENT_ID` + `GIGA_CLIENT_SECRET` — эквивалент.
3. Scope: `GIGACHAT_API_PERS` — физлицо (по умолчанию), `GIGACHAT_API_B2B` — юрлицо/ИП, `GIGACHAT_API_CORP` — корпоративный.
4. Freemium: физлицам — бесплатный пул токенов и **один** поток; юрлицам/ИП — платные тарифы. Квоты задаёт аккаунт; шлюз их не увеличивает.

## 2. CA Минцифры

Russian Trusted (Минцифры) нет в публичных trust store: TLS падает с `unable to get local issuer certificate` или `self-signed certificate in certificate chain`.

```bash
uv run freeproxy-ca install
uv run freeproxy-ca check
```

После `uv sync` (доступ к <https://gu-st.ru>). `install` скачивает/валидирует CA, атомарно пишет `russian_trusted_root_ca.pem`,
`russian_trusted_sub_ca.pem`, `giga-ca-bundle.pem` (`600`) и печатает `GIGA_CA_BUNDLE=<путь>`. Без `--force` файлы/симлинки не трогаются; с
ним — бэкап `.bak-YYYYmmdd-HHMMSS` (симлинк → `.bak-*` без изменения цели, путь → файл `600`; занятое имя → `-1`, `-2`, ...). `check --json`
→ `{ok, path, size}` или `{"ok": false, "error": ...}`.

Ручной PEM: Root + Sub CA (root, sub) с <https://gu-st.ru> → `ssl.SSLContext`; `secrets/` вне git. Путь: `.env` → окружение →
`secrets/certs` (относительный — от CWD); `--dir`/`--path` важнее. `.env` > процесс только в `freeproxy-ca`; остальные
(`freeproxy-up`/`freeproxy-status`/doctor) — процесс > `.env`. `GIGA_VERIFY_SSL=false` — без TLS-проверки (warning, CA игнорируется), только
локально.

## 3. `.env`

`freeproxy-up` создаёт `.env` (`0600`); вручную: `cp -n .env.example .env`, затем `chmod 600 .env`.

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `GIGA_AUTH_KEY` | пусто | authorization key из консоли |
| `GIGA_CLIENT_ID` | пусто | client id (альтернатива ключу) |
| `GIGA_CLIENT_SECRET` | пусто | client secret (пара к `GIGA_CLIENT_ID`) |
| `GIGA_SCOPE` | `GIGACHAT_API_PERS` | OAuth scope |
| `GIGA_MODEL` | `GigaChat-3-Ultra` | модель по умолчанию; применяется только при наличии в `models` |
| `GIGA_BASE_URL` | `https://api.giga.chat/v1` | OpenAI-совместимый base URL |
| `GIGA_TOKEN_URL` | `https://ngw.devices.sberbank.ru:9443/api/v2/oauth` | OAuth endpoint |
| `GIGA_CA_BUNDLE` | пусто | объединённый PEM с российскими CA |
| `GIGA_VERIFY_SSL` | `true` | `false` отключает проверку TLS (небезопасно) |
| `GIGA_ALLOW_INSECURE_HTTP` | `false` | явный opt-in для `http://` в `GIGA_BASE_URL`/`GIGA_TOKEN_URL` при кредах (небезопасно) |
| `GIGA_TIMEOUT_SECONDS` | `120` | таймаут HTTP-клиента |

Без `FP_`; `FP_GIGA_*` — псевдонимы везде (`freeproxy-up`, `freeproxy-status`, doctor). Нужен `GIGA_AUTH_KEY` или
`GIGA_CLIENT_ID`+`GIGA_CLIENT_SECRET`. Приоритет: процесс > `.env`; `GIGA_*` > `FP_GIGA_*`; пустое в `.env` = не задано (псевдоним); пустое
в процессе > `.env` (systemd/Docker): ключи/пара → «не настроено», `GIGA_CA_BUNDLE` → «своего CA bundle нет»,
`GIGA_VERIFY_SSL`/`GIGA_ALLOW_INSECURE_HTTP`/`GIGA_TIMEOUT_SECONDS`/`GIGA_MODEL` → ошибка. `GIGA_TIMEOUT_SECONDS=` в `.env` → `120`; пустые
`GIGA_SCOPE`/`GIGA_BASE_URL`/`GIGA_TOKEN_URL` → дефолты. При кредах
`GIGA_BASE_URL`/`GIGA_TOKEN_URL` — только `https://`; `http://` разрешает лишь
`GIGA_ALLOW_INSECURE_HTTP=true` (небезопасно).

Нет/нечитаемый/невалидный PEM `GIGA_CA_BUNDLE`: TLS не отключается молча; native `/health` → `503` (detail про `GIGA_CA_BUNDLE`), native
chat → `503 provider_not_configured`. `provider_not_configured` — non-parkable: запрос не ждёт 90 секунд и не создаёт HITL-сессию;
при следующем кандидате alias сразу уходит в fallback, а без него получает `503 verification_required` (`code=auth_required`,
`verification_action=env_config`, `id=null`; `verification.instruction` — про ключи/пару и `GIGA_CA_BUNDLE`); OAuth не отправляется.
`freeproxy-up` на свежем `.env`/пустом `FP_ADMIN_API_KEY` на безопасном loopback по умолчанию готовит keyless UI (пишет
`FP_LOCAL_UI=1`) и открывает `http://127.0.0.1:8080/ui` в браузере; существующий реальный `FP_ADMIN_API_KEY` сохраняется, для его очистки
нужен `--keyless-ui` (с бэкапом); `--force-env` с существующим реальным admin key ротирует его и сохраняет admin-защиту (keyless не
включает). На небезопасном хосте/при `FP_TRUST_PROXY_HEADERS=true` keyless по умолчанию не включается (WARNING), а
`--keyless-ui` требует `--force`. Для admin-key UI задайте ключ и `FP_LOCAL_UI=false` и запускайте `uv run freeproxy` напрямую. `freeproxy-up` до
установки/записи CA-пути проверяет непустой `GIGA_CA_BUNDLE`/`FP_GIGA_CA_BUNDLE` процесса: невалидный PEM — ошибка/выход (включая
`--dry-run`), валидный — как есть, пустой — «своего CA bundle нет»; при `GIGA_*` и отсутствующем/незагружаемом bundle CA ставится
автоматически (кроме `GIGA_VERIFY_SSL=false`).

## 4. Запуск и проверка

```bash
uv run freeproxy-up
```

Флаги: `--dry-run` (план), `--no-start` (без запуска), `--yes` (без вопросов), `--force-env` (`.env`+бэкап; существующий реальный
`FP_ADMIN_API_KEY` ротируется, admin-защита сохраняется, keyless не включается), `--keyless-ui` (явно очистить
`FP_ADMIN_API_KEY` с бэкапом и включить keyless loopback UI), `--force` (продолжить при ERROR doctor и разрешить `--keyless-ui` на
не-loopback/trust-proxy хосте с предупреждением), `--opencode` (OpenCode; по умолчанию/не-TTY не стартует). По умолчанию keyless включается
только для свежего `.env`/пустого admin key на безопасном loopback; существующий реальный ключ сохраняется (с `--force-env` ротируется),
на небезопасном хосте — WARNING без изменения настроек. `--keyless-ui` отказывает при непустом `FP_ADMIN_API_KEY`/ложном `FP_LOCAL_UI` в
процессе и без `--force` на небезопасном хосте. На общем/проксируемом хосте оставьте admin key и запускайте `uv run freeproxy`. Стоп — `uv run freeproxy-down`, логи —
`uv run freeproxy-logs`.

`.env` — обычный файл: симлинк без `--force-env` отклоняется, с флагом → `.env.bak-*` (цель не меняется), новый `.env` — `0600`; занятое `.bak-*` → `-1`, `-2`, ... Ручной путь: `uv sync`, `uv run freeproxy`.

```bash
curl -s http://127.0.0.1:8080/readyz
curl -s -H "Authorization: Bearer $FP_KEY" http://127.0.0.1:8080/v1/models
uv run python scripts/check_upstreams.py
```

`check_upstreams.py`: `native giga` → `OK` при креденшелах и читаемом CA, иначе `FAIL`+detail. `freeproxy-doctor` проверяет ключ/пару и CA (не token store): включён без креденшелов — WARN, выключен — `not configured`. Chat (стриминг — `"stream": true` + `curl -N`):

```bash
curl -s http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $FP_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"giga/GigaChat-3-Ultra","messages":[{"role":"user","content":"Привет"}]}'
```

### Ответы `2xx` и ошибки стриминга

Валидный JSON/SSE — без изменений (кроме `function_call`, раздел 7), но `2xx` GigaChat не всегда успех.

- Без `stream`: `choices` как есть; inline-ошибка без `choices` → OpenAI-ошибка; `40003`/`401`/`403` → `upstream_auth_error`
  (`verification_reason=auth`, `verification_action=env_config`); `429` → `upstream_rate_limited`; остальное, пустое тело, `204`,
  не-JSON/HTML → `502 upstream_error` (HTML не выводится).
- `stream: true`: не `text/event-stream`/`204` → JSON-ошибка до потока; SSE без `data:` → кадр `error` (`code=upstream_error`) + `data: [DONE]`; upstream закрывается.

## 5. Модели

Статические из `config/providers.json`: `GigaChat-3-Ultra` (по умолчанию, `default_model`/`GIGA_MODEL`), `GigaChat-3-Pro`,
`GigaChat-3-Lightning` (быстрая/дешёвая), `GigaChat-2-Max` (прошлое поколение), `GigaChat-2-Pro`, `GigaChat-2`. Запросы — `giga/...`;
неизвестное имя — как есть. `GIGA_MODEL` меняет `default_model` только при наличии в `models`; иначе — warning со списком.

## 6. Потоки и лимиты

- `GIGACHAT_API_PERS`: **1 поток** (`max_concurrency: 1`); лишние ждут (`queue_timeout_seconds: 120`) → `429`. `GIGACHAT_API_B2B`/`GIGACHAT_API_CORP`: по умолчанию 10 потоков, `max_concurrency` поднимается вручную.
- `max_rpm: 30`, `max_requests_per_day: 400` — локальные предохранители; квоты — по тарифу. OAuth-токен/обновление — [адаптер](#gigachat-адаптер).

## 7. Tools

GigaChat **не** понимает `tools` (XML-текст, `finish_reason="stop"`); legacy `functions`/`function_call` работают. См. [адаптер](#gigachat-адаптер).

## GigaChat: адаптер

`src/freeproxy/native/giga.py`: адаптер валидирует `2xx` (non-SSE, HTML/пустое тело, inline-конверты ошибок) и маппит в ошибки; браузер не нужен (креды в окружении).

**OAuth.**

- `POST https://ngw.devices.sberbank.ru:9443/api/v2/oauth` (`GIGA_TOKEN_URL`), `RqUID` — новый UUID на запрос; `Authorization: Bearer <GIGA_AUTH_KEY>` или `Basic base64(<GIGA_CLIENT_ID>:<GIGA_CLIENT_SECRET>)`; тело `scope=<GIGA_SCOPE>` (значения — раздел 1).
- Токен ~30 минут (`expires_at` в мс epoch, fallback 1800 с); обновление за **60 с** и принудительно раз после `401` от chat с повтором; обновления сериализованы, параллельные запросы делят токен.

**Chat.**

- `POST https://api.giga.chat/v1/chat/completions` (`GIGA_BASE_URL` + `/chat/completions`); без tool-полей — байт-в-байт; `tools`/`tool_calls` → legacy `functions`; `reasoning_content` и usage не переписываются.
- `stream: true`: валидный SSE без изменений, кроме `function_call` → `tool_calls`; не-SSE `2xx`/`204` отклоняется до старта; SSE без
  `data:` завершается OpenAI-shaped error event и `[DONE]`, как и сетевая ошибка в середине. Discovery — тот же статический список;
  vision/файлы не конвертируются (тело как есть).

**Tools → legacy functions.**

- **Запрос:** непустой `tools` → `functions` (`name`, `description`, `parameters`), `tools` удаляется; невалидные (не объект, без `function.name`) отбрасываются; пусто → оба поля удаляются (пустой `functions` не принимается; `tools: []` тоже).
- `tool_choice` → `function_call`: `"auto"`/`"none"` как есть; `{"type":"function","function":{"name":X}}` → `{"name":X}`; `"required"` → `{"name":X}` при одной функции, иначе `"auto"`+warning.
- assistant `tool_calls` → `function_call`: `arguments` JSON-строка → объект; `tool_call_id` запоминается; `[]` удаляется (`content` остаётся, `function_call` не добавляется); `role:"tool"` → `"function"`, `name` по `tool_call_id` (иначе warning, без `name`), `tool_call_id` удаляется.
- `content` функции — валидный JSON (`422 INVALID_PARAMS: invalid function result`): не-JSON → JSON-строка, валидный JSON как есть, `null` → `""`, dict/list сериализуются, `content` остаётся; legacy `function` так же; прочие роли без изменений; без tools — байт-в-байт.
- **Ответ:** `message.function_call` → `message.tool_calls` (`id`, `type:"function"`, `name`, `arguments` JSON-строкой), `finish_reason:"tool_calls"`; `function_call`/`functions_state_id` удаляются; без `name` в JSON → `502 upstream_error` («GigaChat returned a function_call without a name»).
- SSE: `delta.function_call` → `delta.tool_calls` (`index: 0`), `finish_reason:"tool_calls"`; прочие чанки, `[DONE]`, рамки сохраняются; не-JSON `data:` — как есть; без `name` чанк legacy+warning (заголовки отправлены).
- Ограничения: один вызов на assistant (остальные отбрасываются, warning); `"required"` приближается; `function_call` — одним чанком (фрагментированные `tool_calls` не поддерживаются); `functions_state_id` клиенту не пробрасывается; непарсящийся `arguments` — строкой (warning).

**Ошибки.**

- `401`/`403` после обновления токена → `upstream_auth_error` с исходным статусом (`verification_reason=auth`, `verification_action=env_config`, без HITL; non-parkable).
- `429` OAuth/chat → `upstream_rate_limited` с `Retry-After`, без verification (см. [Потоки и лимиты](#6-потоки-и-лимиты)); `5xx`:
  OAuth → `upstream_unavailable`, chat → `upstream_error` (fallback/breaker, не `auth_required`); шлюз `5xx` →
  `502 upstream_error`; сеть/таймаут → `503 upstream_unavailable`.

## 8. Ошибки

Типовые ошибки: TLS (`CERTIFICATE_VERIFY_FAILED`, `unable to get local issuer certificate`, `self-signed certificate in certificate chain`)
— [CA](#2-ca-минцифры): `freeproxy-ca install`/`check --json`, `export GIGA_CA_BUNDLE="$PWD/secrets/certs/giga-ca-bundle.pem"`, перезапуск,
обновление `install --force`; `GIGA_CA_BUNDLE`/`503 provider_not_configured` (non-parkable: без 90 c и HITL-сессии, fallback или `503` с
`verification.id=null`) — [`.env`](#3-env); `.env`/CA-симлинк —
`--force-env`/`--force`; `401`/`429`/`5xx` — [адаптер](#gigachat-адаптер); `2xx` с inline-ошибкой/пустым/HTML телом —
[Ответы `2xx`](#ответы-2xx-и-ошибки-стриминга); `404 model_not_found` — `GET /v1/models` (`giga/...`) или `GIGA_MODEL`; `502 upstream_error`
про `function_call without a name` — повторить, проверить описание функции.

## 9. Безопасность

Ключи — в `.env` (`0600`, не коммитьте); CA — в `secrets/certs/`. Шлюз — loopback + `FP_API_KEYS`; логи чистят секреты, `GIGA_*` нет в `/admin/*`; `GIGA_VERIFY_SSL=false` — только локально.

## 10. Отзыв доступа и очистка

1. **Отзовите/перегенерируйте ключ** в Sber Studio.
2. **Креденшелы** — `uv run freeproxy-auth clear --provider giga` — удаляет `GIGA_AUTH_KEY`, `GIGA_CLIENT_ID`, `GIGA_CLIENT_SECRET`, `GIGA_CA_BUNDLE`; бэкап `.env.bak-<время>` (`0600`); флаги `--yes`, `--dry-run`, `--env-file path/to/.env`.
3. **CA bundle**:

   ```bash
   uv run freeproxy-ca remove --dry-run
   uv run freeproxy-ca remove --yes
   uv run freeproxy-ca remove --all --yes
   ```

Без `--yes` — `y/N`; `EOF`/иной ответ — отмена. `--all` — только `russian_trusted_root_ca.pem`, `russian_trusted_sub_ca.pem`, bundle (не
каталог/чужие файлы); отсутствующие — `not found` (код `0`). `.env`/token store/auth-файлы не трогаются.
`freeproxy-auth clear --provider giga --include-ca` — то же для `GIGA_CA_BUNDLE`; лучше `freeproxy-ca remove`.
4. **Проверка** — `uv run freeproxy-auth status`, `uv run freeproxy-doctor`, `curl -s http://127.0.0.1:8080/health`: `status` не показывает GigaChat; health после удаления ключа → `503 provider_not_configured`.
5. **Остальные** — `uv run freeproxy-auth clear --provider glm|qwen|deepseek|arena|yandex`; `--provider all` удаляет токены/cookies,
   профили, экспорты пятерых store и `GIGA_*` из `.env` (детали, token-only Yandex, `YANDEX_*` — [auth.md](auth.md)). GigaChat не в store:
   `all` удаляет его только из `.env`.
