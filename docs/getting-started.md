# Быстрый старт: первый запуск за пару минут

FreeProxyAPI - локальная программа (шлюз) на вашем компьютере: даёт один API, совместимый с OpenAI. Сначала попробуйте без входа,
браузера и ключей: демо-режим даёт 5 запросов в сутки. Настоящая нейронка (DeepSeek) подключается ниже отдельно.

> Секреты не публикуйте: `.env` и `secrets/` остаются на вашем компьютере. Демо-запросы уходят в публичный Pollinations, не
> отправляйте туда пароли, ключи и личные данные. Подробная ручная установка и глоссарий - [installation.md](installation.md#глоссарий).

## Linux

Нужны только терминал и интернет: права администратора, Chrome и аккаунты не требуются. Команды выполняйте в терминале (`Ctrl+Alt+T`).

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

### 3. Запустите демо

```bash
uv run freeproxy-demo
```

Терминал не закрывайте. Ожидается `Starting FreeProxyAPI in demo mode (loopback only):` и строка
`Uvicorn running on http://127.0.0.1:8080`. Демо слушает только `127.0.0.1`, пускает анонимные запросы и даёт 5 запросов в день.
Запросы идут в публичный Pollinations: не отправляйте секреты и личные данные. Остановить демо - `Ctrl+C`.

### 4. Проверьте запрос во втором терминале

Откройте второй терминал (`Ctrl+Alt+T`) и выполните:

```bash
cd freeProxyOpenAiCompatibility-master
FP_ALLOW_ANONYMOUS=true uv run freeproxy-check --model pollinations/openai-fast
```

Ожидается `Result: gateway answered all checked endpoints.` и четыре `OK` (health, readyz, models, chat). Как открыть чат в OpenCode -
[opencode.md](opencode.md#демо-без-входа-и-ключа-десктопный-opencode).

## Windows

Нужны только PowerShell и интернет: права администратора, Chrome и аккаунты не требуются. Откройте PowerShell из меню «Пуск».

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

### 3. Запустите демо

```powershell
uv run freeproxy-demo
```

Окно не закрывайте. Ожидается `Starting FreeProxyAPI in demo mode (loopback only):` и строка
`Uvicorn running on http://127.0.0.1:8080`. Демо слушает только `127.0.0.1`, пускает анонимные запросы и даёт 5 запросов в день.
Запросы идут в публичный Pollinations: не отправляйте секреты и личные данные. Остановить демо - `Ctrl+C`.

### 4. Проверьте запрос во втором окне PowerShell

Откройте второе окно PowerShell и выполните:

```powershell
cd "$env:USERPROFILE\freeProxyOpenAiCompatibility-master"
$env:FP_ALLOW_ANONYMOUS="true"
uv run freeproxy-check --model pollinations/openai-fast
```

Ожидается `Result: gateway answered all checked endpoints.` и четыре `OK` (health, readyz, models, chat). Это второе окно нужно
только для проверки: перед разделом о DeepSeek закройте его или очистите переменную (`Remove-Item Env:FP_ALLOW_ANONYMOUS`), чтобы
`FP_ALLOW_ANONYMOUS=true` не остался в окружении. Как открыть чат в OpenCode -
[opencode.md](opencode.md#демо-без-входа-и-ключа-десктопный-opencode).

## Если что-то пошло не так

| Что вы видите | Что сделать |
|---|---|
| `uv: command not found` (Linux) или `The term 'uv' is not recognized` (Windows) | Добавьте PATH: Linux - `export PATH="$HOME/.local/bin:$PATH"`; Windows - `$env:Path = "$env:USERPROFILE\.local\bin;$env:Path"`, затем откройте новый терминал ([troubleshooting.md](troubleshooting.md)). |
| Порт 8080 занят | Linux: `FP_PORT=8081 uv run freeproxy-demo`, затем `FP_ALLOW_ANONYMOUS=true uv run freeproxy-check --base-url http://127.0.0.1:8081 --model pollinations/openai-fast`; Windows: `$env:FP_PORT=8081; uv run freeproxy-demo`, затем `$env:FP_ALLOW_ANONYMOUS="true"; uv run freeproxy-check --base-url http://127.0.0.1:8081 --model pollinations/openai-fast` ([troubleshooting.md](troubleshooting.md)). |
| `429` или закончилась квота | Демо даёт 5 запросов в UTC-сутки на анонимного клиента. Перезапустите `uv run freeproxy-demo` или подождите следующий день; для постоянной работы подключите DeepSeek ниже ([troubleshooting.md](troubleshooting.md)). |
| `FreeProxyAPI started, but no provider is authorized yet` или `not configured`/`401` | Это про настоящий шлюз: выполните `uv run freeproxy-auth login deepseek`, затем `uv run freeproxy-up` ([auth.md](auth.md), [troubleshooting.md](troubleshooting.md)). |
| Chrome не открылся или `browser_unavailable` | `uv run playwright install chromium`; на минимальном Linux ещё `uv run playwright install-deps chromium`, затем повторите вход ([auth.md](auth.md), [troubleshooting.md](troubleshooting.md)). |

Больше ошибок и диагностика - [troubleshooting.md](troubleshooting.md), вход и токены - [auth.md](auth.md).

## Подключить настоящую нейронку (DeepSeek)

Сначала остановите демо: `Ctrl+C` в первом терминале. Понадобятся Chrome или Chromium (если Chrome нет:
`uv run playwright install chromium`) и аккаунт DeepSeek. Вход ручной: откроется Chrome, войдите в DeepSeek, откройте чат и
отправьте тестовое сообщение (например, `ok`), затем вернитесь в терминал и нажмите Enter. Токен и cookies сохранятся в `secrets/`.

```bash
uv run freeproxy-auth login deepseek
uv run freeproxy-up
```

`freeproxy-up` поднимает шлюз в фоне. На свежем `.env` он по умолчанию включает локальный UI без admin-ключа на loopback и
открывает `http://127.0.0.1:8080/ui` (если браузер не открылся, откройте адрес сами); существующий реальный `FP_ADMIN_API_KEY` в
`.env` сохраняется. Остановить шлюз - `uv run freeproxy-down`, посмотреть логи - `uv run freeproxy-logs`. Подробности - [ui.md](ui.md).

```bash
uv run freeproxy-check --model deepseek/deepseek-chat
uv run freeproxy-opencode --model freeproxy/deepseek-chat
```

Ожидается `Result: gateway answered all checked endpoints.` Для `freeproxy-opencode` нужен установленный OpenCode V2: установка и
настройка - [opencode.md](opencode.md).

Демо ставит корневой `opencode.jsonc` на демо-конфиг. Если раньше у вас был свой `opencode.jsonc`, демо сохранило его в
`opencode.jsonc.normal-backup-*`: верните самый свежий бэкап на место `opencode.jsonc`. Иначе запустите
`uv run freeproxy-opencode --force --model freeproxy/deepseek-chat`: без `--force` лаунчер существующий конфиг не перезаписывает, с
`--force` копирует `examples/opencode.jsonc` и сохраняет старый файл в бэкап.
Вход, ручная установка и частые ошибки - [auth.md](auth.md), [installation.md](installation.md), [opencode.md](opencode.md),
[troubleshooting.md](troubleshooting.md).

## Если нужен Qwen

Qwen необязателен и работает через тот же Chrome/Chromium и ручной вход:

```bash
uv run freeproxy-auth login qwen
```

![Страница входа Qwen: вход в браузере, не в терминале](images/getting-started/provider-auth-window.png)

Если шлюз уже запущен и профиль занят, остановите его (`uv run freeproxy-down`), повторите вход и снова запустите `uv run freeproxy-up`.
Подробности - [auth.md](auth.md), [troubleshooting.md](troubleshooting.md).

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
