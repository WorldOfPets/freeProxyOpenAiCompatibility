# С нуля: установка и первый запрос

FreeProxyAPI — локальный OpenAI-совместимый шлюз к веб-чатам DeepSeek, Qwen,
GLM, GigaChat и Arena. Инструкция — для Linux (Windows-команды даны вставками);
macOS не проверялся.

> **Секреты.** `.env`, папку `secrets/`, ключи и токены не публикуйте.
> Пароль вводится в браузере, не в терминале.

## Перед началом

Нужны Python 3.12+, `uv`, Git, Chrome/Chromium и аккаунт DeepSeek или Qwen
(GLM необязателен и работает fail-closed). Терминал: Linux — `Ctrl+Alt+T`,
Windows — PowerShell. Копируйте команду целиком (`Ctrl+Shift+V` или правый клик);
`pwd`/`Get-Location` должны показывать папку с `pyproject.toml`.

`FP_API_KEYS` — клиентский ключ для curl/OpenCode; токены провайдеров забирает
`freeproxy-auth` (`status` показывает длину и срок, не сами токены). Термины —
[глоссарий](#глоссарий).

## Шаги

### 1. Окружение

```bash
python3.12 --version
uv --version
git --version
```

Нужны Python `3.12.x`, `uv 0.13.x+`, git `2.x`; Chrome/Chromium нужен Qwen и входу.
Debian/Ubuntu: `sudo apt install python3.12 git chromium`; Windows:
`winget install --id Python.Python.3.12 -e`, `winget install --id Git.Git -e`,
`winget install --id Google.Chrome -e`. uv: `curl -LsSf https://astral.sh/uv/install.sh | sh`
и `export PATH="$HOME/.local/bin:$PATH"` (Windows PowerShell:
`powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`).
В новом терминале повторите `export PATH`; без системного Chrome подойдёт Chromium из Playwright (шаг 2).

### 2. Скачайте проект и зависимости

```bash
git clone https://github.com/WorldOfPets/freeProxyOpenAiCompatibility.git
cd freeProxyOpenAiCompatibility
uv sync
uv run playwright install chromium   # не нужно, если установлен Google Chrome
```

В папке должны быть `pyproject.toml` и `README.md`; первый `uv sync` может занять несколько минут.

### 3. Создайте `.env`

`uv run freeproxy-up` (шаг 5) сам создаёт `.env` с клиентским и admin ключами
(права `0600`, значения не печатаются). Ручной вариант:

```bash
cp .env.example .env
uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
nano .env
```

Скопируйте ключ в `FP_API_KEYS=`, проверьте `FP_ALLOW_ANONYMOUS=false`; без
кавычек и пробелов. Это клиентский ключ, не токен провайдера. Мастер:
`uv run freeproxy-init`.

### 4. Войдите в провайдеры

```bash
uv run freeproxy-auth login all
```

Откроется Chrome: войдите, отправьте тестовое сообщение, вернитесь в терминал и
нажмите Enter — CLI заберёт токен и cookies. `login all` идёт по очереди
DeepSeek, Qwen, GLM, Arena, Yandex; GLM после логина всё равно отвечает
fail-closed (`captcha_failed`), Arena экспериментальная. Отдельно:
`uv run freeproxy-auth login deepseek`, `login qwen`, `login yandex` (Yandex
спросит API-ключ и folder ID).

![Пример страницы входа (Qwen): вход происходит в браузере, а не в терминале](images/getting-started/provider-auth-window.png)

Проверьте: `uv run freeproxy-auth status` — нужен `ok, token=... chars`;
`not configured` — повторите вход. Подробно: [auth.md](auth.md).

### 5. Запустите шлюз

```bash
uv run freeproxy-up
```

Команда создаёт `.env` с ключами, проверяет окружение, поднимает шлюз в фоне
(`http://127.0.0.1:8080`; лог и PID — в `~/.local/state/freeproxy`) и проверяет `/v1/models`. По умолчанию UI и
`/admin/*` защищены admin key; остановка — `uv run freeproxy-down`, логи — `uv run freeproxy-logs`, передний план —
`uv run freeproxy` (`Ctrl+C`). Ожидаемый результат: `Gateway is up at http://127.0.0.1:8080` или
`Uvicorn running on http://127.0.0.1:8080`.

### 6. Проверьте шлюз

```bash
curl -sS http://127.0.0.1:8080/health
curl -sS http://127.0.0.1:8080/readyz
export FP_KEY="<ваш-ключ>"
curl -sS -H "Authorization: Bearer $FP_KEY" http://127.0.0.1:8080/v1/models
```

| Команда | Ожидаемый результат |
|---|---|
| `/health` | `"status":"ok"` |
| `/readyz` | `200` и `"status":"ready"`; `503` — нет живого провайдера |
| `/v1/models` | `"object":"list"` и непустой `data` |

Достаточно одного живого провайдера; `/health` считает всех из реестра
(`providers:7`, включая выключенные yandex, arena, pollinations), `/readyz` —
только включённых. Windows: `curl.exe` и `$env:FP_KEY = "<ключ>"`.

## Первое тестовое сообщение

`auto` выбирает провайдера и при ошибке пробует следующего. Первый запрос может
ждать до ~90 секунд, если шлюз приостановил его на captcha/WAF или истёкшую
авторизацию (`FP_VERIFICATION_HOLD_SECONDS`).

```bash
curl -sS -H "Authorization: Bearer $FP_KEY" -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"Привет! Ответь одним предложением."}]}' \
  http://127.0.0.1:8080/v1/chat/completions
```

Ожидаемый результат: JSON с `"object":"chat.completion"` и текстом в
`choices[0].message.content`; `model` содержит выбранную модель, а не `auto`.
Для потока добавьте `"stream":true` и `-N` у curl; ответ идёт строками
`data: {...}` и заканчивается `data: [DONE]`. Windows: PowerShell ест кавычки в
`-d`, поэтому JSON сначала пишется в файл:
`'{"model":"auto","messages":[{"role":"user","content":"Привет!"}]}' | Set-Content -Path "$env:TEMP\fp-body.json" -Encoding UTF8`,
затем `curl.exe -sS -H "Authorization: Bearer $env:FP_KEY" -H "Content-Type: application/json" -d "@$env:TEMP\fp-body.json" http://127.0.0.1:8080/v1/chat/completions`.

UI: `http://127.0.0.1:8080/ui` → **Playground** (по умолчанию попросит admin key).
Режим без ключа — только явно: `uv run freeproxy-up --local-ui` очищает
`FP_ADMIN_API_KEY` в `.env` с бэкапом и пишет `FP_LOCAL_UI=1`; откажется при ключе
в окружении, а без `--force` — на не-loopback хосте или при `FP_TRUST_PROXY_HEADERS=true`.
На общем/проксируемом хосте оставьте ключ; после изменения `.env` перезапустите
шлюз. Подробно: [ui.md](ui.md).

![Тестовый чат в локальном Playground: запрос ушёл через шлюз, ответила Qwen, в ответе видно провайдера и usage](images/getting-started/test-chat.png)

## OpenCode

Установка OpenCode V2 (если ещё не ставили):

```bash
curl -fsSL https://opencode.ai/v2/install | bash
export PATH="$HOME/.opencode/bin:$PATH"
opencode --version
```

В корне репозитория уже есть `opencode.jsonc`. `uv run freeproxy-opencode` проверит шлюз, подставит `FREEPROXY_API_KEY`
из `.env` и запустит OpenCode
(нужен интерактивный терминал; существующий `opencode.jsonc` не перезаписывает, новый создаёт из `examples/opencode.jsonc`).
Вручную — `export FREEPROXY_API_KEY="<ваш-ключ>"` и `opencode`. В TUI наберите `/models`; в веб-интерфейсе нажмите на
название модели над полем ввода → **FreeProxyAPI** → **auto** (`coding`/`reasoning` — для кодинга и reasoning). Для
другого проекта — `uv run freeproxy-setup --agent opencode`. Подробно: [opencode.md](opencode.md).

![Выбор модели в OpenCode (веб-интерфейс): провайдер FreeProxyAPI и модель Auto (GLM → Qwen → DeepSeek → Arena)](images/getting-started/opencode-model-selection.png)

## Если что-то пошло не так

```bash
uv run freeproxy-doctor
uv run freeproxy-auth status
```

Базовые сбои: `uv: command not found` — новый терминал/PATH; не та папка —
`pwd`/`cd freeProxyOpenAiCompatibility`; `Permission denied` — работайте в своей
папке; порт 8080 занят — [troubleshooting.md](troubleshooting.md).

| Что видите | HTTP | Код | Что делать |
|---|---:|---|---|
| `invalid_api_key` | 401 | `invalid_api_key` | Ключ не совпадает с `FP_API_KEYS`. Проверьте `.env`, кавычки/пробелы; в OpenCode — `FREEPROXY_API_KEY`. |
| `provider_not_configured` | 503 | native, через шлюз часто `auth_required`/`provider_unavailable` | Нет токена: `uv run freeproxy-auth login <провайдер>`, затем `status`. |
| `captcha_failed` | 503 | native, через шлюз `captcha_required` | Автоматическое решение GLM captcha не поддерживается: шлюз не выдаёт `captcha_verify_param`. Используйте DeepSeek/Qwen/другого провайдера. |
| `/readyz` вернул `503` | 503 | `not_ready` | Ни один провайдер не здоров. `doctor`, `status`, логи; достаточно одного живого. |

При `FP_VERIFICATION_MODE=hybrid`/`async` шлюз отвечает `503 auth_required`/`captcha_required`
с `error.verification` (`reason`/`action`). Если `error.verification.id` не пустой:
`uv run freeproxy-verify --list`, `uv run freeproxy-verify --session <id>`. Для GLM HITL
обычно не помогает (не выдаёт `captcha_verify_param`). JSON-ошибки: [api.md](api.md).

## Куда дальше

[providers.md](providers.md) — провайдеры и модели; [auth.md](auth.md) — вход и токены;
[opencode.md](opencode.md) — OpenCode; [troubleshooting.md](troubleshooting.md) — ошибки;
[../README.md](../README.md) — все команды.

## Глоссарий

В русской прозе — русский термин, в коде/API/конфигах/CLI — английский идентификатор; при первом упоминании можно дать английский вариант в скобках, дальше — только выбранный термин; не смешивайте «шлюз» и `gateway` в одном абзаце.

| Термин | English identifier | Значение |
| --- | --- | --- |
| Шлюз | `gateway` | FreeProxyAPI: принимает OpenAI-совместимые запросы и проксирует их в провайдеров. |
| Провайдер | `provider` | Нативный адаптер к веб-чату (GLM, Qwen, DeepSeek) или демо/Arena. |
| Алиас | `alias` | Имя модели шлюза (`auto`, `fast`, `coding`, `reasoning`, `vision`, `arena-ai`) с цепочкой резервных маршрутов. |
| Резервный маршрут (fallback) | `fallback` | Переход алиаса к следующему кандидату до первого байта ответа. |
| Хранилище токенов | `token store` | Файлы с токенами и cookies провайдеров; историческое `auth store` в коде не переименовывается. |
| Апстрим | `upstream` | Внешний сервис или веб-чат, куда шлюз отправляет запрос. |
| Нативный провайдер | `native provider` | Встроенный адаптер в `src/freeproxy/native/`, без внешнего моста. |
| Клиентский ключ | `client key` | Ключ из `FP_API_KEYS` для авторизации в шлюзе; не токен провайдера. |
| Админ-ключ (admin key) | `admin key` | Отдельный ключ для `/admin/*`; не равен клиентскому. |
| Верификация | `HITL` (human-in-the-loop) | Ручной шаг пользователя: captcha, WAF или вход в браузере; автоматически не обходится. |
| Egress-прокси (egress proxy) | `egress proxy` | Opt-in пул исходящих прокси для запросов к провайдерам. |
| Профиль лимитов (rate-limit profile) | `rate_limit_profile` | Набор лимитов RPM, суточной квоты и concurrency для клиента или провайдера. |
