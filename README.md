# FreeProxyAPI

Единый OpenAI-совместимый прокси к веб-чатам GLM, Qwen и DeepSeek, к
GigaChat и YandexGPT. Все провайдеры работают **внутри одного Python-процесса**:

- **DeepSeek Web** — PoW через `wasmtime`, сессии и SSE; порт
  [FreeDeepseekAPI](https://github.com/ForgetMeAI/FreeDeepseekAPI);
- **GLM / Z.AI** — прямой HTTP, подпись, device-token pool и legacy Aliyun
  captcha (выключена по умолчанию);
  порт [GLM-Free-API](https://github.com/izaart95-jpg/GLM-Free-API);
- **Qwen Chat** — встроенный Playwright-сеанс, который выполняет запросы из
  реальной страницы (Qwen WAF не пропускает обычный HTTP); порт
  [FreeQwenApi](https://github.com/y13sint/FreeQwenApi);
- **GigaChat (Sber)** — официальный OpenAI-совместимый API с OAuth-токеном и
  российским CA bundle; `tools` транслируются в legacy `functions`, поэтому
  tool calling работает через адаптер. Креденшелы задаются в окружении.
  Гайд: [docs/gigachat.md](docs/gigachat.md).
- **YandexGPT (Yandex AI Studio)** — официальный OpenAI-совместимый HTTP API:
  `Authorization: Api-Key`, model URI `gpt://<folder>/<model>`,
  `max_completion_tokens` и tools. Провайдер выключен по умолчанию; после
  `freeproxy-auth login yandex` (или `login all`) `auto_enable` включает его при
  старте. Гайд:
  [docs/providers/yandexgpt.md](docs/providers/yandexgpt.md).

Прокси написан на **Python 3.12 / FastAPI / httpx** и управляется через **uv**.
Он даёт один адрес `http://127.0.0.1:8080/v1`, один клиентский ключ, общий
список моделей, alias-маршрутизацию с fallback и многоуровневые rate limit'ы.

> **Статус порта.** Внешние bridge-процессы и порты `3001`, `3264`, `9655`
> больше не нужны. `uv run freeproxy` — единственный сервис. Qwen требует
> установленный Chrome/Chromium; GLM по умолчанию не решает captcha
> автоматически: legacy-генератор включается только `FP_GLM_CAPTCHA_SOLVER=1`,
> а `tokens.sqlite` собирается один раз для этого же legacy-пути.
> Подробно: [docs/native-port.md](docs/native-port.md).

## Возможности

- OpenAI-compatible `POST /v1/chat/completions` (JSON и SSE streaming) и
  `POST /v1/responses` (JSON/SSE, function calling и custom tools вроде
  `apply_patch`) для современного Codex CLI.
- Проброс `tools`, `tool_calls` и reasoning-полей без потери структуры.
  Vision-части пока не загружаются нативными провайдерами и заменяются на
  `[image]` (см. `docs/native-port.md`).
- Единый `GET /v1/models` с пространствами имён `glm/...`, `qwen/...`,
  `deepseek/...`, `giga/...`, `yandex/...`, `arena/...`.
- Алиасы `auto`, `fast`, `coding`, `reasoning`, `vision` с fallback между
  провайдерами до первого байта ответа; `arena-ai` — fallback-цепочка
  Arena → Qwen Max → DeepSeek Chat (ToS/аккаунт risk). Arena выключена по
  умолчанию и включается только локальным opt-in; при запросах с непустым
  `tools` провайдеры с `supports_tools: false` (Arena) пропускаются, а
  демо-провайдер остаётся доступен и сам вычищает `tools` из payload.
- Аутентификация клиентов по API-ключу (`Bearer` или `X-API-Key`).
- Лимиты: общий RPM, RPM на клиента, суточная квота, RPM/сутки и concurrency
  на каждого провайдера, очередь и circuit breaker.
- `429` с `Retry-After` и стандартными `X-RateLimit-*` заголовками.
- Health/readiness и админ-статистика без утечки ключей.
- Локальный веб-интерфейс `/ui` (Jinja2 + vanilla JS, без CDN и сборки):
  dashboard, провайдеры/модели, auth-статус и экспорт, ring-buffer логов,
  SSE-playground, переключатель rate-limit и генератор `opencode.jsonc`.
  Защищён admin key или loopback, серверной сессией, CSRF и строгим CSP;
  `/v1/*` и `/admin/*` не меняются. Подробно: [docs/ui.md](docs/ui.md).
- Opt-in egress-прокси пул (`FP_PROXY_*`): HTTP-трафик выбранных провайдеров
  идёт через доверенные HTTP(S)- или SOCKS5-прокси; по умолчанию выключен.
  SOCKS5 работает только для HTTP-транспортов, browser egress — только HTTP(S).
  У Qwen/Arena
  browser egress включается отдельным флагом `egress_browser` и требует
  `egress_proxy`; без него браузер идёт напрямую (`--no-proxy-server`).
  `freeproxy-auth`, `freeproxy-verify`, OAuth/captcha и CA всегда напрямую.
  При отсутствии здоровых прокси — fail closed без direct-fallback.
  В `/ui/providers` есть read-only карточка «Egress-прокси»: health, регионы,
  allowlist и предупреждения, без редактирования.
  Экспериментальная функция, требует ручной проверки; гайд и чек-лист:
  умолчанию и включается только локальным opt-in; запросы с непустым `tools`
  не идут в провайдеров с `supports_tools: false` (Arena), а демо-провайдер
  сам вычищает `tools`.
- Аутентификация клиентов по API-ключу (`Bearer` или `X-API-Key`), лимиты
  RPM/сутки/concurrency, очередь, circuit breaker, `429` с `Retry-After` и
  `X-RateLimit-*`.
- Профили rate-limit `safe` / `balanced` / `max` (`FP_RATE_LIMIT_PROFILE`) и
  per-provider override `rate_limit_profile`.
- Health/readiness и админ-статистика без утечки ключей; локальный `/ui`
  (Jinja2 + vanilla JS, без CDN и сборки), защищённый admin key/loopback,
  сессией, CSRF и CSP. Подробно: [docs/ui.md](docs/ui.md).
- Opt-in egress-прокси пул (`FP_PROXY_*`) с fail closed; экспериментальная
  функция, требует ручной проверки:
  [docs/egress-proxy.md](docs/egress-proxy.md#статус-и-обязательная-ручная-проверка).
- Браузерная авторизация `freeproxy-auth login deepseek|qwen|glm|arena` и
  ручной `freeproxy-auth login yandex` (API-ключ и folder ID в token store);
  `login all` включает Yandex, если он настроен. Шифрованный
  `profile export/import` (AES-256-GCM + scrypt) и журнал `secrets/audit.log`.
- YandexGPT выключен по умолчанию: `auto_enable` включает его при старте,
  когда API-ключ и folder ID есть в token store или в `YANDEX_*`; UI
  playground сразу показывает `yandex/...`.
- Human-in-the-loop верификация (`freeproxy-verify`): `hybrid`/`async`/`off`,
  `503` с `verification_id`, ручной проход в браузерном профиле, captcha не
  обходится автоматически. Подробно: [docs/verification.md](docs/verification.md).
- `freeproxy-setup` подключает OpenCode, Codex и Continue и печатает шаги для
  Cline/Roo/Cursor, не записывая API-ключи в конфиги.
- JSON-логи с `X-Request-ID`, без логирования промптов и секретов;
  Docker/Compose, smoke-скрипты, pytest и ruff.
- Готовые конфиги OpenCode V2: `examples/opencode.jsonc`,
  `examples/opencode.demo.jsonc`, `examples/opencode-multi-agent.jsonc`.

## Архитектура

```text
OpenCode / OpenAI SDK / curl
            │
            ▼
  FreeProxyAPI :8080/v1
  ├─ auth + client rate limits
  ├─ alias / namespace routing
  ├─ provider RPM + concurrency + breaker
  ├─ native/glm.py       → chat.z.ai  (legacy captcha solver: opt-in)
  ├─ native/qwen.py      → chat.qwen.ai (Playwright page context)
  ├─ native/deepseek.py  → chat.deepseek.com (PoW + SSE)
  ├─ native/giga.py      → api.giga.chat (OAuth + tools→functions shim)
  └─ SSE / JSON passthrough
```

Один клиентский запрос может породить несколько upstream-попыток (например,
`auto` сначала идёт в GLM, затем в Qwen). Это учитывается в лимитах
провайдеров, но клиентский лимит считает запрос один раз. Подробнее:
[docs/architecture.md](docs/architecture.md).

## Быстрый старт

Краткая версия. Полный справочник по установке, ручному запуску и всем режимам:
[docs/installation.md](docs/installation.md).

### Требования

- Python **3.12+**, [uv](https://docs.astral.sh/uv/)
- Google Chrome или Chromium для Qwen (`uv run playwright install chromium`)
- Node.js и Go больше не нужны

### Установка

```bash
uv sync
uv run playwright install chromium   # не нужно при установленном Google Chrome
```

### Вход в провайдеры

```bash
uv run freeproxy-auth login all
uv run freeproxy-auth status
```

CLI откроет обычный Chrome. Войдите в аккаунт, при необходимости пройдите
слайдер Access Verification вручную, отправьте тестовое сообщение и нажмите
Enter в терминале. Для Arena нужен ручной проход Cloudflare/reCAPTCHA;
`login all --headless` пропускает Arena. Если шлюз вернул `503
captcha_required`/`waf_challenge`/`auth_required`, используйте
`uv run freeproxy-verify --list`, затем `--provider glm` или `--session ver_...`.
Подробно: [docs/auth.md](docs/auth.md) и
[docs/verification.md](docs/verification.md).

### Ключ и запуск

Запустите `uv run freeproxy-up`. Одна команда создаёт `.env` с client/admin
ключами, запускает doctor, при необходимости ставит CA Минцифры для GigaChat и
запускает gateway. OpenCode по умолчанию не запускается (`--opencode` включает
его). Полезные флаги: `--dry-run`, `--yes` (без вопроса об установке CA),
`--no-start`, `--force-env`. Для ручного запуска задайте в `.env` длинный
`FP_API_KEYS` и
`FP_ALLOW_ANONYMOUS=false` (полный список — в
[docs/configuration.md](docs/configuration.md)).

В шаблоне `FP_API_KEYS` намеренно пуст: `freeproxy-up` и `freeproxy-init`
сгенерируют ключ сами, а прямой запуск с пустым или публичным ключом завершится
ошибкой. Автоматический GLM captcha solver по умолчанию выключен, считается
legacy и может нарушать ToS; включайте его только явно
(`FP_GLM_CAPTCHA_SOLVER=1`) и на свой риск. Полные предупреждения и ручной
запуск: [docs/installation.md](docs/installation.md).

### Проверка

```bash
uv run freeproxy-init --check
curl http://127.0.0.1:8080/health
curl -H "Authorization: Bearer <ваш-ключ>" http://127.0.0.1:8080/v1/models
uv run python scripts/smoke.py --api-key <ваш-ключ>
```

Swagger: `http://127.0.0.1:8080/docs`. UI: `http://127.0.0.1:8080/ui`
(admin key или loopback; [docs/ui.md](docs/ui.md)).

### Клиент

```bash
cp examples/opencode.jsonc ./opencode.jsonc
export FREEPROXY_API_KEY="<ваш-ключ>"   # PowerShell: $env:FREEPROXY_API_KEY = "..."
opencode
```

Затем `/models` → `FreeProxyAPI` → `auto` или `coding`. Мульти-агентный пример:
`examples/opencode-multi-agent.jsonc`; детали —
[docs/agents/opencode.md](docs/agents/opencode.md). Другие агенты:
`uv run freeproxy-setup --agent <name>`, матрица поддержки —
[docs/agents.md](docs/agents.md).

### Дальше

- [docs/installation.md](docs/installation.md) — `freeproxy-init`,
  `freeproxy-up`, `freeproxy-help`, ручной запуск, portable и проверка.
- [docs/configuration.md](docs/configuration.md) — переменные окружения и
  `config/providers.json`.
- [docs/troubleshooting.md](docs/troubleshooting.md) — диагностика и ошибки.

Если что-то не работает, сначала проще всего прогнать мастер в режиме проверки
(он объединяет проверки окружения и, если ключ в порядке, read-only пробы
`health`/`readyz`/`models`; реальный запрос в чат не отправляется, временные файлы
не создаются):

```bash
uv run freeproxy-init --check
# при необходимости добавить сквозной запрос в чат:
uv run freeproxy-init --check --chat
```

Публичный ключ-заглушка (`replace-with-...`, `sk-your-...` и т.п.) считается
отсутствующим: `--check` завершается с кодом `1`, первичная настройка
`freeproxy-init` и `freeproxy-up` заменяют его с бэкапом до запуска шлюза.
В recovery-режиме уже установленного окружения `freeproxy-init` только
показывает issue; `.env` исправляет `freeproxy-up --force-env`. Доктор считает
публичный ключ блокирующей ошибкой (в том числе при `FP_ALLOW_ANONYMOUS=true`,
потому что шлюз не стартует).

`Settings` и сам шлюз тоже отвергают такой ключ при загрузке: в ошибке будет
`FP_API_KEYS contains a public placeholder` без значения ключа. Заглушка может
остаться в старом `.env` или быть вставлена из прежней документации/примера —
исправьте `.env` вручную или выполните `uv run freeproxy-up --force-env` (новые
ключи, backup старого файла). Если значение экспортировано в process environment,
`--force-env` не поможет, пока переменная не удалена или не заменена.
`--force-env` также выставляет `FP_ALLOW_ANONYMOUS=false`: для анонимного
loopback-режима это смена режима, поэтому такой `.env` лучше исправить вручную.
Для явного анонимного loopback-режима `FP_API_KEYS` должен быть пустым, а не
содержать заглушку.

Перед тем как что-то менять, также можно запустить read-only диагностику:

```bash
uv run freeproxy-doctor          # человекочитаемые проверки и подсказки
uv run freeproxy-doctor --json   # машиночитаемый вывод
uv run freeproxy-doctor --no-network
```

Доктор проверяет расположение и права `.env`, загрузку `Settings`, клиентские
и admin-ключи (только длины), токены в auth store, GigaChat CA bundle,
Playwright/Chromium, `config/providers.json`, egress-пул (`FP_PROXY_MODE` /
`FP_PROXY_URLS`: пустой или невалидный URL, private/loopback без
`FP_PROXY_ALLOW_PRIVATE`, отсутствие opt-in, Qwen/Arena с `egress_proxy` без
`egress_browser`, несовместимость giga с `GIGA_VERIFY_SSL=false`) и запущенный
шлюз (`/health`, `/readyz`, `/v1/models`). Exit code `0` — нет ERROR, `1` —
есть хотя бы одна ERROR.
Секреты в вывод не попадают. `FP_HOST` — это голое имя хоста или IP
без схемы и порта; IPv6 можно писать как `::1` или `[::1]`. Подробнее:
[docs/troubleshooting.md](docs/troubleshooting.md).

### Статус запущенного шлюза

`freeproxy-status` показывает, что реально запущено сейчас: адрес шлюза,
`/health`, `/readyz`, здоровье провайдеров и breaker/RPM из
`/admin/providers` (или количество моделей из `/v1/models`), а также
провайдеров из конфига, alias'ы, egress-пул, auth store и лимиты. Секция
`Egress proxy` показывает mode, количество валидных URL и провайдеров с
`egress_proxy=true`. URL с credentials/userinfo не печатается; в region-секции
может отображаться `safe_url` (`scheme://host:port`) без credentials — это
нужно для диагностики и не является секретом.

```bash
uv run freeproxy-status            # человекочитаемый отчёт
uv run freeproxy-status --json     # машиночитаемый вывод
uv run freeproxy-status --no-network
uv run freeproxy-status --strict   # exit 1 при settings error или down/not ready
```

`--strict` также возвращает `1`, если не загрузились `Settings` или не включён
ни один провайдер. Без
`--strict` exit code всегда `0`. Вывод содержит только длины токенов,
флаги SET/MISSING, пути и HTTP-статусы, без значений секретов. Адрес можно
переопределить через `--base-url http://host:port`; credentials, путь,
query и fragment в нём отклоняются. Ошибки чтения `.env` или
`config/providers.json` (права доступа, не-UTF-8) выводятся как ERROR-секции
`settings` / `config` и не прерывают остальные проверки.

### Сквозная проверка: `freeproxy-check`

`freeproxy-status` показывает состояние, но не отправляет запрос. `freeproxy-check`
проходит весь путь клиента: `/health` → `/readyz` → `/v1/models` → реальный
`POST /v1/chat/completions` (по умолчанию через alias `auto`). Каждая строка
`OK`/`FAIL`/`SKIP` сопровождается подсказкой с конкретной командой исправления.

```bash
uv run freeproxy-check              # health, readyz, models + короткий чат
uv run freeproxy-check --no-chat    # без обращения к провайдеру
uv run freeproxy-check --json       # машиночитаемый вывод
uv run freeproxy-check --model auto --timeout 10
```

Ключ берётся из `FP_API_KEYS` в `.env`; его можно передать через `--api-key`
или через переменную, заданную в `--api-key-env` (по умолчанию
`FREEPROXY_API_KEY`). Адрес берётся из `FP_HOST`/`FP_PORT` или `--base-url`.
Секреты не печатаются: только наличие ключа и HTTP-статусы. Exit code `0` —
все проверки прошли, `1` — есть `FAIL`. Если провайдеры ещё не авторизованы,
`/readyz` вернёт `503`, и команда подскажет `freeproxy-auth login ...`. Когда
гейтвей ответил ошибкой, в отчёт попадают его собственные `message` и `hint`
(например, `glm=503, qwen=401`), поэтому не нужно отдельно читать лог.

### CA bundle для GigaChat

GigaChat отдаёт TLS с цепочкой Russian Trusted Root/Sub CA, которой нет в
стандартном trust store Python. Скачайте и проверьте bundle одной командой:

```bash
uv run freeproxy-ca install                 # secrets/certs или каталог GIGA_CA_BUNDLE
uv run freeproxy-ca install --dir secrets/certs --force
uv run freeproxy-ca check                   # проверить существующий bundle
uv run freeproxy-ca check --json
uv run freeproxy-ca remove --dry-run        # показать, что будет удалено
uv run freeproxy-ca remove --yes            # удалить bundle
uv run freeproxy-ca remove --all --yes      # ещё root/sub в том же каталоге
```

`remove` берёт `--path`, затем `GIGA_CA_BUNDLE` из `.env`, затем из
окружения, иначе `secrets/certs/giga-ca-bundle.pem`. Без `--yes` она
спрашивает `y/N`; каталоги, `.env`, token store и auth-файлы не удаляются,
отсутствующие файлы отмечаются как `not found` с кодом `0`. `--all` удаляет
только три известных CA-файла, не каталог.

`check` и `install` разрешают `GIGA_CA_BUNDLE` так же: сначала `.env` в
текущем каталоге (относительный путь считается от него), затем окружение,
иначе `secrets/certs`. Явные `--path`/`--dir` всегда важнее `.env`.

Это историческое исключение только для `freeproxy-ca`: путь из `.env` здесь
важнее переменной процесса. `freeproxy-up`, `freeproxy-status` и doctor
используют обычный порядок, где переменная процесса важнее `.env`.

`install` скачивает оба сертификата, валидирует их через `ssl`, атомарно
пишет `russian_trusted_root_ca.pem`, `russian_trusted_sub_ca.pem` и
`giga-ca-bundle.pem` с правами `600` и в конце печатает строку
`GIGA_CA_BUNDLE=<путь>`. Существующие файлы не перезаписываются без
`--force`; с ним рядом остаётся бэкап `.bak-YYYYmmdd-HHMMSS`. Симлинк в
целевом пути (висячий или рабочий) считается существующим: без `--force`
`install` отказывается, с `--force` сохраняет саму ссылку как `.bak-*`, не
читает и не пишет её цель, а на месте ссылки появляется обычный файл `600`.
Занятое висячее имя `.bak-*` пропускается в пользу `-1`, `-2`, .... `check`
возвращает `0` для загружаемого bundle и `1` иначе; `--json` отдаёт
`{ok, path, size, error?}`. Если `gu-st.ru` не проходит проверку сертификата
(сайт отдаёт ту самую цепочку), загрузка один раз повторяется без проверки с
явным предупреждением; остальные запросы и сам шлюз проверку не отключают.
Exit code: `0` — успех, `1` — ошибка, `2` — неверные аргументы.

### Остановка и логи

```bash
uv run freeproxy-down              # остановить gateway, запущенный freeproxy-up
uv run freeproxy-down --dry-run
uv run freeproxy-logs              # последние 100 строк
uv run freeproxy-logs -n 200
uv run freeproxy-logs --follow
```

`freeproxy-down` читает PID-файл из каталога состояния
(`$XDG_STATE_HOME/freeproxy` или `~/.local/state/freeproxy` на Linux,
`%LOCALAPPDATA%\FreeProxyAPI\state` на Windows, `$FP_HOME/state` в portable
сборке), проверяет командную строку процесса через `/proc/<pid>/cmdline` или
`Win32_Process`, что это действительно freeproxy, и только затем завершает его
(SIGTERM, при необходимости SIGKILL; на Windows — мягкий `taskkill`, затем
`taskkill /F` только если процесс не завершился).
Чужие процессы не трогаются. `--force` без PID-файла ищет слушателя порта:
сначала проверяет, что `/health` отвечает payload'ом FreeProxyAPI, затем
находит PID через `/proc/net/tcp` и fd-ссылки (Linux) или `netstat -ano`
(Windows) и повторяет проверку командной строки перед завершением; если порт
занят чужим сервисом, сигнал не отправляется. `freeproxy-logs` читает
`gateway.log` оттуда же; `--path` задаёт другой файл.

Exit codes:

| Команда | Код | Значение |
|---|---|---|
| `freeproxy-down` | `0` | остановлено; или шлюз не запущен / stale PID-файл удалён |
| | `1` | сигнал отклонён, процесс не завершился или нужен ручной stop |
| | `2` | неверные аргументы (argparse) |
| `freeproxy-logs` | `0` | хвост показан; `--follow` завершён по Ctrl+C |
| | `1` | файла нет или его нельзя прочитать |
| | `2` | неверные аргументы (argparse) |

`--follow` повторяет поведение `tail -f`: при переименовании и создании нового
файла переоткрывает его с начала, при обрезании на месте (`copytruncate` или
`> gateway.log`) возвращается к смещению 0 и читает заново; неполная строка
показывается только после прихода `\n`.

`freeproxy-down` и `freeproxy-logs` работают на Linux и Windows: на Linux
используется `/proc`, на Windows — `netstat -ano` и Win32 API.
`freeproxy-down --json` печатает `{running, pid, action, stopped, error?}`.

### Egress-прокси

> **⚠️ Экспериментальная функция. Требует серьезной ручной проверки перед
> production:** реальный доверенный прокси, Chrome/Playwright для Qwen/Arena,
> WAF/Cloudflare, streaming, rate limits и ToS. Автотесты не заменяют e2e.
> Чек-лист: [docs/egress-proxy.md](docs/egress-proxy.md#статус-и-обязательная-ручная-проверка).

Пул доверенных HTTP(S)/SOCKS5-прокси для chat-трафика включается только opt-in
и по умолчанию выключен (`FP_PROXY_MODE=off`). Укажите прокси в `.env`:

```dotenv
FP_PROXY_URLS=http://proxy1.example:3128,http://proxy2.example:3128
FP_PROXY_MODE=egress
```

Поддерживаются `http://`, `https://`, `socks5://` и `socks5h://` (порт SOCKS5
по умолчанию 1080). SOCKS5 работает только для HTTP-транспортов; browser
egress Qwen/Arena требует HTTP(S) endpoint. Оба SOCKS5-варианта передают
доменное имя прокси (DNS на стороне прокси).

Добавьте `"egress_proxy": true` нужному провайдеру в
`config/providers.json` и перезапустите шлюз. `egress_proxy` включает
HTTP-транспорт: `egress` проксирует только chat/completions, `all` — ещё
models/health. При необходимости ограничьте назначения через прокси:

```json
{
  "id": "glm",
  "egress_proxy": true,
  "egress_allow_hosts": ["glm.example.com"]
}
```

`egress_allow_hosts` необязателен. Без поля/с `null` разрешены все хосты;
непустой список включает default deny, а `[]` — ошибка конфигурации (для
«разрешить всё» используйте `null`). Запрос на хост вне allowlist получает
`403 egress_destination_denied` и не уходит напрямую. Allowlist несовместим с
`egress_browser: true`; для `native: qwen` он запрещён (chat browser-only), а
для Arena покрывает только catalog HTTP в режиме `all`. Browser-трафик
Qwen/Arena gateway не видит — для него нужен ACL на самом прокси.

Прокси можно пометить операторскими регионами (это не GeoIP, а метка
оператора) и выбирать регион у провайдера:

```dotenv
FP_PROXY_REGIONS={"http://proxy1.example:3128": "eu", "http://proxy2.example:3128": "us"}
```

```json
{
  "id": "glm",
  "egress_proxy": true,
  "egress_region": "eu"
}
```

Провайдер с `egress_region` использует только прокси с точно этой меткой;
endpoints без региона ему не подходят. Если в регионе нет здорового прокси,
запрос завершается ошибкой без кросс-регионального fallback. Регион
сочетается с `egress_browser` и `egress_allow_hosts`; пустой
`FP_PROXY_REGIONS=` означает «регионов нет». Для Qwen регион требует
`egress_browser: true` (chat browser-only), для Arena без browser egress он
действует только на catalog HTTP в `all`.

Для Qwen/Arena chat выполняет Playwright-страница, поэтому им нужен отдельный
флаг `"egress_browser": true` (он требует `egress_proxy` и разрешён только для
`native: qwen`/`native: arena`): только тогда весь
gateway-браузер, включая загрузку страницы, in-page `fetch`,
localStorage-токен и WAF/Cloudflare-челлендж, идёт через пул. Без
`egress_browser` браузер Qwen/Arena стартует с `--no-proxy-server`, а HTTP
control/catalog может остаться в пуле: cookies/localStorage через прокси не
проходят, но возможен split IP. `freeproxy-auth`, `freeproxy-verify`, OAuth
token endpoint GigaChat, Aliyun captcha SDK и установка CA всегда идут
напрямую. Если все прокси недоступны, запрос к opted-in провайдеру не
переключается на direct: попытка завершается ошибкой, а alias переходит к
следующему кандидату (если он есть).

> **Миграция с phase 1.** Раньше `egress_proxy: true` включал и HTTP, и
> браузер Qwen/Arena. Теперь browser egress — отдельный флаг. Если вы
> использовали egress для Qwen/Arena, добавьте `"egress_browser": true`;
> иначе их браузер начнёт ходить напрямую.

Проверка: `uv run freeproxy-doctor`, `uv run freeproxy-status` и
`GET /admin/providers` (credentials не выводятся, в админке только `safe_url`
без userinfo). Полный гайд: [docs/egress-proxy.md](docs/egress-proxy.md).

## Модели и alias'ы
## Модели и алиасы

Пространства имён:

| Модель | Провайдер |
|---|---|
| `glm/glm-5.3-flash`, `glm/glm-4.7`, ... | GLM |
| `qwen/qwen3.8-max`, `qwen/qwen3.7-plus`, ... | Qwen |
| `deepseek/deepseek-chat`, `deepseek/deepseek-reasoner`, ... | DeepSeek |
| `giga/GigaChat-3-Ultra`, `giga/GigaChat-3-Pro`, ... | GigaChat |
| `yandex/yandexgpt-5.1`, `yandex/aliceai-llm`, ... | YandexGPT (после `freeproxy-auth login yandex` или `YANDEX_*`) |
| `pollinations/openai-fast` | Pollinations Classic (только при `FP_DEMO_PROVIDER=true`) |

YandexGPT выключен по умолчанию и не входит в алиасы. Основной путь —
`uv run freeproxy-auth login yandex` (или `login all`): ключ и folder ID
попадают в token store, а `auto_enable: true` включает провайдера при старте.
`YANDEX_API_KEY`/`YANDEX_FOLDER_ID` в env — альтернатива с приоритетом над
store. Без этих credentials `yandex/...` отвечает `404 model_not_found`.
`config/providers.local.json` нужен только чтобы переопределить поля/лимиты.
Настройка: [docs/providers/yandexgpt.md](docs/providers/yandexgpt.md).

Алиасы из `config/providers.json`:

| Алиас | Порядок fallback | Когда использовать |
|---|---|---|
| `auto` | GLM Flash → Qwen Max → DeepSeek Chat → Arena | обычный чат по умолчанию |
| `fast` | GLM Flash → Qwen Plus → DeepSeek Chat → Arena | короткие ответы |
| `coding` | Qwen 3.7 Plus → GLM 4.7 → DeepSeek Chat → Arena | код и tool calling |
| `reasoning` | DeepSeek Reasoner → GLM 5.3 → Qwen Max | сложные рассуждения |
| `vision` | Qwen 3.8 Max → GLM-5v | изображения |
| `arena-ai` | Arena → Qwen Max → DeepSeek Chat | экспериментальный Arena; ToS и риск блокировки аккаунта |

Arena по умолчанию выключена: пока она не включена в
`config/providers.local.json`, `arena-ai` сразу уходит в Qwen/DeepSeek.
Запросы с непустым `tools` не маршрутизируются в провайдеров с
`supports_tools: false` (Arena); пустой `tools: []` и `tool_choice` без `tools`
фильтр не включают. Локальный opt-in:
[docs/providers/arena-experimental.md](docs/providers/arena-experimental.md#локальный-opt-in).

Любую модель можно вызвать напрямую: `"model": "qwen/qwen3.7-max"`.
Для Qwen explicit-имя не подменяется на `DEFAULT_MODEL`: account-only модель
сохраняется на холодном старте, а неизвестная/опечатка получает
`404 model_not_found`. Заголовок `X-FreeProxy-Provider: qwen` принудительно
сужает alias до одного провайдера. Демо-подробности:
[docs/providers.md](docs/providers.md#pollinations-classic-демо-провайдер).

## API

Основные endpoints:

| Метод | Путь | Авторизация | Назначение |
|---|---|---|---|
| `GET` | `/health` | нет | liveness |
| `GET` | `/readyz` | нет | проверка upstream'ов |
| `GET` | `/v1/models` | да | список моделей |
| `POST` | `/v1/chat/completions` | да | чат, JSON или SSE |
| `POST` | `/v1/responses` | да | Responses API (Codex), JSON или SSE |
| `GET` | `/admin/status` | admin | состояние провайдеров |
| `GET` | `/ui` | admin key / loopback | локальный веб-интерфейс (вне OpenAPI) |
| `*` | `/ui/api/*` | сессия UI (+ CSRF для POST) | JSON/SSE API интерфейса |

Пример:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <ваш-ключ>" \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"Привет!"}]}'
```

Полный список admin/verification endpoints, поля, ошибки, streaming и SDK:
[docs/api.md](docs/api.md).

## Диагностика

- `uv run freeproxy-init --check` — read-only проверка окружения; `--chat`
  добавляет сквозной запрос.
- `uv run freeproxy-doctor` — проверки `.env`, ключей, auth store, CA,
  Playwright, провайдеров, egress и шлюза; `--json`, `--no-network`.
- `uv run freeproxy-status` — что реально запущено; `--json`, `--no-network`,
  `--strict`.
- `uv run freeproxy-check` — весь путь клиента, включая короткий чат;
  `--no-chat`, `--json`.
- `uv run freeproxy-ca install|check|remove` — CA bundle GigaChat.
- `uv run freeproxy-down` и `uv run freeproxy-logs` — остановка и логи.

Типовые ошибки, коды выхода и подробности команд:
[docs/troubleshooting.md](docs/troubleshooting.md). Egress-прокси остаётся
экспериментальным и требует ручной проверки:
[docs/egress-proxy.md](docs/egress-proxy.md).

## Конфигурация

Все настройки шлюза имеют префикс `FP_`, кроме `GIGA_*` и провайдерских
`YANDEX_*`, и читаются из `.env`. Полная таблица переменных, значения по
умолчанию, приоритет источников и `config/providers.json`:
[docs/configuration.md](docs/configuration.md).

Коротко о приоритете: переменная процесса важнее `.env`; каноническое `GIGA_*`
важнее псевдонима `FP_GIGA_*`; для Yandex `YANDEX_*` важнее token store; пустое
значение в `.env` означает «не задано», а пустое значение в процессе — явное
пустое значение. Ключи в JSON задавайте через `${ENV_VAR}` или
`${ENV_VAR:-default}`.

Подключение GigaChat (Sber ID, scope, CA Минцифры, `.env`, проверка):
[docs/gigachat.md](docs/gigachat.md).
Подключение YandexGPT (ключ, folder ID, model URI, лимиты):
[docs/providers/yandexgpt.md](docs/providers/yandexgpt.md).

## Docker

```bash
cp .env.example .env
# отредактируйте .env
uv run freeproxy-auth login all   # токены/cookies; Yandex — API key + folder ID
docker compose up --build -d
docker compose logs -f gateway
```

Compose монтирует `./secrets` в контейнер: веб-провайдеры читают токены оттуда,
GLM удаляет израсходованные device-токены из `tokens.sqlite`. GigaChat работает
без `secrets/`: его `GIGA_*` и CA bundle передаются через окружение/volume.
Образ собирается с Chromium для Qwen. Внешний `tokens.sqlite` для GLM положите
в `secrets/` и задайте `FP_GLM_TOKENS_DB`. Прокси слушает только
`127.0.0.1:8080`; не меняйте это без reverse proxy и TLS/аутентификации.

Arena в `config/providers.docker.json` выключена (`"enabled": false`).
Не включайте её в Docker по умолчанию: в контейнере нет видимого Chrome, а
Cloudflare/reCAPTCHA требует ручного прохождения, поэтому Docker-путь не
рекомендуется для Arena. Локальный opt-in:
[docs/providers/arena-experimental.md](docs/providers/arena-experimental.md#локальный-opt-in).

## Разработка

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run python scripts/check_docs_links.py
uv run pytest -q
uv run pytest --cov=freeproxy --cov-report=term-missing
```

Окружение, структура проекта, тесты, инварианты streaming/лимитов, правила PR,
оригинальные проекты, GitHub Wiki и ECC: [CONTRIBUTING.md](CONTRIBUTING.md).
Об уязвимостях сообщайте приватно по [SECURITY.md](SECURITY.md), а не через
публичные issues.

## Ограничения и безопасность

- Это неофициальный инструмент. Использование веб-чатов через прокси может
  нарушать ToS провайдеров; аккаунты могут получить ограничения. Только для
  локальных экспериментов, не для production.
- Upstream'ы авторизуются вручную; шлюз не открывает браузер и по умолчанию не
  обходит captcha. Исключение — legacy GLM solver `FP_GLM_CAPTCHA_SOLVER=1`
  (неподдерживаемо).
- GLM, Qwen, DeepSeek, GigaChat и YandexGPT могут менять API, лимиты и названия
  моделей. При поломке проверяйте upstream и `scripts/check_upstreams.py`.
- GigaChat — официальный платный API: нужны `GIGA_*` и российский CA bundle;
  квоты и биллинг определяет аккаунт.
- YandexGPT — официальный платный API: нужны `YANDEX_API_KEY` и
  `YANDEX_FOLDER_ID`; квоты и биллинг определяет аккаунт Yandex Cloud.
- Не публикуйте порты в интернет, держите их на loopback. Всегда задавайте
  `FP_API_KEYS`, если шлюз доступен не только с localhost;
  `FP_ALLOW_ANONYMOUS` действует только при пустом списке ключей.
- За reverse proxy задавайте `FP_ADMIN_API_KEY` и не доверяйте
  `X-Forwarded-For` без очистки на прокси. `FP_TRUST_PROXY_HEADERS` включайте
  только для доверенного прокси.
- Не логируйте `.env`, `secrets/tokens.json`, `deepseek-auth.json`, `session/`,
  `tokens.sqlite` и browser-профили; `secrets/` исключён через `.gitignore`.

Полные правила развёртывания и защиты: [SECURITY.md](SECURITY.md).

## Документация

- [docs/installation.md](docs/installation.md) — установка, `freeproxy-init/up/help`, portable, ручной запуск.
- [docs/portable.md](docs/portable.md) — portable-архивы Windows/Linux, systemd, проверка на чистой VM.
- [docs/configuration.md](docs/configuration.md) — переменные окружения и `config/providers.json`.
- [docs/glossary.md](docs/glossary.md) — единые термины: шлюз, провайдер, алиас, апстрим.
- [docs/auth.md](docs/auth.md) — вход в браузере, захват токенов/cookies и экспорт.
- [docs/verification.md](docs/verification.md) — human-in-the-loop captcha/WAF/auth.
- [docs/opencode.md](docs/opencode.md) — подключение к OpenCode V2.
- [docs/opencode-demo-desktop.md](docs/opencode-demo-desktop.md) — демо OpenCode без входа и ключа.
- [docs/agents.md](docs/agents.md) — `freeproxy-setup` для Codex, Continue и других агентов.
- [docs/providers.md](docs/providers.md) — запуск и настройка провайдеров.
- [docs/research/arena-research.md](docs/research/arena-research.md) — исследование и оценка риска Arena.ai.
- [docs/providers/arena-experimental.md](docs/providers/arena-experimental.md) — экспериментальный браузерный провайдер Arena.
- [docs/gigachat.md](docs/gigachat.md) — подключение GigaChat: доступ, CA, `.env`, проверка.
- [docs/providers/yandexgpt.md](docs/providers/yandexgpt.md) — YandexGPT: ключ/folder ID, model URI, `max_completion_tokens`, tools, лимиты.
- [docs/rate-limiting.md](docs/rate-limiting.md) — лимиты, заголовки, тюнинг.
- [docs/api.md](docs/api.md) — endpoints, ошибки, примеры.
- [docs/ui.md](docs/ui.md) — локальный `/ui`: доступ, сессии/CSRF/CSP, API, SSE, логи.
- [docs/architecture.md](docs/architecture.md) — устройство и поток запроса.
- [docs/egress-proxy.md](docs/egress-proxy.md) — opt-in egress-прокси пул: HTTP/browser флаги, режимы, матрица провайдеров, безопасность и диагностика.
- [docs/egress-proxy.md](docs/egress-proxy.md) — opt-in egress-прокси пул.
- [docs/troubleshooting.md](docs/troubleshooting.md) — диагностика.

## Лицензия

MIT. Сторонние проекты и ECC-материалы сохраняют свои лицензии; см. ссылки
выше и `.opencode/ECC-LICENSE`.
