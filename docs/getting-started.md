# С нуля: установка и первый запрос

FreeProxyAPI — локальный OpenAI-совместимый шлюз к веб-чатам DeepSeek, Qwen,
GLM, GigaChat и Arena. Инструкция — для Linux (Windows-команды даны вставками);
macOS не проверялся.

> **Секреты.** `.env`, папку `secrets/`, ключи и токены не публикуйте.
> Пароль вводится в браузере, не в терминале.

## Перед началом

- **Терминал и папка:** Linux — `Ctrl+Alt+T`, Windows — PowerShell. Копируйте команду целиком
  (`Ctrl+Shift+V` или правый клик). `pwd`/`Get-Location` должны показывать папку с `pyproject.toml`.
- **Ключи и термины:** `FP_API_KEYS` — клиентский ключ для curl/OpenCode; токены
  провайдеров забирает `freeproxy-auth` (`status` показывает длину и срок, не
  сами токены). alias — короткое имя модели (`auto`); fallback — переход к
  следующему провайдеру; native — провайдер внутри шлюза; HITL — ручная проверка
  captcha/WAF в браузере.

## Что понадобится

| Что | Зачем |
|---|---|
| Python 3.12+ и uv | Окружение и команды проекта; `uv` может поставить Python. |
| Chrome или Chromium | Qwen и вход в провайдеры. |
| Git | Получить код (или ZIP с GitHub). |
| Аккаунт DeepSeek или Qwen | Хотя бы один; GLM необязателен и работает fail-closed. |

## Шаги

### 1. Проверьте Python

```bash
python3.12 --version
```

Нужен `Python 3.12.x`. Если нет — `sudo apt install python3.12` или установите
`uv` (шаг 2) и выполните `uv python install 3.12`. Windows: `py -3.12 --version`;
установка — `winget install --id Python.Python.3.12 -e`.

### 2. Установите uv

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv --version
```

Нужен `uv 0.13.x` или новее; в новом терминале повторите `export PATH`.
Windows PowerShell:
`powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`.

### 3. Проверьте Chrome

Qwen и вход требуют Chrome/Chromium: `sudo apt install chromium` (Windows:
`winget install --id Google.Chrome -e`). Без системного Chrome подойдёт Chromium
из Playwright (шаг 6).

### 4. Проверьте Git

```bash
git --version
```

Нужен `git version 2.x...`; иначе `sudo apt install git` (Windows:
`winget install --id Git.Git -e`) или ZIP с GitHub.

### 5. Скачайте проект

```bash
git clone https://github.com/WorldOfPets/freeProxyOpenAiCompatibility.git
cd freeProxyOpenAiCompatibility
ls
```

В списке должны быть `pyproject.toml` и `README.md`.

### 6. Установите зависимости

```bash
uv sync
uv run playwright install chromium   # не нужно, если установлен Google Chrome
```

Первый `uv sync` может занять несколько минут.

### 7. Создайте `.env`

`uv run freeproxy-up` (шаг 9) сам создаёт `.env` с клиентским и admin ключами
(права `0600`, значения не печатаются). Ручной вариант:

```bash
cp .env.example .env
uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
nano .env
```

Скопируйте ключ в `FP_API_KEYS=`, проверьте `FP_ALLOW_ANONYMOUS=false`; без
кавычек и пробелов. Это клиентский ключ, не токен провайдера. Мастер:
`uv run freeproxy-init`.

### 8. Войдите в провайдеры

```bash
uv run freeproxy-auth login all
```

Откроется Chrome: войдите, отправьте тестовое сообщение, вернитесь в терминал и
нажмите Enter — CLI заберёт токен и cookies. `login all` идёт по очереди
DeepSeek, Qwen, GLM, Arena; GLM после логина всё равно отвечает fail-closed
(`captcha_failed`), Arena экспериментальная. Отдельно:
`uv run freeproxy-auth login deepseek`, `login qwen`, `login yandex` (Yandex
спросит API-ключ и folder ID).

![Пример страницы входа (Qwen): вход происходит в браузере, а не в терминале](images/getting-started/provider-auth-window.png)

Проверьте:

```bash
uv run freeproxy-auth status
```

Нужен `ok, token=... chars`; `not configured` — повторите вход. Подробно:
[auth.md](auth.md).

### 9. Запустите шлюз

```bash
uv run freeproxy-up
```

Команда создаёт `.env` с ключами, проверяет окружение, поднимает шлюз в фоне
(`http://127.0.0.1:8080`; лог и PID — в `~/.local/state/freeproxy`) и проверяет
`/v1/models`. По умолчанию UI и `/admin/*` защищены admin key. Остановка —
`uv run freeproxy-down`, логи — `uv run freeproxy-logs`. Для переднего плана:
`uv run freeproxy` (`Ctrl+C` останавливает). Ожидаемый результат:
`Gateway is up at http://127.0.0.1:8080` или
`Uvicorn running on http://127.0.0.1:8080`.

### 10. Проверьте шлюз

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

`auto` выбирает провайдера и при ошибке пробует следующего. Первый запрос может ждать до ~90 секунд,
если шлюз приостановил его на captcha/WAF или истёкшую авторизацию (`FP_VERIFICATION_HOLD_SECONDS`).

```bash
curl -sS -H "Authorization: Bearer $FP_KEY" -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"Привет! Ответь одним предложением."}]}' \
  http://127.0.0.1:8080/v1/chat/completions
```

Ожидаемый результат: JSON с `"object":"chat.completion"` и текстом в
`choices[0].message.content`; `model` содержит выбранную модель, а не `auto`.
Для потока добавьте `"stream":true` и `-N` у curl; ответ идёт строками
`data: {...}` и заканчивается `data: [DONE]`.

Windows: PowerShell ест кавычки в `-d`, поэтому JSON сначала пишется в файл:

```powershell
'{"model":"auto","messages":[{"role":"user","content":"Привет!"}]}' | Set-Content -Path "$env:TEMP\fp-body.json" -Encoding UTF8
curl.exe -sS -H "Authorization: Bearer $env:FP_KEY" -H "Content-Type: application/json" -d "@$env:TEMP\fp-body.json" http://127.0.0.1:8080/v1/chat/completions
```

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

В корне репозитория уже есть `opencode.jsonc`. `uv run freeproxy-opencode` проверит шлюз, подставит
`FREEPROXY_API_KEY` из `.env` и запустит OpenCode (нужен интерактивный терминал; существующий
`opencode.jsonc` не перезаписывает, новый создаёт из `examples/opencode.jsonc`). Вручную —
`export FREEPROXY_API_KEY="<ваш-ключ>"` и `opencode`. В TUI наберите `/models`; в веб-интерфейсе
нажмите на название модели над полем ввода → **FreeProxyAPI** → **auto** (`coding`/`reasoning` — для
кодинга и reasoning).

![Выбор модели в OpenCode (веб-интерфейс): провайдер FreeProxyAPI и модель Auto (GLM → Qwen → DeepSeek → Arena)](images/getting-started/opencode-model-selection.png)

Для другого проекта — `uv run freeproxy-setup --agent opencode`. Подробно:
[opencode.md](opencode.md).

## Если что-то пошло не так

```bash
uv run freeproxy-doctor
uv run freeproxy-auth status
```

### Базовые ошибки

| Что видите | Что делать |
|---|---|
| `'uv' is not recognized` / `uv: command not found` | Закройте и откройте терминал; переустановите uv и проверьте `PATH`. |
| `No such file or directory` / `не удаётся найти путь` | Не та папка: `pwd`/`Get-Location`, затем `cd freeProxyOpenAiCompatibility`. |
| `Access is denied` / `Permission denied` | Работайте в своей папке, не в `Program Files` и не в `/usr/local`; администратор не нужен. |
| `opencode` не найден / `uv sync` падает на сети | Проверьте `opencode --version` и новый терминал; проверьте интернет/VPN/прокси и повторите `uv sync`. |
| Порт 8080 занят | См. [troubleshooting.md](troubleshooting.md). |

### Ошибки API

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
[opencode.md](opencode.md) — OpenCode; [troubleshooting.md](troubleshooting.md) — ошибки; [../README.md](../README.md) — все команды.

## Проверь себя

| Проверка | Признак успеха |
|---|---|
| Терминал в папке проекта | `pwd`/`Get-Location` показывает `freeProxyOpenAiCompatibility` |
| uv установлен | `uv --version` печатает версию |
| Шлюз запущен | `/health` отвечает `"status":"ok"` |
| Ключ работает | `/v1/models` вернул непустой `data` |
| Первое сообщение | в ответе есть `choices[0].message.content` |
