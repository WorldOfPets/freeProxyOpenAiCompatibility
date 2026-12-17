# Быстрый старт: первый запуск за пару минут

FreeProxyAPI - локальная программа (шлюз) на вашем компьютере: даёт один API, совместимый с OpenAI. Эта страница за 4 шага
доведёт вас до первого чата с настоящей нейросетью DeepSeek. Понадобятся Chrome или Chromium и аккаунт DeepSeek.

> Секреты не публикуйте: `.env` и `secrets/` остаются на вашем компьютере. Подробная ручная установка и глоссарий -
> [installation.md](installation.md#глоссарий).

## Linux

Нужны терминал, интернет и Chrome/Chromium. Команды выполняйте в терминале (`Ctrl+Alt+T`). Права администратора нужны только для
системных библиотек Playwright на минимальном Linux, если Chrome не установлен.

### 1. Установите `uv`

`uv` - менеджер Python-окружений: сам скачает нужный Python.

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
```

### 2. Скачайте проект и установите зависимости

```bash
curl -fL https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/archive/refs/heads/master.tar.gz | tar xz
cd freeProxyOpenAiCompatibility-master
uv sync
```

### 3. Войдите в DeepSeek

Если Google Chrome уже установлен, сразу запустите вход:

```bash
uv run freeproxy-auth login deepseek
```

Если Chrome нет, сначала поставьте Chromium:

```bash
uv run playwright install chromium
```

На минимальном Linux может понадобиться `uv run playwright install-deps chromium` ([auth.md](auth.md), [troubleshooting.md](troubleshooting.md)).
Откроется Chrome. Войдите в DeepSeek, откройте чат и отправьте тестовое сообщение (например, `ok`), затем вернитесь в терминал и
нажмите Enter. Токен и cookies сохранятся в `secrets/`.

### 4. Запустите шлюз и напишите в чат

```bash
uv run freeproxy-up
```

Ожидается `Gateway is up at http://127.0.0.1:8080.`. На свежем `.env` на безопасном loopback команда включает локальный UI без
admin-ключа и открывает `http://127.0.0.1:8080/ui` в браузере (если браузер не открылся, откройте адрес сами); существующий
реальный `FP_ADMIN_API_KEY` в `.env` сохраняется. Откроется «Чат»: напишите сообщение и получите ответ. Остановить шлюз -
`uv run freeproxy-down`, посмотреть логи - `uv run freeproxy-logs`. Подробности - [ui.md](ui.md).

Проверить шлюз и модель можно так:

```bash
uv run freeproxy-check --model deepseek/deepseek-chat
```

Ожидается `Result: gateway answered all checked endpoints.`.

## Windows

Нужны PowerShell, интернет и Chrome/Chromium; права администратора не нужны. Откройте PowerShell из меню «Пуск».

### 1. Установите `uv`

`uv` - менеджер Python-окружений: сам скачает нужный Python.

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
```

### 3. Войдите в DeepSeek

Если Google Chrome уже установлен, сразу запустите вход:

```powershell
uv run freeproxy-auth login deepseek
```

Если Chrome нет, сначала поставьте Chromium:

```powershell
uv run playwright install chromium
```

Откроется Chrome. Войдите в DeepSeek, откройте чат и отправьте тестовое сообщение (например, `ok`), затем вернитесь в терминал и
нажмите Enter. Токен и cookies сохранятся в `secrets/`.

### 4. Запустите шлюз и напишите в чат

```powershell
uv run freeproxy-up
```

Ожидается `Gateway is up at http://127.0.0.1:8080.`. На свежем `.env` на безопасном loopback команда включает локальный UI без
admin-ключа и открывает `http://127.0.0.1:8080/ui` в браузере (если браузер не открылся, откройте адрес сами); существующий
реальный `FP_ADMIN_API_KEY` в `.env` сохраняется. Откроется «Чат»: напишите сообщение и получите ответ. Остановить шлюз -
`uv run freeproxy-down`, посмотреть логи - `uv run freeproxy-logs`. Подробности - [ui.md](ui.md).

Проверить шлюз и модель можно так:

```powershell
uv run freeproxy-check --model deepseek/deepseek-chat
```

Ожидается `Result: gateway answered all checked endpoints.`.

## Если что-то пошло не так

| Что вы видите | Что сделать |
|---|---|
| `uv: command not found` (Linux) или `The term 'uv' is not recognized` (Windows) | Добавьте PATH: Linux - `export PATH="$HOME/.local/bin:$PATH"`; Windows - `$env:Path = "$env:USERPROFILE\.local\bin;$env:Path"`, затем откройте новый терминал ([troubleshooting.md](troubleshooting.md)). |
| Порт 8080 занят | Запустите `uv run freeproxy-up --port 8081` и проверьте `uv run freeproxy-check --base-url http://127.0.0.1:8081 --model deepseek/deepseek-chat` ([troubleshooting.md](troubleshooting.md)). |
| `FreeProxyAPI started, but no provider is authorized yet` или `not configured`/`401` | Выполните `uv run freeproxy-auth login deepseek`, затем `uv run freeproxy-up` ([auth.md](auth.md), [troubleshooting.md](troubleshooting.md)). |
| Chrome не открылся или `browser_unavailable` | `uv run playwright install chromium`; на минимальном Linux ещё `uv run playwright install-deps chromium`, затем повторите вход ([auth.md](auth.md), [troubleshooting.md](troubleshooting.md)). |
| `503` или `not_ready` | `uv run freeproxy-doctor` и `uv run freeproxy-auth status` ([troubleshooting.md](troubleshooting.md)). |

Больше ошибок и диагностика - [troubleshooting.md](troubleshooting.md), вход и токены - [auth.md](auth.md).

## Если нужен Qwen

Qwen необязателен и работает через тот же Chrome/Chromium и ручной вход:

```bash
uv run freeproxy-auth login qwen
```

![Страница входа Qwen: вход в браузере, не в терминале](images/getting-started/provider-auth-window.png)

Если шлюз уже запущен и профиль занят, остановите его (`uv run freeproxy-down`), повторите вход и снова запустите `uv run freeproxy-up`.
Подробности - [auth.md](auth.md), [troubleshooting.md](troubleshooting.md).

## Подключить OpenCode

Если нужен OpenCode, установите OpenCode V2 (команды установки - [opencode.md](opencode.md#быстрый-запуск)) и запустите:

```bash
uv run freeproxy-opencode --model freeproxy/deepseek-chat
```

Ключ клиента подставляется автоматически: лаунчер передаёт его процессу, а `opencode.jsonc` хранит только имя переменной
`FREEPROXY_API_KEY`, не значение. Установка, конфиг и частые ошибки - [opencode.md](opencode.md).

## Продвинутое

- [installation.md](installation.md) - подробная ручная установка, `.env`, все команды и глоссарий.
- [providers.md](providers.md) - провайдеры, модели и алиасы.
- [configuration.md](configuration.md) - переменные окружения и `config/providers.json`.
- [opencode.md](opencode.md) - подключение OpenCode.
- [auth.md](auth.md) - вход, токены и очистка.
- [api.md](api.md) - HTTP API и примеры curl.
- [ui.md](ui.md) - локальный UI: «Чат» (бывший Playground), провайдеры и логи.
- [egress-proxy.md](egress-proxy.md) - исходящие прокси для запросов к провайдерам.
- [troubleshooting.md](troubleshooting.md) - диагностика и частые ошибки.

Сверено с текущим `master`: 2026-12-17.
