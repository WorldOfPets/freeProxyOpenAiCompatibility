# Установка и запуск

Справочник по установке, входу в провайдеры и запуску шлюза; быстрый путь — `uv run freeproxy-init` или `uv run freeproxy-up`, ручной — ниже.

## Требования

- Python **3.12+**, [uv](https://docs.astral.sh/uv/), Google Chrome или Chromium для Qwen (`uv run playwright install chromium`); Node.js и Go не нужны.

## Мастер `freeproxy-init`

```bash
uv run freeproxy-init
```

Интерактивный мастер (русское меню) проверяет окружение, `.env`, вход в провайдеры, порт и шлюз; создаёт `.env` с
клиентским и admin ключами (заглушки заменяет, старый файл — в бэкап, ключи не печатает); помогает войти в
DeepSeek/Qwen/GLM в браузере (captcha вручную); настраивает AI-клиент через `freeproxy-setup`; запускает шлюз без
второго экземпляра; проверяет `health`, `readyz`, модели и чат. Публичный доступ и отключение TLS не включаются, замена
токенов/конфигов — после подтверждения; `--local-ui` — явный режим без admin key.

Режимы: `--check` (только проверить; `--chat` — сквозной запрос, важнее `--yes`), `--dry-run` (план), `--yes`
(без вопросов, браузерного входа, клиентов и chat; для CI). Коды: пропущенный chat не ошибка; без готового `/readyz`
автопроверка выходит с кодом `1` и подсказкой `uv run freeproxy-auth login <provider>`; после входа —
`uv run freeproxy-init --check --chat` или `uv run freeproxy-check`.
На Windows `--check`/`--dry-run` не создают файлов, поэтому проверка записи в существующие каталоги даёт WARN
«не проверены» (ACL нельзя надёжно узнать без пробы) вместо ложного OK; полный `freeproxy-init` проверяет запись
временным файлом и удаляет его.

Повторный запуск — меню восстановления. Публичные заглушки (`replace-with-...`, `sk-your-...`) считаются отсутствующими (`--check` — код `1`); в recovery `.env` правит `uv run freeproxy-up --force-env`. Диагностика: [troubleshooting.md](troubleshooting.md).

## Одна команда `freeproxy-up`

```bash
uv run freeproxy-up
```

На новом `.env` создаёт клиентский и admin ключи (`0600`, не печатает), прогоняет `freeproxy-doctor`, при необходимости
ставит CA Минцифры для GigaChat и поднимает шлюз в фоне
(лог/PID — `~/.local/state/freeproxy`, Windows — `%LOCALAPPDATA%\FreeProxyAPI\state`; стоп/логи — `freeproxy-down`/`freeproxy-logs`).
UI и `/admin/*` защищены admin key; OpenCode сам не запускается — нужен `--opencode`. Права `.env` шире `0600`
ужимаются; невалидный `GIGA_CA_BUNDLE` переустанавливается. Нет `FP_ADMIN_API_KEY` — `--force-env` или вручную
([configuration.md](configuration.md#fp_admin_api_key-в-новом-и-существующем-env)).

Режимы: `--dry-run`, `--opencode`/`--no-opencode`, `--no-start`, `--yes` (CA без вопроса), `--force-env`
(пересоздать `.env` с бэкапом и ключами), `--local-ui` (очистить `FP_ADMIN_API_KEY` с бэкапом, `FP_LOCAL_UI=1`),
`--port`/`--base-url` (взаимоисключающие, иначе код `2`), `--timeout`, `--force`
(продолжить при ERROR doctor и разрешить `--local-ui` вне loopback/с proxy headers).

`.env` — только обычный файл: симлинк отклоняется без `--force-env` (сохраняется как `.env.bak-*`, цель не читается); бэкап `0600`, висячее `.env.bak-*` пропускается (`-1`, `-2`, ...); при ошибке бэкапа `.env` не перезаписывается. В не-TTY OpenCode не запускается даже с `--opencode`.

На POSIX каталог состояния (`gateway.log`/`gateway.pid`) создаётся/приводится к `0700`, а `gateway.log` создаётся/приводится
к `0600` (обычный файл); symlink вместо каталога/лога, не-каталог или не-обычный файл отклоняются ошибкой с подсказкой
без перехода по ссылке и без изменения цели. Windows mode bits не применяет.

`--force-env` заменяет заглушку в `.env`, но не process environment; оба ключа генерируются заново; ставит
`FP_ALLOW_ANONYMOUS=false`. Анонимный loopback: пустой `FP_API_KEYS` + `FP_ALLOW_ANONYMOUS=true` вручную; существующий
анонимный режим `up` сохраняет. Имена `FP_*`/`GIGA_*` в `.env` читаются без учёта регистра.

`--local-ui`: очищает `FP_ADMIN_API_KEY` (бэкап), пишет `FP_LOCAL_UI=1`, остальное сохраняет; откажется при ключе в
окружении, а без `--force` — при не-loopback `FP_HOST`/`--base-url` или `FP_TRUST_PROXY_HEADERS=true`. Reverse proxy
может подставить loopback `Host` — на общем/проксируемом хосте оставьте ключ; шлюз перезапустите.

## Справка `freeproxy-help`

Офлайн-справка по консольным скриптам из `pyproject.toml`; шлюз не запускает, секретов не читает.

```bash
uv run freeproxy-help              # список команд
uv run freeproxy-help doctor       # справка команды (можно freeproxy-doctor)
uv run freeproxy-help --json       # реестр {"commands": [...]}
```

`--json` ASCII-safe (`\uXXXX`); обычный вывод на не-UTF консоли заменяет непечатаемые символы на `?` (stderr — `\uXXXX`). Полный текст: `chcp 65001` или `PYTHONIOENCODING=utf-8`.

## Ручная установка

### 1. Зависимости

```bash
uv sync
uv run playwright install chromium   # не нужно, если установлен Google Chrome
```

### 2. Авторизация в браузере

```bash
uv run freeproxy-auth login all
```

CLI откроет обычный Chrome (без automation-флагов) для DeepSeek, Qwen, GLM и Arena: войдите, при необходимости пройдите
Access Verification вручную, отправьте тестовое сообщение и нажмите Enter — затем CLI заберёт токен, cookies и
заголовки. Для Arena — ручной Cloudflare/reCAPTCHA; `login all --headless` пропускает Arena. YandexGPT отдельно:
`uv run freeproxy-auth login yandex` (API-ключ и folder ID без браузера); `login all` включает Yandex, если он настроен.
Подробно: [auth.md](auth.md).

Проверка: `uv run freeproxy-auth status`. На `503 captcha_required`/`waf_challenge`/`auth_required`:

```bash
uv run freeproxy-verify --list
uv run freeproxy-verify --provider qwen
# или: uv run freeproxy-verify --session ver_...
```

Chrome с профилем открывается только после подтверждения; `--dry-run` и `--no-open` браузер не открывают ([verification.md](verification.md)).

Удалить креды: `uv run freeproxy-auth clear --provider <glm|qwen|deepseek|arena|yandex|giga|all>`
(для `all` также `*.bak-*` профилей/экспортов, `secrets/*.vault`, `tokens.json.bak-*`, `.env.bak-*`, staging и `FP_AUTH_PASSPHRASE` рядом; [auth.md](auth.md#7-отзыв-доступа-и-очистка)).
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

`FP_API_KEYS` в шаблоне пуст намеренно: `freeproxy-up`/`freeproxy-init` генерируют ключ; прямой запуск с пустым или публичным ключом завершится ошибкой. Минимум:

```dotenv
FP_API_KEYS=<ваш-длинный-ключ>
FP_ALLOW_ANONYMOUS=false
```

GLM fail-closed: Aliyun captcha не решается автоматически, шлюз не собирает captcha и не выдаёт `captcha_verify_param`.
С GLM-токеном native отвечает `503` `code=captcha_failed` (`verification_reason=captcha`, `verification_action=none`),
через шлюз — `503 captcha_required` (`error.verification.action=none`); без токена native — `provider_not_configured`
(`auth`/`none`), при `mode=off` шлюз — `provider_unavailable`/fallback. При следующем target у alias ошибка уходит в
fallback. `/readyz` показывает GLM неготовым; используйте DeepSeek, Qwen или другого. `FP_VERIFICATION_MODE` управляет
HITL отдельно и GLM не включает. Достаточно **одного** провайдера (`/readyz` → `200`, если хоть один здоров);
`FP_API_KEYS` — клиентский ключ, не токен провайдера.

```bash
uv run python scripts/check_upstreams.py
uv run freeproxy
```

`freeproxy --help`/`--version` (и `python -m freeproxy --help`) печатают справку/версию и выходят без uvicorn;
неизвестный аргумент или некорректный `--port` — код `2`. `--host HOST`/`--port PORT` (1..65535) переопределяют адрес
только для процесса и приоритетнее `FP_HOST`/`FP_PORT`, не меняя `.env`.

`scripts/run_upstreams.py` — deprecated-алиас (bridge-портов `3001`/`3264`/`9655` нет): запускает `freeproxy`, `--help`
ничего не запускает, неизвестные аргументы — код `2`, код выхода `freeproxy` пробрасывается. Демо-лаунчеры
(`freeproxy-demo`) — [providers.md](providers.md#pollinations-classic-демо-провайдер); их `--help`/`--version` безопасны
(до чтения `.env` и перезаписи `opencode.jsonc`), неизвестные аргументы — код `2`; обычный `freeproxy` держит демо
выключенным.

### 4. Проверка

```bash
curl http://127.0.0.1:8080/health
curl -H "Authorization: Bearer <ваш-ключ>" http://127.0.0.1:8080/v1/models
uv run python scripts/smoke.py --api-key <ваш-ключ>
```

`scripts/smoke.py` проверяет non-stream (`gateway-ok` отдельным токеном) и SSE до `data: [DONE]` без error-событий;
ошибка — `FAIL` и код `1`, `WARN` о модели проверки не отменяет. Swagger: `http://127.0.0.1:8080/docs`. UI:
`http://127.0.0.1:8080/ui` — попросит admin key; без ключа — `uv run freeproxy-up --local-ui`
(только loopback, `/admin/*` тоже; на общем хосте оставьте ключ). Подробности: [ui.md](ui.md).

## Portable-сборки

Готовые архивы из Releases без Python/uv/прав администратора; таблица архивов, `SHA256SUMS`, systemd и чек-лист VM: [portable.md](portable.md).

## OpenCode и другие агенты

OpenCode, `opencode.jsonc`, лаунчер `freeproxy-opencode` и мульти-агентная схема: [opencode.md](opencode.md). Codex, Continue, Cline, Roo, Cursor и Claude Code: [agents.md](agents.md).

## Куда дальше

[configuration.md](configuration.md) — окружение и `config/providers.json`; [troubleshooting.md](troubleshooting.md) — ошибки; [api.md](api.md) — endpoints; [rate-limiting.md](rate-limiting.md) — лимиты и заголовки.
