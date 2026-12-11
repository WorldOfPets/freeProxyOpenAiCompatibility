# С нуля: установка и первый запрос

FreeProxyAPI — локальный OpenAI-совместимый шлюз к веб-чатам DeepSeek, Qwen,
GLM, GigaChat и Arena. Клиент думает, что говорит с OpenAI; шлюз переводит
запрос в чат провайдера. Нужен Windows или Linux, 10-20 минут и аккаунт
DeepSeek или Qwen.

Инструкция для Windows и Linux. macOS не проверялся: команды Linux обычно
подходят, но Chrome/Playwright могут настраиваться иначе.

> **Секреты.** `.env`, папку `secrets/`, ключи и токены не публикуйте.
> Пароль вводится в браузере, не в терминале.

## Перед началом

- **Терминал** — окно для команд. Windows: «Пуск» → `Windows PowerShell` или
  `Терминал`. Linux: `Ctrl+Alt+T`.
- **Команда** — скопируйте серый блок целиком, вставьте и нажмите Enter.
  Вставка: Windows PowerShell — правый клик или `Ctrl+Shift+V`; Linux —
  `Ctrl+Shift+V`.
- **Папка и путь** — команды работают в текущей папке. Проверить:
  `Get-Location` (Windows) или `pwd` (Linux).
- **Перейти в папку:** `cd freeProxyOpenAiCompatibility`. **Показать файлы:**
  `dir` (Windows) или `ls` (Linux). Нет файлов проекта — вы не в той папке.
- **Ожидаемый вывод** — версия, `ok`, `ready` или JSON с нужными полями;
  точный текст может отличаться. Первый `uv sync` может занять несколько минут.
- **Клиентский ключ** (`FP_API_KEYS`) — пароль для curl/OpenCode. **Токены
  провайдеров** — отдельные пароли DeepSeek/Qwen/GLM, их забирает
  `freeproxy-auth`; `status` показывает длину и срок, не сами токены.
- **Термины:** alias — короткое имя модели (`auto`); fallback — переход к
  следующему провайдеру; native — провайдер внутри шлюза; HITL — ручная
  проверка captcha/WAF в браузере.
- **Провайдер** — сервис (DeepSeek, Qwen, GLM, GigaChat, Arena).
- **Шлюз** — переводчик между OpenAI API и чатами провайдеров.

## Что понадобится

| Что | Зачем |
|---|---|
| Python 3.12+ | На нём работает шлюз; `uv` может поставить его сам. |
| uv | Окружение и команды проекта. |
| Chrome или Chromium | Qwen и вход в провайдеры. |
| Git или ZIP | Получить код. |
| Аккаунт DeepSeek или Qwen | Хотя бы один. GLM необязателен и работает fail-closed: автоматическое решение captcha не поддерживается. GigaChat и Arena необязательны. |

## Windows PowerShell

### 1. Проверьте Python

```powershell
py -3.12 --version
```

Должно получиться: `Python 3.12.x`. Если не найдено, установите:

```powershell
winget install --id Python.Python.3.12 -e
```

Закройте и откройте PowerShell, повторите проверку. Если `python` открывает
Microsoft Store — это заглушка; используйте `py -3.12` или переустановите
Python с python.org и галочкой «Add python.exe to PATH».

### 2. Установите uv

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Закройте и откройте PowerShell, затем проверьте:

```powershell
uv --version
```

Должно получиться: `uv 0.13.x` или новее. Если `uv` не найден — см. строку
`uv` в базовых ошибках.

### 3. Проверьте Chrome

Если Chrome нет:

```powershell
winget install --id Google.Chrome -e
```

Должно получиться: Chrome открывается. Без Chrome подойдёт Chromium из
Playwright (шаг 6).

### 4. Проверьте Git

```powershell
git --version
```

Должно получиться: `git version 2.x...`. Если не найдено:

```powershell
winget install --id Git.Git -e
```

Закройте и откройте PowerShell, повторите. Без Git скачайте ZIP с GitHub.

### 5. Скачайте проект

```powershell
git clone https://github.com/WorldOfPets/freeProxyOpenAiCompatibility.git
cd freeProxyOpenAiCompatibility
dir
```

Должно получиться: в `dir` есть `pyproject.toml` и `README.md`.

### 6. Установите зависимости

```powershell
uv sync
uv run playwright install chromium
```

Должно получиться: `Checked ... packages` или `Installed ... packages`, без
`error`. Chromium нужен, только если Chrome не установлен.

### 7. Создайте `.env`

```powershell
Copy-Item .env.example .env
uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
notepad .env
```

Скопируйте ключ в `FP_API_KEYS=`. Проверьте, что
`FP_ALLOW_ANONYMOUS=false` уже есть. Без кавычек и пробелов; сохраните
`Ctrl+S`. Это клиентский ключ, не токен провайдера.

Должно получиться: в `.env` есть ваш ключ, файл сохранён.

Быстрее: `uv run freeproxy-up` создаст `.env` и запустит шлюз, но не печатает
ключи — откройте `.env` и скопируйте `FP_API_KEYS` (и `FP_ADMIN_API_KEY`). Вход
в провайдеры всё равно нужен.

### 8. Войдите в провайдеры

```powershell
uv run freeproxy-auth login all
```

Chrome откроется: войдите, отправьте тестовое сообщение, вернитесь и нажмите
Enter — CLI заберёт токен и cookies. `login all` идёт по очереди DeepSeek,
Qwen, GLM, Arena; GLM после логина всё равно отвечает fail-closed
(`captcha_failed`), Arena экспериментальная.

Если нужны не все сервисы:

DeepSeek:

```powershell
uv run freeproxy-auth login deepseek
```

Qwen:

```powershell
uv run freeproxy-auth login qwen
```

![Пример страницы входа (Qwen): вход происходит в браузере, а не в терминале](images/getting-started/provider-auth-window.png)

Проверьте:

```powershell
uv run freeproxy-auth status
```

Должно получиться: `ok, token=... chars`. Если `not configured` — повторите
вход. Путь может быть `secrets/tokens.json` или `secrets\tokens.json`.

![Статус провайдеров: «настроен» = сохранены нужные креды (у DeepSeek/Qwen/GLM токен, у Arena cookies); пустые cookies у токен-провайдеров — норма.](images/getting-started/provider-status.png)

В новом интерфейсе пять строк: Yandex необязателен, для этой инструкции
достаточно deepseek/qwen/glm/arena; бейдж «настроен» означает, что сохранены
нужные креды: токен или cookies.

### 9. Запустите шлюз

```powershell
uv run freeproxy
```

Должно получиться: `Uvicorn running on http://127.0.0.1:8080`. Окно не
закрывайте; `Ctrl+C` останавливает шлюз.

### 10. Проверьте шлюз

```powershell
curl.exe http://127.0.0.1:8080/health
curl.exe http://127.0.0.1:8080/readyz
$env:FP_KEY = "<ваш-ключ>"
curl.exe -H "Authorization: Bearer $env:FP_KEY" http://127.0.0.1:8080/v1/models
```

| Команда | Должно получиться |
|---|---|
| `/health` | `"status":"ok"` |
| `/readyz` | `200` и `"status":"ready"`; `503` — см. ошибки |
| `/v1/models` | `"object":"list"` и непустой `data` |

`/readyz` перечисляет все включённые провайдеры; `ok` показывает, какие
здоровы. Список моделей начинается с alias'ов, затем идут модели всех
включённых провайдеров, даже если токен ещё не настроен. Пример `/health`:
`{"status":"ok","service":"FreeProxyAPI","version":"0.1.0","environment":"local","uptime_seconds":1.19,"providers":7}`.
`/health` считает всех провайдеров из реестра, включая выключенные по умолчанию
yandex, arena и pollinations, поэтому там `providers:7`; `/readyz` перечисляет
только включённых и их здоровье, поэтому по умолчанию там 4 (Yandex
добавится, когда настроите его ключ).

```json
{"id":"auto","object":"model","created":0,"owned_by":"freeproxy","provider":"auto","routing":["glm/glm-5.3-flash","qwen/qwen3.7-max","deepseek/deepseek-chat"]}
```

## Linux (bash)

### 1. Проверьте Python

```bash
python3.12 --version
```

Должно получиться: `Python 3.12.x`. Если не найдено: поставьте uv (шаг 2) и
выполните `uv python install 3.12`; на Debian/Ubuntu также подойдёт
`sudo apt install python3.12`.

### 2. Установите uv

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Перезапустите терминал и проверьте:

```bash
uv --version
```

Должно получиться: `uv 0.13.x` или новее. Если `uv` не найден — см. строку
`uv` в базовых ошибках.

### 3. Проверьте Chrome

Если Chrome нет:

```bash
sudo apt install chromium
```

Должно получиться: Chrome или Chromium открывается. Без него подойдёт
Chromium из Playwright (шаг 6).

### 4. Проверьте Git

```bash
git --version
```

Должно получиться: `git version 2.x...`. Если не найдено:

```bash
sudo apt install git
```

Повторите `git --version`. Без Git скачайте ZIP с GitHub.

### 5. Скачайте проект

```bash
git clone https://github.com/WorldOfPets/freeProxyOpenAiCompatibility.git
cd freeProxyOpenAiCompatibility
ls
```

Должно получиться: в `ls` есть `pyproject.toml` и `README.md`.

### 6. Установите зависимости

```bash
uv sync
uv run playwright install chromium
```

Должно получиться: `Checked ... packages` или `Installed ... packages`, без
`error`. Chromium нужен, только если Chrome/Chromium не установлен.

### 7. Создайте `.env`

```bash
cp .env.example .env
uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
nano .env
```

Скопируйте ключ в `FP_API_KEYS=`. Проверьте, что
`FP_ALLOW_ANONYMOUS=false` уже есть. Без кавычек и пробелов; сохраните
`Ctrl+O`, затем `Ctrl+X`. Это клиентский ключ, не токен провайдера.

Должно получиться: в `.env` есть ваш ключ, файл сохранён.

Быстрее: `uv run freeproxy-up` создаст `.env` и запустит шлюз, но не печатает
ключи — откройте `.env` и скопируйте `FP_API_KEYS` (и `FP_ADMIN_API_KEY`). Вход
в провайдеры всё равно нужен.

### 8. Войдите в провайдеры

```bash
uv run freeproxy-auth login all
```

Chrome откроется: войдите, отправьте тестовое сообщение, вернитесь и нажмите
Enter — CLI заберёт токен и cookies. `login all` идёт по очереди DeepSeek,
Qwen, GLM, Arena; GLM после логина всё равно отвечает fail-closed
(`captcha_failed`), Arena экспериментальная.

Если нужны не все сервисы:

DeepSeek:

```bash
uv run freeproxy-auth login deepseek
```

Qwen:

```bash
uv run freeproxy-auth login qwen
```

![Пример страницы входа (Qwen): вход происходит в браузере, а не в терминале](images/getting-started/provider-auth-window.png)

Проверьте:

```bash
uv run freeproxy-auth status
```

Должно получиться: `ok, token=... chars`. Если `not configured` — повторите
вход.

![Статус провайдеров: «настроен» = сохранены нужные креды (у DeepSeek/Qwen/GLM токен, у Arena cookies); пустые cookies у токен-провайдеров — норма.](images/getting-started/provider-status.png)

В новом интерфейсе пять строк: Yandex необязателен, для этой инструкции
достаточно deepseek/qwen/glm/arena; бейдж «настроен» означает, что сохранены
нужные креды: токен или cookies.

### 9. Запустите шлюз

```bash
uv run freeproxy
```

Должно получиться: `Uvicorn running on http://127.0.0.1:8080`. Окно не
закрывайте; `Ctrl+C` останавливает шлюз.

### 10. Проверьте шлюз

```bash
curl -sS http://127.0.0.1:8080/health
curl -sS http://127.0.0.1:8080/readyz
export FP_KEY="<ваш-ключ>"
curl -sS -H "Authorization: Bearer $FP_KEY" http://127.0.0.1:8080/v1/models
```

| Команда | Должно получиться |
|---|---|
| `/health` | `"status":"ok"` |
| `/readyz` | `200` и `"status":"ready"`; `503` — см. ошибки |
| `/v1/models` | `"object":"list"` и непустой `data` |

## Первое тестовое сообщение

`auto` выбирает провайдера и при ошибке пробует следующего. Первый запрос
может ждать до ~90 секунд, если шлюз приостановил его на captcha/WAF или
истёкшую авторизацию (`FP_VERIFICATION_HOLD_SECONDS`); это не зависание.

### Windows PowerShell

PowerShell ест кавычки в `-d`, поэтому JSON сначала пишется в файл:

```powershell
'{"model":"auto","messages":[{"role":"user","content":"Привет! Ответь одним предложением."}]}' | Set-Content -Path "$env:TEMP\fp-body.json" -Encoding UTF8
curl.exe -sS -H "Authorization: Bearer $env:FP_KEY" -H "Content-Type: application/json" -d "@$env:TEMP\fp-body.json" http://127.0.0.1:8080/v1/chat/completions
```

Должно получиться: JSON с `"object":"chat.completion"` и текстом в
`choices[0].message.content`.

### Linux bash

```bash
curl -sS -H "Authorization: Bearer $FP_KEY" -H "Content-Type: application/json" -d '{"model":"auto","messages":[{"role":"user","content":"Привет! Ответь одним предложением."}]}' http://127.0.0.1:8080/v1/chat/completions
```

Должно получиться: тот же JSON. Поле `model` содержит выбранную модель, а не
`auto`:

```json
{"id":"chatcmpl-...","object":"chat.completion","created":1760000000,"model":"qwen3.7-max","choices":[{"index":0,"message":{"role":"assistant","content":"Привет! Чем помочь?"},"finish_reason":"stop"}],"usage":{"prompt_tokens":18,"completion_tokens":9,"total_tokens":27}}
```

Для потока добавьте `"stream":true` и `-N` у curl; ответ идёт строками
`data: {...}` и заканчивается `data: [DONE]`.

Тот же запрос можно повторить в UI: `http://127.0.0.1:8080/ui` → **Playground**.
По умолчанию установка создаёт admin key, и UI попросит его. Режим без ключа
включается только явно: `uv run freeproxy-up --local-ui` очищает ключ в `.env` с
бэкапом и записывает `FP_LOCAL_UI=1`. Команда откажется работать, если ключ
задан в окружении процесса, и без `--force` не станет очищать ключ, если
`FP_HOST` в `.env` или в окружении процесса либо хост из `--base-url` не
loopback, либо при `FP_TRUST_PROXY_HEADERS=true`. Один и тот же хост reverse
proxy не определяется, поэтому на общем хосте оставьте ключ; запущенный gateway
надо перезапустить.

![Тестовый чат в локальном Playground: запрос ушёл через шлюз, ответила Qwen, в ответе видно провайдера и usage](images/getting-started/test-chat.png)

## OpenCode

В корне репозитория уже есть `opencode.jsonc`; копировать не нужно. Проверьте:

Windows:

```powershell
opencode --version
```

Linux:

```bash
opencode --version
```

Должно получиться: версия OpenCode. Если не найдено — установите по ссылке
<https://opencode.ai/docs/> и откройте новый терминал.

Запустите из корня репозитория.

Windows:

```powershell
$env:FREEPROXY_API_KEY = "<ваш-ключ>"
opencode
```

Linux:

```bash
export FREEPROXY_API_KEY="<ваш-ключ>"
opencode
```

В TUI наберите `/models`; в веб-интерфейсе нажмите на название модели над
полем ввода. Выберите **FreeProxyAPI** → **auto**. Для кодинга — **coding**,
для reasoning — **reasoning**.

![Выбор модели в OpenCode (веб-интерфейс): провайдер FreeProxyAPI и модель Auto (GLM → Qwen → DeepSeek → Arena)](images/getting-started/opencode-model-selection.png)

`uv run freeproxy-opencode` — альтернатива: проверит шлюз и запустит OpenCode
(нужен интерактивный терминал). Существующий `opencode.jsonc` не перезаписывает.
Для другого проекта — `uv run freeproxy-setup --agent opencode`.

## Если что-то пошло не так

Сначала:

```bash
uv run freeproxy-doctor
uv run freeproxy-auth status
```

### Базовые ошибки

| Что видите | Что делать |
|---|---|
| `'uv' is not recognized` / `uv: command not found` | Закройте и откройте терминал. Не помогло — перезагрузка и повторная установка: старый `PATH`. |
| `python` открывает Microsoft Store | Это заглушка. Используйте `py -3.12` или переустановите Python с python.org и «Add python.exe to PATH». |
| `No such file or directory` / `не удаётся найти путь` | Не та папка. `Get-Location`/`pwd`, затем `cd freeProxyOpenAiCompatibility`; `dir`/`ls` должны показать `pyproject.toml`. |
| `Access is denied` / `Permission denied` | Работайте в своей папке, не в `Program Files` и не в `/usr/local`. Администратор не нужен. |
| `uv sync` падает на сети | Проверьте интернет, повторите. VPN/прокси выключите или включите. |
| `opencode` не найден | Установите OpenCode и откройте новый терминал; проверьте `opencode --version`. |
| Порт 8080 занят | См. [troubleshooting.md](troubleshooting.md). |
| `401` / `503` | См. таблицу ниже. |

### Ошибки API

| Что видите | HTTP | Код | Что делать |
|---|---:|---|---|
| `invalid_api_key` | 401 | `invalid_api_key` | Ключ не совпадает с `FP_API_KEYS`. Проверьте `.env`, уберите кавычки/пробелы. В OpenCode — `FREEPROXY_API_KEY`. |
| `provider_not_configured` | 503 | native, через шлюз часто `auth_required`/`provider_unavailable` | Нет токена. `uv run freeproxy-auth login <провайдер>`, затем `status`. |
| `captcha_failed` | 503 | native, через шлюз `captcha_required` | Автоматическое решение GLM captcha не поддерживается: шлюз не выдаёт `captcha_verify_param`. Используйте DeepSeek/Qwen/другого провайдера. |
| `/readyz` вернул `503` | 503 | `not_ready` | Ни один провайдер не здоров. `status`, `doctor`, логи. Достаточно одного живого. |

Точные ответы.

`401`:

```json
{"error":{"message":"Invalid or missing API key","type":"authentication_error","code":"invalid_api_key","param":null,"hint":"Send a client key from FP_API_KEYS as `Authorization: Bearer <key>`. Run `freeproxy-doctor` if the gateway rejects it."}}
```

`/readyz` без живых провайдеров:

```json
{"status":"not_ready","rate_limit_profile":"balanced","providers":{"glm":{"ok":false},"qwen":{"ok":false},"deepseek":{"ok":false},"giga":{"ok":false}}}
```

`/readyz` с живыми DeepSeek и Qwen:

```json
{"status":"ready","rate_limit_profile":"balanced","providers":{"glm":{"ok":false},"qwen":{"ok":true},"deepseek":{"ok":true},"giga":{"ok":false}}}
```

DeepSeek без токена:

```json
{"error":{"message":"DeepSeek token is not configured. Run `uv run freeproxy-auth login deepseek`.","type":"upstream_error","code":"provider_not_configured","param":null,"verification_reason":"auth","verification_action":"browser_login"}}
```

GLM без `captcha_verify_param`:

```json
{"error":{"message":"GLM automatic captcha solving is not supported: FreeProxyAPI does not mint captcha_verify_param. Use DeepSeek/Qwen or another provider.","type":"upstream_error","code":"captcha_failed","param":null,"verification_reason":"captcha","verification_action":"none"}}
```

- Через шлюз при `FP_VERIFICATION_MODE=hybrid`/`async` это `503 auth_required`
  или `503 captcha_required` с `error.verification` (`reason`/`action`).
- Если `error.verification.id` не пустой: `uv run freeproxy-verify --list` и
  `uv run freeproxy-verify --session <id>`.
- Для GLM это обычно не помогает: HITL не выдаёт `captcha_verify_param`.
- Если у alias есть следующий живой провайдер, шлюз может уйти в fallback.

## Куда дальше

- [troubleshooting.md](troubleshooting.md) — ошибки, порт, лимиты, Windows/Linux.
- [providers.md](providers.md) — провайдеры, модели, ограничения.
- [auth.md](auth.md) — вход, обновление токенов, очистка, перенос.
- [opencode.md](opencode.md) — подробная настройка OpenCode.
- [../README.md](../README.md) — все возможности и команды.

## Проверь себя

| Проверка | Признак успеха |
|---|---|
| Терминал в папке проекта | `Get-Location`/`pwd` показывает `freeProxyOpenAiCompatibility` |
| uv установлен | `uv --version` печатает версию |
| Шлюз запущен | окно с `Uvicorn running on http://127.0.0.1:8080` не закрыто |
| `/health` | `"status":"ok"` |
| Ключ работает | `/v1/models` вернул непустой `data` |
| Первое сообщение | в ответе есть `choices[0].message.content` |
