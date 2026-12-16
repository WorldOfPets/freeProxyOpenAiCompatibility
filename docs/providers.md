# Провайдеры

Все провайдеры работают **внутри `uv run freeproxy`**; отдельные bridge'и, Node.js и Go в runtime не нужны.

| Провайдер | Транспорт | Что требуется |
|---|---|---|
| GLM / Z.AI | прямой HTTP + подпись; captcha не решается (fail-closed) | `freeproxy-auth login glm`, но запросы отвечают `captcha_failed`; нужен DeepSeek/Qwen |
| Qwen Chat | встроенный Playwright-сеанс | Chrome/Chromium и `freeproxy-auth login qwen` |
| DeepSeek Web | прямой HTTP + PoW (`wasmtime`) | `freeproxy-auth login deepseek` |
| GigaChat (Sber) | прямой HTTP + OAuth, OpenAI-совместимый | `GIGA_AUTH_KEY` или `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET`, `GIGA_CA_BUNDLE` |
| YandexGPT (Yandex AI Studio) | прямой HTTP, OpenAI-совместимый | `YANDEX_API_KEY`, `YANDEX_FOLDER_ID`; выключен по умолчанию |
| Arena.ai (эксперим.) | браузер Playwright + cookies | `freeproxy-auth login arena`; выключен по умолчанию, локальный opt-in, нарушает ToS |
| Pollinations Classic | обычный HTTP, OpenAI-совместимый | **opt-in**: `FP_DEMO_PROVIDER=true`, без ключа; локальный лимит 60/мин, 1000/день |

## Быстрый старт

```bash
uv sync
uv run playwright install chromium   # если нет Google Chrome
uv run freeproxy-auth login all
uv run python scripts/check_upstreams.py
uv run freeproxy
```

`freeproxy-auth` открывает Chrome, ждёт вход и **Enter**, сохраняет токены/cookies в `secrets/tokens.json` ([auth.md](auth.md)).

Выбор: **DeepSeek / Qwen** — веб-чаты без API-ключей (Qwen требует Chrome/Chromium); **GigaChat / YandexGPT** —
официальные API с ключами (YandexGPT включается сам при полных кредах, GigaChat нужен российский CA bundle); **GLM** —
fail-closed из-за captcha (`captcha_failed`/`captcha_required`); **Pollinations** — демо без ключа, только opt-in и без
приватных данных; **Arena.ai** — экспериментальный opt-in с ToS-риском.

## Egress-прокси (opt-in)

По умолчанию провайдеры идут напрямую, `HTTP_PROXY`/`HTTPS_PROXY` игнорируются. `"egress_proxy": true` отправляет
HTTP-трафик провайдера через пул `FP_PROXY_*`; без здоровых прокси direct-fallback нет. SOCKS5 (`socks5`/`socks5h`) —
только для HTTP-транспортов, browser egress Playwright требует HTTP(S) endpoint.

- GLM/DeepSeek/GigaChat проксируют chat; Arena — ещё catalog HTTP в `all`. Qwen/Arena chat — только при `"egress_browser": true` (требует `egress_proxy`, разрешён только им; socks-only пул без HTTP(S) в регионе — ошибка старта); без флага браузер ходит с `--no-proxy-server`.
- Login/verification CLI, captcha, OAuth GigaChat и установка CA пул не используют (`--no-proxy-server`; `freeproxy-auth login <provider> --cdp-url` — внешний Chrome).
- `"egress_allow_hosts": ["chat.example.com"]` — default deny для HTTP-трафика; хост вне списка → `403 egress_destination_denied`; `null`/нет поля — разрешить всё, `[]` — ошибка. Несовместим с `egress_browser: true`; для `native: qwen` запрещён; для `native: arena` — только catalog HTTP в `all`.
- `"egress_region": "eu"` + `FP_PROXY_REGIONS` (JSON `safe_url -> region`, не GeoIP): только прокси региона, иначе fail
  closed без кросс-регионального fallback. Для Qwen требует `egress_browser: true` (иначе шлюз не стартует); для Arena
  без browser egress действует только на catalog HTTP в `all` (browser chat всегда direct, doctor предупреждает).

Настройка, режимы и ограничения: [egress-proxy.md](egress-proxy.md#регионы).

## Модели и алиасы

```bash
uv run freeproxy-models              # локальный конфиг + /v1/models шлюза
uv run freeproxy-models --json       # для скриптов
uv run freeproxy-models --no-network # без HTTP
uv run freeproxy-models --provider glm
uv run freeproxy-models --aliases
```

Команда не печатает значения ключей. Exit code: `0` — успех, `1` — ошибка настроек/`config/providers.json`, `2` —
неверные аргументы. `--json` отдаёт `aliases`, `providers` (`id`, `prefix`, `enabled`, `models`, `default_model`),
`advertised`, `source` (`gateway`/`local`) и `default_alias`; `--aliases` в `--json` игнорируется, `--provider` не
фильтрует общие alias'ы. При ошибке с `--json`: `{"ok": false, "error": ...}`.

Модели обновляются из upstream в фоне (`/models`), TTL — `FP_MODEL_DISCOVERY_TTL_SECONDS`; после успешного discovery `/v1/models` показывает только модели upstream'а, иначе — статический список (Qwen — до первого чата). Подробнее: [README](../README.md#модели-и-алиасы).

## GLM

Нативный провайдер `src/freeproxy/native/glm.py` ходит в `chat.z.ai` напрямую, но в шлюзе остаётся fail-closed из-за captcha; для реальной работы выбирайте DeepSeek, Qwen или другого провайдера.

- Читает `ZAI_TOKEN` из `secrets/tokens.json` и `user_id` из JWT; подписывает запрос HMAC-SHA256 с salt key; `POST https://chat.z.ai/api/v2/chat/completions`; разбирает edit-based SSE (`content`, `delta_content`, `edit_content`, `<details>` → reasoning).
- Без `chat_reuse` удаляет одноразовый chat после ответа; при активном sticky-turn успешный commit оставляет его ([sticky-chat.md](providers/sticky-chat.md)).
- HITL не выдаёт `captcha_verify_param`; автоматическое решение captcha не поддерживается. С токеном native — `503`
  `error.code=captcha_failed` (`verification_reason=captcha`, `verification_action=none`), через шлюз —
  `503 captcha_required` (`error.verification.action=none`); следующий target алиаса получает fallback.
- Без токена native — `provider_not_configured` (`auth`/`none`), при `mode=off` шлюз — обычный `provider_unavailable`/fallback; WAF (`verification_reason=waf`) тоже non-parkable (`none`); non-parkable сигнал с следующим target уходит в alias fallback, ошибка GLM может не дойти до клиента.
- GLM остаётся в реестре, `/readyz` показывает его неготовым. `GlmHttpTransport` сохраняет HTTP/signature/SSE-путь для
  embedders и тестов: явный `captcha_param` передаётся только программно, шлюз его не задаёт; `/health` `healthy=true`
  означает только наличие токена и chat-capable transport, не гарантию успешного запроса.

Модели: `glm-5.3-flash`, `glm-5.3`, `glm-5.2`, `GLM-5.1`, `GLM-5-Turbo`, `GLM-5v-Turbo`, `glm-4.7`; неизвестное имя передаётся upstream как есть.

## Qwen

Нативный провайдер `src/freeproxy/native/qwen.py` держит один Playwright-page на процесс и ходит в `chat.qwen.ai` из реальной страницы: WAF (Baxia) не пропускает обычный HTTP и Node-streaming. Нужны Chrome/Chromium и `freeproxy-auth login qwen`.

- Страница загружается с cookies и `localStorage.token` из auth-store; `POST /api/v2/chats/new` и `POST /api/v2/chat/completions?chat_id=...` идут через `page.evaluate` с `baxia_headers`; SSE читается внутри страницы и стримится в Python; запросы сериализуются (`max_concurrency: 1`).
- Токен короткоживущий и читается перед запросом; истёкшая сессия — `401`, повторите `uv run freeproxy-auth login qwen`.
  Access Verification: запустите с `FP_QWEN_HEADLESS=false` и пройдите проверку вручную
  (или используйте профиль после `freeproxy-auth`). WAF-challenge
  (`_____tmd_____`, `punish`, Cloudflare-подобные ответы) даёт `upstream_waf_blocked` и может создать HITL-сессию
  (`reason=waf`, `action=browser_captcha`); пройти: `uv run freeproxy-verify --provider qwen`.
- Модели: до запуска браузерной страницы `/v1/models` отдаёт статический список `qwen3.8-max`, `qwen3.7-max`,
  `qwen3.7-plus`; после первого чата — `GET /api/v2/models`, кэш `FP_MODEL_DISCOVERY_TTL_SECONDS` (по умолчанию 300),
  неудачное обновление сохраняет предыдущий список и повторяется через ~30 с; листинг браузер не запускает. После
  discovery показываются только модели аккаунта, статический список остаётся fallback'ом. Неизвестная модель уходит
  upstream как есть и проверяется после старта браузера; нет в списке аккаунта — `404 model_not_found` с именем модели
  (без подмены на `DEFAULT_MODEL`); при недоступном discovery запрос всё равно уходит upstream. На холодном старте
  account-only модель сохраняется, алиасы разрешаются как обычно, пустое/отсутствующее имя даёт `DEFAULT_MODEL`.
- Без `chat_reuse` чат удаляется при штатном завершении, ошибке, таймауте и обрыве клиента; при активном sticky-turn
  успешный ход коммитится, новый чат без commit удаляется, переиспользованный чат транспорт не удаляет
  ([sticky-chat.md](providers/sticky-chat.md)). Удаление bounded: create-chat не удался — удалять нечего; ответ
  create-chat потерян по first-response таймауту — `chat_id` неизвестен; DELETE non-2xx/сеть — чат может остаться; оба
  проблемных случая best-effort (логируются, исходную ошибку не подменяют).
- Phase-scoped `status=finished` (`thinking_summary` и др.) не завершает весь стрим — провайдер ждёт answer.
  Inline-ошибки в 200-кадре (`Unauthorized`, `Not_Found`, WAF, rate limit) маппятся в `401`/`404`/`503`/`429`; пустой
  SSE без content/reasoning/finish — `502 Qwen empty upstream response`. Если upstream молчит после summary-finish,
  действует обычный idle timeout (до `timeout_seconds` провайдера).

## DeepSeek Web

`src/freeproxy/native/deepseek.py` + `pow.py`:

- PoW `DeepSeekHashV1` через официальный WASM и `wasmtime`;
- `POST /api/v0/chat_session/create`, `POST /api/v0/chat_completion`;
- разбор `THINK`/`REASONING`, `RESPONSE`/`SEARCH`, patch-операций;
- tool-call prompt shim и разбор DSML с полноширинными вертикальными чертами: `invoke`/`parameter` → OpenAI `tool_calls`, несколько `invoke` поддерживаются, сломанная разметка — `malformed_tool_call`.

Модели: `deepseek-chat`, `deepseek-default`, `deepseek-v4-flash`, `deepseek-v4.1-flash`, `deepseek-reasoner`, `deepseek-r1`, `deepseek-chat-search` и search/expert-варианты.

## GigaChat (Sber)

Нативный провайдер (`native/giga.py`) с официальным OpenAI-совместимым API: OAuth по `GIGA_*`, российский CA bundle, `tools` → legacy `functions`. Доступ и CA: [gigachat.md](gigachat.md). OAuth, tools, потоки, лимиты, TLS и env: [gigachat.md#gigachat-адаптер](gigachat.md#gigachat-адаптер).

## YandexGPT (Yandex AI Studio)

Официальный OpenAI-совместимый HTTP-провайдер `yandex` без native-адаптера и браузера: `auth_mode: "api-key"` →
`Authorization: Api-Key`, folder ID в `gpt://<folder_id>/<model>` (`model_template`), `max_completion_tokens`,
`supports_vision: false`, `discover_models: false`. Ключ и folder ID — через `freeproxy-auth login yandex`
(или `login all`). Выключен по умолчанию; `auto_enable` включает при наличии кредов в token store или `YANDEX_*`;
env/config важнее token store. Гайд: [providers/yandexgpt.md](providers/yandexgpt.md). Исследование:
[research.md](research.md#yandexgpt-yandex-ai-studio).

## Pollinations Classic (демо-провайдер)

Опциональный провайдер **без авторизации** для проверки установки: 60 запросов/мин, 1000/сутки, 1 одновременный запрос. В реестре `"enabled": false`; модель `pollinations/openai-fast`.

> [!WARNING]
> Публичный best-effort сервис без SLA: промпты уходят третьей стороне и могут логироваться/кэшироваться. **Не передавайте секреты, пароли, ключи и персональные данные**; не используйте как основной провайдер. ToS/privacy: https://pollinations.ai/terms и https://pollinations.ai/privacy.

Включение — явный opt-in в `.env`:

```dotenv
FP_DEMO_PROVIDER=true
```

Демо-лаунчеры (`Запустить_демо.cmd`/`./start-demo.sh`) для своего процесса: ставят `FP_ANONYMOUS_DAILY_REQUESTS=5`,
очищают `FP_API_KEYS` и CORS, включают `FP_DEMO_ONLY=1` (реальные GLM/Qwen/DeepSeek/GigaChat отключены), требуют
`FP_DEMO_PROVIDER` из `1`/`true`/`yes`/`on`/`t`/`y`, не переопределяют `FP_PORT` и `FP_PROVIDERS_FILE`. Без настройки
анонимная квота — `1000`; `FP_DEMO_ONLY=1` оставляет только демо-провайдера.

После перезапуска модель доступна как `pollinations/openai-fast`:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <клиентский ключ>" \
  -H "Content-Type: application/json" \
  -d '{"model":"pollinations/openai-fast","messages":[{"role":"user","content":"ping"}]}'
```

Заголовок — **клиентский ключ шлюза** (`FP_API_KEYS`), на upstream не пересылается; upstream-секретов нет
(`api_key` пуст, `auth_mode: none`, `auth_required: false`). Upstream: `POST https://text.pollinations.ai/openai`,
каталог — `GET https://text.pollinations.ai/models`; модель по умолчанию — `openai-fast`. `tools` и принудительный
`max_tokens` отключены; `pollinations/openai-fast` доступна напрямую и **не входит** в alias `auto`. Перед отправкой
шлюз убирает `tools` и обрезает длинные системные промпты/историю (лимит публичного API 16 000 символов, иначе `413`).

Ошибки: `402`/`429` приходят клиенту с `Retry-After` и OpenAI-совместимым телом; `401` upstream не утекает заголовками клиента и даёт недоступность с fallback. `freeproxy-doctor` предупреждает о демо, `/admin/status` содержит `"demo": true`.

Исследование кандидатов (DuckDuckGo AI Chat, AI Horde и др.): [research.md](research.md).

## Исследованные кандидаты

### Arena.ai — экспериментальный провайдер

Arena.ai — платформа сравнения моделей, а не официальный inference-провайдер; upstream issue #14 — `not planned`
(ToS запрещают автоматизацию). В форке добавлен экспериментальный `native: "arena"`, но в `config/providers.json` и
`config/providers.docker.json` он **выключен** (`"enabled": false`). Локальный opt-in — gitignored
`config/providers.local.json` (`FP_PROVIDERS_FILE`), см.
[providers/arena-experimental.md](providers/arena-experimental.md#локальный-opt-in). С непустым `tools` Arena
исключается из target'ов; пустой `tools: []` и `tool_choice` без `tools` фильтр не включают. `/health` и `/readyz`
проверяют только наличие cookies, не валидность.

- [providers/arena-experimental.md](providers/arena-experimental.md) — запуск, ограничения, ToS.
- [research.md](research.md#оценка-риска-для-аккаунтов) — исследование, риск для аккаунтов и обоснование для upstream.

## Конфигурация

```json
{
  "id": "glm", "base_url": "http://glm.native", "api_key": "",
  "auth_mode": "none", "auth_required": false, "native": "glm",
  "prefix": "glm", "models": ["glm-5.3-flash"],
  "default_model": "glm-5.3-flash",
  "models_path": "/v1/models", "chat_path": "/v1/chat/completions",
  "max_rpm": 6, "max_requests_per_day": 300,
  "max_concurrency": 1, "timeout_seconds": 600
}
```

- `native`: `glm`, `qwen`, `deepseek`, `giga` или `arena`.
- `base_url`: синтетический хост для `StreamingASGITransport` (`http://glm.native` и т.п.), сетевых запросов нет; `models_path`/`chat_path` — `/v1/models` и `/v1/chat/completions`.
- `timeout_seconds`: read-таймаут; для нативных — read-таймаут внутреннего клиента. `FP_REQUEST_CONNECT_TIMEOUT_SECONDS` относится к сетевым клиентам; у in-process `StreamingASGITransport` фазы connect нет.
- `max_concurrency`: для Qwen и Arena рекомендуется `1`; GLM — direct HTTP и fail-closed.
- `health_url` для native не нужен: health проверяет token store (для `giga` — наличие `GIGA_*`).
- `demo`: `true` только у Pollinations; такие провайдеры не нативные и включаются только opt-in.
- `verification`: `true` разрешает HITL-сессию при captcha/WAF/auth-ошибке. Включено для `glm`, `qwen`, `deepseek`, `arena`; для `giga`/`yandex`/`pollinations` — `false`. GigaChat и с `false` возвращает actionable `env_config`-ошибку. Подробно: [verification.md](verification.md).
- `auth_mode`: `bearer`, `x-api-key`, `api-key` (Yandex: `Api-Key <key>`) или `none`.
- `auto_enable`: `true` только у Yandex; при старте включает при наличии API-ключа и folder ID в token store (или env/config). Неполные credentials оставляют disabled. Явный `"enabled": false` важнее `auto_enable`; `"enabled": true` без credentials не активирует.
- `folder_id`: ID каталога/проекта для `model_template`; не выводится в статусе, логах и ответах. Обязателен, если включённый провайдер использует `{folder}`.
- `model_template`: шаблон upstream-модели, по умолчанию `"{model}"`. Только `{model}` (ровно один раз) и `{folder}`; без `str.format`; пробелы и control-символы запрещены. С `{folder}` нужны `discover_models: false` и `rewrite_response_model: true`, иначе загрузка конфига падает.
- `max_tokens_field`: `max_tokens` (по умолчанию) или `max_completion_tokens` (переносит клиентский `max_tokens`).
- `discover_models`: `true` по умолчанию; `false` отключает фоновый `GET /models` и оставляет статический список.
- `supports_vision`: `true` по умолчанию; `false` исключает провайдера из image-запросов.
- `rewrite_response_model`: `true` заменяет upstream model URI на публичный ID в JSON, SSE и error body (Yandex, чтобы не утекал folder ID).

## Как шлюз общается с провайдерами

Нативный провайдер — внутреннее FastAPI-приложение через `StreamingASGITransport` (`src/freeproxy/native/transport.py`):
порт снаружи закрыт, работают `ProviderRuntime`
(RPM, суточная квота, concurrency, breaker, fallback до `http.response.start`). Ответ стримится по мере создания без
полной буферизации; read-таймаут — `timeout_seconds`, `FP_REQUEST_CONNECT_TIMEOUT_SECONDS` — для сетевых клиентов.
Отключение клиента отменяет native-задачу и освобождает слоты; `FP_MAX_UPSTREAM_BYTES` проверяется во время чтения
(`stream_too_large` → событие `error`). Клиентские `Authorization`/`X-API-Key` **никогда** не пересылаются; веб-адаптеры
читают токены из `secrets/tokens.json`, GigaChat — OAuth из `GIGA_*`.

## Sticky chat (opt-in)

`"chat_reuse": true` у native `deepseek`/`qwen`/`glm` закрепляет upstream-чат за `(provider, conversation_key)`; по умолчанию выключено. Контракт, echo, lease/`chat_busy`, хранилище, probe, изоляция: [providers/sticky-chat.md](providers/sticky-chat.md).

## Добавить свой OpenAI-совместимый провайдер

Обычный HTTP-провайдер без `native`:

```json
{
  "id": "local", "name": "My local model",
  "base_url": "http://127.0.0.1:9000/v1",
  "api_key": "${LOCAL_UPSTREAM_KEY:-}", "auth_mode": "bearer",
  "prefix": "local", "models": ["my-coder"], "default_model": "my-coder",
  "health_url": "http://127.0.0.1:9000/health", "timeout_seconds": 300
}
```

`auth_mode`: `bearer`, `x-api-key`, `api-key` или `none`. Секреты — через `${ENV_VAR}` / `${ENV_VAR:-default}`, не в JSON.

## Research

- [Новые провайдеры: доступность в России](research.md) — YandexGPT, Cloudflare Workers AI, OpenRouter, Hugging Face, DuckDuckGo, Pollinations, Arena: решения и причины.
- [YandexGPT](providers/yandexgpt.md) — ключ/folder ID, model URI, `max_completion_tokens`, tools, лимиты, ошибки.
- [arena.ai](research.md#оценка-риска-для-аккаунтов) — upstream `not planned`; в форке экспериментальный opt-in (`native: "arena"`), ToS запрещают автоматизацию.
- [Pollinations Classic](research.md) — сравнение демо-провайдеров без авторизации.

## Проверка

```bash
uv run freeproxy-auth status
uv run python scripts/check_upstreams.py
curl http://127.0.0.1:8080/health
curl -H "Authorization: Bearer <ключ>" http://127.0.0.1:8080/v1/models
```

`check_upstreams.py`: веб-провайдеры — по token store; Arena — по cookies `arena-auth-prod-v1` или чанкам `arena-auth-prod-v1.0`, `.1`, ...; GigaChat — по `GIGA_*`; Yandex — `GET /models` с `Api-Key` и project-заголовками; остальные внешние — по health URL. Ключи и токены не печатаются.
