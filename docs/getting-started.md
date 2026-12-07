# С нуля: установка и первый запрос

Эта инструкция проведёт вас от пустой папки до первого ответа модели через
FreeProxyAPI. Нужен компьютер с Windows или Linux, 10-20 минут и аккаунт хотя
бы в одном сервисе: DeepSeek или Qwen. GLM можно подключить отдельно, но по
умолчанию он не работает без captcha solver. GigaChat и Arena необязательны.

FreeProxyAPI — локальный шлюз. Он запускается на вашем компьютере по адресу
`http://127.0.0.1:8080/v1` и выглядит для клиентов как OpenAI-совместимый API.
OpenCode, curl и другие программы думают, что говорят с OpenAI, а шлюз сам
ходит в веб-чаты провайдеров.

> **Секреты.** Клиентский ключ и токены провайдеров — это пароли. Не
> публикуйте `.env`, папку `secrets/`, скриншоты с ключами и полные логи.
> Вход в провайдеры происходит в обычном браузере, пароль в терминал вводить
> не нужно.

Короткий словарь:

- **провайдер** — сервис, куда шлюз отправляет запросы: DeepSeek, Qwen, GLM,
  GigaChat или Arena.
- **native** — провайдер работает внутри процесса шлюза, без отдельной
  программы-моста.
- **alias** — короткое имя модели вроде `auto`, за которым стоит цепочка
  провайдеров.
- **fallback** — если первый провайдер не ответил, шлюз пробует следующий.
- **loopback** — адрес `127.0.0.1`, доступный только с этого компьютера.
- **HITL** (human-in-the-loop) — ручная проверка captcha/WAF в браузере,
  которую шлюз не обходит сам.

## Что понадобится

| Что | Зачем |
|---|---|
| Python 3.12+ | На нём работает шлюз. `uv` умеет поставить Python сам. |
| [uv](https://docs.astral.sh/uv/) | Управляет Python-окружением и командами проекта. |
| Google Chrome или Chromium | Для Qwen и для входа в провайдеры. Подойдёт и Chromium из Playwright. |
| Git или архив ZIP | Чтобы получить код проекта. |
| Аккаунт DeepSeek или Qwen | Хотя бы один. Это обычный бесплатный веб-аккаунт. GLM необязателен: ему нужен `FP_GLM_CAPTCHA_SOLVER=1`, а это может нарушать условия upstream. |

Дальше выберите свою систему. Команды отличаются только оболочкой.

## Windows PowerShell

Откройте «Пуск» → «Windows PowerShell» (или «Терминал»). Все команды ниже
выполняются в PowerShell из папки проекта.

### 1. Python 3.12

Проверьте версию:

```powershell
py -3.12 --version
```

Если команда не найдена, установите Python 3.12 с
<https://www.python.org/downloads/windows/> или через winget:

```powershell
winget install --id Python.Python.3.12 -e
```

После установки закройте и снова откройте PowerShell.

### 2. uv

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Закройте и откройте PowerShell заново, затем проверьте:

```powershell
uv --version
```

### 3. Chrome или Chromium

Если Google Chrome уже установлен, этот шаг можно пропустить. Иначе:

```powershell
winget install --id Google.Chrome -e
```

Если winget нет, скачайте Chrome с <https://www.google.com/chrome/>. Chromium
из Playwright тоже подойдёт; его можно поставить на шаге 5.

### 4. Скачайте проект

```powershell
git clone https://github.com/WorldOfPets/freeProxyOpenAiCompatibility.git
cd freeProxyOpenAiCompatibility
```

Если Git не установлен, скачайте ZIP на странице GitHub, распакуйте и
перейдите в папку проекта командой `cd путь\к\папке`.

### 5. Зависимости

```powershell
uv sync
uv run playwright install chromium
```

`uv sync` создаст `.venv` и поставит зависимости. Вторая команда ставит
Chromium для Playwright; она нужна, только если Google Chrome не установлен.
Первый запуск может занять несколько минут.

### 6. `.env` и клиентский ключ

Скопируйте шаблон:

```powershell
Copy-Item .env.example .env
```

Сгенерируйте длинный ключ:

```powershell
uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Скопируйте напечатанную строку. Откройте `.env`:

```powershell
notepad .env
```

Найдите строку `FP_API_KEYS=` и вставьте ключ после знака равенства:

```dotenv
FP_API_KEYS=<ваш-длинный-ключ>
```

Строка `FP_ALLOW_ANONYMOUS=false` уже есть в шаблоне — проверьте, что она не
изменена. Сохраните файл. `FP_API_KEYS` — это ключ для ваших клиентов (curl,
OpenCode), а не токен провайдера. Токены провайдеров появятся в следующем шаге.
Не добавляйте кавычки и пробелы вокруг ключа.

> Если не хочется править `.env` вручную, выполните `uv run freeproxy-up`.
> Он создаст `.env`, сгенерирует ключи и запустит шлюз, но **не печатает
> ключи**. После него откройте `.env` и скопируйте `FP_API_KEYS` (и
> `FP_ADMIN_API_KEY`, если будете открывать `/ui`) перед проверками. Либо
> пропустите ручные проверки и запустите `uv run freeproxy-opencode`. Вход в
> провайдеры (шаг 7) всё равно нужен.

### 7. Вход в провайдеры

Для простого старта авторизуйте DeepSeek или Qwen:

```powershell
uv run freeproxy-auth login deepseek
```

Откроется обычный Chrome. Войдите в аккаунт, отправьте тестовое сообщение в
чат и вернитесь в терминал. Нажмите Enter: только после этого CLI заберёт
токен и cookies. Вместо DeepSeek можно выбрать Qwen:

```powershell
uv run freeproxy-auth login qwen
```

Если нужны все сервисы сразу:

```powershell
uv run freeproxy-auth login all
```

`login all` проведёт по очереди через DeepSeek, Qwen, GLM и Arena. GLM
необязателен: по умолчанию он не отвечает, пока не включён
`FP_GLM_CAPTCHA_SOLVER=1`, а это может нарушать условия upstream. Arena
экспериментальная; если она не нужна, авторизуйте только нужные сервисы
отдельными командами.

![Пример страницы входа (Qwen): пароль вводится в браузере, а не в терминале](images/getting-started/provider-auth-window.png)

Проверьте, что токены сохранились:

```powershell
uv run freeproxy-auth status
```

Вы увидите что-то вроде:

```text
Auth store: secrets/tokens.json
  deepseek  : ok, token=1234 chars, expires=..., cookies=True
  qwen      : ok, token=987 chars, expires=..., cookies=True
  glm       : ok, token=1100 chars, expires=..., cookies=True
  arena     : ok, session cookies=True
```

На Windows путь может выглядеть как `secrets\tokens.json`; разделитель зависит
от ОС. Значения токенов не показываются, только длина и срок действия. То же
самое видно в локальном UI: `http://127.0.0.1:8080/ui/auth`.

![Статус провайдеров: «настроен» = токен сохранён; cookies могут быть пустыми](images/getting-started/provider-status.png)

### 8. Запуск шлюза

```powershell
uv run freeproxy
```

Оставьте это окно открытым: шлюз работает, пока процесс не остановлен.
По умолчанию он слушает только `127.0.0.1:8080`. `Ctrl+C` в этом окне
останавливает шлюз. Если порт занят, см. раздел про порт в
[troubleshooting.md](troubleshooting.md).

### 9. Проверки

Откройте второе окно PowerShell, не закрывая первое.

```powershell
curl.exe http://127.0.0.1:8080/health
curl.exe http://127.0.0.1:8080/readyz
```

Пример ответа `/health`:

```json
{"status":"ok","service":"FreeProxyAPI","version":"0.1.0","environment":"local","uptime_seconds":1.19,"providers":6}
```

`/readyz` при хотя бы одном живом провайдере отвечает `200`. В объекте
`providers` перечислены все включённые провайдеры, а `ok` показывает, какие из
них здоровы:

```json
{"status":"ready","rate_limit_profile":"balanced","providers":{"glm":{"ok":false},"qwen":{"ok":true},"deepseek":{"ok":true},"giga":{"ok":false}}}
```

Теперь проверьте список моделей с клиентским ключом:

```powershell
$env:FP_KEY = "<ваш-ключ>"
curl.exe -H "Authorization: Bearer $env:FP_KEY" http://127.0.0.1:8080/v1/models
```

Список начинается с alias'ов. Одна из записей выглядит так:

```json
{
  "object": "list",
  "data": [
    {
      "id": "auto",
      "object": "model",
      "created": 0,
      "owned_by": "freeproxy",
      "provider": "auto",
      "routing": [
        "glm/glm-5.3-flash",
        "qwen/qwen3.7-max",
        "deepseek/deepseek-chat"
      ]
    }
  ]
}
```

После alias'ов идут модели всех включённых провайдеров, даже если токен ещё не
настроен.

## Linux (bash)

Откройте терминал. Все команды ниже выполняются из папки проекта.

### 1. Python 3.12

Проверьте версию:

```bash
python3.12 --version
```

Если Python 3.12 нет, поставьте его через пакетный менеджер вашего
дистрибутива. Либо сначала установите `uv` (шаг 2), а затем выполните
`uv python install 3.12`.

### 2. uv

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Перезапустите терминал или выполните подсказанную установщиком команду
`source ...`, затем проверьте:

```bash
uv --version
```

### 3. Chrome или Chromium

Если Google Chrome уже установлен, шаг можно пропустить. В Debian/Ubuntu
подойдёт Chromium из репозитория:

```bash
sudo apt install chromium
```

Либо поставьте Chromium для Playwright на шаге 5.

### 4. Скачайте проект

```bash
git clone https://github.com/WorldOfPets/freeProxyOpenAiCompatibility.git
cd freeProxyOpenAiCompatibility
```

Если Git не установлен, скачайте ZIP на странице GitHub, распакуйте и
перейдите в папку проекта.

### 5. Зависимости

```bash
uv sync
uv run playwright install chromium
```

`uv sync` создаст `.venv` и поставит зависимости. Вторая команда ставит
Chromium для Playwright; она нужна, только если Chrome/Chromium не установлен
системно.

### 6. `.env` и клиентский ключ

```bash
cp .env.example .env
uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Скопируйте напечатанную строку и откройте `.env` (подойдёт любой текстовый
редактор):

```bash
nano .env
```

Найдите строку `FP_API_KEYS=` и вставьте ключ:

```dotenv
FP_API_KEYS=<ваш-длинный-ключ>
```

Строка `FP_ALLOW_ANONYMOUS=false` уже есть в шаблоне — проверьте, что она не
изменена. Сохраните файл (`Ctrl+O`, затем `Ctrl+X` в nano). `FP_API_KEYS` —
ключ для клиентов, а не токен провайдера. Кавычки и пробелы вокруг значения не
нужны.

> Альтернатива: `uv run freeproxy-up` сам создаст `.env`, сгенерирует ключи и
> запустит шлюз, но **не печатает ключи**. После него откройте `.env` и
> скопируйте `FP_API_KEYS` (и `FP_ADMIN_API_KEY`, если будете открывать `/ui`)
> перед проверками. Либо пропустите ручные проверки и запустите
> `uv run freeproxy-opencode`. Вход в провайдеры (шаг 7) всё равно нужен.

### 7. Вход в провайдеры

Для простого старта авторизуйте DeepSeek или Qwen:

```bash
uv run freeproxy-auth login deepseek
```

Откроется обычный Chrome. Войдите в аккаунт, отправьте тестовое сообщение и
вернитесь в терминал. Нажмите Enter, чтобы CLI забрал токен. Вместо DeepSeek
можно выбрать Qwen:

```bash
uv run freeproxy-auth login qwen
```

Если нужны все сервисы сразу:

```bash
uv run freeproxy-auth login all
```

`login all` проведёт по очереди через DeepSeek, Qwen, GLM и Arena. GLM
необязателен: по умолчанию он не отвечает, пока не включён
`FP_GLM_CAPTCHA_SOLVER=1`, а это может нарушать условия upstream. Arena
экспериментальная; если она не нужна, авторизуйте только нужные сервисы.

![Пример страницы входа (Qwen): пароль вводится в браузере, а не в терминале](images/getting-started/provider-auth-window.png)

Проверка:

```bash
uv run freeproxy-auth status
```

![Статус провайдеров: «настроен» = токен сохранён; cookies могут быть пустыми](images/getting-started/provider-status.png)

### 8. Запуск шлюза

```bash
uv run freeproxy
```

Оставьте терминал открытым. Шлюз слушает `127.0.0.1:8080`. `Ctrl+C`
останавливает шлюз. Если порт занят, см. раздел про порт в
[troubleshooting.md](troubleshooting.md).

### 9. Проверки

Во втором терминале:

```bash
curl -sS http://127.0.0.1:8080/health
curl -sS http://127.0.0.1:8080/readyz
```

Пример ответа `/health`:

```json
{"status":"ok","service":"FreeProxyAPI","version":"0.1.0","environment":"local","uptime_seconds":1.19,"providers":6}
```

`/readyz` при хотя бы одном живом провайдере отвечает `200`. В объекте
`providers` перечислены все включённые провайдеры, а `ok` показывает, какие из
них здоровы:

```json
{"status":"ready","rate_limit_profile":"balanced","providers":{"glm":{"ok":false},"qwen":{"ok":true},"deepseek":{"ok":true},"giga":{"ok":false}}}
```

Список моделей с ключом:

```bash
export FP_KEY="<ваш-ключ>"
curl -sS -H "Authorization: Bearer $FP_KEY" http://127.0.0.1:8080/v1/models
```

Форма ответа такая же, как в разделе для Windows: `object: "list"` и массив
`data` с моделями.

## Первое тестовое сообщение

Команды ниже выполняются в том же втором терминале, где вы задали `FP_KEY`.
Модель `auto` сама выбирает первого доступного провайдера и при ошибке
пробует следующего. Для простого старта используйте DeepSeek или Qwen: GLM по
умолчанию не отвечает без captcha solver.

Первый запрос может ждать до ~90 секунд, если шлюз приостановил его на ручную
проверку captcha/WAF или истёкшей авторизации (`FP_VERIFICATION_HOLD_SECONDS`).
Это не зависание.

### PowerShell

PowerShell ест кавычки в `-d '{"..."}'`, поэтому JSON сначала пишется в файл:

```powershell
'{"model":"auto","messages":[{"role":"user","content":"Привет! Ответь одним предложением."}]}' | Set-Content -Path "$env:TEMP\fp-body.json" -Encoding UTF8
curl.exe -sS -H "Authorization: Bearer $env:FP_KEY" -H "Content-Type: application/json" -d "@$env:TEMP\fp-body.json" http://127.0.0.1:8080/v1/chat/completions
```

### curl в bash

```bash
curl -sS -H "Authorization: Bearer $FP_KEY" -H "Content-Type: application/json" -d '{"model":"auto","messages":[{"role":"user","content":"Привет! Ответь одним предложением."}]}' http://127.0.0.1:8080/v1/chat/completions
```

Ответ — обычный OpenAI-совместимый JSON. Числа и текст будут другими. Поле
`model` содержит модель, которую выбрал шлюз: при запросе `auto` это не
`auto`, а конкретная модель провайдера.

```json
{
  "id": "chatcmpl-...",
  "object": "chat.completion",
  "created": 1760000000,
  "model": "qwen3.7-max",
  "choices": [
    {
      "index": 0,
      "message": {
        "role": "assistant",
        "content": "Привет! Чем помочь?"
      },
      "finish_reason": "stop"
    }
  ],
  "usage": {
    "prompt_tokens": 18,
    "completion_tokens": 9,
    "total_tokens": 27
  }
}
```

Для потокового ответа добавьте `"stream":true` в JSON и флаг `-N` у curl.
Ответ придёт строками `data: {...}` и закончится строкой `data: [DONE]`.

Тот же запрос можно отправить из локального UI: откройте
`http://127.0.0.1:8080/ui` и перейдите в **Playground**. Если задан
`FP_ADMIN_API_KEY`, UI попросит его; без ключа UI доступен только с loopback.

![Тестовый чат в локальном Playground: запрос ушёл через шлюз, ответила Qwen, в ответе видно провайдера и usage](images/getting-started/test-chat.png)

### OpenCode

В корне репозитория уже лежит готовый `opencode.jsonc` с провайдером
FreeProxyAPI. Копировать его никуда не нужно. Нужен только бинарник `opencode`
в `PATH`; проверьте:

```powershell
opencode --version
```

```bash
opencode --version
```

Если команда не найдена, установите OpenCode по инструкции
<https://opencode.ai/docs/> и откройте новый терминал.

Задайте ключ в окружении процесса OpenCode и запустите его из корня
репозитория:

```powershell
$env:FREEPROXY_API_KEY = "<ваш-ключ>"
opencode
```

```bash
export FREEPROXY_API_KEY="<ваш-ключ>"
opencode
```

Либо одна команда `uv run freeproxy-opencode`: она проверит шлюз и запустит
OpenCode. Если `opencode.jsonc` в текущем каталоге нет, лаунчер создаст его из
`examples/opencode.jsonc`; существующий файл не перезаписывается без `--force`.
Для другого проекта (не корня репозитория) используйте
`uv run freeproxy-setup --agent opencode` или скопируйте
`examples/opencode.jsonc` в тот проект.

В TUI наберите `/models`; в веб-интерфейсе нажмите на название текущей модели
над полем ввода. Выберите провайдера **FreeProxyAPI** и модель **auto**. Для
кодинга подойдёт **coding**, для reasoning-задач — **reasoning**.

![Выбор модели в OpenCode (веб-интерфейс): провайдер FreeProxyAPI и модель Auto (GLM → Qwen → DeepSeek → Arena)](images/getting-started/opencode-model-selection.png)

Если OpenCode уже был запущен, перезапустите его после установки переменной
`FREEPROXY_API_KEY`: он читает ключ из окружения своего процесса.

## Если что-то пошло не так

Сначала запустите диагностику. Она read-only и не печатает секреты:

```bash
uv run freeproxy-doctor
uv run freeproxy-auth status
```

| Что видите | HTTP | Код или статус | Что делать |
|---|---:|---|---|
| `invalid_api_key` | 401 | `invalid_api_key` | Ключ в `Authorization` не совпадает с `FP_API_KEYS`. Проверьте `.env`, уберите кавычки и пробелы. В OpenCode проверьте `FREEPROXY_API_KEY`. |
| `provider_not_configured` | 503 | `provider_not_configured` (native), через шлюз часто `auth_required` или `provider_unavailable` | У провайдера нет токена. Выполните `uv run freeproxy-auth login <провайдер>` и проверьте `uv run freeproxy-auth status`. |
| `captcha_failed` | 503 | `captcha_failed` (native), через шлюз `captcha_required` | Автоматический GLM captcha solver выключен. Проще выбрать DeepSeek/Qwen. Включать legacy solver (`FP_GLM_CAPTCHA_SOLVER=1`) не рекомендуется: это может нарушать условия upstream. |
| `/readyz` вернул `503` | 503 | `not_ready` | Ни один провайдер не здоров. Проверьте `uv run freeproxy-auth status`, `uv run freeproxy-doctor` и логи шлюза. Достаточно одного живого провайдера. |

Точные ответы выглядят так.

`401 invalid_api_key`:

```json
{"error":{"message":"Invalid or missing API key","type":"authentication_error","code":"invalid_api_key","param":null,"hint":"Send a client key from FP_API_KEYS as `Authorization: Bearer <key>`. Run `freeproxy-doctor` if the gateway rejects it."}}
```

`/readyz` без живых провайдеров:

```json
{"status":"not_ready","rate_limit_profile":"balanced","providers":{"glm":{"ok":false},"qwen":{"ok":false},"deepseek":{"ok":false},"giga":{"ok":false}}}
```

Native-провайдер без токена (пример для DeepSeek):

```json
{"error":{"message":"DeepSeek token is not configured. Run `uv run freeproxy-auth login deepseek`.","type":"upstream_error","code":"provider_not_configured","param":null,"verification_reason":"auth","verification_action":"browser_login"}}
```

Через шлюз с включённой HITL-проверкой это же событие приходит как
`503 auth_required` с объектом `error.verification` (`reason: "auth"`,
`action: "browser_login"`).

Native GLM без captcha solver:

```json
{"error":{"message":"GLM automatic captcha solver is disabled. Set FP_GLM_CAPTCHA_SOLVER=1 to enable the legacy solver. GLM cannot complete requests without it.","type":"upstream_error","code":"captcha_failed","param":null,"verification_reason":"captcha","verification_action":"env_config"}}
```

Через шлюз при `FP_VERIFICATION_MODE=hybrid` или `async` это выглядит как
`503 captcha_required` с `error.verification.action = "env_config"`. Если
`error.verification.id` не пустой, можно попробовать
`uv run freeproxy-verify --list` и `uv run freeproxy-verify --session <id>`.
Для GLM это обычно не помогает: HITL не выдаёт `captcha_verify_param`,
поэтому надёжнее выбрать другого провайдера. Если у alias есть следующий
живой провайдер, шлюз может уйти в fallback, и ошибка GLM не дойдёт до
клиента.

## Куда дальше

- [troubleshooting.md](troubleshooting.md) — разбор ошибок, порт, ключи,
  лимиты, Windows и Linux.
- [providers.md](providers.md) — как устроены GLM, Qwen, DeepSeek, GigaChat и
  Arena, какие модели и ограничения у каждого.
- [auth.md](auth.md) — вход в браузере, обновление токенов, очистка и
  шифрованный перенос авторизации.
- [opencode.md](opencode.md) — подробная настройка OpenCode, модели и
  переменные окружения.
- [../README.md](../README.md) — полный список возможностей и команд.
