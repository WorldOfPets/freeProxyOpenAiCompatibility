# FreeProxyAPI

Единый OpenAI-совместимый прокси к веб-чатам GLM, Qwen и DeepSeek, к
GigaChat и YandexGPT. Все провайдеры работают **внутри одного Python-процесса**:

- **DeepSeek Web** — PoW через `wasmtime`, сессии и SSE; порт
  [FreeDeepseekAPI](https://github.com/ForgetMeAI/FreeDeepseekAPI);
- **GLM / Z.AI** — прямой HTTP и подпись; автоматическое решение captcha не
  поддерживается, native GLM работает fail-closed (без `captcha_verify_param`).
  HTTP-протокол портирован из
  [GLM-Free-API](https://github.com/izaart95-jpg/GLM-Free-API);
- **Qwen Chat** — встроенный Playwright-сеанс, который выполняет запросы из
  реальной страницы (Qwen WAF не пропускает обычный HTTP); порт
  [FreeQwenApi](https://github.com/y13sint/FreeQwenApi);
- **GigaChat (Sber)** — официальный OpenAI-совместимый API с OAuth-токеном и
  российским CA bundle; `tools` транслируются в legacy `functions`, поэтому
  tool calling работает через адаптер. Креденшелы задаются в окружении.
  Гайд: [docs/gigachat.md](docs/gigachat.md).
- **YandexGPT (Yandex AI Studio)** — официальный OpenAI-совместимый HTTP API:
  `Authorization: Api-Key`, model URI `gpt://<folder>/<model>`,
  `max_completion_tokens` и tools. Провайдер выключен по умолчанию; после
  `freeproxy-auth login yandex` (Yandex не входит в `login all`) `auto_enable`
  включает его при старте. Гайд:
  [docs/providers/yandexgpt.md](docs/providers/yandexgpt.md).

Прокси написан на **Python 3.12 / FastAPI / httpx** и управляется через **uv**.
Он даёт один адрес `http://127.0.0.1:8080/v1`, один клиентский ключ, общий
список моделей, alias-маршрутизацию с fallback и многоуровневые rate limit'ы.

> **Статус порта.** Внешние bridge-процессы и порты `3001`, `3264`, `9655`
> больше не нужны. `uv run freeproxy` — единственный сервис. Qwen требует
> установленный Chrome/Chromium; native GLM работает fail-closed: автоматическое
> решение captcha не поддерживается, и шлюз не выдаёт `captcha_verify_param`.
> Для работы используйте DeepSeek, Qwen или другого провайдера.
> Подробно: [docs/native-port.md](docs/native-port.md).

## Возможности

- OpenAI-compatible `POST /v1/chat/completions` (JSON и SSE streaming) и
  `POST /v1/responses` (JSON/SSE, function calling и custom tools вроде
  `apply_patch`) для современного Codex CLI.
- Проброс `tools`, `tool_calls` и reasoning-полей без потери структуры.
  Vision-части пока не загружаются нативными провайдерами и заменяются на
  `[image]` (см. `docs/native-port.md`).
- Opt-in sticky chat (`"chat_reuse": true` у native DeepSeek/Qwen/GLM): один
  upstream-чат на диалог, lease на весь ход (включая streaming) и
  `429 chat_busy` при конфликте; клиент обязан вернуть assistant-ответ
  предыдущего хода. По умолчанию выключен, перед включением нужен реальный
  probe: [docs/providers/sticky-chat.md](docs/providers/sticky-chat.md). Сброс
  провайдера в `/admin` или UI удаляет и его локальные sticky-chat записи.
- Единый `GET /v1/models` с пространствами имён `glm/...`, `qwen/...`,
  `deepseek/...`, `giga/...`, `yandex/...`, `arena/...`.
- Алиасы `auto`, `fast`, `coding`, `reasoning`, `vision` с fallback между
  провайдерами до первого байта ответа; `arena-ai` — fallback-цепочка
  Arena → Qwen Max → DeepSeek Chat (ToS/аккаунт risk). Arena выключена по
  умолчанию и включается только локальным opt-in; запросы с непустым `tools`
  не идут в провайдеров с `supports_tools: false` (Arena), а демо-провайдер
  сам вычищает `tools`.
- Аутентификация клиентов по API-ключу (`Bearer` или `X-API-Key`), лимиты
  RPM/сутки/concurrency, очередь, circuit breaker, `429` с `Retry-After` и
  `X-RateLimit-*`.
- Профили rate-limit `safe` / `balanced` / `max` (`FP_RATE_LIMIT_PROFILE`) и
  per-provider override `rate_limit_profile`.
- Health/readiness и админ-статистика без утечки ключей; локальный `/ui`
  (Jinja2 + vanilla JS, без CDN и сборки), защищённый admin key/loopback,
  сессией, CSRF и CSP. Подробно: [docs/ui.md](docs/ui.md).
- Opt-in egress-прокси пул (`FP_PROXY_*`) с fail closed: HTTP(S) и SOCKS5
  только для HTTP-транспортов; browser egress Qwen/Arena — только HTTP(S)
  через `egress_browser`; allowlist назначений, регионы и read-only карточка
  `/ui/providers`. Экспериментальная функция, требует ручной проверки:
  [docs/egress-proxy.md](docs/egress-proxy.md#статус-и-обязательная-ручная-проверка).
- Браузерная авторизация `freeproxy-auth login deepseek|qwen|glm|arena` и
  ручной `freeproxy-auth login yandex` (API-ключ и folder ID в token store);
  `login all` авторизует DeepSeek, Qwen и GLM, а Arena и Yandex подключаются
  только явными командами. Шифрованный
  `profile export/import` (AES-256-GCM + scrypt) и журнал `secrets/audit.log`.
- YandexGPT выключен по умолчанию: `auto_enable` включает его при старте,
  когда API-ключ и folder ID есть в token store или в `YANDEX_*`; раздел
  «Чат» в UI сразу показывает `yandex/...`.
- Human-in-the-loop верификация (`freeproxy-verify`): `hybrid`/`async`/`off`,
  `503` с `verification_id`, ручной проход в браузерном профиле, captcha не
  обходится автоматически. Подробно: [docs/verification.md](docs/verification.md).
- `freeproxy-setup` подключает OpenCode, Codex и Continue и печатает шаги для
  Cline/Roo/Cursor, не записывая API-ключи в конфиги.
- JSON-логи с `X-Request-ID`, без логирования промптов и секретов;
  Docker/Compose, smoke-скрипты, pytest и ruff.
- Готовые конфиги OpenCode V2: `examples/opencode.jsonc`,
  `examples/opencode.demo.jsonc`, `examples/opencode-multi-agent.jsonc`.

## Архитектура

```text
OpenCode / OpenAI SDK / curl
            │
            ▼
  FreeProxyAPI :8080/v1
  ├─ auth + client rate limits
  ├─ alias / namespace routing
  ├─ provider RPM + concurrency + breaker
  ├─ native/glm.py       → chat.z.ai  (fail-closed: no captcha minting)
  ├─ native/qwen.py      → chat.qwen.ai (Playwright page context)
  ├─ native/deepseek.py  → chat.deepseek.com (PoW + SSE)
  ├─ native/giga.py      → api.giga.chat (OAuth + tools→functions shim)
  └─ SSE / JSON passthrough
```

Один клиентский запрос может породить несколько upstream-попыток (например,
`auto` сначала идёт в DeepSeek, затем в Qwen, GLM и Arena). Это учитывается в
лимитах
провайдеров, но клиентский лимит считает запрос один раз. Подробнее:
[docs/architecture.md](docs/architecture.md).

## Быстрый старт

Краткая версия. Полный справочник по установке, ручному запуску и всем режимам:
[docs/installation.md](docs/installation.md).
Новичку проще пошагово, с нуля: [docs/getting-started.md](docs/getting-started.md).

### Требования

- Python **3.12+**, [uv](https://docs.astral.sh/uv/)
- Google Chrome (используется автоматически) или Chromium для Qwen и входа:
  `uv run playwright install chromium`, если Chrome/Chromium не установлен
- Node.js и Go больше не нужны

### Установка

```bash
uv sync
uv run playwright install chromium   # не нужно при установленном Google Chrome
```

### Вход в провайдеры

```bash
uv run freeproxy-auth login deepseek   # достаточно одного; или qwen / login all
uv run freeproxy-auth status
```

CLI откроет обычный Chrome. Войдите в аккаунт, при необходимости пройдите
слайдер Access Verification вручную, отправьте тестовое сообщение и нажмите
Enter в терминале. `login all` авторизует DeepSeek, Qwen и GLM;
`login all --headless` идёт по тем же трём провайдерам без спец-пропусков.
Arena и YandexGPT подключаются только явными командами: `login arena` (нужен
ручной проход Cloudflare/reCAPTCHA в видимом Chrome) и `login yandex`
(API-ключ и folder ID). GLM после логина отвечает fail-closed на captcha.
Если шлюз вернул `503
captcha_required`/`waf_challenge`/`auth_required`, используйте
`uv run freeproxy-verify --list`, затем `--provider qwen` или `--session ver_...`.
Подробно: [docs/auth.md](docs/auth.md) и
[docs/verification.md](docs/verification.md).

### Ключ и запуск

Запустите `uv run freeproxy-up`. На новом `.env` команда создаёт клиентский
ключ, запускает doctor, при необходимости ставит CA Минцифры для GigaChat и
запускает gateway. По умолчанию она готовит keyless UI только для loopback:
очищает `FP_ADMIN_API_KEY` в `.env` (для существующего файла — с бэкапом),
записывает `FP_LOCAL_UI=1` и после успешного запуска автоматически открывает
UI `http://127.0.0.1:8080/ui` в браузере; если браузер не открылся, откройте
URL вручную. Существующий `.env` команда не пересоздаёт: она сохраняет
реальные клиентские ключи и настройки, генерирует клиентский ключ, если тот
пуст (кроме явного анонимного режима), и заменяет публичные заглушки, но
`FP_ADMIN_API_KEY` по умолчанию очищает. Для admin-key-protected UI на loopback
задайте `FP_ADMIN_API_KEY` и `FP_LOCAL_UI=false` вручную и запускайте
`uv run freeproxy` напрямую: `freeproxy-up` на loopback по умолчанию снова
очистит ключ.

`freeproxy-up` отказывается работать, если `FP_ADMIN_API_KEY` задан в
окружении процесса или там явно задан ложный `FP_LOCAL_UI` (`false`/`0`/`no`/
`off`). Без `--force` команда также откажется, если `FP_HOST` (в `.env` или
в процессе) либо хост из `--base-url` не loopback, либо при
`FP_TRUST_PROXY_HEADERS=true`; `--force` обходит только эту unsafe-проверку с
предупреждением, но не отказы из-за process environment. Один и тот же хост
reverse proxy не определяется: он может подставить loopback `Host` и открыть
`/admin` без ключа, поэтому на общем или проксируемом хосте admin key
обязателен, а keyless-режим `freeproxy-up` использовать нельзя — настройте
`.env` и запускайте `uv run freeproxy` напрямую. Уже запущенный gateway
перезапустите, чтобы он перечитал `.env`.

Если ни один провайдер ещё не авторизован, сводка не пишет `ready`, а
сообщает `FreeProxyAPI started, but no provider is authorized yet` и
следующую команду `uv run freeproxy-auth login deepseek` (клиентский ключ
остаётся в `FP_API_KEYS` в `.env`). OpenCode по умолчанию не запускается
(`--opencode` включает
его). Полезные флаги: `--dry-run`, `--yes` (без вопроса об установке CA),
`--no-start`, `--force` (продолжить при ошибках doctor и на не-loopback/
trust-proxy хосте с предупреждением), `--force-env`. Для ручного запуска задайте в `.env`
длинный `FP_API_KEYS` и
`FP_ALLOW_ANONYMOUS=false` (для UI — `FP_ADMIN_API_KEY` или `FP_LOCAL_UI=1`
только на loopback; полный список — в
[docs/configuration.md](docs/configuration.md)). Сам шлюз запускается
`uv run freeproxy`: `--help` и `--version` ничего не запускают, а
`--host`/`--port` меняют адрес привязки только для текущего процесса и имеют
приоритет над `FP_HOST`/`FP_PORT`.

В шаблоне `FP_API_KEYS` намеренно пуст: `freeproxy-up` и `freeproxy-init`
сгенерируют клиентский ключ. Прямой запуск с пустым или публичным ключом
завершится ошибкой. По умолчанию `freeproxy-up` оставляет `.env` без
admin-ключа (`FP_ADMIN_API_KEY` пуст, `FP_LOCAL_UI=1`) для loopback UI; если
нужен admin key, задайте его и `FP_LOCAL_UI=false` и запускайте
`uv run freeproxy`, а не `freeproxy-up`. Автоматическое
решение GLM captcha не поддерживается: native GLM отвечает fail-closed, а
gateway никогда не передаёт `captcha_verify_param`. Полные предупреждения и
ручной запуск: [docs/installation.md](docs/installation.md).

### Проверка

```bash
uv run freeproxy-init --check
curl http://127.0.0.1:8080/health
curl -H "Authorization: Bearer <ваш-ключ>" http://127.0.0.1:8080/v1/models
uv run python scripts/smoke.py --api-key <ваш-ключ>
```

`smoke.py` проверяет содержимое, а не только HTTP-статусы: chat-ответ должен
содержать `gateway-ok` как отдельный токен, SSE-поток — дойти до `data: [DONE]`
без error-событий; иначе скрипт печатает `FAIL` и выходит с кодом `1`.
Подробности — [docs/installation.md](docs/installation.md).

Swagger: `http://127.0.0.1:8080/docs`. UI: `http://127.0.0.1:8080/ui`
(admin key или `FP_LOCAL_UI=1`; [docs/ui.md](docs/ui.md)).

### Клиент

```bash
cp examples/opencode.jsonc ./opencode.jsonc
export FREEPROXY_API_KEY="<ваш-ключ>"   # PowerShell: $env:FREEPROXY_API_KEY = "..."
opencode
```

Затем `/models` → `FreeProxyAPI` → `auto` или `coding`. Мульти-агентный пример:
`examples/opencode-multi-agent.jsonc`; детали —
[docs/agents/opencode.md](docs/agents/opencode.md). Другие агенты:
`uv run freeproxy-setup --agent <name>`, матрица поддержки —
[docs/agents.md](docs/agents.md).

### Дальше

- [docs/installation.md](docs/installation.md) — `freeproxy-init`,
  `freeproxy-up`, `freeproxy-help`, ручной запуск, portable и проверка.
- [docs/configuration.md](docs/configuration.md) — переменные окружения и
  `config/providers.json`.
- [docs/troubleshooting.md](docs/troubleshooting.md) — диагностика и ошибки.

## Модели и алиасы

Пространства имён:

| Модель | Провайдер |
|---|---|
| `glm/glm-5.3-flash`, `glm/glm-4.7`, ... | GLM |
| `qwen/qwen3.8-max`, `qwen/qwen3.7-plus`, ... | Qwen |
| `deepseek/deepseek-chat`, `deepseek/deepseek-reasoner`, ... | DeepSeek |
| `giga/GigaChat-3-Ultra`, `giga/GigaChat-3-Pro`, ... | GigaChat |
| `yandex/yandexgpt-5.1`, `yandex/aliceai-llm`, ... | YandexGPT (после `freeproxy-auth login yandex` или `YANDEX_*`) |
| `pollinations/openai-fast` | Pollinations Classic (только при `FP_DEMO_PROVIDER=true`) |

YandexGPT выключен по умолчанию и не входит в алиасы. Основной путь —
`uv run freeproxy-auth login yandex` (Yandex не входит в `login all`): ключ и
folder ID попадают в token store, а `auto_enable: true` включает провайдера при старте.
`YANDEX_API_KEY`/`YANDEX_FOLDER_ID` в env — альтернатива с приоритетом над
store. Без этих credentials `yandex/...` отвечает `404 model_not_found`.
`config/providers.local.json` нужен только чтобы переопределить поля/лимиты.
Настройка: [docs/providers/yandexgpt.md](docs/providers/yandexgpt.md).

Алиасы из `config/providers.json`:

| Алиас | Порядок fallback | Когда использовать |
|---|---|---|
| `auto` | DeepSeek Chat → Qwen Max → GLM 5.3 Flash → Arena | обычный чат по умолчанию |
| `fast` | DeepSeek Chat → Qwen 3.7 Plus → GLM 5.3 Flash → Arena | короткие ответы |
| `coding` | DeepSeek Chat → Qwen 3.7 Plus → GLM 4.7 → Arena | код и tool calling |
| `reasoning` | DeepSeek Reasoner → Qwen Max → GLM 5.3 | сложные рассуждения |
| `vision` | Qwen 3.8 Max → GLM-5v | изображения |
| `arena-ai` | Arena → Qwen Max → DeepSeek Chat | экспериментальный Arena; ToS и риск блокировки аккаунта |

Arena по умолчанию выключена: пока она не включена в
`config/providers.local.json`, `arena-ai` сразу уходит в Qwen/DeepSeek.
Запросы с непустым `tools` не маршрутизируются в провайдеров с
`supports_tools: false` (Arena); пустой `tools: []` и `tool_choice` без `tools`
фильтр не включают. Локальный opt-in:
[docs/providers/arena-experimental.md](docs/providers/arena-experimental.md#локальный-opt-in).

Любую модель можно вызвать напрямую: `"model": "qwen/qwen3.7-max"`.
Для Qwen explicit-имя не подменяется на `DEFAULT_MODEL`: account-only модель
сохраняется на холодном старте, а неизвестная/опечатка получает
`404 model_not_found`. Заголовок `X-FreeProxy-Provider: qwen` принудительно
сужает alias до одного провайдера. Демо-подробности:
[docs/providers.md](docs/providers.md#pollinations-classic-демо-провайдер).

## API

Основные endpoints:

| Метод | Путь | Авторизация | Назначение |
|---|---|---|---|
| `GET` | `/health` | нет | liveness |
| `GET` | `/readyz` | нет | проверка upstream'ов |
| `GET` | `/v1/models` | да | список моделей |
| `POST` | `/v1/chat/completions` | да | чат, JSON или SSE |
| `POST` | `/v1/responses` | да | Responses API (Codex), JSON или SSE |
| `GET` | `/admin/status` | admin | состояние провайдеров |
| `GET` | `/ui` | admin key / loopback | локальный веб-интерфейс (вне OpenAPI) |
| `*` | `/ui/api/*` | сессия UI (+ CSRF для POST) | JSON/SSE API интерфейса |

Пример:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <ваш-ключ>" \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"Привет!"}]}'
```

Полный список admin/verification endpoints, поля, ошибки, streaming и SDK:
[docs/api.md](docs/api.md).

## Диагностика

- `uv run freeproxy-init --check` — read-only проверка окружения; `--chat`
  добавляет явный сквозной запрос, а `--yes` в мастере установки автоматический
  chat-запрос не отправляет (он идёт только при готовом `/readyz`).
- `uv run freeproxy-doctor` — проверки `.env`, ключей, auth store, CA,
  Playwright/Chromium (включая реальный пробный запуск браузера), провайдеров,
  egress и шлюза; `--json`, `--no-network`.
- `uv run freeproxy-status` — что реально запущено; `--json`, `--no-network`,
  `--strict`.
- `uv run freeproxy-check` — весь путь клиента, включая короткий чат;
  `--no-chat`, `--json`.
- `uv run freeproxy-ca install|check|remove` — CA bundle GigaChat.
- `uv run freeproxy-down` и `uv run freeproxy-logs` — остановка и логи.

С `--json` команды `freeproxy-ca check|remove`, `freeproxy-down`,
`freeproxy-models`, `freeproxy-verify` и `freeproxy-help` печатают ошибки как
`{"ok": false, "error": ...}` в stdout, сохраняя exit code. `freeproxy-check`,
`freeproxy-doctor` и `freeproxy-status` оставляют свой отчёт и сообщают о сбое
только через exit code (кроме ошибок аргументов). Типовые ошибки, коды выхода и
подробности команд:
[docs/troubleshooting.md](docs/troubleshooting.md).

## Конфигурация

Все настройки шлюза имеют префикс `FP_`, кроме `GIGA_*` и провайдерских
`YANDEX_*`, и читаются из `.env`. Полная таблица переменных, значения по
умолчанию, приоритет источников и `config/providers.json`:
[docs/configuration.md](docs/configuration.md).

`FP_PORT` должен состоять из десятичных цифр и быть в диапазоне `1..65535`
(знаки и `_` отклоняются); пустое значение означает `8080`. Эффективный порт
выбирается по приоритету `--port` →
порт из `--base-url` → `FP_PORT` в process environment → `FP_PORT` в `.env` →
`8080`. `freeproxy-up`/`freeproxy-init` работают fail-closed и сообщают ошибку до
записи `.env`, бэкапа и запуска (включая `--force-env`). `freeproxy-status`,
`freeproxy-check` и `freeproxy-down` могут
показать/использовать default `8080` для read-only/display/probe или остановки,
но шлюз с таким `.env` не стартует.

Коротко о приоритете: переменная процесса важнее `.env`; каноническое `GIGA_*`
важнее псевдонима `FP_GIGA_*`; для Yandex `YANDEX_*` важнее token store; пустое
значение в `.env` означает «не задано», а пустое значение в процессе — явное
пустое значение. Ключи в JSON задавайте через `${ENV_VAR}` или
`${ENV_VAR:-default}`.

Подключение GigaChat (Sber ID, scope, CA Минцифры, `.env`, проверка):
[docs/gigachat.md](docs/gigachat.md).
Подключение YandexGPT (ключ, folder ID, model URI, лимиты):
[docs/providers/yandexgpt.md](docs/providers/yandexgpt.md).

## Docker

```bash
cp .env.example .env
# отредактируйте .env
uv run freeproxy-auth login all   # DeepSeek, Qwen, GLM; Arena/Yandex — отдельно
docker compose up --build -d
docker compose logs -f gateway
```

Compose монтирует `./secrets` в контейнер: веб-провайдеры читают токены оттуда.
GigaChat работает без `secrets/`: его `GIGA_*` и CA bundle передаются через
окружение/volume. Образ собирается с Chromium для Qwen. Native GLM не решает
captcha автоматически и по умолчанию отвечает fail-closed; используйте
DeepSeek/Qwen. Прокси слушает только
`127.0.0.1:8080`; не меняйте это без reverse proxy и TLS/аутентификации.

Arena в `config/providers.docker.json` выключена (`"enabled": false`).
Не включайте её в Docker по умолчанию: в контейнере нет видимого Chrome, а
Cloudflare/reCAPTCHA требует ручного прохождения, поэтому Docker-путь не
рекомендуется для Arena. Локальный opt-in:
[docs/providers/arena-experimental.md](docs/providers/arena-experimental.md#локальный-opt-in).

## Разработка

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run python scripts/check_docs_links.py
uv run mypy src/freeproxy --no-color-output | uv run mypy-baseline filter --baseline-path mypy-baseline.txt
uv run pytest -q
uv run pytest -q --cov=freeproxy --cov-report=term-missing --cov-fail-under=85
```

Окружение, структура проекта, тесты, инварианты streaming/лимитов, правила PR,
оригинальные проекты, GitHub Wiki и ECC: [CONTRIBUTING.md](CONTRIBUTING.md).
Об уязвимостях сообщайте приватно по [SECURITY.md](SECURITY.md), а не через
публичные issues.

## Ограничения и безопасность

- Это неофициальный инструмент. Использование веб-чатов через прокси может
  нарушать ToS провайдеров; аккаунты могут получить ограничения. Только для
  локальных экспериментов, не для production.
- Upstream'ы авторизуются вручную; шлюз не открывает браузер и не обходит
  captcha. Автоматическое решение captcha не поддерживается, включая GLM:
  native GLM без `captcha_verify_param` отвечает fail-closed.
- GLM, Qwen, DeepSeek, GigaChat и YandexGPT могут менять API, лимиты и названия
  моделей. При поломке проверяйте upstream и `scripts/check_upstreams.py`.
- GigaChat — официальный платный API: нужны `GIGA_*` и российский CA bundle;
  квоты и биллинг определяет аккаунт.
- YandexGPT — официальный платный API: нужны `YANDEX_API_KEY` и
  `YANDEX_FOLDER_ID`; квоты и биллинг определяет аккаунт Yandex Cloud.
- Не публикуйте порты в интернет, держите их на loopback. Всегда задавайте
  `FP_API_KEYS`, если шлюз доступен не только с localhost;
  `FP_ALLOW_ANONYMOUS` действует только при пустом списке ключей.
- За reverse proxy задавайте `FP_ADMIN_API_KEY` и не доверяйте
  `X-Forwarded-For` без очистки на прокси. `FP_TRUST_PROXY_HEADERS` включайте
  только для доверенного прокси и добавляйте его адрес/CIDR в
  `FP_TRUSTED_PROXIES` (по умолчанию доверен только loopback:
  `127.0.0.0/8,::1/128`); без доверенного peer в списке forwarding-заголовки не
  используются.
- Не логируйте `.env`, `secrets/tokens.json`, `deepseek-auth.json`, `session/`
  и browser-профили; `secrets/` исключён через `.gitignore`.

Полные правила развёртывания и защиты: [SECURITY.md](SECURITY.md).

## Документация

- [docs/installation.md](docs/installation.md) — установка, `freeproxy-init/up/help`, portable, ручной запуск.
- [docs/portable.md](docs/portable.md) — portable-архивы Windows/Linux, systemd, проверка на чистой VM.
- [docs/configuration.md](docs/configuration.md) — переменные окружения и `config/providers.json`.
- [docs/glossary.md](docs/glossary.md) — единые термины: шлюз, провайдер, алиас, апстрим.
- [docs/auth.md](docs/auth.md) — вход в браузере, захват токенов/cookies и экспорт.
- [docs/verification.md](docs/verification.md) — human-in-the-loop captcha/WAF/auth.
- [docs/opencode.md](docs/opencode.md) — подключение к OpenCode V2; демо без входа и ключа — [docs/opencode-demo-desktop.md](docs/opencode-demo-desktop.md).
- [docs/agents.md](docs/agents.md) — `freeproxy-setup` для Codex, Continue и других агентов.
- [docs/providers.md](docs/providers.md) — запуск и настройка провайдеров; детали по большинству провайдеров — в `docs/providers/`.
- [docs/providers/arena-experimental.md](docs/providers/arena-experimental.md) — экспериментальный браузерный провайдер Arena; риск и обоснование — [docs/research/arena-research.md](docs/research/arena-research.md).
- [docs/gigachat.md](docs/gigachat.md) — подключение GigaChat: доступ, CA, `.env`, проверка.
- [docs/providers/yandexgpt.md](docs/providers/yandexgpt.md) — YandexGPT: ключ/folder ID, model URI, `max_completion_tokens`, tools, лимиты.
- [docs/rate-limiting.md](docs/rate-limiting.md) — лимиты, заголовки, тюнинг.
- [docs/api.md](docs/api.md) — endpoints, ошибки, примеры.
- [docs/ui.md](docs/ui.md) — локальный `/ui`: доступ, сессии/CSRF/CSP, API, SSE, логи.
- [docs/architecture.md](docs/architecture.md) — устройство и поток запроса.
- [docs/egress-proxy.md](docs/egress-proxy.md) — opt-in egress-прокси пул.
- [docs/troubleshooting.md](docs/troubleshooting.md) — диагностика; разборы по темам — в `docs/troubleshooting/`.
- [CHANGELOG.md](CHANGELOG.md) — история изменений.
- [docs/release.md](docs/release.md) — версия, CHANGELOG и portable snapshot.

## Лицензия

MIT. Сторонние проекты и ECC-материалы сохраняют свои лицензии;
[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md), ссылки выше и
`.opencode/ECC-LICENSE`.
