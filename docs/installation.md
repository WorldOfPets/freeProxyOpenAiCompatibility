# Установка и запуск

Установка, вход, запуск; быстро: `uv run freeproxy-init`/`uv run freeproxy-up`, вручную ниже.

## Требования

- Python **3.12+** (uv поставит его при необходимости), [uv](https://docs.astral.sh/uv/), Git — только для `git clone` (без Git распакуйте ZIP-архив `master`).
- Google Chrome или Chromium нужны для входа в веб-чаты и Qwen (без Chrome — `uv run playwright install chromium`); Node.js и Go не нужны.
- Короткий путь Linux/Windows — [getting-started.md](getting-started.md).

## Мастер `freeproxy-init`

```bash
uv run freeproxy-init
```

Мастер (русское меню): окружение, `.env`, вход, порт, шлюз. Создаёт `.env` с клиентским/admin ключами (заглушки заменяет, старый файл в бэкап, не
печатает), помогает войти в DeepSeek/Qwen/GLM (captcha вручную), настраивает клиент (`freeproxy-setup`), запускает шлюз без дубля, проверяет
`health`/`readyz`/модели/чат. Без публичного доступа/TLS; токены/конфиги меняет после подтверждения.

Режимы: `--check` (проверка; `--chat` сквозной запрос, важнее `--yes`), `--dry-run` (план), `--yes` (без вопросов/входа/клиентов/chat; CI).
Пропущенный chat не ошибка; без `/readyz` код `1`, подсказка `uv run freeproxy-auth login <provider>`; после входа:
`uv run freeproxy-init --check --chat` или `uv run freeproxy-check`. Windows: `--check`/`--dry-run` файлов не создают; запись: WARN «не проверены»
(ACL без пробы), не ложный OK; полный `freeproxy-init` пишет/удаляет временный файл.

Повторный запуск: меню восстановления. Заглушки (`replace-with-...`, `sk-your-...`) отсутствуют (`--check`: код `1`); в recovery `.env` правит
`uv run freeproxy-up --force-env`. Диагностика: [troubleshooting.md](troubleshooting.md).

## Одна команда `freeproxy-up`

```bash
uv run freeproxy-up
```

На новом `.env`: ключи (`0600`, не печатает), `freeproxy-doctor`, при необходимости CA Минцифры для GigaChat, шлюз в фоне (лог/PID
`~/.local/state/freeproxy`, Windows `%LOCALAPPDATA%\FreeProxyAPI\state`; `freeproxy-down`/`freeproxy-logs`). UI, `/admin/*`: admin key;
OpenCode только с `--opencode`. `.env` шире `0600` ужимается; невалидный `GIGA_CA_BUNDLE` переустанавливается. Нет `FP_ADMIN_API_KEY`:
`--force-env` или вручную ([configuration.md](configuration.md#fp_admin_api_key-в-новом-и-существующем-env)).

Режимы: `--dry-run`, `--opencode`/`--no-opencode`, `--no-start`, `--yes` (CA без вопроса), `--force-env` (пересоздать `.env` с
бэкапом/ключами), `--local-ui` (очистить `FP_ADMIN_API_KEY` с бэкапом, `FP_LOCAL_UI=1`), `--port`/`--base-url` (взаимоисключающие, иначе
код `2`), `--timeout`, `--force` (продолжить при ERROR doctor; разрешить `--local-ui` вне loopback/с proxy headers).

`.env`: только обычный файл; симлинк без `--force-env` отклоняется (в `.env.bak-*`, цель не читается); бэкап `0600`; висячее `.env.bak-*`
пропускается (`-1`, `-2`, ...); ошибка бэкапа `.env` не перезаписывает. Не-TTY: OpenCode не запускается даже с `--opencode`.

POSIX: каталог состояния (`gateway.log`/`gateway.pid`) к `0700`, `gateway.log` к `0600` (обычный файл); symlink каталога/лога, не-каталог,
не-обычный файл отклоняются с подсказкой без перехода по ссылке и изменения цели. Windows mode bits не применяет.

`--force-env` заменяет заглушку в `.env` (не в process environment), оба ключа заново, `FP_ALLOW_ANONYMOUS=false`. Анонимный loopback: пустой
`FP_API_KEYS` + `FP_ALLOW_ANONYMOUS=true` вручную; существующий анонимный `up` сохраняет. `FP_*`/`GIGA_*` в `.env` без учёта регистра.

`--local-ui`: очищает `FP_ADMIN_API_KEY` (бэкап), пишет `FP_LOCAL_UI=1`, остальное сохраняет; отказ при ключе в окружении, без `--force`:
не-loopback `FP_HOST`/`--base-url` или `FP_TRUST_PROXY_HEADERS=true`. Reverse proxy может подставить loopback `Host`: на общем/проксируемом
хосте оставьте ключ; перезапуск шлюза.

## Справка `freeproxy-help`

Офлайн-справка по скриптам `pyproject.toml`; шлюз не запускает, секретов не читает.

```bash
uv run freeproxy-help              # список команд
uv run freeproxy-help doctor       # справка команды (можно freeproxy-doctor)
uv run freeproxy-help --json       # реестр {"commands": [...]}
```

`--json` ASCII-safe (`\uXXXX`); не-UTF консоль заменяет непечатаемые символы на `?` (stderr: `\uXXXX`). Полный текст: `chcp 65001` или
`PYTHONIOENCODING=utf-8`.

## HTTP и API-ключи в CLI

Команды `freeproxy-status`, `freeproxy-check`, `freeproxy-verify` и
`freeproxy-setup` проверяют адрес, на который будет отправлен или настроен для
отправки API-ключ:

- `https://` — без предупреждений.
- `http://` на loopback (`127.0.0.1`, `::1`, `localhost`) — команда работает,
  но печатает предупреждение в stderr, когда ключ отправляется или
  конфигурируется. `freeproxy-setup` считает, что агент отправит ключ позже,
  поэтому проверяет адрес всегда, даже с `--no-verify` и без заданной
  переменной ключа.
- `http://` на не-loopback хосте без `--allow-insecure-http` — ошибка с кодом
  `2`; запрос не отправляется, конфиг агента не пишется. С флагом команда
  печатает предупреждение в stderr и продолжает работу.

Предупреждение и отказ срабатывают только при наличии ключа: для
`freeproxy-status` — клиентский или admin, для `freeproxy-check` — клиентский,
для `freeproxy-verify` — admin key; `freeproxy-setup` проверяет адрес всегда,
кроме режима `--list`. В `--json` режимах `freeproxy-status`, `freeproxy-check` и
`freeproxy-verify` отказ для non-loopback `http://` выводится как JSON
`{"ok": false, "error": ...}` в stdout, stderr при этом пуст. Предупреждения
всегда идут в stderr и в JSON не попадают. Значение ключа не печатается ни в
предупреждениях, ни в ошибках.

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

CLI откроет Chrome (без automation-флагов) для DeepSeek, Qwen, GLM, Arena: вход, при необходимости Access Verification вручную, тестовое
сообщение, Enter; заберёт токен, cookies, заголовки. Arena: ручной Cloudflare/reCAPTCHA; `login all --headless` пропускает Arena. YandexGPT:
`uv run freeproxy-auth login yandex` (API-ключ/folder ID без браузера); `login all` включает настроенный Yandex. Подробно: [auth.md](auth.md).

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
Минимум:

```dotenv
FP_API_KEYS=<ваш-длинный-ключ>
FP_ALLOW_ANONYMOUS=false
```

GLM fail-closed: Aliyun captcha не решается; шлюз не собирает captcha и не выдаёт `captcha_verify_param`. С токеном native:
`503 code=captcha_failed` (`verification_reason=captcha`, `verification_action=none`), через шлюз `503 captcha_required`
(`error.verification.action=none`); без токена native `provider_not_configured` (`auth`/`none`), `mode=off`: `provider_unavailable`/fallback; при
следующем target у alias ошибка уходит в fallback. `/readyz`: GLM не готов; используйте DeepSeek/Qwen/другого. `FP_VERIFICATION_MODE` управляет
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
`WARN` о модели проверки не отменяет. Swagger: `http://127.0.0.1:8080/docs`. UI: `http://127.0.0.1:8080/ui` (попросит admin key); без ключа
`uv run freeproxy-up --local-ui` (только loopback, `/admin/*` тоже; на общем хосте оставьте ключ). Подробности: [ui.md](ui.md).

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
