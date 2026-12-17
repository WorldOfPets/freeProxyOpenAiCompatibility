# С нуля: установка и первый запрос

FreeProxyAPI — локальный OpenAI-совместимый шлюз к веб-чатам DeepSeek, Qwen,
GLM, к GigaChat, YandexGPT и экспериментальному Arena. Клиент думает, что
говорит с OpenAI; шлюз переводит запрос в чат провайдера. Нужны macOS, Linux
или Windows, 5 минут и аккаунт DeepSeek или Qwen.

macOS теперь проверяется тестами в CI (job `test-macos`); portable-сборка
по-прежнему доступна только для Windows и Linux
([portable.md](portable.md)).

> **Секреты.** `.env`, папку `secrets/`, ключи и токены не публикуйте.
> Пароль вводится в браузере, не в терминале.

## Быстрый старт за 5 минут

Команды одинаковые для macOS, Linux и Windows; отличается только установка
`uv` и Git. Всё остальное делает `freeproxy-up`: вручную править `.env` не
нужно.

### 1. Установите uv и Git

macOS / Linux:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Windows PowerShell:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Если `git --version` не работает: macOS — `xcode-select --install` (или
`brew install git`), Linux — `sudo apt install git`, Windows —
`winget install --id Git.Git -e`. Закройте и откройте терминал, затем
проверьте `uv --version` и `git --version`. Python отдельно ставить не нужно:
`uv sync` подтянет Python 3.12 сам.

### 2. Получите проект и зависимости

```bash
git clone https://github.com/WorldOfPets/freeProxyOpenAiCompatibility.git
cd freeProxyOpenAiCompatibility
uv sync
```

Обычный Chrome, если он уже установлен, используется автоматически. Если
Chrome/Chromium нет, поставьте браузер Playwright:

```bash
uv run playwright install chromium
```

Браузер нужен для `freeproxy-auth login` и Qwen; для первого запуска с
DeepSeek достаточно любого из двух вариантов.

### 3. Войдите в один провайдер

```bash
uv run freeproxy-auth login deepseek
```

Откроется обычный Chrome. Войдите в аккаунт и пройдите проверку вручную —
captcha/WAF не обходится автоматически. Для Qwen используйте
`uv run freeproxy-auth login qwen`. GLM по дизайну fail-closed на captcha,
поэтому для первого запуска его лучше не выбирать; Arena и YandexGPT
подключаются только явными командами `login arena` и `login yandex`.
`login all` идёт по очереди DeepSeek, Qwen и GLM.

Проверить сохранённые креды: `uv run freeproxy-auth status`.

### 4. Запустите шлюз

```bash
uv run freeproxy-up
```

Команда сама создаёт/обновляет `.env` и генерирует клиентский ключ (значения
не печатает), проверяет окружение и браузер, затем запускает gateway. По
умолчанию она готовит keyless loopback UI: очищает `FP_ADMIN_API_KEY` в `.env`
(для существующего файла — с бэкапом), записывает `FP_LOCAL_UI=1` и после
успешного запуска автоматически открывает UI `http://127.0.0.1:8080/ui` в
браузере; если браузер не открылся, откройте URL вручную. Keyless-режим
рассчитан только на loopback одной доверенной машины.

`freeproxy-up` откажется работать, если `FP_ADMIN_API_KEY` задан в окружении
процесса или там явно задан ложный `FP_LOCAL_UI` (`false`/`0`/`no`/`off`).
Без `--force` команда также откажется, если `FP_HOST` (в `.env` или в
процессе) либо хост из `--base-url` не loopback, либо при
`FP_TRUST_PROXY_HEADERS=true`; `--force` обходит только эту unsafe-проверку с
предупреждением. На общем или проксируемом хосте keyless-режим небезопасен:
один и тот же хост reverse proxy не определяется и может подставить loopback
`Host`. Для admin-key-protected UI задайте `FP_ADMIN_API_KEY` и
`FP_LOCAL_UI=false` вручную и запускайте `uv run freeproxy` напрямую (не
`freeproxy-up`, который на loopback по умолчанию снова очистит ключ).

Если ни один провайдер ещё не авторизован, сводка не пишет `ready`, а честно
сообщает:

```text
FreeProxyAPI started, but no provider is authorized yet
  next: uv run freeproxy-auth login deepseek
```

Выполните подсказанную команду входа и снова запустите `uv run freeproxy-up`
(или проверьте `uv run freeproxy-auth status`). Предупреждение про
`FP_API_KEYS in .env` в сводке означает, что клиентский ключ лежит в `.env`;
печатать его значение не нужно.

### 5. Проверьте

```bash
uv run freeproxy-check --no-chat
```

Сквозной запрос в чат: `uv run freeproxy-check` (без `--no-chat`). После
`freeproxy-up` UI уже открывается в браузере по умолчанию: `http://127.0.0.1:8080/ui`
→ первая кнопка **«Чат»** в верхнем меню; если браузер не открылся, откройте
URL вручную. Ответы ассистента в чате поддерживают базовый markdown
(`**жирный**`, `__жирный__`, `*курсив*`, `_курсив_`; HTML и ссылки не
интерпретируются), текст пользователя не форматируется. При ручном
запуске `uv run freeproxy` с admin-ключом UI попросит этот ключ.
Остановить шлюз: `uv run freeproxy-down`.

### 6. Подключите агента

```bash
uv run freeproxy-opencode
```

или для Codex:

```bash
uv run freeproxy-setup --agent codex --yes
```

Ключ клиента подставляется автоматически (лаунчер передаёт его процессу, а
`freeproxy-setup` пишет в конфиг агента только имя переменной
`FREEPROXY_API_KEY`, не значение). Список остальных агентов:
`uv run freeproxy-setup --list`.

### Что выбрать: алиасы

Порядок fallback — слева направо; Arena в цепочках выключена по умолчанию и
пропускается, пока её не включат локально.

| Алиас | Порядок fallback | Когда использовать |
|---|---|---|
| `auto` | DeepSeek Chat → Qwen Max → GLM 5.3 Flash → Arena | обычный чат по умолчанию |
| `fast` | DeepSeek Chat → Qwen 3.7 Plus → GLM 5.3 Flash → Arena | короткие ответы |
| `coding` | DeepSeek Chat → Qwen 3.7 Plus → GLM 4.7 → Arena | код и tool calling |
| `reasoning` | DeepSeek Reasoner → Qwen Max → GLM 5.3 | сложные рассуждения |
| `vision` | Qwen 3.8 Max → GLM-5v | изображения |
| `arena-ai` | Arena Gemini 3.8 Flash → Qwen Max → DeepSeek Chat | экспериментальный Arena; ToS и риск блокировки |

### Если что-то пошло не так

Сначала запустите:

```bash
uv run freeproxy-doctor
uv run freeproxy-auth status
```

| Что видите | Что делать |
|---|---|
| `FreeProxyAPI started, but no provider is authorized yet` | Выполните `uv run freeproxy-auth login deepseek` (или `login qwen`) и снова запустите `uv run freeproxy-up`. |
| `provider_not_configured` | Нет токена/кредов. `uv run freeproxy-auth login <провайдер>`. Ошибка non-parkable: запрос не ждёт 90 секунд, сразу уходит в fallback к следующему кандидату alias или возвращает `503` без HITL-сессии. |
| Qwen: `503 browser_unavailable` | Браузер не запускается. Выполните `uv run playwright install chromium` (или установите Google Chrome). |
| `login qwen`: профиль браузера уже используется (`SingletonLock: File exists`) | Профиль держит запущенный gateway или другое окно Chrome. Выполните `uv run freeproxy-down`, затем `uv run freeproxy-auth login qwen` и `uv run freeproxy-up`. Для HITL используйте `uv run freeproxy-verify --provider qwen`; устаревший lock CLI очищает сам. |
| `Providers config not found ... Run from the project root` | Запустите команду из корня проекта (где лежат `.env` и `config/providers.json`) или задайте `FP_PROVIDERS_FILE`. |
| `captcha_failed` / `captcha_required` от GLM | Автоматическое решение captcha не поддерживается, GLM fail-closed. Используйте DeepSeek/Qwen/другого провайдера. |
| `401 invalid_api_key` | Ключ не совпадает с `FP_API_KEYS` в `.env`; в OpenCode проверьте `FREEPROXY_API_KEY`. Уберите кавычки/пробелы. |
| UI не открылся или отвечает `403` | Откройте `http://127.0.0.1:8080/ui` вручную. Keyless-режим работает только с loopback и включается `freeproxy-up`; для ручного `uv run freeproxy` задайте `FP_ADMIN_API_KEY` или `FP_LOCAL_UI=1`. |
| `/readyz` вернул `503` | Ни один провайдер не здоров. Достаточно одного живого: проверьте `status`, `doctor` и логи. |
| Порт 8080 занят | См. [troubleshooting.md](troubleshooting.md). |

Подробный разбор ошибок и команд — в [troubleshooting.md](troubleshooting.md)
и [troubleshooting/diagnostics.md](troubleshooting/diagnostics.md).

## Приложение: подробная установка и ручной запуск

Короткий путь выше использует `freeproxy-up`. Ниже — тот же результат
вручную, отдельно для Windows PowerShell и Linux/macOS bash, плюс ручной
`.env`, скриншоты и точные ответы API.

### Перед началом

- **Терминал** — окно для команд. Windows: «Пуск» → `Windows PowerShell` или
  `Терминал`. Linux: `Ctrl+Alt+T`. macOS: `Терминал`.
- **Команда** — скопируйте блок целиком, вставьте и нажмите Enter. Вставка:
  Windows PowerShell — правый клик или `Ctrl+Shift+V`; Linux/macOS —
  `Cmd+V`/`Ctrl+Shift+V`.
- **Папка и путь** — команды работают в текущей папке. Проверить:
  `Get-Location` (Windows) или `pwd` (Linux/macOS).
- **Ожидаемый вывод** — версия, `ok`, `ready` или JSON с нужными полями;
  точный текст может отличаться. Первый `uv sync` может занять несколько
  минут.
- **Клиентский ключ** (`FP_API_KEYS`) — пароль для curl/OpenCode. **Токены
  провайдеров** — отдельные пароли DeepSeek/Qwen/GLM, их забирает
  `freeproxy-auth`; `status` показывает длину и срок, не сами токены.
- **Термины:** alias — короткое имя модели (`auto`); fallback — переход к
  следующему провайдеру; native — провайдер внутри шлюза; HITL — ручная
  проверка captcha/WAF в браузере.
- **Провайдер** — сервис (DeepSeek, Qwen, GLM, GigaChat, YandexGPT, Arena).
- **Шлюз** — переводчик между OpenAI API и чатами провайдеров.

### Windows PowerShell

#### 1. Проверьте Python

```powershell
py -3.12 --version
```

Должно получиться: `Python 3.12.x`. Если не найдено:

```powershell
winget install --id Python.Python.3.12 -e
```

Закройте и откройте PowerShell, повторите проверку. Если `python` открывает
Microsoft Store — это заглушка; используйте `py -3.12` или переустановите
Python с python.org и галочкой «Add python.exe to PATH».

#### 2. Установите uv и Git

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Закройте и откройте PowerShell, затем проверьте `uv --version` (`uv 0.13.x`
или новее). Если `uv` не найден — см. базовые ошибки в
[troubleshooting.md](troubleshooting.md).

```powershell
git --version
```

Если Git нет: `winget install --id Git.Git -e`, затем новый терминал. Без Git
скачайте ZIP с GitHub.

#### 3. Chrome и проект

Chrome нужен для входа и Qwen; если его нет:

```powershell
winget install --id Google.Chrome -e
```

Без Chrome подойдёт Chromium из Playwright (шаг 4). Скачайте проект:

```powershell
git clone https://github.com/WorldOfPets/freeProxyOpenAiCompatibility.git
cd freeProxyOpenAiCompatibility
dir
```

В `dir` должны быть `pyproject.toml` и `README.md`.

#### 4. Установите зависимости

```powershell
uv sync
uv run playwright install chromium
```

Вторая команда нужна, только если Chrome/Chromium не установлен. Должно
получиться: `Checked ... packages` или `Installed ... packages`, без `error`.

#### 5. Войдите в провайдеры

```powershell
uv run freeproxy-auth login deepseek
```

Chrome откроется: войдите, отправьте тестовое сообщение, вернитесь и нажмите
Enter — CLI заберёт токен и cookies. Для Qwen:

```powershell
uv run freeproxy-auth login qwen
```

![Пример страницы входа (Qwen): вход происходит в браузере, а не в терминале](images/getting-started/provider-auth-window.png)

`uv run freeproxy-auth login all` проходит DeepSeek, Qwen и GLM. Для Qwen и
GLM после логина отправьте тестовое сообщение в чате. GLM после логина всё
равно отвечает fail-closed (`captcha_failed`). Arena и YandexGPT в `login all`
не входят: Arena — только явный `uv run freeproxy-auth login arena` (нужен
видимый Chrome для Cloudflare/reCAPTCHA), YandexGPT — только явный
`uv run freeproxy-auth login yandex` (API-ключ и folder ID в терминале, без
браузерной сессии). `login all --headless` идёт по тем же трём провайдерам
без спец-пропусков; явный `login arena` работает как раньше.

Проверьте:

```powershell
uv run freeproxy-auth status
```

Должно получиться: `ok, token=... chars`. Если `not configured` — повторите
вход. Путь может быть `secrets/tokens.json` или `secrets\tokens.json`.

![Статус провайдеров: «настроен» = сохранены нужные креды (у DeepSeek/Qwen/GLM токен, у Arena cookies); пустые cookies у токен-провайдеров — норма.](images/getting-started/provider-status.png)

#### 6. Ключ и ручной запуск

Короткий путь использует `freeproxy-up` и `.env` не редактирует. Для ручного
запуска создайте `.env` сами:

```powershell
Copy-Item .env.example .env
uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
notepad .env
```

Скопируйте ключ в `FP_API_KEYS=`. Проверьте, что `FP_ALLOW_ANONYMOUS=false`
уже есть. Без кавычек и пробелов; сохраните `Ctrl+S`. Это клиентский ключ, не
токен провайдера. В шаблоне `FP_API_KEYS` намеренно пуст: `freeproxy-up` и
`freeproxy-init` сгенерируют его сами; `freeproxy-up` по умолчанию оставит
admin-ключ пустым (`FP_LOCAL_UI=1`) для loopback UI.

```powershell
uv run freeproxy
```

Должно получиться: `Uvicorn running on http://127.0.0.1:8080`. Окно не
закрывайте; `Ctrl+C` останавливает шлюз, а `uv run freeproxy-down` —
останавливает фоновый gateway, запущенный `freeproxy-up`.

#### 7. Проверьте шлюз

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
включённых провайдеров, даже если токен ещё не настроен. `/health` считает
всех провайдеров из реестра, включая выключенные по умолчанию yandex, arena и
pollinations, поэтому там `providers:7`; `/readyz` перечисляет только
включённых и их здоровье, поэтому по умолчанию там 4 (Yandex добавится, когда
настроите его ключ).

```json
{"id":"auto","object":"model","created":0,"owned_by":"freeproxy","provider":"auto","routing":["deepseek/deepseek-chat","qwen/qwen3.7-max","glm/glm-5.3-flash"]}
```

#### 8. Первое тестовое сообщение

PowerShell ест кавычки в `-d`, поэтому JSON сначала пишется в файл:

```powershell
'{"model":"auto","messages":[{"role":"user","content":"Привет! Ответь одним предложением."}]}' | Set-Content -Path "$env:TEMP\fp-body.json" -Encoding UTF8
curl.exe -sS -H "Authorization: Bearer $env:FP_KEY" -H "Content-Type: application/json" -d "@$env:TEMP\fp-body.json" http://127.0.0.1:8080/v1/chat/completions
```

Должно получиться: JSON с `"object":"chat.completion"` и текстом в
`choices[0].message.content`. Для потока добавьте `"stream":true` и `-N` у
curl; ответ идёт строками `data: {...}` и заканчивается `data: [DONE]`.

### Linux и macOS (bash)

#### 1. Проверьте Python, uv и Git

```bash
python3.12 --version
```

Если Python не найден: установите `uv` (ниже) и выполните
`uv python install 3.12`; на Debian/Ubuntu подойдёт `sudo apt install python3.12`.

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
# новый терминал:
uv --version
git --version
```

Если Git не найден: `sudo apt install git` (Debian/Ubuntu), `brew install git`
(macOS) или `xcode-select --install` (macOS). Chrome/Chromium:

```bash
# только если Chrome/Chromium не установлен:
sudo apt install chromium   # Debian/Ubuntu
uv run playwright install chromium   # после uv sync, работает и на macOS
```

#### 2. Проект и зависимости

```bash
git clone https://github.com/WorldOfPets/freeProxyOpenAiCompatibility.git
cd freeProxyOpenAiCompatibility
ls
uv sync
uv run playwright install chromium   # только если нет Chrome/Chromium
```

В `ls` должны быть `pyproject.toml` и `README.md`.

#### 3. Войдите в провайдеры

```bash
uv run freeproxy-auth login deepseek
# для Qwen:
uv run freeproxy-auth login qwen
```

Chrome откроется: войдите, отправьте тестовое сообщение, вернитесь и нажмите
Enter — CLI заберёт токен и cookies. `uv run freeproxy-auth login all` проходит
DeepSeek, Qwen и GLM; для Qwen/GLM отправьте тестовое сообщение. GLM после
логина всё равно отвечает fail-closed (`captcha_failed`). Arena и YandexGPT в
`login all` не входят: Arena — только явный `uv run freeproxy-auth login arena`
(видимый Chrome для Cloudflare/reCAPTCHA), YandexGPT — только явный
`uv run freeproxy-auth login yandex` (API-ключ и folder ID без браузерной
сессии). `login all --headless` идёт по тем же трём провайдерам без
спец-пропусков; явный `login arena` работает как раньше.

![Пример страницы входа (Qwen): вход происходит в браузере, а не в терминале](images/getting-started/provider-auth-window.png)

Проверьте:

```bash
uv run freeproxy-auth status
```

![Статус провайдеров: «настроен» = сохранены нужные креды (у DeepSeek/Qwen/GLM токен, у Arena cookies); пустые cookies у токен-провайдеров — норма.](images/getting-started/provider-status.png)

#### 4. Ключ и ручной запуск

```bash
cp .env.example .env
uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
nano .env
```

Скопируйте ключ в `FP_API_KEYS=`, проверьте `FP_ALLOW_ANONYMOUS=false`, без
кавычек и пробелов; сохраните `Ctrl+O`, затем `Ctrl+X`.

```bash
uv run freeproxy
```

Должно получиться: `Uvicorn running on http://127.0.0.1:8080`. Для фонового
запуска и автоматического `.env` используйте `uv run freeproxy-up`.

#### 5. Проверка и первое сообщение

```bash
curl -sS http://127.0.0.1:8080/health
curl -sS http://127.0.0.1:8080/readyz
export FP_KEY="<ваш-ключ>"
curl -sS -H "Authorization: Bearer $FP_KEY" http://127.0.0.1:8080/v1/models
curl -sS -H "Authorization: Bearer $FP_KEY" -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"Привет! Ответь одним предложением."}]}' \
  http://127.0.0.1:8080/v1/chat/completions
```

Поле `model` в ответе содержит выбранную модель, а не `auto`:

```json
{"id":"chatcmpl-...","object":"chat.completion","created":1760000000,"model":"deepseek-chat","choices":[{"index":0,"message":{"role":"assistant","content":"Привет! Чем помочь?"},"finish_reason":"stop"}],"usage":{"prompt_tokens":18,"completion_tokens":9,"total_tokens":27}}
```

Первый запрос может ждать до ~90 секунд, если шлюз приостановил его на
captcha/WAF или истёкшую авторизацию (`FP_VERIFICATION_HOLD_SECONDS`); это не
зависание. `provider_not_configured` (нет токена/кредов) non-parkable: запрос
не ждёт 90 секунд, а сразу уходит в fallback к следующему кандидату alias или
получает `503` без HITL-сессии.

### UI и чат

По умолчанию `uv run freeproxy-up` готовит keyless loopback UI: очищает
`FP_ADMIN_API_KEY` в `.env` (для существующего файла — с бэкапом), записывает
`FP_LOCAL_UI=1` и после успешного запуска автоматически открывает UI
`http://127.0.0.1:8080/ui` в браузере; если браузер не открылся, откройте URL
вручную → первая кнопка **«Чат»** в верхнем меню (бывший Playground).

При ручном запуске `uv run freeproxy` с заданным `FP_ADMIN_API_KEY` UI попросит
этот ключ. Если нужен admin-key-protected UI на loopback, задайте
`FP_ADMIN_API_KEY` и `FP_LOCAL_UI=false` и запускайте `uv run freeproxy`
напрямую. `freeproxy-up` отказывается работать, если `FP_ADMIN_API_KEY` задан в
окружении процесса или там явно задан ложный `FP_LOCAL_UI`; без `--force` —
если `FP_HOST` в `.env` или в окружении процесса либо хост из `--base-url` не
loopback, либо при `FP_TRUST_PROXY_HEADERS=true` (`--force` обходит только эту
unsafe-проверку с предупреждением). Один и тот же хост reverse proxy не
определяется, поэтому на общем или проксируемом хосте admin key обязателен;
запущенный gateway надо перезапустить после изменения `.env`.

![Тестовый чат в разделе «Чат» локального UI: запрос ушёл через шлюз, в ответе виден провайдер и usage](images/getting-started/test-chat.png)

### OpenCode вручную

В корне репозитория уже есть `opencode.jsonc`; копировать не нужно. Проверьте
`opencode --version` (если не найдено — установите по ссылке
<https://opencode.ai/docs/> и откройте новый терминал). Запустите из корня
репозитория:

Windows:

```powershell
$env:FREEPROXY_API_KEY = "<ваш-ключ>"
opencode
```

Linux/macOS:

```bash
export FREEPROXY_API_KEY="<ваш-ключ>"
opencode
```

В TUI наберите `/models`; в веб-интерфейсе нажмите на название модели над
полем ввода. Выберите **FreeProxyAPI** → **auto**. Для кодинга — **coding**,
для reasoning — **reasoning**.

![Выбор модели в OpenCode (веб-интерфейс): провайдер FreeProxyAPI и модель Auto (DeepSeek → Qwen → GLM → Arena)](images/getting-started/opencode-model-selection.png)

`uv run freeproxy-opencode` — альтернатива: проверит шлюз, подставит ключ из
`.env` и запустит OpenCode (нужен интерактивный терминал). Существующий
`opencode.jsonc` он не перезаписывает. Для другого проекта —
`uv run freeproxy-setup --agent opencode` (ключ в конфиг не пишется).

### Ошибки API и точные ответы

| Что видите | HTTP | Код | Что делать |
|---|---:|---|---|
| `invalid_api_key` | 401 | `invalid_api_key` | Ключ не совпадает с `FP_API_KEYS`. Проверьте `.env`, уберите кавычки/пробелы. В OpenCode — `FREEPROXY_API_KEY`. |
| `provider_not_configured` | 503 | native `provider_not_configured`; через шлюз `auth_required`/fallback | Нет токена/кредов. `uv run freeproxy-auth login <провайдер>`, затем `status`. Non-parkable: не ждёт 90 c, сразу fallback к следующему кандидату alias или `503` без HITL-сессии. |
| `browser_unavailable` | 503 | `browser_unavailable` | Qwen не смог запустить браузер. `uv run playwright install chromium` или установите Google Chrome / задайте `FP_AUTH_CHROME_PATH`. |
| `captcha_failed` | 503 | native `captcha_failed`; через шлюз `captcha_required` | Автоматическое решение GLM captcha не поддерживается: шлюз не выдаёт `captcha_verify_param`. Используйте DeepSeek/Qwen/другого провайдера. |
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

DeepSeek без токена (native):

```json
{"error":{"message":"DeepSeek token is not configured. Run `uv run freeproxy-auth login deepseek`.","type":"upstream_error","code":"provider_not_configured","param":null,"verification_reason":"auth","verification_action":"browser_login"}}
```

Qwen без запускаемого браузера (native):

```json
{"error":{"message":"Qwen browser could not start. Run `uv run playwright install chromium` (or install Google Chrome and set FP_AUTH_BROWSER_CHANNEL / FP_AUTH_CHROME_PATH; profile directory: FP_AUTH_BROWSER_DIR).","type":"upstream_error","code":"browser_unavailable","param":null}}
```

GLM без `captcha_verify_param`:

```json
{"error":{"message":"GLM automatic captcha solving is not supported: FreeProxyAPI does not mint captcha_verify_param. Use DeepSeek/Qwen or another provider.","type":"upstream_error","code":"captcha_failed","param":null,"verification_reason":"captcha","verification_action":"none"}}
```

- Через шлюз при `FP_VERIFICATION_MODE=hybrid`/`async` parkable-ошибка
  (например, истёкшая авторизация или captcha Qwen) это `503 auth_required`
  или `503 captcha_required` с `error.verification` (`reason`/`action`).
- `provider_not_configured` non-parkable: HITL-сессия не создаётся, запрос не
  ждёт `FP_VERIFICATION_HOLD_SECONDS`; при следующем кандидате alias он сразу
  уходит в fallback, а на последнем кандидате возвращается `503
  verification_required`/`auth_required` с `verification.id=null` и
  `status=failed`.
- Если `error.verification.id` не пустой: `uv run freeproxy-verify --list` и
  `uv run freeproxy-verify --session <id>`.
- Для GLM это обычно не помогает: HITL не выдаёт `captcha_verify_param`.
- Если у alias есть следующий живой провайдер, шлюз может уйти в fallback.

### Куда дальше

- [troubleshooting.md](troubleshooting.md) — ошибки, порт, лимиты, Windows/Linux/macOS.
- [ui.md](ui.md) — локальный UI, keyless loopback-режим и admin key.
- [troubleshooting/diagnostics.md](troubleshooting/diagnostics.md) — `doctor`,
  `status`, `check`, `down`, реальный пробный запуск браузера.
- [providers.md](providers.md) — провайдеры, модели, ограничения.
- [auth.md](auth.md) — вход, обновление токенов, очистка, перенос.
- [opencode.md](opencode.md) — подробная настройка OpenCode.
- [../README.md](../README.md) — все возможности и команды.

### Проверь себя

| Проверка | Признак успеха |
|---|---|
| Терминал в папке проекта | `Get-Location`/`pwd` показывает `freeProxyOpenAiCompatibility` |
| uv установлен | `uv --version` печатает версию |
| Шлюз запущен | окно с `Uvicorn running on http://127.0.0.1:8080` не закрыто или `freeproxy-up` напечатал адрес gateway |
| `/health` | `"status":"ok"` |
| Ключ работает | `/v1/models` вернул непустой `data` |
| Первое сообщение | в ответе есть `choices[0].message.content` |
