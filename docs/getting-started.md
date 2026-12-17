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

Ожидается `Gateway is up at http://127.0.0.1:8080.`; свежий loopback-запуск по умолчанию готовит keyless UI (пишет `FP_LOCAL_UI=1`) и
открывает `http://127.0.0.1:8080/ui` в браузере — если браузер не открылся, откройте URL вручную. Существующий реальный
`FP_ADMIN_API_KEY` в `.env` сохраняется (`--force-env` ротирует его, сохраняя admin-защиту); для keyless — `uv run freeproxy-up --keyless-ui`.
Остановить шлюз — `uv run freeproxy-down`, посмотреть логи — `uv run freeproxy-logs`.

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

Ожидается `Gateway is up at http://127.0.0.1:8080.`; свежий loopback-запуск по умолчанию готовит keyless UI (пишет `FP_LOCAL_UI=1`) и
открывает `http://127.0.0.1:8080/ui` в браузере — если браузер не открылся, откройте URL вручную. Существующий реальный
`FP_ADMIN_API_KEY` в `.env` сохраняется (`--force-env` ротирует его, сохраняя admin-защиту); для keyless — `uv run freeproxy-up --keyless-ui`.
Остановить шлюз — `uv run freeproxy-down`, посмотреть логи — `uv run freeproxy-logs`.

### 5. Проверьте первый запрос

```powershell
uv run freeproxy-check --model deepseek/deepseek-chat
```

Ожидается `Result: gateway answered all checked endpoints.` — шлюз ответил на три служебные проверки и тестовый запрос в чат.

## Веб-интерфейс и чат

`uv run freeproxy-up` на свежем `.env`/пустом `FP_ADMIN_API_KEY` на безопасном loopback по умолчанию готовит keyless UI: очищает
сгенерированный/пустой admin key (с бэкапом для существующего файла), записывает `FP_LOCAL_UI=1` и после успешного запуска автоматически
открывает `http://127.0.0.1:8080/ui` в браузере; если браузер не открылся — откройте URL вручную. Существующий реальный `FP_ADMIN_API_KEY`
**сохраняется** (бэкап не создаётся, keyless не включается) до явного `uv run freeproxy-up --keyless-ui`, который очищает ключ с бэкапом
и пишет `FP_LOCAL_UI=1`; `--force-env` с существующим реальным admin key ротирует его и сохраняет admin-защиту. Первая кнопка в верхнем меню — акцентная **«Чат»** (бывший Playground, маршрут `/ui/playground`).
Ответы ассистента в чате рендерят безопасный базовый markdown: `**жирный**`, `__жирный__`, `*курсив*`, `_курсив_` (включая вложенные
комбинации и `***`); HTML-теги, inline-скрипты и ссылки не интерпретируются, сообщения пользователя показываются как plain text. Копирование
ответа и история в `sessionStorage` хранят исходный текст.

Для админ-ключа оставьте/задайте `FP_ADMIN_API_KEY` и `FP_LOCAL_UI=false` и запускайте `uv run freeproxy` напрямую (или существующий
реальный ключ сохранится и в `freeproxy-up`). На небезопасном не-loopback хосте или при `FP_TRUST_PROXY_HEADERS=true` keyless по
умолчанию не включается: `freeproxy-up` печатает WARNING, запускает gateway и сохраняет admin-настройки; `--keyless-ui` там без `--force`
откажется. `--keyless-ui` также отказывает при непустом `FP_ADMIN_API_KEY` в окружении процесса или явном ложном `FP_LOCAL_UI`. Ключ в
окружении процесса оставляет gateway защищённым и admin-настройки `.env` не меняет. Один и тот же хост reverse proxy не определяется,
поэтому на общем или проксируемом хосте admin key обязателен. Подробнее: [ui.md](ui.md).

## Если что-то пошло не так

| Что вы видите | Что сделать |
|---|---|
| `uv: command not found` (Linux) или `The term 'uv' is not recognized` (Windows) | Linux: `export PATH="$HOME/.local/bin:$PATH"`; Windows: `$env:Path = "$env:USERPROFILE\.local\bin;$env:Path"` ([troubleshooting.md](troubleshooting.md)). |
| `FreeProxyAPI started, but no provider is authorized yet` | Выполните `uv run freeproxy-auth login deepseek` (или `login qwen`) и снова запустите `uv run freeproxy-up`. |
| `not configured` или `401` | Повторите `uv run freeproxy-auth login deepseek`; проверьте вход ([auth.md](auth.md), [troubleshooting.md](troubleshooting.md)). |
| `provider_not_configured` | `uv run freeproxy-auth login <провайдер>`; ошибка non-parkable: запрос не ждёт 90 c и не создаёт HITL-сессию, сразу fallback или `503`. |
| Qwen `503 browser_unavailable` | `uv run playwright install chromium` или установите Google Chrome; это не HITL-сигнал. |
| `login qwen`: профиль уже используется / `SingletonLock: File exists` | Профиль занят запущенным gateway или окном Chrome: `uv run freeproxy-down`, затем `uv run freeproxy-auth login qwen` и `uv run freeproxy-up`. Для HITL — `freeproxy-verify --provider qwen`; устаревший lock CLI очищает сам. |
| `Providers config not found` | Запустите из корня проекта или задайте `FP_PROVIDERS_FILE=config/providers.json`. |
| `503` / `not_ready` | `uv run freeproxy-doctor` (включая реальный пробный запуск браузера), `uv run freeproxy-auth status`; [troubleshooting.md](troubleshooting.md). |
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

Профиль `secrets/browser/qwen` общий с запущенным шлюзом: если gateway уже использовал Qwen-браузер или открыто другое окно с этим
профилем, `login qwen` выдаст понятную ошибку с PID. Остановите шлюз (`uv run freeproxy-down`), повторите вход и запустите `uv run
freeproxy-up`; для HITL используйте `uv run freeproxy-verify --provider qwen` (он сам освобождает и возвращает профиль). Устаревший lock
`SingletonLock` CLI очищает автоматически. `login all` авторизует DeepSeek, Qwen и GLM; Arena (`login arena`) и Yandex (`login yandex`) —
только явно.

Вход по умолчанию использует системный Chrome. `uv run freeproxy-auth --browser playwright login qwen` или
`FP_AUTH_BROWSER_CHANNEL=playwright` (env-алиас `bundled`) запускает bundled Chromium через Playwright, пропуская системный Chrome; нужен
`uv run playwright install chromium`. Automation-браузер Playwright может не пройти Qwen Access Verification/капчу, поэтому включайте режим
осознанно; `--browser chromium` лишь предпочитает системный Chromium и не форсирует Playwright ([auth.md](auth.md)).
`FP_AUTH_BROWSER_CHANNEL` валидируется runtime (допустимы `chrome`/`chromium`/`playwright`/`bundled`, иначе ошибка значения; doctor
предупреждает о неизвестном канале); отсутствующий или неисполняемый (включая каталог) `FP_AUTH_CHROME_PATH` игнорируется с откатом на
автоопределение/bundled, doctor выводит WARN `ignored, runtime falls back to auto-detected browsers`.

## Подключите агента

```bash
uv run freeproxy-opencode
# или для Codex:
uv run freeproxy-setup --agent codex --yes
```

Ключ клиента подставляется автоматически (лаунчер передаёт его процессу, а `freeproxy-setup` пишет в конфиг агента только имя переменной
`FREEPROXY_API_KEY`, не значение). Список остальных агентов: `uv run freeproxy-setup --list` ([opencode.md](opencode.md),
[agents.md](agents.md)).

## Продвинутое

- [installation.md](installation.md) — подробная ручная установка, `.env`, все команды и глоссарий.
- [providers.md](providers.md) — провайдеры, модели и алиасы.
- [configuration.md](configuration.md) — переменные окружения и `config/providers.json`.
- [opencode.md](opencode.md) — подключение OpenCode.
- [auth.md](auth.md) — вход, токены и очистка.
- [api.md](api.md) — HTTP API и примеры curl.
- [ui.md](ui.md) — локальный UI: «Чат» (бывший Playground), провайдеры и логи.
- [egress-proxy.md](egress-proxy.md) — исходящие прокси для запросов к провайдерам.
- [troubleshooting.md](troubleshooting.md) — диагностика и частые ошибки.

Сверено с текущим `master`: 2026-12-17.
