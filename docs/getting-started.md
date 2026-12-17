# Быстрый старт: установка и первый запрос

FreeProxyAPI — локальный шлюз (программа на вашем компьютере), который даёт один API, совместимый с OpenAI, к веб-чатам и официальным
API провайдеров. Ниже — один путь для первого запуска через DeepSeek: понадобятся Chrome или Chromium и аккаунт DeepSeek. Qwen
подключается отдельно в [конце страницы](#если-нужен-qwen).

> Секреты не публикуйте: `.env` и `secrets/` остаются на вашем компьютере. Подробная ручная установка и глоссарий — [installation.md](installation.md#глоссарий).

## Linux

Нужны терминал, интернет и Chrome/Chromium; команды открываются в терминале (`Ctrl+Alt+T`). Права администратора нужны только
для системных библиотек Playwright на минимальном Linux (`uv run playwright install-deps chromium`).

### 1. Установите `uv`

`uv` — менеджер Python-окружений: сам скачает нужный Python.

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
```

### 2. Скачайте проект и установите зависимости

```bash
curl -fL https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/archive/refs/heads/master.tar.gz | tar xz
cd freeProxyOpenAiCompatibility-master
uv sync
uv run playwright install chromium   # не нужно, если установлен Google Chrome
```

Если Playwright не запускается из-за системных библиотек: `uv run playwright install-deps chromium`.

### 3. Войдите в DeepSeek

Откроется Chrome. Войдите в DeepSeek, откройте чат и отправьте тестовое сообщение (например, `ok`), затем вернитесь в терминал и нажмите Enter — токен и cookies сохранятся в `secrets/`.

```bash
uv run freeproxy-auth login deepseek
```

### 4. Запустите шлюз

```bash
uv run freeproxy-up
```

Ожидается `Gateway is up at http://127.0.0.1:8080.`. Остановить шлюз — `uv run freeproxy-down`, посмотреть логи — `uv run freeproxy-logs`.

### 5. Проверьте первый запрос

```bash
uv run freeproxy-check --model deepseek/deepseek-chat
```

Ожидается `Result: gateway answered all checked endpoints.` — шлюз ответил на три служебные проверки и тестовый запрос в чат.

## Windows

Нужны PowerShell, интернет и Chrome/Chromium; права администратора не нужны. Откройте PowerShell из меню «Пуск».

### 1. Установите `uv`

`uv` — менеджер Python-окружений: сам скачает нужный Python.

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
$env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
```

### 2. Скачайте проект и установите зависимости

```powershell
curl.exe -fL "https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/archive/refs/heads/master.zip" -o "$env:TEMP\fp.zip"
Expand-Archive "$env:TEMP\fp.zip" -DestinationPath "$env:USERPROFILE" -Force
cd "$env:USERPROFILE\freeProxyOpenAiCompatibility-master"
uv sync
uv run playwright install chromium   # не нужно, если установлен Google Chrome
```

### 3. Войдите в DeepSeek

Откроется Chrome. Войдите в DeepSeek, откройте чат и отправьте тестовое сообщение (например, `ok`), затем вернитесь в терминал и нажмите Enter — токен и cookies сохранятся в `secrets/`.

```powershell
uv run freeproxy-auth login deepseek
```

### 4. Запустите шлюз

```powershell
uv run freeproxy-up
```

Ожидается `Gateway is up at http://127.0.0.1:8080.`. Остановить шлюз — `uv run freeproxy-down`, посмотреть логи — `uv run freeproxy-logs`.

### 5. Проверьте первый запрос

```powershell
uv run freeproxy-check --model deepseek/deepseek-chat
```

Ожидается `Result: gateway answered all checked endpoints.` — шлюз ответил на три служебные проверки и тестовый запрос в чат.

## Если что-то пошло не так

| Что вы видите | Что сделать |
|---|---|
| `uv: command not found` (Linux) или `The term 'uv' is not recognized` (Windows) | Linux: `export PATH="$HOME/.local/bin:$PATH"`; Windows: `$env:Path = "$env:USERPROFILE\.local\bin;$env:Path"` ([troubleshooting.md](troubleshooting.md)). |
| `not configured` или `401` | Повторите `uv run freeproxy-auth login deepseek`; проверьте вход ([auth.md](auth.md), [troubleshooting.md](troubleshooting.md)). |
| `503` / `not_ready` | `uv run freeproxy-doctor`, `uv run freeproxy-auth status`; [troubleshooting.md](troubleshooting.md). |
| Chrome не открылся | `uv run playwright install chromium`; на минимальном Linux — `uv run playwright install-deps chromium`; затем повторите `login deepseek` ([auth.md](auth.md), [troubleshooting.md](troubleshooting.md)). |
| `captcha_failed` | GLM не решает captcha (fail-closed); Arena — ручная проверка (`uv run freeproxy-verify --provider arena`); используйте DeepSeek или [Если нужен Qwen](#если-нужен-qwen) ([troubleshooting.md](troubleshooting.md)). |

Порт 8080 занят: `uv run freeproxy-up --port 8081`, затем `uv run freeproxy-check --base-url http://127.0.0.1:8081 --model deepseek/deepseek-chat`
([troubleshooting.md](troubleshooting.md)). Полный список ошибок и диагностика — [troubleshooting.md](troubleshooting.md).

## Если нужен Qwen

Qwen работает через тот же Chrome/Chromium и ручную проверку; для первого запуска это необязательно:

```bash
uv run freeproxy-auth login qwen
```

![Страница входа Qwen: вход в браузере, не в терминале](images/getting-started/provider-auth-window.png)

## Продвинутое

- [installation.md](installation.md) — подробная ручная установка, `.env`, все команды и глоссарий.
- [providers.md](providers.md) — провайдеры, модели и алиасы.
- [configuration.md](configuration.md) — переменные окружения и `config/providers.json`.
- [opencode.md](opencode.md) — подключение OpenCode.
- [auth.md](auth.md) — вход, токены и очистка.
- [api.md](api.md) — HTTP API и примеры curl.
- [ui.md](ui.md) — локальная веб-панель Playground, провайдеры и логи.
- [egress-proxy.md](egress-proxy.md) — исходящие прокси для запросов к провайдерам.
- [troubleshooting.md](troubleshooting.md) — диагностика и частые ошибки.

Сверено с текущим `master`: 2026-12-17.
