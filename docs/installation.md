# Установка и запуск

Установка, вход, запуск; быстро: `uv run freeproxy-init`/`uv run freeproxy-up`, вручную ниже.

## Требования

- Python **3.12+** (uv поставит его при необходимости), [uv](https://docs.astral.sh/uv/), Git — только для `git clone` (без Git распакуйте ZIP-архив `master`).
- Google Chrome (используется автоматически) или Chromium нужны для входа в веб-чаты и Qwen; без Chrome — `uv run playwright install chromium` (также обязательно для `--browser playwright` / `FP_AUTH_BROWSER_CHANNEL=playwright`). Node.js и Go не нужны.
- Короткий путь Linux/Windows — [getting-started.md](getting-started.md).

## Мастер `freeproxy-init`

```bash
uv run freeproxy-init
```

Мастер (русское меню): окружение, `.env`, вход, порт, шлюз. Создаёт `.env` с клиентским/admin ключами (заглушки заменяет, старый файл в бэкап, не
печатает), помогает войти в DeepSeek/Qwen/GLM (captcha вручную), настраивает клиент (`freeproxy-setup`), запускает шлюз без дубля, проверяет
`health`/`readyz`/модели/чат. Без публичного доступа/TLS; токены/конфиги меняет после подтверждения.

Режимы: `--check` (проверка; `--chat` сквозной запрос, важнее `--yes`), `--dry-run` (план), `--yes` (без вопросов/входа/клиентов/chat; CI),
`--allow-insecure-http` (не-loopback `http://` с ключом).
Пропущенный chat не ошибка; без `/readyz` код `1`, подсказка `uv run freeproxy-auth login <provider>`; после входа:
`uv run freeproxy-init --check --chat` или `uv run freeproxy-check`. Windows: `--check`/`--dry-run` файлов не создают; запись: WARN «не проверены»
(ACL без пробы), не ложный OK; полный `freeproxy-init` пишет/удаляет временный файл.

Повторный запуск: меню восстановления. Заглушки (`replace-with-...`, `sk-your-...`) отсутствуют (`--check`: код `1`); в recovery `.env` правит
`uv run freeproxy-up --force-env`. Диагностика: [troubleshooting.md](troubleshooting.md).

## Одна команда `freeproxy-up`

```bash
uv run freeproxy-up
```

`freeproxy-up` создаёт/обновляет `.env` (`0600`, значения ключей не печатает), прогоняет `freeproxy-doctor` (включая реальный
пробный запуск браузера с allowlist env без `FP_*`/`GIGA_*`/proxy-секретов, в отдельной группе процессов с завершением при таймауте/`Ctrl+C`),
при необходимости ставит CA Минцифры для GigaChat и запускает шлюз в фоне (лог/PID
`~/.local/state/freeproxy`, Windows `%LOCALAPPDATA%\FreeProxyAPI\state`; `freeproxy-down`/`freeproxy-logs`). На новом `.env`
генерируется клиентский ключ; на безопасном loopback команда по умолчанию готовит keyless UI: очищает сгенерированный/пустой
`FP_ADMIN_API_KEY` (с бэкапом для существующего файла), записывает `FP_LOCAL_UI=1` и после успешного запуска автоматически открывает UI
`http://127.0.0.1:8080/ui` в браузере (если браузер не открылся — откройте URL вручную). UI и `/admin/*` в этом режиме доступны
только с loopback. Существующий реальный `FP_ADMIN_API_KEY` в `.env` **сохраняется** без изменений и бэкапа, keyless не включается (при
`--force-env` ключ ротируется в новый сгенерированный, admin-защита сохраняется) — для перехода на keyless нужен явный
`uv run freeproxy-up --keyless-ui`. На небезопасном хосте/при `FP_TRUST_PROXY_HEADERS=true` keyless
по умолчанию не включается: печатается WARNING, gateway запускается, admin key/настройки сохраняются. Ключ в окружении процесса
оставляет gateway защищённым и admin-настройки `.env` не меняет. Если ни один провайдер не авторизован, сводка печатает
`FreeProxyAPI started, but no provider is authorized yet`, `next: uv run freeproxy-auth login deepseek` и напоминание `FP_API_KEYS in .env`.
OpenCode только с `--opencode`.
`.env` шире `0600` ужимается; невалидный `GIGA_CA_BUNDLE` переустанавливается. Матрица admin-key:
[configuration.md](configuration.md#fp_admin_api_key-и-fp_local_ui-при-freeproxy-up).

Режимы: `--dry-run`, `--opencode`/`--no-opencode`, `--no-start`, `--no-open` (не открывать UI в браузере), `--yes` (CA без вопроса), `--force-env` (пересоздать `.env` с
бэкапом/новым клиентским ключом; прежний реальный `FP_ADMIN_API_KEY` ротируется, admin-защита сохраняется, keyless для него — только с
`--keyless-ui`), `--keyless-ui` (явно очистить `FP_ADMIN_API_KEY` с бэкапом и включить keyless loopback UI; отказ при
непустом ключе/ложном `FP_LOCAL_UI` в процессе и без `--force` на не-loopback/trust-proxy), `--port`/`--base-url` (взаимоисключающие, иначе код
`2`), `--timeout`, `--force` (продолжить при ERROR doctor и разрешить `--keyless-ui` на не-loopback/trust-proxy хосте с предупреждением;
отказы из-за process environment не обходит). Прежний флаг локального UI удалён — неизвестные флаги отклоняются с кодом `2`.

`.env`: только обычный файл; симлинк без `--force-env` отклоняется (в `.env.bak-*`, цель не читается); бэкап `0600`; висячее `.env.bak-*`
пропускается (`-1`, `-2`, ...); ошибка бэкапа `.env` не перезаписывает. Не-TTY: OpenCode не запускается даже с `--opencode`.

POSIX: каталог состояния (`gateway.log`/`gateway.pid`) к `0700`, `gateway.log` к `0600` (обычный файл); symlink каталога/лога, не-каталог,
не-обычный файл отклоняются с подсказкой без перехода по ссылке и изменения цели. Windows mode bits не применяет.

`--force-env` заменяет заглушку в `.env` (не в process environment), заново генерирует клиентский ключ и выставляет
`FP_ALLOW_ANONYMOUS=false`. Если до запуска в `.env` был реальный `FP_ADMIN_API_KEY`, он ротируется в новый сгенерированный ключ, а
admin-защита сохраняется (keyless не включается; очистка — только с `--keyless-ui`). Если прежнего реального admin key не было, на
безопасном loopback затем действует обычный keyless-режим (`FP_ADMIN_API_KEY` очищается, пишется `FP_LOCAL_UI=1`), а на небезопасном
хосте — WARNING и admin key остаётся. Анонимный loopback: пустой `FP_API_KEYS` + `FP_ALLOW_ANONYMOUS=true` вручную; существующий
анонимный `up` сохраняет. `FP_*`/`GIGA_*` в `.env` без учёта регистра.

Keyless-режим `freeproxy-up` по умолчанию включается только для свежего `.env`/пустого `FP_ADMIN_API_KEY` на безопасном loopback и рассчитан
на одну доверенную машину. Существующий реальный `FP_ADMIN_API_KEY` сохраняется (без бэкапа, keyless не включается; с `--force-env`
ротируется и admin-защита сохраняется); для его очистки используйте `--keyless-ui`. На небезопасном хосте/при `FP_TRUST_PROXY_HEADERS=true` keyless по умолчанию не включается (WARNING, настройки
сохраняются), а `--keyless-ui` без `--force` откажет (с `--force` — предупреждение). `--keyless-ui` также отказывает, если
непустой `FP_ADMIN_API_KEY` задан в окружении процесса или там явно задан ложный `FP_LOCAL_UI` (`false`/`0`/`no`/`off`). Reverse proxy может
подставить loopback `Host`: на общем или проксируемом хосте оставьте admin key (`FP_ADMIN_API_KEY`, `FP_LOCAL_UI=false`) и запускайте
`uv run freeproxy` напрямую, а не keyless-режим. Уже запущенный gateway перезапустите, чтобы он перечитал `.env`.

## Справка `freeproxy-help`

Офлайн-справка по скриптам `pyproject.toml`; шлюз не запускает, секретов не читает.

```bash
uv run freeproxy-help              # список команд
uv run freeproxy-help doctor       # справка команды (можно freeproxy-doctor)
uv run freeproxy-help --json       # реестр {"commands": [...]}
```

`--json` ASCII-safe (`\uXXXX`); не-UTF консоль заменяет непечатаемые символы на `?` (stderr: `\uXXXX`). Полный текст: `chcp 65001` или
`PYTHONIOENCODING=utf-8`.

Desktop/GUI: машинный JSON-контракт `freeproxy-ctl` (оболочка, команды, коды выхода) - [desktop-contract.md](desktop-contract.md).

## HTTP и API-ключи в CLI

`freeproxy-status`, `freeproxy-check`, `freeproxy-verify`, `freeproxy-setup`, `freeproxy-init`,
`freeproxy-models`, `freeproxy-doctor`, `freeproxy-up`, `freeproxy-opencode`, `freeproxy-ctl` и `scripts/smoke.py`
проверяют адрес до отправки ключа:

- `https://` — без предупреждений.
- `http://` на loopback (`127.0.0.1`, `::1`, `localhost`) — предупреждение в
  stderr (кроме `freeproxy-doctor`), команда продолжает.
- `http://` на не-loopback хосте без `--allow-insecure-http` —
  `status`/`check`/`verify`/`setup`/`models` выходят с кодом `2` до запроса/записи,
  `init` — с кодом `1` до запроса; `doctor` пропускает `/v1/models` с WARN; `up`
  отказывается до запросов/записи; `freeproxy-opencode` — ошибка и код `1` до
  запроса/записи (включая `--dry-run`); `scripts/smoke.py` печатает `FAIL` и выходит с
  кодом `1` до запроса. С флагом — предупреждение и продолжение (у `doctor` без него).

Проверка срабатывает при наличии ключа (у `setup` — всегда, кроме `--list`; у `status`
не срабатывает с `--no-network`; у `freeproxy-opencode` анонимный placeholder ключом не
считается; лаунчер также проверяет `baseURL` провайдера с ключом в локальных `opencode.jsonc`,
`.opencode/opencode.json(c)`/`opencode.json` и глобальных/системных конфигах OpenCode — битый JSONC отказ, `--force` берёт пример, предупреждения до probe/записи). В `--json` у `status`/`check`/`verify`/`models` отказ —
`{"ok": false, "error": ...}` в stdout, stderr пуст; предупреждения всегда в stderr
и в JSON не попадают. Значения ключей не печатаются. Подробности —
[troubleshooting.md](troubleshooting.md#http-и-ключи-в-диагностике).

## Ручная установка

### 1. Зависимости

```bash
git clone https://github.com/WorldOfPets/freeProxyOpenAiCompatibility.git
cd freeProxyOpenAiCompatibility
uv sync
uv run playwright install chromium   # не нужно, если установлен Google Chrome
```

### 2. Авторизация в браузере

```bash
uv run freeproxy-auth login all
```

`login all` открывает Chrome (без automation-флагов) для DeepSeek, Qwen и GLM: вход, при необходимости Access Verification вручную,
тестовое сообщение, Enter; заберёт токен, cookies, заголовки. `login all --headless` идёт по тем же трём провайдерам. Для первого запуска
достаточно одного: `uv run freeproxy-auth login deepseek` (или `qwen`). GLM после логина отвечает fail-closed (`captcha_failed`); подсказки
первого входа предлагают DeepSeek/Qwen/Arena, а GLM помечают fail-closed. Arena и
YandexGPT в `login all` не входят: Arena — только явный `uv run freeproxy-auth login arena` (нужен видимый Chrome для Cloudflare/reCAPTCHA),
Yandex — только явный `uv run freeproxy-auth login yandex` (API-ключ/folder ID без браузера). По умолчанию вход идёт через системный
Chrome; `--browser playwright` / `FP_AUTH_BROWSER_CHANNEL=playwright` запускает bundled Chromium (нужен `uv run playwright install
chromium`, системный Chrome пропускается, но automation-браузер может не пройти капчу/WAF; `--browser chromium` лишь предпочитает
системный Chromium). `FP_AUTH_BROWSER_CHANNEL` валидируется runtime (`chrome`/`chromium`/`playwright`/`bundled`, иначе ошибка значения; doctor предупреждает
о неизвестном канале); отсутствующий/неисполняемый (включая каталог) `FP_AUTH_CHROME_PATH` игнорируется runtime с откатом на
автоопределение/bundled-браузер, doctor выводит WARN `ignored, runtime falls back to auto-detected browsers`. Занятый профиль Qwen: CLI
различает gateway/Playwright и окно Chrome/Chromium с PID; остановите gateway (`uv run freeproxy-down`), повторите `login qwen` и снова
запустите `uv run freeproxy-up` (окно Chrome/Chromium закройте); для HITL — `freeproxy-verify --provider qwen`, устаревший/zombie/огромный или
чужой PID lock CLI очищает сам с перепроверкой PID перед удалением (битый/нечитаемый не блокирует вход и не удаляется) ([auth.md](auth.md)).

Если Qwen не может запустить браузер, native отвечает `503 browser_unavailable` с подсказкой `uv run playwright install chromium`; это не
verification-сигнал и HITL-сессия не создаётся.

Проверка: `uv run freeproxy-auth status`. На `503 captcha_required`/`waf_challenge`/`auth_required`:

```bash
uv run freeproxy-verify --list
uv run freeproxy-verify --provider qwen
# или: uv run freeproxy-verify --session ver_...
```

Chrome с профилем открывается только после подтверждения; `--dry-run` и `--no-open` браузер не открывают ([verification.md](verification.md)).

Удалить креды: `uv run freeproxy-auth clear --provider <glm|qwen|deepseek|arena|yandex|giga|all>` (для `all`: `*.bak-*` профилей/экспортов,
`secrets/*.vault`, `tokens.json.bak-*`, `.env.bak-*`, staging и `FP_AUTH_PASSPHRASE` рядом; [auth.md](auth.md#7-отзыв-доступа-и-очистка)).
Экспорт/импорт зашифрованного профиля:

```bash
uv run freeproxy-auth profile export --provider all --out secrets/auth-profile.vault
uv run freeproxy-auth profile import --in secrets/auth-profile.vault
# на той же машине с существующим профилем:
uv run freeproxy-auth profile import --in secrets/auth-profile.vault --force
```

Парольная фраза, Windows/Chrome и `secrets/audit.log`: [auth.md](auth.md#8-шифрованный-экспорт-и-импорт-профиля).

### 3. Ключ и запуск

```bash
cp .env.example .env
uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
```

`FP_API_KEYS` в шаблоне пуст намеренно: `freeproxy-up`/`freeproxy-init` генерируют ключ; прямой запуск с пустым/публичным ключом: ошибка.
Для UI при ручном запуске задайте `FP_ADMIN_API_KEY` или включите `FP_LOCAL_UI=1` (только loopback). Минимум:

```dotenv
FP_API_KEYS=<ваш-длинный-ключ>
FP_ALLOW_ANONYMOUS=false
```

GLM fail-closed: Aliyun captcha не решается; шлюз не собирает captcha и не выдаёт `captcha_verify_param`. С токеном native:
`503 code=captcha_failed` (`verification_reason=captcha`, `verification_action=none`), через шлюз `503 captcha_required`
(`error.verification.action=none`); без токена native `provider_not_configured` (`auth`/`none`), `mode=off`: `provider_unavailable`/fallback;
`provider_not_configured` non-parkable (без ожидания 90 c и HITL-сессии); при следующем target у alias ошибка уходит в fallback. `/readyz`: GLM не готов; используйте DeepSeek/Qwen/другого. `FP_VERIFICATION_MODE` управляет
HITL отдельно, GLM не включает. Достаточно **одного** провайдера (`/readyz` → `200`, если здоров хоть один); `FP_API_KEYS`: клиентский ключ,
не токен провайдера.

```bash
uv run python scripts/check_upstreams.py
uv run freeproxy
```

`freeproxy --help`/`--version` (`python -m freeproxy --help`) печатают справку/версию и выходят без uvicorn; неизвестный аргумент или
некорректный `--port`: код `2`. `--host HOST`/`--port PORT` (1..65535) меняют адрес только процесса, приоритетнее `FP_HOST`/`FP_PORT`, не
меняя `.env`.

`scripts/run_upstreams.py`: deprecated-алиас (bridge-портов `3001`/`3264`/`9655` нет), запускает `freeproxy`; `--help` ничего не запускает;
неизвестные аргументы: код `2`; выход `freeproxy` пробрасывается. Демо-лаунчеры (`freeproxy-demo`) —
[providers.md](providers.md#pollinations-classic-демо-провайдер); `--help`/`--version` безопасны (до чтения `.env` и перезаписи
`opencode.jsonc`), неизвестные аргументы: код `2`; обычный `freeproxy` держит демо выключенным.

### 4. Проверка

```bash
curl -sS http://127.0.0.1:8080/health
curl -sS http://127.0.0.1:8080/readyz
curl -sS -H "Authorization: Bearer <ваш-ключ>" http://127.0.0.1:8080/v1/models
uv run python scripts/smoke.py --api-key <ваш-ключ>
```

| Команда | Ожидаемый результат |
|---|---|
| `/health` | `"status":"ok"` |
| `/readyz` | `200` и `"status":"ready"`; `503`: нет живого провайдера |
| `/v1/models` | `"object":"list"` и непустой `data` |

Первое сообщение через `auto` (OpenAI-совместимый запрос):

```bash
export FP_KEY="<ваш-ключ>"
curl -sS -H "Authorization: Bearer $FP_KEY" -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"Привет! Ответь одним предложением."}]}' \
  http://127.0.0.1:8080/v1/chat/completions
```

Ожидается `"object":"chat.completion"`, текст в `choices[0].message.content`; `model` — выбранная модель (не `auto`). Поток:
`"stream":true` и `curl -N`; строки `data: {...}` до `data: [DONE]`. Windows PowerShell ломает кавычки в `-d`: JSON в файл, затем
`-d "@$env:TEMP\fp-body.json"`:

```powershell
'{"model":"auto","messages":[{"role":"user","content":"Привет!"}]}' | Set-Content -Path "$env:TEMP\fp-body.json" -Encoding UTF8
curl.exe -sS -H "Authorization: Bearer $env:FP_KEY" -H "Content-Type: application/json" -d "@$env:TEMP\fp-body.json" http://127.0.0.1:8080/v1/chat/completions
```

`scripts/smoke.py` проверяет non-stream (`gateway-ok` отдельным токеном) и SSE до `data: [DONE]` без error-событий; ошибка: `FAIL` и код `1`,
`WARN` о модели проверки не отменяет. Не-loopback `http://` с ключом — только с `--allow-insecure-http` (иначе `FAIL` и код `1` до запроса);
loopback `http://` — предупреждение в stderr. Swagger: `http://127.0.0.1:8080/docs`. UI: `http://127.0.0.1:8080/ui`; свежий loopback-запуск `uv run
freeproxy-up` по умолчанию готовит keyless UI (пишет `FP_LOCAL_UI=1`) и открывает его в браузере автоматически (если браузер не
открылся — откройте URL вручную; первая кнопка меню — «Чат»). Существующий реальный `FP_ADMIN_API_KEY` сохраняется (UI защищён;
`--force-env` ротирует его, сохраняя admin-защиту); для keyless выполните `uv run freeproxy-up --keyless-ui` (очищает ключ с бэкапом).
При ручном запуске `uv run freeproxy` шаблон оставляет UI
закрытым: задайте `FP_ADMIN_API_KEY` или включите `FP_LOCAL_UI=1` только на loopback. На общем/проксируемом хосте admin key обязателен и
запускайте `uv run freeproxy` напрямую. Подробности: [ui.md](ui.md).

## Portable-сборки

Готовые архивы из Releases без Python/uv/прав администратора; архивы, `SHA256SUMS`, systemd и чек-лист VM: [portable.md](portable.md).

## OpenCode и другие агенты

OpenCode, `opencode.jsonc`, лаунчер `freeproxy-opencode` и мульти-агентная схема: [opencode.md](opencode.md). Codex, Continue, Cline, Roo, Cursor и
Claude Code: [agents.md](agents.md).

## Куда дальше

[configuration.md](configuration.md): окружение и `config/providers.json`; [troubleshooting.md](troubleshooting.md): ошибки; [api.md](api.md):
endpoints; [rate-limiting.md](rate-limiting.md): лимиты и заголовки.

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
