# Команды диагностики

## `freeproxy-init --check`

Если что-то не работает, сначала проще всего прогнать мастер в режиме
проверки: он объединяет проверки окружения и, если ключ в порядке, read-only
пробы `health`/`readyz`/`models`; реальный запрос в чат не отправляется,
временные файлы не создаются.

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
публичный ключ блокирующей ошибкой, в том числе при
`FP_ALLOW_ANONYMOUS=true`, потому что шлюз не стартует. Подробно:
[`FP_API_KEYS contains a public placeholder`](http-errors.md#fp_api_keys-contains-a-public-placeholder)
и [api.md](../api.md#авторизация).

## `freeproxy-doctor`: что проверяет

```bash
uv run freeproxy-doctor          # человекочитаемые проверки и подсказки
uv run freeproxy-doctor --json   # машиночитаемый вывод
uv run freeproxy-doctor --no-network
```

Доктор проверяет расположение и права `.env`, загрузку `Settings`, клиентские
и admin-ключи (только длины), токены в auth store, GigaChat CA bundle,
Playwright/Chromium, `config/providers.json`, egress-пул (`FP_PROXY_MODE` /
`FP_PROXY_URLS`: пустой или невалидный URL, private/loopback без
`FP_PROXY_ALLOW_PRIVATE`, отсутствие opt-in, несовместимость giga с
`GIGA_VERIFY_SSL=false`) и запущенный шлюз (`/health`, `/readyz`,
`/v1/models`). Exit code `0` — нет ERROR, `1` — есть хотя бы одна ERROR.
Секреты в вывод не попадают. `FP_HOST` — это голое имя хоста или IP
без схемы и порта; IPv6 можно писать как `::1` или `[::1]`.

## `freeproxy-status`

`freeproxy-status` показывает, что реально запущено сейчас: адрес шлюза,
`/health`, `/readyz`, здоровье провайдеров и breaker/RPM из
`/admin/providers` (или количество моделей из `/v1/models`), а также
провайдеров из конфига, алиасы, egress-пул, auth store и лимиты. Секция
`Egress proxy` показывает mode, количество валидных URL, провайдеров с
`egress_proxy=true`, политику и region-map. URL с credentials/userinfo не
печатается; `safe_url` (`scheme://host:port`) без credentials может
отображаться в region-секции для диагностики.

```bash
uv run freeproxy-status            # человекочитаемый отчёт
uv run freeproxy-status --json     # машиночитаемый вывод
uv run freeproxy-status --no-network
uv run freeproxy-status --strict   # exit 1 при settings error или down/not ready
```

`--strict` также возвращает `1`, если не загрузились `Settings`, не включён
ни один провайдер или состояние шлюза осталось неизвестным. В частности,
`--strict --no-network` всегда завершается с кодом `1`: без сетевого опроса
нельзя подтвердить, что шлюз запущен и готов. Без `--strict` exit code всегда
`0`. Вывод содержит только длины токенов,
флаги SET/MISSING, пути и HTTP-статусы, без значений секретов. Адрес можно
переопределить через `--base-url http://host:port`; credentials, путь,
query и fragment в нём отклоняются. Для non-loopback `http://` нужен
`--allow-insecure-http` (см. ниже). Ошибки чтения `.env` или
`config/providers.json` (права доступа, не-UTF-8) выводятся как ERROR-секции
`settings` / `config` и не прерывают остальные проверки.

## `freeproxy-check`

`freeproxy-status` показывает состояние, но не отправляет запрос.
`freeproxy-check` проходит весь путь клиента: `/health` → `/readyz` →
`/v1/models` → реальный `POST /v1/chat/completions` (по умолчанию через alias
`auto`). Каждая строка `OK`/`FAIL`/`SKIP` сопровождается подсказкой с
конкретной командой исправления.

```bash
uv run freeproxy-check              # health, readyz, models + короткий чат
uv run freeproxy-check --no-chat    # без обращения к провайдеру
uv run freeproxy-check --json       # машиночитаемый вывод
uv run freeproxy-check --model auto --timeout 10
```

`--timeout` принимает только конечное число больше нуля; `nan`, `inf` и
переполнение (например, `1e400`) завершаются ошибкой аргумента с exit 2 до
отправки probe-запросов.

Ключ берётся из `FP_API_KEYS` в `.env`; его можно передать через `--api-key`
или через переменную, заданную в `--api-key-env` (по умолчанию
`FREEPROXY_API_KEY`). Адрес берётся из `FP_HOST`/`FP_PORT` или `--base-url`.
Для non-loopback `http://` нужен `--allow-insecure-http` (см. ниже).
Секреты не печатаются: только наличие ключа и HTTP-статусы. Exit code `0` —
все проверки прошли, `1` — есть `FAIL`. Если провайдеры ещё не авторизованы,
`/readyz` вернёт `503`, и команда подскажет `freeproxy-auth login ...`. Когда
гейтвей ответил ошибкой, в отчёт попадают его собственные `message` и `hint`
(например, `glm=503, qwen=401`), поэтому не нужно отдельно читать лог.

## HTTP и ключи в диагностических командах

`freeproxy-status`, `freeproxy-check` и `freeproxy-verify` печатают
предупреждение в stderr при `http://` на loopback (`127.0.0.1`, `::1`,
`localhost`), когда отправляют ключ. При `http://` на не-loopback хосте без
`--allow-insecure-http` команда завершается с кодом `2` и ничего не
отправляет; с флагом печатает предупреждение и продолжает работу. Проверка
действует, только когда ключ есть: клиентский или admin для
`freeproxy-status`, клиентский для `freeproxy-check` и admin для
`freeproxy-verify`.

В `--json` режимах этих команд отказ для non-loopback `http://` оформляется
как `{"ok": false, "error": ...}` в stdout, а stderr остаётся пустым.
Предупреждения всегда пишутся в stderr и в JSON не попадают. `freeproxy-setup`
проверяет `--base-url` всегда, даже с `--no-verify`: не-loopback `http://` без
флага даёт exit `2` до записи конфига, а loopback или `--allow-insecure-http`
— предупреждение в stderr. Значения ключей в предупреждениях и ошибках не
выводятся.

## CA bundle для GigaChat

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
возвращает `0` для загружаемого bundle и `1` иначе; при успехе `--json` отдаёт
`{ok, path, size}`, при ошибке — `{"ok": false, "error": ...}`. Если `gu-st.ru`
не проходит проверку сертификата
(сайт отдаёт ту самую цепочку), загрузка один раз повторяется без проверки с
явным предупреждением; остальные запросы и сам шлюз проверку не отключают.
`remove --json` требует `--yes` или `--dry-run`, иначе завершается с кодом `2`.
Успешный JSON содержит `ok: true`.
Exit code: `0` — успех, `1` — ошибка, `2` — неверные аргументы.

## Остановка и логи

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
`freeproxy-down --json` при успехе печатает `{running, pid, action, stopped}`,
а при ошибке — `{"ok": false, "error": ...}`.
