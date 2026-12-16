# Команды диагностики

Что запускать при сбое: `uv run freeproxy-doctor`, затем `freeproxy-init --check`, `freeproxy-status`, `freeproxy-check`. Секреты в вывод не попадают.

## `freeproxy-init --check`

Read-only проверка окружения и, при валидном ключе, `health`/`readyz`/`models`; чат не отправляется, временные файлы не создаются.

```bash
uv run freeproxy-init --check
uv run freeproxy-init --check --chat  # + сквозной запрос в чат
```

Публичный ключ-заглушка (`replace-with-...`, `sk-your-...` и т.п.) считается отсутствующим:

- `--check` → exit `1`;
- первичные `freeproxy-init`/`freeproxy-up` заменяют его с бэкапом до запуска шлюза;
- recovery-режим `freeproxy-init` только показывает issue; `.env` правит `freeproxy-up --force-env`;
- doctor считает это блокирующей ошибкой и при `FP_ALLOW_ANONYMOUS=true`.

Подробно: [`FP_API_KEYS contains a public placeholder`](http-errors.md#fp_api_keys-contains-a-public-placeholder), [api.md](../api.md#авторизация).

## `freeproxy-doctor`: что проверяет

```bash
uv run freeproxy-doctor          # проверки и подсказки
uv run freeproxy-doctor --json
uv run freeproxy-doctor --no-network
```

Проверяет:

- `.env`, загрузку `Settings`;
- длины клиентских/admin-ключей, токены auth store;
- GigaChat CA bundle, Playwright/Chromium, `config/providers.json`;
- egress-пул (`FP_PROXY_MODE`/`FP_PROXY_URLS`): пустой/невалидный URL, private/loopback без `FP_PROXY_ALLOW_PRIVATE`, отсутствие opt-in, несовместимость giga с `GIGA_VERIFY_SSL=false`;
- запущенный шлюз: `/health`, `/readyz`, `/v1/models`.

Exit code: `0` — без ERROR, `1` — есть ERROR. `FP_HOST` — имя хоста или IP без схемы/порта; IPv6: `::1` или `[::1]`.

## `freeproxy-status`

Показывает адрес и `/health`, `/readyz`; здоровье провайдеров, breaker/RPM из `/admin/providers` (или число моделей из `/v1/models`); провайдеров из конфига, алиасы, egress-пул, auth store, лимиты.

Секция `Egress proxy`: `mode`, число валидных URL, провайдеры с `egress_proxy=true`, политика, region-map. URL с credentials не печатается; `safe_url` (`scheme://host:port`) без credentials может быть в region-секции.

```bash
uv run freeproxy-status
uv run freeproxy-status --json
uv run freeproxy-status --no-network
uv run freeproxy-status --strict   # exit 1 при settings error или down/not ready
```

`--strict` → `1`, если `Settings` не загрузились, не включён ни один провайдер, шлюз не ready/down или состояние неизвестно. `--strict --no-network` всегда `1`. Без `--strict` exit code всегда `0`.

Только длины токенов, SET/MISSING, пути и HTTP-статусы, без секретов. `--base-url http://host:port` переопределяет адрес; credentials, path, query и fragment отклоняются. Ошибки чтения `.env`/`config/providers.json` (права, не-UTF-8) выводятся как ERROR-секции `settings`/`config` и не прерывают проверки.

## `freeproxy-check`

`freeproxy-status` только показывает состояние; `freeproxy-check` проходит весь путь клиента: `/health` → `/readyz` → `/v1/models` → реальный `POST /v1/chat/completions` (по умолчанию alias `auto`). Каждая строка `OK`/`FAIL`/`SKIP` идёт с подсказкой-командой исправления.

```bash
uv run freeproxy-check              # health, readyz, models + короткий чат
uv run freeproxy-check --no-chat    # без запроса к провайдеру
uv run freeproxy-check --json
uv run freeproxy-check --model auto --timeout 10
```

`--timeout` — конечное число > 0; `nan`, `inf`, `1e400` → ошибка аргумента, exit `2` до probe-запросов.

Параметры: ключ — `FP_API_KEYS` из `.env`, `--api-key` или переменная из `--api-key-env` (по умолчанию `FREEPROXY_API_KEY`); адрес — `FP_HOST`/`FP_PORT` или `--base-url`.

Exit code: `0` — всё прошло, `1` — есть `FAIL`. Если провайдеры не авторизованы, `/readyz` вернёт `503`, команда подскажет `freeproxy-auth login ...`. В отчёт попадают `message`/`hint` шлюза (например, `glm=503, qwen=401`).

## CA bundle для GigaChat

GigaChat отдаёт TLS с цепочкой Russian Trusted Root/Sub CA, которой нет в стандартном trust store Python.

```bash
uv run freeproxy-ca install                 # secrets/certs или каталог GIGA_CA_BUNDLE
uv run freeproxy-ca install --dir secrets/certs --force
uv run freeproxy-ca check
uv run freeproxy-ca check --json
uv run freeproxy-ca remove --dry-run
uv run freeproxy-ca remove --yes
uv run freeproxy-ca remove --all --yes      # ещё root/sub в том же каталоге
```

Путь: `--path`/`--dir` → `GIGA_CA_BUNDLE` из `.env` в текущем каталоге (относительный путь от него) → окружение → `secrets/certs` (`giga-ca-bundle.pem`). Для `freeproxy-ca` `.env` важнее переменной процесса — историческое исключение; `freeproxy-up`, `freeproxy-status` и doctor используют обычный порядок (процесс важнее `.env`).

`install`: скачивает оба сертификата, валидирует через `ssl`, атомарно пишет `russian_trusted_root_ca.pem`, `russian_trusted_sub_ca.pem`, `giga-ca-bundle.pem` с правами `600`, печатает `GIGA_CA_BUNDLE=<путь>`. Существующие файлы не перезаписываются без `--force`; с ним рядом остаётся `.bak-YYYYmmdd-HHMMSS`.

Симлинк в целевом пути (висячий или рабочий) считается существующим:

- без `--force` `install` отказывается;
- с `--force` ссылка сохраняется как `.bak-*` (её цель не читается и не пишется), на месте появляется файл `600`;
- занятое имя `.bak-*` пропускается (`-1`, `-2`, ...).

`check`: `0` для загружаемого bundle, `1` иначе; `--json` → `{ok, path, size}` или `{"ok": false, "error": ...}`. Если `gu-st.ru` не проходит проверку сертификата, загрузка один раз повторяется без проверки с предупреждением; остальные запросы и шлюз проверку не отключают.

`remove`:

- без `--yes` спрашивает `y/N`;
- каталоги, `.env`, token store и auth-файлы не удаляются; отсутствующие файлы — `not found`, exit `0`;
- `--all` удаляет только три известных CA-файла, не каталог;
- `--json` требует `--yes` или `--dry-run`, иначе exit `2`; успешный JSON содержит `ok: true`.

Exit code: `0` — успех, `1` — ошибка, `2` — неверные аргументы.

## Остановка и логи

```bash
uv run freeproxy-down
uv run freeproxy-down --dry-run
uv run freeproxy-logs              # последние 100 строк
uv run freeproxy-logs -n 200
uv run freeproxy-logs --follow
```

`freeproxy-down` читает PID-файл из каталога состояния:

| Платформа | Каталог состояния |
|---|---|
| Linux | `$XDG_STATE_HOME/freeproxy` или `~/.local/state/freeproxy` |
| Windows | `%LOCALAPPDATA%\FreeProxyAPI\state` |
| Portable | `$FP_HOME/state` |

Перед остановкой проверяет, что это freeproxy (`/proc/<pid>/cmdline` или `Win32_Process`); затем SIGTERM, при необходимости SIGKILL; Windows — `taskkill`, затем `taskkill /F`. Чужие процессы не трогаются.

`--force` без PID-файла ищет слушателя порта: проверяет `/health` (payload FreeProxyAPI), находит PID через `/proc/net/tcp` и fd-ссылки (Linux) или `netstat -ano` (Windows), повторяет проверку cmdline. Чужой сервис не завершается.

`freeproxy-logs` читает `gateway.log` из того же каталога; `--path` задаёт другой файл.

Exit codes:

| Команда | Код | Значение |
|---|---:|---|
| `freeproxy-down` | `0` | остановлено; или шлюз не запущен / stale PID-файл удалён |
| | `1` | сигнал отклонён, процесс не завершился или нужен ручной stop |
| | `2` | неверные аргументы (argparse) |
| `freeproxy-logs` | `0` | хвост показан; `--follow` завершён по Ctrl+C |
| | `1` | файла нет или его нельзя прочитать |
| | `2` | неверные аргументы (argparse) |

`--follow` (как `tail -f`): при переименовании/создании файла переоткрывает с начала; при обрезании (`copytruncate`, `> gateway.log`) читает с 0; неполную строку показывает после `\n`.

Linux использует `/proc`, Windows — `netstat -ano` и Win32 API. `freeproxy-down --json` → `{running, pid, action, stopped}`, при ошибке — `{"ok": false, "error": ...}`.
