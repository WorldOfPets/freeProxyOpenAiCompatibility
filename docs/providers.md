# Провайдеры

Все провайдеры: **внутри `uv run freeproxy`**; bridge'и, Node.js, Go не нужны.

|Провайдер|Транспорт|Что требуется|
|---|---|---|
|GLM / Z.AI|HTTP + подпись, fail-closed (captcha)|логин не делает chat-capable; запросы → `captcha_failed`; нужен DeepSeek/Qwen|
|Qwen Chat|Playwright-сеанс|Chrome/Chromium + `freeproxy-auth login qwen`|
|DeepSeek Web|HTTP + PoW (`wasmtime`)|`freeproxy-auth login deepseek`|
|GigaChat (Sber)|HTTP + OAuth, OpenAI-совместимый|`GIGA_AUTH_KEY` или `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET`, `GIGA_CA_BUNDLE`|
|YandexGPT (Yandex AI Studio)|HTTP, OpenAI-совместимый|`YANDEX_API_KEY`, `YANDEX_FOLDER_ID`; выкл. по умолчанию|
|Arena.ai (эксперим.)|Playwright + cookies|`freeproxy-auth login arena`; выкл., локальный opt-in, нарушает ToS|
|Pollinations Classic|HTTP, OpenAI-совместимый|**opt-in** `FP_DEMO_PROVIDER=true`, без ключа; 60/мин, 1000/день|

## Быстрый старт

```bash
uv sync
uv run playwright install chromium   # если нет Google Chrome; нужен и для --browser playwright
uv run freeproxy-auth login deepseek
uv run python scripts/check_upstreams.py
uv run freeproxy
```

`freeproxy-auth login all` авторизует DeepSeek, Qwen и GLM; для первого запуска достаточно одного `login deepseek` (или `login qwen`).
Arena и YandexGPT подключаются только явными `login arena` и `login yandex`. `freeproxy-auth`: Chrome (по умолчанию), вход + **Enter**,
токены/cookies → `secrets/tokens.json` ([auth.md](auth.md)). `--browser playwright` или `FP_AUTH_BROWSER_CHANNEL=playwright` (env-алиас
`bundled`) запускает bundled Chromium через Playwright, пропуская системный Google Chrome (нужен `uv run playwright install chromium`);
`--browser chromium` лишь предпочитает системный Chromium. Automation-браузер Playwright может не пройти Qwen Access Verification/капчу.
`FP_AUTH_BROWSER_CHANNEL` валидируется runtime (`chrome`/`chromium`/`playwright`/`bundled`, иначе ошибка значения; doctor предупреждает о
неизвестном канале); отсутствующий/неисполняемый `FP_AUTH_CHROME_PATH` (включая каталог) игнорируется с откатом на автоопределение/Chromium
(doctor: WARN `ignored, runtime falls back to auto-detected browsers`).

Выбор: **DeepSeek/Qwen** — веб-чаты без API-ключей (Qwen — Chrome/Chromium); **GigaChat/YandexGPT** — API с ключами
(YandexGPT — авто при полных кредах, GigaChat — российский CA bundle); **GLM** — fail-closed
(`captcha_failed`/`captcha_required`); **Pollinations** — демо без ключа, opt-in, без приватных данных; **Arena.ai** —
opt-in, ToS-риск.

## Egress-прокси (opt-in)

По умолчанию напрямую, `HTTP_PROXY`/`HTTPS_PROXY` игнорируются. `"egress_proxy": true` — HTTP-трафик через пул
`FP_PROXY_*`; direct-fallback без здоровых прокси нет; SOCKS5 (`socks5`/`socks5h`) — только HTTP, browser egress
Playwright — HTTP(S) endpoint.

- GLM/DeepSeek/GigaChat — chat; Arena — catalog HTTP в `all`. Qwen/Arena chat — только `"egress_browser": true`
  (нужен `egress_proxy`, разрешён только с ним; socks-only пул без HTTP(S) в регионе — ошибка старта); без флага —
  `--no-proxy-server`.
- Login/verification CLI, captcha, OAuth GigaChat, установка CA — без пула (`--no-proxy-server`;
  `freeproxy-auth login <provider> --cdp-url` — внешний Chrome); `"egress_allow_hosts": ["chat.example.com"]` —
  default deny HTTP; чужой хост → `403 egress_destination_denied`; `null`/нет — всё; `[]` — ошибка; несовместим с
  `egress_browser: true`, запрещён `native: qwen`; `native: arena` — catalog HTTP в `all`.
- `"egress_region": "eu"` + `FP_PROXY_REGIONS` (JSON `safe_url -> region`, не GeoIP): только прокси региона, иначе
  fail closed без кросс-регионального fallback; Qwen — `egress_browser: true` (иначе шлюз не стартует); Arena без
  browser egress — catalog HTTP в `all` (chat всегда direct, doctor предупреждает).

Настройка/режимы: [egress-proxy.md](egress-proxy.md#регионы).

## Модели и алиасы

```bash
uv run freeproxy-models
uv run freeproxy-models --json
uv run freeproxy-models --no-network
uv run freeproxy-models --provider glm
uv run freeproxy-models --aliases
```

Ключи не печатаются. Для не-loopback `http://` с ключом нужен
`--allow-insecure-http` ([troubleshooting.md](troubleshooting.md#http-и-ключи-в-диагностике)). Exit code: `0` — успех, `1` — ошибка настроек/`config/providers.json`, `2` — неверные
аргументы. `--json`: `aliases`, `providers` (`id`, `prefix`, `enabled`, `models`, `default_model`), `advertised`,
`source` (`gateway`/`local`), `default_alias`; `--aliases` в `--json` игнорируется; `--provider` не фильтрует общие
alias'ы. Ошибка с `--json`: `{"ok": false, "error": ...}`.

Модели обновляются в фоне (`/models`), TTL `FP_MODEL_DISCOVERY_TTL_SECONDS`; после discovery `/v1/models` — только
upstream-модели, иначе статический список (Qwen — до первого чата). [README](../README.md#модели-и-алиасы).

## GLM

`src/freeproxy/native/glm.py`: прямой `chat.z.ai`, в шлюзе fail-closed из-за captcha; рабочие — DeepSeek, Qwen, др.

- `ZAI_TOKEN` из `secrets/tokens.json`, `user_id` из JWT; HMAC-SHA256 с salt key;
  `POST https://chat.z.ai/api/v2/chat/completions`; edit-based SSE (`content`, `delta_content`, `edit_content`,
  `<details>` → reasoning).
- Без `chat_reuse` одноразовый chat удаляется после ответа; активный sticky-turn после commit оставляет.
- HITL не выдаёт `captcha_verify_param`; авторешение captcha — нет. Native с токеном: `503`
  `error.code=captcha_failed` (`verification_reason=captcha`, `verification_action=none`), шлюз: `503 captcha_required`
  (`error.verification.action=none`); следующий target: fallback.
- Без токена native: `provider_not_configured` (`auth`/`none`, non-parkable: запрос не ждёт 90 секунд и не создаёт HITL-сессию; следующий
  target → fallback, иначе `503` без `verification.id`); `mode=off` в шлюзе — `provider_unavailable`/fallback.
  WAF (`verification_reason=waf`) — non-parkable (`none`); такой сигнал + следующий target → alias fallback
  (ошибка GLM может не дойти до клиента).
- GLM в реестре, `/readyz` — неготов; `GlmHttpTransport` — HTTP/signature/SSE-путь для embedders/тестов:
  `captcha_param` — только программно, шлюз не задаёт; `/health` `healthy=true` = токен + chat-capable transport, без
  гарантии запроса.

Модели: `glm-5.3-flash`, `glm-5.3`, `glm-5.2`, `GLM-5.1`, `GLM-5-Turbo`, `GLM-5v-Turbo`, `glm-4.7`; неизвестное
имя — upstream как есть.

## Qwen

`src/freeproxy/native/qwen.py`: один Playwright-page на процесс, `chat.qwen.ai` из страницы — WAF (Baxia) не
пропускает HTTP/Node-streaming. Нужны Chrome/Chromium, `freeproxy-auth login qwen`.

- Страница: cookies + `localStorage.token` из auth-store; `POST /api/v2/chats/new`, `POST /api/v2/chat/completions?chat_id=...`
  — `page.evaluate` с `baxia_headers`; SSE в странице → Python; `max_concurrency: 1`.
- Токен короткоживущий, читается до запроса; `401` → `uv run freeproxy-auth login qwen`. Access Verification:
  `FP_QWEN_HEADLESS=false`, вручную/профиль после `freeproxy-auth`. WAF-challenge (`_____tmd_____`, `punish`,
  Cloudflare-подобные) → `upstream_waf_blocked`, HITL-сессия возможна (`reason=waf`, `action=browser_captcha`);
  `uv run freeproxy-verify --provider qwen`.
- Профиль `secrets/browser/qwen` общий с gateway: если он уже запущен и использовал Qwen-браузер (или открыто другое окно Chrome с этим
  профилем), `login qwen` выдаёт понятную ошибку с PID вместо сырого `ProcessSingleton`/`SingletonLock: File exists`. CLI различает
  gateway/Playwright и окно Chrome/Chromium; остановите шлюз (`uv run freeproxy-down`), повторите вход и запустите `uv run freeproxy-up`
  (окно Chrome/Chromium закройте). Для HITL — `freeproxy-verify --provider qwen` (сам освобождает и возвращает профиль). Устаревший,
  zombie, огромный или переиспользованный чужой PID lock CLI очищает сам с перепроверкой PID перед удалением; битый/нечитаемый lock
  не блокирует вход и не удаляется ([auth.md#занятый-профиль-qwen](auth.md#занятый-профиль-qwen)).
- Если браузер не запускается (нет Chrome/Chromium/Playwright или сломан профиль), native отвечает `503 browser_unavailable` с подсказкой
  `uv run playwright install chromium` (или установите Google Chrome/задайте `FP_AUTH_CHROME_PATH`); это не verification-сигнал, HITL-сессии
  нет. Неверный `FP_AUTH_BROWSER_CHANNEL` — ошибка значения, не `browser_unavailable`; отсутствующий/неисполняемый `FP_AUTH_CHROME_PATH`
  игнорируется с откатом на автоопределение. `provider_not_configured` (нет токена) тоже non-parkable: без 90-секундного ожидания,
  fallback или `503`.
- Вход через bundled Chromium: `uv run freeproxy-auth --browser playwright login qwen` или `FP_AUTH_BROWSER_CHANNEL=playwright` (env-алиас
  `bundled`; нужен `uv run playwright install chromium`, системный Chrome пропускается). Для Access Verification/капчи обычный Chrome
  (режим по умолчанию) обычно надёжнее; `--browser chromium` лишь предпочитает системный Chromium.

Модели: до браузера `/v1/models` — `qwen3.8-max`, `qwen3.7-max`, `qwen3.7-plus`; после первого чата
`GET /api/v2/models`, кэш `FP_MODEL_DISCOVERY_TTL_SECONDS` (300); сбой обновления — прежний список, повтор ~30 с;
листинг браузер не запускает. После discovery — модели аккаунта, статический список — fallback. Неизвестная
модель — upstream как есть, проверка после старта браузера; нет в аккаунте — `404 model_not_found` с именем (без
`DEFAULT_MODEL`); discovery недоступен — upstream. Холодный старт: account-only сохраняется, алиасы как обычно,
пустое имя — `DEFAULT_MODEL`.

- Без `chat_reuse` удаление при штатном завершении/ошибке/таймауте/обрыве клиента; sticky-turn коммитит ход, новый
  чат без commit удаляется, переиспользованный не удаляется ([providers/sticky-chat.md](providers/sticky-chat.md)).
  Bounded: create-chat fail — нечего удалять; потерянный ответ create-chat (first-response timeout) — `chat_id`
  неизвестен; DELETE non-2xx/сеть — чат может остаться; оба best-effort (лог; исходная ошибка сохраняется).
- `status=finished` (`thinking_summary` и др., phase-scoped) не завершает стрим — провайдер ждёт answer. Inline-ошибки
  200-кадра (`Unauthorized`, `Not_Found`, WAF, rate limit) → `401`/`404`/`503`/`429`; пустой SSE без
  content/reasoning/finish — `502 Qwen empty upstream response`; молчание после summary-finish — idle timeout (до
  `timeout_seconds`).

## DeepSeek Web

`src/freeproxy/native/deepseek.py` + `pow.py`: PoW `DeepSeekHashV1` (официальный WASM, `wasmtime`);
`POST /api/v0/chat_session/create`, `POST /api/v0/chat/completion`; разбор `THINK`/`REASONING`, `RESPONSE`/`SEARCH`,
patch-операций; tool-call prompt shim и DSML с полноширинными вертикальными чертами: `invoke`/`parameter` → OpenAI
`tool_calls`, несколько `invoke`, сломанная разметка — `malformed_tool_call`.

Модели: `deepseek-chat`, `deepseek-default`, `deepseek-v4-flash`, `deepseek-v4.1-flash`, `deepseek-reasoner`,
`deepseek-r1`, `deepseek-chat-search` и search/expert-варианты.

## GigaChat (Sber)

Нативный (`native/giga.py`), официальный OpenAI-совместимый API: OAuth по `GIGA_*`, российский CA bundle, `tools` →
legacy `functions`. Доступ/CA: [gigachat.md](gigachat.md); OAuth, tools, потоки, лимиты, TLS, env:
[gigachat.md#gigachat-адаптер](gigachat.md#gigachat-адаптер).

## YandexGPT (Yandex AI Studio)

HTTP-провайдер `yandex` без native-адаптера/браузера, OpenAI-совместимый: `auth_mode: "api-key"` →
`Authorization: Api-Key`, folder ID в `gpt://<folder_id>/<model>` (`model_template`), `max_completion_tokens`,
`supports_vision: false`, `discover_models: false`. Ключ и folder ID — только явный `freeproxy-auth login yandex` (Yandex не входит в
`login all`);
выключен по умолчанию; `auto_enable` включает при кредах в token store или `YANDEX_*`; env/config важнее token
store. Гайд: [providers/yandexgpt.md](providers/yandexgpt.md); исследование:
[research.md](research.md#yandexgpt-yandex-ai-studio).

## Pollinations Classic (демо-провайдер)

**Без авторизации**, для проверки установки: 60/мин, 1000/сутки, 1 одновременный запрос; реестр
`"enabled": false`; модель `pollinations/openai-fast`.

> [!WARNING]
> Best-effort без SLA: промпты третьей стороне, логируются/кэшируются. **Не передавайте секреты, пароли,
> ключи, персональные данные**. ToS/privacy: https://pollinations.ai/terms, https://pollinations.ai/privacy.

Opt-in в `.env`:

```dotenv
FP_DEMO_PROVIDER=true
```

Демо-лаунчеры (`Запустить_демо.cmd`/`./start-demo.sh`): `FP_ANONYMOUS_DAILY_REQUESTS=5`, чистят `FP_API_KEYS`/CORS,
`FP_DEMO_ONLY=1` (GLM/Qwen/DeepSeek/GigaChat off), требуют `FP_DEMO_PROVIDER` из `1`/`true`/`yes`/`on`/`t`/`y`, не
меняют `FP_PORT`/`FP_PROVIDERS_FILE`; квота `1000`, `FP_DEMO_ONLY=1` — только демо.

Перезапуск:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <клиентский ключ>" \
  -H "Content-Type: application/json" \
  -d '{"model":"pollinations/openai-fast","messages":[{"role":"user","content":"ping"}]}'
```

Заголовок — **клиентский ключ шлюза** (`FP_API_KEYS`), upstream не пересылается; upstream-секретов нет (`api_key`
пуст, `auth_mode: none`, `auth_required: false`). Upstream: `POST https://text.pollinations.ai/openai`, каталог
`GET https://text.pollinations.ai/models`; модель по умолчанию `openai-fast`. `tools`/принудительный `max_tokens`
отключены; `pollinations/openai-fast` — напрямую, **не входит** в alias `auto`; шлюз режет системные
промпты/историю и убирает `tools` (лимит публичного API 16 000 символов, иначе `413`). Ошибки: `402`/`429` — с
`Retry-After` и OpenAI-совместимым телом; `401` не утекает заголовками клиента → недоступность с fallback.
`freeproxy-doctor` предупреждает о демо, `/admin/status` — `"demo": true`. Новые провайдеры (YandexGPT, Cloudflare
Workers AI, OpenRouter, Hugging Face, DuckDuckGo, Pollinations, Arena): [research.md](research.md).

## Исследованные кандидаты

### Arena.ai — экспериментальный провайдер

Arena.ai — платформа сравнения, не официальный inference-провайдер; upstream issue #14 — `not planned` (ToS
запрещают автоматизацию). В форке `native: "arena"` экспериментальный, в
`config/providers.json`/`config/providers.docker.json` **выключен** (`"enabled": false`). Локальный opt-in — gitignored
`config/providers.local.json` (`FP_PROVIDERS_FILE`):
[providers/arena-experimental.md](providers/arena-experimental.md#локальный-opt-in). Непустой `tools` исключает Arena
из target'ов; `tools: []` и `tool_choice` без `tools` — нет. `/health`/`/readyz` — только cookies, не валидность.

- [providers/arena-experimental.md](providers/arena-experimental.md) — запуск, ограничения, ToS;
  [research.md](research.md#оценка-риска-для-аккаунтов) — риск аккаунтов и обоснование.

## Конфигурация

```json
{
"id":"glm","base_url":"http://glm.native","api_key":"",
"auth_mode":"none","auth_required":false,"native":"glm",
"prefix":"glm","models":["glm-5.3-flash"],"default_model":"glm-5.3-flash",
"models_path":"/v1/models","chat_path":"/v1/chat/completions",
"max_rpm":6,"max_requests_per_day":300,"max_concurrency":1,"timeout_seconds":600
}
```

- `native`: `glm`, `qwen`, `deepseek`, `giga`, `arena`.
- `base_url`: синтетический хост `StreamingASGITransport` (`http://glm.native`), без сети;
  `models_path`/`chat_path` — `/v1/models`, `/v1/chat/completions`.
- `allow_insecure_http`: opt-in (`false`) для `http://` в `base_url`/`health_url` включённого
  провайдера с `auth_mode != "none"` и непустым `api_key`; `https://`, выключенный/`auth_mode: "none"` и
  пустой/placeholder-ключ — без него (синтетические `http://*.native` допустимы без opt-in только при пустом/placeholder `api_key`).
- `timeout_seconds`: read-таймаут; нативные — внутренний клиент; `FP_REQUEST_CONNECT_TIMEOUT_SECONDS` — сетевые
  клиенты; `StreamingASGITransport` in-process — без connect-фазы; `max_concurrency`: Qwen/Arena — `1`, GLM — direct
  HTTP, fail-closed.
- `health_url` native не нужен: token store (для `giga` — `GIGA_*`); `demo`: `true` только у Pollinations, не
  нативные, только opt-in; `verification`: `true` — HITL при captcha/WAF/auth-ошибке; on:
  `glm`/`qwen`/`deepseek`/`arena`, `false`: `giga`/`yandex`/`pollinations`; GigaChat и `false` → `env_config`-ошибка
  ([verification.md](verification.md)).
- `auth_mode`: `bearer`, `x-api-key`, `api-key` (Yandex: `Api-Key <key>`), `none`.
- `auto_enable`: `true` только у Yandex; включает при API-ключе + folder ID в token store/env/config;
  неполные credentials → disabled; явный `"enabled": false` важнее `"enabled": true` без credentials (не активирует).
- `folder_id`: ID каталога/проекта для `model_template`; скрыт в статусе/логах/ответах; нужен с `{folder}`.
- `model_template`: шаблон upstream-модели (`"{model}"` по умолчанию); только `{model}` (раз) и `{folder}`, без
  `str.format`, пробелов/control-символов; с `{folder}` — `discover_models: false`,
  `rewrite_response_model: true`, иначе ошибка загрузки.
- `max_tokens_field`: `max_tokens` (по умолчанию) или `max_completion_tokens` (переносит клиентский `max_tokens`);
  `discover_models`: `true` по умолчанию, `false` — без фонового `GET /models`, статический список;
  `supports_vision`: `true` по умолчанию, `false` — вне image-запросов.
- `rewrite_response_model`: `true` — публичный ID вместо upstream model URI в JSON, SSE, error body (Yandex — без
  утечки folder ID).

Нативный провайдер — FastAPI через `StreamingASGITransport` (`src/freeproxy/native/transport.py`): порт закрыт,
`ProviderRuntime` (RPM, квота, concurrency, breaker, fallback до `http.response.start`); стрим без полной
буферизации; read-таймаут `timeout_seconds`; `FP_REQUEST_CONNECT_TIMEOUT_SECONDS` — сетевые клиенты; отключение
клиента отменяет задачу, освобождая слоты; `FP_MAX_UPSTREAM_BYTES` — при чтении (`stream_too_large` → `error`);
`Authorization`/`X-API-Key` **никогда** не пересылаются; адаптеры — токены из `secrets/tokens.json`, GigaChat —
OAuth из `GIGA_*`.

## Sticky chat

`"chat_reuse": true` у native `deepseek`/`qwen`/`glm` закрепляет upstream-чат за `(provider, conversation_key)`; в поставляемых
`config/providers*.json` включено у `deepseek` (у `qwen`/`glm` и в опции по умолчанию — `false`). `X-FreeProxy-Stateless: 1|true`
принудительно отключает sticky на запрос. Контракт, echo, lease/`chat_busy`, хранилище, probe, изоляция:
[providers/sticky-chat.md](providers/sticky-chat.md).

## Добавить свой OpenAI-совместимый провайдер

Обычный HTTP-провайдер без `native`:

```json
{
"id":"local","name":"My local model","base_url":"http://127.0.0.1:9000/v1",
"allow_insecure_http":true,
"api_key":"${LOCAL_UPSTREAM_KEY:-}","auth_mode":"bearer","prefix":"local",
"models":["my-coder"],"default_model":"my-coder",
"health_url":"http://127.0.0.1:9000/health","timeout_seconds":300
}
```

`auth_mode`: `bearer`, `x-api-key`, `api-key` или `none`. Секреты — через `${ENV_VAR}` / `${ENV_VAR:-default}`, не в
JSON. `"allow_insecure_http": true` нужен только для `http://` включённого провайдера с `auth_mode != "none"` и
непустым `api_key`; секреты в `extra_headers` не детектируются — для них только `https://`.

## Проверка

```bash
uv run freeproxy-auth status
uv run python scripts/check_upstreams.py
curl http://127.0.0.1:8080/health
curl -H "Authorization: Bearer <ключ>" http://127.0.0.1:8080/v1/models
```

`check_upstreams.py`: веб-провайдеры — token store; Arena — cookies `arena-auth-prod-v1`/чанки
`arena-auth-prod-v1.0`, `.1`, ...; GigaChat — `GIGA_*`; Yandex — `GET /models` с `Api-Key` и project-заголовками;
остальные — health URL; ключи/токены не печатаются.
