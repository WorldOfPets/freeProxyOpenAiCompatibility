# С нуля: установка и первый запрос

FreeProxyAPI: локальный OpenAI-совместимый шлюз к веб-чатам DeepSeek, Qwen, GLM и официальным API GigaChat/YandexGPT (плюс Arena). Linux-инструкция (Windows: вставками); macOS не проверялся.

> **Секреты.** `.env`, `secrets/`, ключи, токены не публикуйте; пароль в браузере, не в терминале.

## Перед началом

Python 3.12+, `uv`, Git, Chrome/Chromium, аккаунт DeepSeek или Qwen (GLM необязателен, fail-closed). Терминал: Linux `Ctrl+Alt+T`, Windows PowerShell. Команду копируйте целиком (`Ctrl+Shift+V`/правый клик); `pwd`/`Get-Location`: папка с `pyproject.toml`.

`FP_API_KEYS`: клиентский ключ curl/OpenCode; токены провайдеров забирает `freeproxy-auth` (`status`: длина/срок, не токены). Термины: [глоссарий](#глоссарий).

## Шаги

### 1. Окружение

```bash
python3.12 --version
uv --version
git --version
```

Python `3.12.x`, `uv 0.13.x+`, git `2.x`; Chrome/Chromium: Qwen и вход. Debian/Ubuntu: `sudo apt install python3.12 git chromium`; Windows:
`winget install --id Python.Python.3.12 -e`, `winget install --id Git.Git -e`, `winget install --id Google.Chrome -e`. uv:
`curl -LsSf https://astral.sh/uv/install.sh | sh` и `export PATH="$HOME/.local/bin:$PATH"` (Windows PowerShell:
`powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`). Новый терминал: повторить `export PATH`; без Chrome:
Chromium из Playwright (шаг 2).

### 2. Скачайте проект и зависимости

```bash
git clone https://github.com/WorldOfPets/freeProxyOpenAiCompatibility.git
cd freeProxyOpenAiCompatibility
uv sync
uv run playwright install chromium   # не нужно, если установлен Google Chrome
```

В папке `pyproject.toml` и `README.md`; первый `uv sync`: несколько минут.

### 3. Создайте `.env`

`uv run freeproxy-up` (шаг 5) создаёт `.env` с клиентским и admin ключами (`0600`, не печатает). Вручную:

```bash
cp .env.example .env
uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
nano .env
```

Ключ в `FP_API_KEYS=`, `FP_ALLOW_ANONYMOUS=false`, без кавычек/пробелов; клиентский ключ, не токен провайдера. Мастер: `uv run freeproxy-init`.

### 4. Войдите в провайдеры

```bash
uv run freeproxy-auth login all
```

Chrome: вход, тестовое сообщение, возврат в терминал, Enter: CLI заберёт токен и cookies. `login all`: DeepSeek, Qwen, GLM, Arena, Yandex;
GLM после логина fail-closed (`captcha_failed`), Arena экспериментальная. Отдельно: `uv run freeproxy-auth login deepseek`, `login qwen`,
`login yandex` (Yandex: API-ключ и folder ID).

![Страница входа Qwen: вход в браузере, не в терминале](images/getting-started/provider-auth-window.png)

Проверка: `uv run freeproxy-auth status` → `ok, token=... chars`; `not configured`: повторить вход. [auth.md](auth.md).

### 5. Запустите шлюз

```bash
uv run freeproxy-up
```

Создаёт `.env` с ключами, проверяет окружение, поднимает шлюз в фоне (`http://127.0.0.1:8080`; лог/PID `~/.local/state/freeproxy`),
проверяет `/v1/models`. UI и `/admin/*`: admin key; стоп `uv run freeproxy-down`, логи `uv run freeproxy-logs`, передний план
`uv run freeproxy` (`Ctrl+C`). Ожидается `Gateway is up at http://127.0.0.1:8080` или `Uvicorn running on http://127.0.0.1:8080`.

### 6. Проверьте шлюз

```bash
curl -sS http://127.0.0.1:8080/health
curl -sS http://127.0.0.1:8080/readyz
export FP_KEY="<ваш-ключ>"
curl -sS -H "Authorization: Bearer $FP_KEY" http://127.0.0.1:8080/v1/models
```

|Команда|Ожидаемый результат|
|---|---|
|`/health`|`"status":"ok"`|
|`/readyz`|`200` и `"status":"ready"`; `503`: нет живого провайдера|
|`/v1/models`|`"object":"list"` и непустой `data`|

Достаточно одного живого провайдера; `/health`: все из реестра (`providers:7`, включая выключенные yandex, arena, pollinations), `/readyz`: только включённые. Windows: `curl.exe`, `$env:FP_KEY = "<ключ>"`.

## Первое тестовое сообщение

`auto` выбирает провайдера, при ошибке пробует следующего; первый запрос до ~90 с при паузе на captcha/WAF или истёкшую авторизацию (`FP_VERIFICATION_HOLD_SECONDS`).

```bash
curl -sS -H "Authorization: Bearer $FP_KEY" -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"Привет! Ответь одним предложением."}]}' \
  http://127.0.0.1:8080/v1/chat/completions
```

Ожидается `"object":"chat.completion"`, текст в `choices[0].message.content`; `model`: выбранная модель (не `auto`). Поток: `"stream":true`,
`-N` у curl; строки `data: {...}` до `data: [DONE]`. Windows: PowerShell ломает кавычки в `-d`: JSON в файл
`'{"model":"auto","messages":[{"role":"user","content":"Привет!"}]}' | Set-Content -Path "$env:TEMP\fp-body.json" -Encoding UTF8`, затем
`curl.exe -sS -H "Authorization: Bearer $env:FP_KEY" -H "Content-Type: application/json" -d "@$env:TEMP\fp-body.json" http://127.0.0.1:8080/v1/chat/completions`.

UI: `http://127.0.0.1:8080/ui` → **Playground** (admin key). Без ключа только явно: `uv run freeproxy-up --local-ui` очищает
`FP_ADMIN_API_KEY` в `.env` с бэкапом, пишет `FP_LOCAL_UI=1`; откажется при ключе в окружении, без `--force`: на не-loopback хосте или при
`FP_TRUST_PROXY_HEADERS=true`. Общий/проксируемый хост: оставьте ключ; после правки `.env` перезапустите шлюз. [ui.md](ui.md).

![Тестовый чат в Playground: запрос через шлюз, ответ Qwen, провайдер и usage](images/getting-started/test-chat.png)

## OpenCode

Установка OpenCode V2 (если нет):

```bash
curl -fsSL https://opencode.ai/v2/install | bash
export PATH="$HOME/.opencode/bin:$PATH"
opencode --version
```

В корне репозитория `opencode.jsonc`. `uv run freeproxy-opencode` проверит шлюз, подставит `FREEPROXY_API_KEY` из `.env`, запустит OpenCode
(интерактивный терминал; существующий `opencode.jsonc` не перезаписывает, новый из `examples/opencode.jsonc`). Вручную:
`export FREEPROXY_API_KEY="<ваш-ключ>"`, `opencode`. TUI: `/models`; веб: модель над полем → **FreeProxyAPI** → **auto**
(`coding`/`reasoning`: кодинг/reasoning). Другой проект: `uv run freeproxy-setup --agent opencode`. [opencode.md](opencode.md).

![Выбор модели OpenCode: FreeProxyAPI, Auto (GLM → Qwen → DeepSeek → Arena)](images/getting-started/opencode-model-selection.png)

## Если что-то пошло не так

```bash
uv run freeproxy-doctor
uv run freeproxy-auth status
```

`uv: command not found`: новый терминал/PATH; не та папка: `pwd`/`cd freeProxyOpenAiCompatibility`; `Permission denied`: своя папка; порт 8080: [troubleshooting.md](troubleshooting.md).

|Что видите|HTTP|Код|Что делать|
|---:|---|---|---|
|`invalid_api_key`|401|`invalid_api_key`|Ключ ≠ `FP_API_KEYS`: `.env`, кавычки/пробелы; OpenCode — `FREEPROXY_API_KEY`.|
|`provider_not_configured`|503|native, через шлюз часто `auth_required`/`provider_unavailable`|Нет токена: `uv run freeproxy-auth login <провайдер>`, затем `status`.|
|`captcha_failed`|503|native, через шлюз `captcha_required`|Авто-решение GLM captcha не поддерживается: шлюз не выдаёт `captcha_verify_param`. DeepSeek/Qwen/другой.|
|`/readyz` вернул `503`|503|`not_ready`|Ни один провайдер не здоров. `doctor`, `status`, логи; достаточно одного живого.|

`FP_VERIFICATION_MODE=hybrid`/`async`: `503 auth_required`/`captcha_required` с `error.verification` (`reason`/`action`). При непустом
`error.verification.id`: `uv run freeproxy-verify --list`, `uv run freeproxy-verify --session <id>`. GLM HITL обычно не помогает (нет
`captcha_verify_param`). JSON-ошибки: [api.md](api.md).

## Куда дальше

[providers.md](providers.md): провайдеры и модели; [auth.md](auth.md): вход и токены; [opencode.md](opencode.md): OpenCode; [troubleshooting.md](troubleshooting.md): ошибки; [../README.md](../README.md): все команды.

## Глоссарий

Термины: русская проза: русский, код/API/конфиги/CLI: английский идентификатор; первое упоминание: English в скобках; не смешивать «шлюз» и `gateway` в абзаце.

|Термин|English identifier|Значение|
|---|---|---|
|Шлюз|`gateway`|FreeProxyAPI: OpenAI-совместимый вход, проксирует провайдерам.|
|Провайдер|`provider`|Нативный адаптер к веб-чату (GLM, Qwen, DeepSeek) или демо/Arena.|
|Алиас|`alias`|Имя модели шлюза (`auto`, `fast`, `coding`, `reasoning`, `vision`, `arena-ai`) с цепочкой резервных маршрутов.|
|Резервный маршрут (fallback)|`fallback`|Переход алиаса к следующему кандидату до первого байта.|
|Хранилище токенов|`token store`|Файлы токенов и cookies; историческое `auth store` в коде не переименовано.|
|Апстрим|`upstream`|Внешний сервис/веб-чат, куда шлюз отправляет запрос.|
|Нативный провайдер|`native provider`|Встроенный адаптер `src/freeproxy/native/`, без внешнего моста.|
|Клиентский ключ|`client key`|Ключ `FP_API_KEYS` для авторизации в шлюзе; не токен провайдера.|
|Админ-ключ (admin key)|`admin key`|Отдельный ключ `/admin/*`; не равен клиентскому.|
|Верификация|`HITL` (human-in-the-loop)|Ручной шаг: captcha, WAF или вход в браузере; автоматически не обходится.|
|Egress-прокси (egress proxy)|`egress proxy`|Opt-in пул исходящих прокси для запросов к провайдерам.|
|Профиль лимитов (rate-limit profile)|`rate_limit_profile`|Лимиты RPM, суточной квоты и concurrency для клиента или провайдера.|
