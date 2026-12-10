# Troubleshooting

## Сначала диагностика

```bash
uv run freeproxy-doctor
```

Read-only проверка покажет, что именно сломано (`.env`, ключи, auth store,
CA bundle, провайдеры, шлюз), и подскажет команду для исправления. Для
машиночитаемого вывода добавьте `--json`, для проверки без сети —
`--no-network`. Exit code `1` означает хотя бы одну ERROR.

Что именно запущено (шлюз, провайдеры, readiness, лимиты, auth store),
показывает `uv run freeproxy-status`; добавьте `--json` для скриптов,
`--no-network` для вывода без обращения к шлюзу и `--strict`, чтобы получить
exit code `1` при невалидных Settings или недоступном/неготовом шлюзе. Если
`.env` или
`config/providers.json` не читаются (права доступа, не-UTF-8), статус
покажет ERROR в секциях `settings` / `config` и продолжит остальные
проверки. `--base-url` принимает только `http(s)://host[:port]` без
credentials и пути.

Ответы шлюза на ошибки содержат необязательное поле `error.hint` с готовой
подсказкой (какой ключ отправить, где смотреть модели, когда повторить,
какие команды auth/doctor запустить). Если шлюз запускал `freeproxy-up`,
его PID и лог лежат в `~/.local/state/freeproxy`; `uv run freeproxy-logs`
показывает хвост, `uv run freeproxy-down` останавливает процесс.

## Команды диагностики

### `freeproxy-init --check`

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
[`FP_API_KEYS contains a public placeholder`](#fp_api_keys-contains-a-public-placeholder)
и [api.md](api.md#авторизация).

### `freeproxy-doctor`: что проверяет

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

### `freeproxy-status`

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

`--strict` также возвращает `1`, если не загрузились `Settings` или не включён
ни один провайдер. Без
`--strict` exit code всегда `0`. Вывод содержит только длины токенов,
флаги SET/MISSING, пути и HTTP-статусы, без значений секретов. Адрес можно
переопределить через `--base-url http://host:port`; credentials, путь,
query и fragment в нём отклоняются. Ошибки чтения `.env` или
`config/providers.json` (права доступа, не-UTF-8) выводятся как ERROR-секции
`settings` / `config` и не прерывают остальные проверки.

### `freeproxy-check`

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

## Прокси из окружения игнорируется

Внутренние HTTP-клиенты провайдеров, auth/captcha и браузеры запускаются с
`trust_env=False` / `--no-proxy-server` и **намеренно не используют**
`HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` из окружения. Так токены и cookies не
уходят в чужой прокси. Если egress-прокси действительно нужен, включайте его
явно через `FP_PROXY_*`: см. [egress-proxy.md](egress-proxy.md).

## Egress-прокси

Функция экспериментальная; перед production пройдите чек-лист в
[egress-proxy.md](egress-proxy.md#статус-и-обязательная-ручная-проверка).

Пул `FP_PROXY_*` — явный opt-in и по умолчанию выключен. Сначала проверьте
конфигурацию и состояние:

```bash
uv run freeproxy-doctor
uv run freeproxy-status
curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/providers
```

Без `FP_ADMIN_API_KEY` админка отвечает `403`, если не включён
`FP_LOCAL_UI=1`; с ним GET-запрос разрешён только с loopback.
Полная матрица трафика, безопасность и рекомендуемая инфраструктура:
[egress-proxy.md](egress-proxy.md).

### `proxy_unavailable` / все прокси unhealthy

Qwen/Arena с `egress_browser=true` возвращают внутренний `proxy_unavailable`,
когда пул не может выбрать здоровый endpoint. На уровне alias клиент часто
видит `503 provider_unavailable` (если нет другого кандидата). В
`/admin/providers` смотрите `egress_proxy.endpoints`: `healthy`, `failures`,
`cooldown_remaining`, `last_error`.

Что проверить:

- `FP_PROXY_MODE` не `off`, URL действительно заданы;
- `FP_PROXY_HEALTH_URL` доступен **через прокси** (провайдер прокси может
  блокировать `1.1.1.1`; укажите свой URL);
- прокси отвечает с этой машины и принимает credentials;
- `last_error` (`timeout`, `connect error`, `proxy error`, `HTTP 407`, ...);
- `cooldown_remaining`: подождите или исправьте причину и перезапустите шлюз.

Direct-fallback для opted-in провайдера нет. Чтобы временно вернуть прямое
соединение, поставьте `FP_PROXY_MODE=off` (или уберите `egress_proxy` и
`egress_browser` у провайдера) и перезапустите шлюз.

### `egress_destination_denied` / allowlist не пускает upstream

Провайдер с `egress_proxy=true` и непустым `egress_allow_hosts` работает в
режиме default deny: через пул разрешены только перечисленные хосты. Ответ
`403` с `"type": "permission_error"` и `"code": "egress_destination_denied"`
означает, что gateway заблокировал назначение **до** выбора прокси. Direct
fallback и штраф прокси при этом не выполняются.

В сообщении указан нормализованный хост. Что сделать:

- добавьте этот хост в `egress_allow_hosts` нужного провайдера в
  `config/providers.json` (для поддоменов можно `*.example.com`; apex
  `example.com` wildcard не покрывает);
- либо поставьте `"egress_allow_hosts": null`/уберите поле, если все
  назначения допустимы;
- проверьте `uv run freeproxy-doctor`: для generic-провайдера он сверяет
  `base_url`/models/health с allowlist, для native выдаёт WARNING, потому что
  реальные хосты скрыты внутри native-приложения;
- помните, что `[]` — ошибка конфигурации; «разрешить всё» — только
  `null`/отсутствие поля;
- `egress_allow_hosts` нельзя совмещать с `egress_browser: true`. Для
  browser-трафика Qwen/Arena настройте destination ACL на самом прокси и
  уберите allowlist из записи провайдера;
- для `native: qwen` allowlist запрещён полностью: chat выполняется только в
  браузере, HTTP chat-трафика через пул нет. Шлюз не стартует с этой
  комбинацией; используйте ACL прокси;
- для `native: arena` allowlist действует только на catalog HTTP в
  `FP_PROXY_MODE=all`. В `egress` он не ограничивает ничего (catalog и
  браузер direct), а browser chat всегда идёт напрямую — для него нужен ACL
  прокси. `freeproxy-doctor` предупреждает об обеих ситуациях.

Если alias состоит из нескольких targets, запрет одного target может
завершиться успехом следующего. Итоговый `403 egress_destination_denied`
означает, что все targets либо запрещены, либо недоступны; смешанные ошибки
дают `503 provider_unavailable`. Пул при этом здоров: в
`/admin/providers` смотрите `egress_proxy.endpoints` и `egress_allow_hosts`,
а не `last_error`.

### `egress_region` / нет прокси в регионе

Провайдер с `egress_region` использует только endpoints, которым в
`FP_PROXY_REGIONS` назначен **точно этот** тег. Endpoints без региона и
endpoints других регионов не подходят. Кросс-регионального fallback и direct
fallback нет: если в регионе нет здорового прокси, клиент обычно получает
`503 provider_unavailable`.

Что проверить:

- ключ в `FP_PROXY_REGIONS` — это `safe_url` без credentials, path, query и
  fragment (`http://proxy.example:3128`, а не `proxy.example` и не URL с
  логином/паролем); default-порты нормализуются;
- тег провайдера и тег в `FP_PROXY_REGIONS` совпадают после lowercase/strip;
  `eu` и `us` — разные регионы, опечатка (`EU `, `europe`) не матчится;
- все endpoint'ы региона реально присутствуют в `FP_PROXY_URLS`; unknown key —
  ошибка старта, а не молчаливое игнорирование;
- если шлюз не стартует с `requires egress region`, добавьте тег хотя бы
  одному прокси или уберите `egress_region` у провайдера;
- `freeproxy-doctor` показывает ERROR для unknown key, invalid tag и
  отсутствующего у пула региона; `freeproxy-status` печатает карту `regions`
  и регион в `provider_policies`;
- регион — операторская метка, не GeoIP: шлюз не проверяет фактическую страну
  прокси. Ошибочная метка приведёт к fail closed, а не к «умному» выбору.

При `FP_PROXY_MODE=off` `egress_region` провайдера не проверяется и не
применяется: это не ошибка, действует общий warning про игнорируемый egress.
Сам `FP_PROXY_REGIONS` при этом всё равно валидируется на старте, как и
`FP_PROXY_URLS`: stale/неизвестный ключ или невалидный тег нужно убрать, даже
если пул выключен.

### Egress включён, но Qwen/Arena login/verification идут напрямую

Это **by design**, а не поломка: `freeproxy-auth` и `freeproxy-verify` —
отдельные CLI-процессы и не используют управляемый пул. Когда CLI сам
запускает Chrome/Playwright, он передаёт `--no-proxy-server`; флаг `--cdp-url`
у `freeproxy-auth login` — ручное подключение к внешнему Chrome.
`egress_browser` управляет только gateway-браузером Qwen/Arena, поэтому пул не
покрывает вход и ручную проверку.

Как проверить фактическое состояние:

- `uv run freeproxy-status --json`: в `egress_proxy.provider_policies[]`
  у каждого opted-in провайдера есть `"auth": "direct"`;
- `/ui/providers`: в read-only карточке «Детали egress» строка `Auth` =
  `direct`, плюс hint про auth/verification;
- `uv run freeproxy-doctor`: WARNING «auth and verification stay direct» при
  активном пуле;
- `/admin/providers`: поля `egress_proxy`/`egress_browser` показывают
  фактическую конфигурацию запущенного шлюза (отдельного `auth`-поля там нет).

Что делать:

- если прямой IP работает — уберите `egress_proxy`/`egress_browser` у
  Qwen/Arena (или поставьте `FP_PROXY_MODE=off`) и перезапустите шлюз: auth и
  chat будут direct;
- если login нужен именно через прокси — автоматического auth egress нет:
  запустите Chrome вручную с `--proxy-server` и подключитесь через
  `freeproxy-auth login <provider> --cdp-url`; у `freeproxy-verify` такого
  флага нет;
- если после смены IP появился WAF/Cloudflare, см. следующий раздел.

### Qwen/Arena egress не работает

Проверьте `egress_browser` в записи провайдера:

- `"egress_proxy": true` без `"egress_browser": true` не проксирует браузер
  Qwen/Arena. Браузер стартует с `--no-proxy-server`, поэтому chat Qwen и
  browser-сессия Arena идут с прямого IP; у Arena через пул может идти только
  catalog HTTP в режиме `all` (возможен split IP).
- `"egress_browser": true` требует `"egress_proxy": true` и разрешён только
  для `native: qwen`/`native: arena`. Иначе шлюз не стартует с ошибкой
  конфигурации.
- `freeproxy-doctor` показывает WARNING для Qwen/Arena с `egress_proxy=true` и
  `egress_browser=false` при активном пуле.
- **Qwen + `egress_region`:** регион требует `egress_browser=true`, иначе шлюз
  не стартует с ошибкой конфигурации. Без browser egress регион нечему
  применять: Qwen chat полностью browser-only.
- **Arena + `egress_region` без browser egress:** в `FP_PROXY_MODE=egress`
  регион не действует (catalog и браузер direct), в `all` — только catalog
  HTTP; chat идёт напрямую. Doctor выдаёт WARNING с hint про
  `egress_browser=true` или ACL прокси. С browser egress регион применяется к
  браузеру и warning не нужен.
- `/admin/providers` возвращает `egress_proxy`, `egress_browser` и
  `egress_region` у каждого провайдера — удобно проверить фактическую
  конфигурацию запущенного шлюза.

### SOCKS5: browser не стартует / auth / DNS

- `socks5://` и `socks5h://` поддерживаются только для HTTP-транспортов. Если
  у провайдера включён `egress_browser=true`, в пуле и в регионе провайдера
  должен быть хотя бы один `http://`/`https://` endpoint. Socks-only пул даёт
  `ConfigurationError` на старте и ERROR в `freeproxy-doctor`; это
  ожидаемое поведение, а не баг.
- Mixed pool допустим: HTTP-транспорт может идти через SOCKS5, browser — через
  HTTP(S). У них отдельный sticky scope, поэтому разные endpoints/IP — норма.
- Auth задаётся в URL: `socks5://user:password@proxy.example:1080`. Неверные
  credentials обычно дают connection/proxy error и failover/fail closed;
  проверьте `last_error` в `/admin/providers` и doctor. Пароль не должен
  попадать в логи — используйте percent-encoding для спецсимволов.
- `socks5` и `socks5h` в текущем httpx/httpcore передают доменное имя
  SOCKS5-прокси: DNS разрешается на стороне прокси для обоих вариантов.
  Если нужен локальный DNS, текущая реализация этого не обещает.
- `407` через SOCKS5 — это ответ **upstream** внутри уже установленного
  туннеля, а не ошибка auth SOCKS5-прокси. Шлюз возвращает его вызывающему и
  не штрафует SOCKS endpoint. Ошибка SOCKS-auth приходит как
  connection/proxy error, а не как `407`.
- Browser SOCKS5 в phase 2 сознательно не реализован: Playwright умеет
  SOCKSv5, но browser-egress интеграция шлюза использует только HTTP(S)
  (trusted-proxy/cookies policy). Не включайте `egress_browser=true` с
  socks-only пулом; HTTP-транспорты при этом SOCKS5 поддерживают.

### `FP_PROXY_MODE=... requires at least one proxy URL`

`FP_PROXY_MODE=egress` или `all` без `FP_PROXY_URLS`. На старте `Settings`
падает с этой ошибкой, а `freeproxy-doctor` показывает ERROR. Задайте хотя бы
один URL (несколько — через запятую или перевод строки) или верните
`FP_PROXY_MODE=off`.

### `private or local address rejected`

При `FP_PROXY_ALLOW_PRIVATE=false` запрещены literal non-global адреса
(loopback/private/CGNAT/link-local/reserved/multicast/unspecified), `localhost`
и DNS-ответы с приватными адресами. При старте пула шлюз не запустится;
doctor пишет `FP_PROXY_URLS contains a private or local proxy address` для
literal-адресов и `resolves to a private or local address` после DNS-проверки
hostname endpoints (как при startup). Если DNS не разрешается, doctor даёт
WARNING: startup сам пометит endpoint failed. С `--no-network` DNS-проверка
пропускается. При `FP_PROXY_MODE=off` эта проверка не блокирует запуск: пул не
создаётся.

Для локального WARP/сайдкара это ожидаемо: включите
`FP_PROXY_ALLOW_PRIVATE=true` только если прокси действительно доверенный и
локальный. Для публичного VPS оставьте `false`.

### `407 Proxy Authentication Required`

Сначала определите, откуда пришёл `407`:

- **HTTP(S)-прокси** отклонил логин/пароль. Проверьте credentials в
  `FP_PROXY_URLS` и их percent-encoding (`@` → `%40`, `:` → `%3A`), срок
  действия учётной записи и allowlist по IP шлюза. Пул закрывает такой ответ,
  помечает endpoint через `mark_failure("HTTP 407")` и, если тело запроса
  replayable, пробует следующий прокси; не-replayable запрос завершается fail
  closed без direct-fallback. Для HTTPS-target `407` на `CONNECT` приходит как
  `httpx.ProxyError` и тоже помечает endpoint unhealthy. Если origin вернул
  `407` внутри уже установленного HTTPS-туннеля, пул тоже считает это proxy
  failure: origin-`407` и proxy-`407` нельзя надёжно различить после
  `CONNECT`, а fail closed безопаснее, чем принять сомнительный ответ.
- **SOCKS5 handshake/auth failure** — это не HTTP `407`, а
  `httpx.ProxyError`/connection error. Он обрабатывается общим
  failover/fail-closed путём и не создаёт origin-ответ `407`.
- **`407` через SOCKS5-туннель** — это ответ **upstream** внутри уже
  установленного туннеля. Шлюз возвращает его клиенту, не закрывает ответ, не
  штрафует SOCKS endpoint и не делает failover. Не меняйте
  `FP_PROXY_ALLOW_PRIVATE` и не считайте такой `407` ошибкой auth SOCKS5.

Пассивные read/write/timeout (кроме connect) и `RemoteProtocolError` также
учитываются, но сам запрос не повторяется: upstream мог его получить. Ошибка
чтения/закрытия тела уже полученного ответа (обрыв или таймаут после
заголовков, включая SSE) также помечает endpoint unhealthy, но запрос не
повторяется.

### `invalid FP_PROXY_URLS`

Каждый entry должен быть абсолютным `http://`, `https://`, `socks5://` или
`socks5h://` URL без path (пустой path и `/` допустимы), query и fragment;
порт — `1..65535`; credentials не должны содержать управляющих символов.
Default-порты: 80/443/1080/1080. Сообщение называет только номер entry и
причину, без самого URL и пароля. Проверьте запятые/переводы строк и схему
(`socks4` не поддерживается; для browser egress нужен http(s)).

### Qwen/Arena: WAF после смены IP

Новый IP прокси может быть уже помечен Cloudflare/Aliyun WAF. В этом случае
chat отвечает challenge/`403`/`503 upstream_waf_blocked`. HITL-проверка
`freeproxy-verify` открывает браузер **напрямую**, поэтому:
- проверка может пройти с прямого IP, а последующий gateway-браузер через
  прокси снова получит challenge;
- cookies/сессия могут быть привязаны к IP, возможен конфликт IP-сессии.

При проблемах временно уберите `egress_browser` (или оба egress-флага) у
Qwen/Arena, перезапустите шлюз и пройдите проверку в обычном режиме. Не
повторяйте запросы в цикле: это продлевает WAF-блокировку.

### Почему нельзя использовать публичные прокси

Бесплатные списки (ProxyScrape и аналоги) не интегрированы. Их операторы видят
метаданные трафика, могут блокировать запросы, менять IP и логировать
соединения; такие адреса часто уже в блоклистах upstream. Для chat-трафика с
токенами и cookies это недопустимый риск. Используйте только собственные или
явно доверенные прокси с авторизацией.

## Дальше три проверки

```bash
curl http://127.0.0.1:8080/health
curl http://127.0.0.1:8080/readyz
uv run python scripts/check_upstreams.py
```

- `/health` — жив ли шлюз.
- `/readyz` — проверяет token store нативных провайдеров.
- `check_upstreams.py` — показывает статус каждого провайдера без ключей.

Дальше:

```bash
curl -H "Authorization: Bearer <key>" http://127.0.0.1:8080/v1/models
curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/status
```

## Шлюз не стартует

### `Configuration error: FP_API_KEYS is empty ...`

Это **клиентский** ключ, который OpenCode/curl отправляет в `Authorization`, а не
токен провайдера. Без него сервис не стартует при
`FP_ALLOW_ANONYMOUS=false`. Для локальной проверки можно либо задать
`FP_API_KEYS=<длинный-ключ>`, либо поставить `FP_ALLOW_ANONYMOUS=true`.
Наличие одного или нескольких провайдерских токенов на это не влияет: сервис
работает и с одним провайдером, `/readyz` станет `200`, если хотя бы один
провайдер здоров.

### `Missing environment variables referenced by providers config`

В `providers.json` есть `${VAR}` без default, а переменная не задана. Добавьте
её в `.env` (например `SOME_UPSTREAM_KEY=`) или используйте
`${VAR:-default}`.

### `Providers config not found`

`FP_PROVIDERS_FILE` указывает не туда. Из корня проекта:

```bash
FP_PROVIDERS_FILE=config/providers.json uv run freeproxy
```

### `Invalid JSON in ...`

В `config/providers.json` синтаксическая ошибка. Проверьте запятые/кавычки;
сообщение содержит строку и колонку.

### Порт занят

```powershell
Get-NetTCPConnection -LocalPort 8080
```

Или задайте `FP_PORT=8081` и обновите `settings.baseURL` в OpenCode.

## Токены провайдеров

Сначала:

```bash
uv run freeproxy-auth status
```

Если провайдер `not configured`/`EXPIRED`, повторите
`uv run freeproxy-auth login <provider>`; перезапуск `freeproxy` обычно не нужен,
потому что нативные провайдеры читают store при каждом запросе. Полная
инструкция — [auth.md](auth.md).

Arena использует cookies, а не token: `SKIP arena: disabled` в checker означает,
что провайдер выключен в `config/providers.json`, а
``FAIL arena: native (Arena cookies missing or incomplete; run `uv run freeproxy-auth login arena`)``
— cookies не найдены или неполные, нужен повторный
`uv run freeproxy-auth login arena`.

GigaChat не использует token store и браузерный вход: задайте `GIGA_AUTH_KEY`
или пару `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET` в окружении и перезапустите
шлюз. Пошаговая настройка — [gigachat.md](gigachat.md).

## 401 / 403

### `401 invalid_api_key`

- Ключ в `Authorization: Bearer ...` не совпадает ни с одним из `FP_API_KEYS`.
- В ключе пробелы/кавычки. В PowerShell кавычки вокруг значения не нужны:
  `curl.exe -H "Authorization: Bearer $env:FP_KEY" ...`.
- OpenCode: `FREEPROXY_API_KEY` не задан в окружении процесса OpenCode.
  Перезапустите OpenCode после установки переменной.

### `401` на `/v1/models`, но ключ верный

На порту может отвечать старый шлюз из другого чекаута (или процесс,
запущенный до изменения `.env`). Проверьте, кто слушает порт:

```bash
lsof -i :8080        # macOS/Linux
```

Остановите этот процесс и запустите шлюз из текущего каталога:

```bash
uv run freeproxy
```

Если `.env` в текущем каталоге отличается от того, с которым запущен старый
процесс, `GET /v1/models` вернёт `401`. Убедитесь, что `.env` создан заново
(например, `freeproxy-up`) и не остался старым файлом с placeholder из прежней
документации; `uv run freeproxy-doctor` покажет ERROR (exit 1) про placeholder и
подскажет про чужой/старый шлюз на порту. На Windows порт ищется через
`Get-NetTCPConnection -LocalPort 8080`.

### `FP_API_KEYS contains a public placeholder`

В старом `.env` осталось публичное значение (`replace-with-...`, `changeme`,
`your-...`, `sk-your-...` и т.п.) или оно было вставлено из прежней
документации/примера. `Settings` и шлюз не принимают такие ключи и при загрузке
возвращают `FP_API_KEYS contains a public placeholder` без значения ключа.
`freeproxy-doctor` считает это блокирующей ошибкой (exit 1), в том числе при
`FP_ALLOW_ANONYMOUS=true`, потому что шлюз не стартует. Полный список
запрещённых префиксов — в [api.md](api.md#авторизация).
`freeproxy-up --force-env` чинит `.env` с backup; `freeproxy-init` делает это
при первичной настройке, а в recovery-режиме только показывает issue.
Замените ключи или пересоздайте `.env`:

```bash
uv run freeproxy-up --force-env
```

Команда сохранит backup старого `.env` и сгенерирует новые клиентский и admin
ключи. Публичная заглушка тоже заменяется новым ключом. Уже заданный admin key
очищается отдельным флагом `--local-ui` (тоже с backup). Если
placeholder экспортирован в process environment (`export FP_API_KEYS=...`),
сначала удалите или замените переменную: `--force-env` правит только `.env`.
`--force-env` также выставляет `FP_ALLOW_ANONYMOUS=false`; для анонимного
loopback-режима исправьте `.env` вручную. Для анонимного loopback-режима
оставьте `FP_API_KEYS` пустым и задайте `FP_ALLOW_ANONYMOUS=true`; заглушка
вместо пустого значения не подходит.

### `403 admin_forbidden`

`FP_ADMIN_API_KEY` задан, а `X-Admin-Key` неверный. Либо ключ не задан: тогда
`/admin/*` закрыт полностью, пока не включён `FP_LOCAL_UI=1`, а с ним запрос
разрешён только с loopback. Для локальной проверки используйте
`http://127.0.0.1:8080`, а не имя машины/внешний IP.

## 404

### `404 model_not_found`

Модель известна провайдеру (статический список или ранее обнаруженный список
аккаунта), но её нет у аккаунта: Qwen web отвечает `Not_Found` /
`Model not found` на создание чата или completion. Сообщение содержит имя
модели, а в ответе есть `X-FreeProxy-Upstream-Status: 404`.
Для Qwen явно запрошенное имя, которого нет ни в статическом списке, ни в
списке аккаунта, тоже даёт `404 model_not_found` — тихой подмены на
`DEFAULT_MODEL` больше нет.

Выберите модель из `GET /v1/models` (после первого чата там список именно
вашего аккаунта) или запросите другого провайдера через `X-FreeProxy-Provider`.
Это не лимит и не WAF: повторные попытки с тем же именем модели не помогут.

## 429

Смотрите `Retry-After` и `X-RateLimit-Scope`.

```bash
curl -i -H "Authorization: Bearer <key>" \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"test"}]}' \
  http://127.0.0.1:8080/v1/chat/completions
```

- `client_rpm` — подождите или поднимите `FP_CLIENT_RPM`.
- `client_daily` — сброс в 00:00 UTC; поднимите `FP_CLIENT_DAILY_REQUESTS`
  для клиентов с ключом или `FP_ANONYMOUS_DAILY_REQUESTS` для анонимного демо.
- `gateway_rpm` — конкурирующие клиенты; поднимите `FP_GLOBAL_RPM` или
  уменьшите параллелизм.
- `provider:*` — upstream-квота/`max_rpm`; подождите, выберите другую модель
  или уменьшите `max_rpm`, чтобы не злить upstream.
- `providers` — все кандидаты алиаса упёрлись в лимиты. Выберите конкретную
  модель другого провайдера.

## 503 / 502

### `verification_required`

Шлюз распознал captcha/WAF/истёкшую авторизацию и (в режиме `hybrid` или
`async`) создал сессию ручной проверки. Это не сбой шлюза: клиент не может
исправить это ключом прокси.

```json
{
  "error": {
    "type": "verification_required",
    "code": "captcha_required",
    "provider": "glm",
    "verification": {
      "id": "ver_abc123",
      "reason": "captcha",
      "action": "browser_captcha",
      "status": "pending",
      "command": "uv run freeproxy-verify --session ver_abc123"
    }
  }
}
```

Что делать:

```bash
uv run freeproxy-verify --list
uv run freeproxy-verify --provider glm
# или: uv run freeproxy-verify --session ver_abc123
```

CLI откроет профиль только после подтверждения. `--dry-run`/`--no-open`
браузер не открывают. Сессия живёт `FP_VERIFICATION_TTL_SECONDS`; после
перезапуска шлюза она теряется. Если `verification.action=env_config` —
исправьте `.env` и перезапустите шлюз; если `waf_ip`/`wait` — ждите или
смените сеть, браузер не поможет. GigaChat всегда `env_config` и не создаёт
сессию. Полная матрица: [verification.md](verification.md).

`FP_VERIFICATION_MODE=off` возвращает legacy-поведение: вместо
`verification_required` клиент увидит `provider_unavailable`/fallback.

### `provider_unavailable`

Upstream не отвечает, в cooldown или health не `ok`.

```bash
curl http://127.0.0.1:8080/readyz
uv run freeproxy-auth status
```

- GLM: автоматический captcha solver выключен по умолчанию. При настроенном
  GLM-токене и `FP_VERIFICATION_MODE != off` пока не задан
  `FP_GLM_CAPTCHA_SOLVER=1` (legacy, неподдерживаемо), native-приложение
  отвечает `503 captcha_failed`, а через gateway приходит
  `503 captcha_required` (`captcha`/`env_config`): HITL-путь не создаёт
  `captcha_verify_param`. Без GLM-токена native отвечает
  `provider_not_configured` (`auth`/`browser_login`), а `mode=off` даёт обычный
  `provider_unavailable`/fallback. Non-parkable сигнал с следующим target может
  уйти в alias fallback, и ошибка будет не видна клиенту. Если solver включён, проверьте
  `FP_ALIYUN_CAPTCHA_ACCESS_KEY`/`FP_ALIYUN_CAPTCHA_SECRET_KEY`, Aliyun
  risk/flow rejection и `FP_GLM_TOKENS_DB` с `tokens.sqlite`.
  Если Aliyun отвечает `RGV587_ERROR` («too many requests»), это risk-блокировка
  по частоте: выдержите cooldown и не повторяйте запросы подряд — иначе
  блокировка продлевается.
- Qwen: `upstream_auth_error` — токен/сессия истекли; `uv run freeproxy-auth login qwen`.
  Если браузер не стартует, установите Chrome или `uv run playwright install chromium`.
- DeepSeek: `provider_not_configured` — нет токена в `secrets/tokens.json`;
  выполните `uv run freeproxy-auth login deepseek`.

### `provider_busy` / `gateway_busy`

Слишком много одновременных запросов. Уменьшите параллелизм агентов или
поднимите `max_concurrency`/`FP_GLOBAL_MAX_CONCURRENCY` (осторожно: upstream
может ответить `429`).

### `429 chat_busy`

Включён `chat_reuse` у native-провайдера, и тот же диалог уже обслуживается
другим запросом. Lease удерживается на весь target, включая retry и streaming.
Busy не считается ошибкой upstream и не влияет на health/breaker/метрики. Если
в алиасе есть следующий target, шлюз пробует его и `429` не возвращает; `429`
приходит только когда занят последний target. Дождитесь `Retry-After` (не более
30 секунд) или не запускайте два запроса одного conversation key параллельно.
Если это происходит постоянно, проверьте, что агент передаёт стабильный
`X-FreeProxy-Session`/`X-Agent-Session` и не дублирует запросы.

### Sticky-чат не продолжается

Это не ошибка: шлюз намеренно начинает новый upstream-чат с полным prompt.
Проверьте по порядку:

- клиент не вернул assistant-ответ предыдущего хода или изменил его
  `content`/`tool_calls` — `reply_hash` не совпал;
- первое user-сообщение короче 8 символов и нет явного
  `X-FreeProxy-Session`/`X-Agent-Session` — запрос stateless;
- клиент anonymous (`FP_ALLOW_ANONYMOUS=true`, без API key) — sticky chat для
  него отключён, чтобы не смешивать контекст за NAT/proxy;
- прошлый ход завершился ошибкой, обрывом, отменой или `stream_incomplete` —
  запись помечена dirty; следующий ход одноразово идёт с полным prompt;
- сменились модель, `tools`, system/developer-prompt или `auth_epoch` (новый
  `freeproxy-auth login`; `freeproxy-verify` epoch не меняет);
- запись вытеснена по `FP_CHAT_SESSION_MAX_ENTRIES`, файл хранилища больше
  8 MiB (при чтении на старте) или повреждён — реестр стартует пустым, история
  клиента не теряется;
- для Qwen/GLM не пройден probe (`reuse_ok=true` и `context_ok=true`; GLM —
  `strategy=extended`), либо GLM без `FP_GLM_CAPTCHA_SOLVER=1` не может решить
  captcha. Реальный probe перед включением обязателен. Полные условия и
  команды — в [providers.md#sticky-chat](providers.md#sticky-chat).

### Sticky chat и shared API key

Sticky chat — не граница изоляции: один API key — один trust domain, все агенты
с ним делят namespace диалогов. Для multi-agent/shared-key передавайте
уникальный `X-Agent-Session` на агента и диалог; fallback по первому сообщению —
удобство, не изоляция. `chat_sessions.json` — общий LRU на процесс, множество
уникальных сессий одного клиента может вытеснить записи других; старые
upstream-чаты при eviction/replace/reset не удаляются. Для изоляции
используйте отдельный API key на агента или loopback/single-user.
`freeproxy-auth clear` удаляет credentials, но не store; файл в `secrets/`
(`0600`) удаляется вручную при остановленном шлюзе.

### `502 upstream_error`

Upstream вернул `200`, но не JSON (или сломанный JSON). Смотрите лог
провайдера: часто это HTML captcha/WAF или страница логина.

- Qwen: тело с `_____tmd_____/punish` — это Aliyun WAF Access Verification.
  Теперь оно приходит как `503 upstream_waf_blocked` с
  `verification_reason=waf` (раньше было `502 upstream_error`). Запустите
  `uv run freeproxy-verify --provider qwen` или сервис с
  `FP_QWEN_HEADLESS=false`, пройдите слайдер вручную и повторите запрос.
  Первый round-trip (токен, создание чата и заголовки completion POST)
  ограничен 90 секундами, поэтому challenge не ждёт полный `timeout_ms`.
  Стрим без событий дольше `timeout_ms` падает с `503 upstream_unavailable`
  (`Qwen stream stalled`), а не висит бесконечно. Очистка (снятие handle,
  удаление чата) ограничена 5 секундами на шаг и не блокирует завершение
  запроса или disconnect.

### Upstream вернул 401/403

В HITL-режиме (`hybrid`/`async`) шлюз возвращает `503 verification_required` с
`reason=auth` и предлагает `freeproxy-verify`; в `off` — прежний `503` с
`provider_unavailable`, потому что клиент не может исправить авторизацию
прокси. Проверьте:

- GLM: `ZAI_TOKEN` читается из `secrets/tokens.json`; при `401` повторите вход.
- DeepSeek: веб-токен истёк — `uv run freeproxy-auth login deepseek`.
- Qwen: токен короткоживущий — повторите `uv run freeproxy-auth login qwen`.
  Провайдер различает истечение сессии (`unauthorized` / `Token has expired`)
  и отдаёт `401 upstream_auth_error`.
- Arena: `401`/`403` — истекли cookies или сработал Cloudflare/reCAPTCHA.
  `uv run freeproxy-verify --provider arena`, для запросов держите
  `FP_ARENA_HEADLESS=false` и пройдите challenge вручную. `404 model_not_found`
  (модели нет в каталоге) до первого байта фолбэкается на следующий target,
  поэтому `arena-ai` уходит в Qwen/DeepSeek.
- GigaChat: `401/403` — `verification_action=env_config`, `hint` просит
  обновить `GIGA_*`; сессия не создаётся, перезапустите шлюз после правки
  `.env`.

### Arena

- Провайдер экспериментальный и по умолчанию выключен; включается только через
  gitignored `config/providers.local.json` + `FP_PROVIDERS_FILE`. Пока Arena
  выключена, `arena-ai` начинается с Qwen.
- `freeproxy-doctor` предупреждает, если Arena включена при
  `FP_ARENA_HEADLESS=true`: headless-Chrome часто получает Cloudflare challenge.
- `/health` и `/readyz` для Arena проверяют только наличие cookies
  `arena-auth-prod-v1.*`, а не их валидность; просроченные cookies дают `401`
  уже на запросе.
- Тишина в SSE дольше 90 секунд обрывает стрим с
  `503 upstream_unavailable`; пустой/HTML-ответ `200` приходит как SSE-событие
  `error`, а не как успешный пустой ответ.

## GigaChat

Полная инструкция по доступу, CA, `.env` и проверке: [gigachat.md](gigachat.md).

### Ошибка проверки сертификата

`unable to get local issuer certificate` или `self-signed certificate in
certificate chain` — в системе нет российского доверенного корневого УЦ.
Скачайте Russian Trusted Root CA и Sub CA, объедините их в один PEM (root
первым) и укажите путь:

```dotenv
GIGA_CA_BUNDLE=/path/to/russian-trusted-ca-bundle.pem
```

Быстрый путь через UX-команды:

```bash
uv run freeproxy-ca install
uv run freeproxy-ca check --json
export GIGA_CA_BUNDLE="$PWD/secrets/certs/giga-ca-bundle.pem"
```

Затем перезапустите шлюз. `freeproxy-doctor` тоже проверяет, что
`GIGA_CA_BUNDLE` существует и загружается. Если сертификат на `gu-st.ru`
снова обновился, повторите `install --force` (старые файлы останутся рядом с
суффиксом `.bak-YYYYmmdd-HHMMSS`).

`GIGA_VERIFY_SSL=false` убирает ошибку, но отключает
проверку TLS — не используйте это вне локальной отладки.

### `GIGA_CA_BUNDLE` не найден

Если путь в `GIGA_CA_BUNDLE` отсутствует или файл не читается, шлюз не падает
и не отключает TLS молча. GigaChat-провайдер остаётся unhealthy:

- `/health` native-приложения (и строка `native giga` в
  `uv run python scripts/check_upstreams.py`) → `FAIL`/`503` с detail про
  `GIGA_CA_BUNDLE`;
- chat → `503 provider_not_configured`, OAuth-запрос не отправляется.

Исправьте путь и перезапустите шлюз либо соберите PEM из Russian Trusted Root
CA и Sub CA. Если нужен явный opt-out (только локально), задайте
`GIGA_VERIFY_SSL=false` — адаптер предупредит в логе, что проверка TLS
отключена; CA bundle в этом режиме игнорируется.

### `401` после обновления токена

Адаптер уже обновил OAuth-токен, значит отклонены сами креденшелы или scope.
Проверьте `GIGA_AUTH_KEY` (или пару `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET`) и
`GIGA_SCOPE` (`GIGACHAT_API_PERS`, `GIGACHAT_API_B2B`, `GIGACHAT_API_CORP`).
При необходимости перевыпустите authorization key в консоли GigaChat и
перезапустите шлюз. Подробнее: [gigachat.md](gigachat.md#3-env).

### `429` от GigaChat

Это квота аккаунта, а не клиентский лимит шлюза. Смотрите `Retry-After` в
ответе (шлюз пробрасывает его) и уменьшите `max_rpm`/параллелизм в
`config/providers.json`; для клиента ошибка приходит как `429
upstream_rate_limited`. Физлицам доступен один поток —
[gigachat.md](gigachat.md#6-потоки-и-лимиты).

### `provider_not_configured`

Не задан ни `GIGA_AUTH_KEY`, ни пара `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET`.
Chat отвечает `503`, health — `503`. `uv run python scripts/check_upstreams.py`
показывает строку `native giga` с detail об отсутствующих креденшелах.

### `2xx` с ошибкой вместо ответа

GigaChat иногда отвечает `200`, но телом ошибки.

- Без `stream`: inline-ошибка без пригодных `choices` возвращается как
  OpenAI-ошибка, а не пустой успех. `40003`/`401`/`403` →
  `upstream_auth_error` (`verification_reason=auth`,
  `verification_action=env_config`), `429` → `upstream_rate_limited`,
  остальное → `502 upstream_error`. Пустое тело, `204`, не-JSON и HTML —
  `502 upstream_error`; HTML-разметка не выводится.
- Со `stream: true`: ответ не с `text/event-stream` или `204` даёт обычную
  JSON-ошибку до начала потока; SSE без кадров `data:` — data-кадр с `error`
  (`upstream_error`) и `data: [DONE]`. Upstream-ответ закрывается.

Полный разбор — [gigachat.md](gigachat.md#ответы-2xx-и-ошибки-стриминга).

## OpenCode

### После `freeproxy-up` терминал заполняется буквами/символами

`freeproxy-up` по умолчанию OpenCode не запускает — только gateway. Если вы
добавили `--opencode`, но у терминала нет настоящего TTY (вывод захвачен
другой программой или команда запущена изнутри OpenCode), запуск
пропускается: `up` печатает сводку и подсказку. Стартуйте `opencode`
отдельно в обычном терминале; `--no-opencode` остаётся совместимым
синонимом пропуска.

### Провайдер не появился

- `opencode.jsonc` лежит в проекте или `~/.config/opencode/`.
- Используется V2-поле `providers`, а не старое `provider`.
- `package` — `@opencode/ai/providers/openai-compatible`.
- `settings.baseURL` заканчивается на `/v1`.
- Перезапустите OpenCode после изменения env; конфиг сам перечитывается, env —
  нет.

### `Model unavailable: freeproxy/auto`

В `models` нет ключа `auto` или ошибка в `modelID`. Скопируйте
[examples/opencode.jsonc](../examples/opencode.jsonc) целиком.

### `Cannot initialize provider ... baseURL`

Пустая/битая переменная в `baseURL`, либо OpenCode не видит `FREEPROXY_API_KEY`.
Проверьте:

```powershell
$env:FREEPROXY_API_KEY
```

### Модель отвечает, но tools не работают

- Нативные провайдеры используют prompt-shim для tools; сломанный JSON
  возвращается как `malformed_tool_call`, а не как текст ответа. Arena — исключение:
  при непустом `tools` она не выбирается; демо-провайдер вычищает tools из payload.
  Попробуйте `coding`/`qwen-coder`/`deepseek-chat`.
- DeepSeek DSML теперь разбирается в `tool_calls`. Если всё же приходит
  `malformed_tool_call`, значит модель вернула сломанную разметку, и запрос
  стоит повторить.
- В OpenCode у модели должно быть `"tools": true`.

### `OpenAI Chat stream ended without finish_reason`

Upstream-прокси не отправил финальный chunk с `finish_reason`. Обновите
upstream (все три проекта обычно отправляют его). Как временная мера в
`opencode.jsonc` у конкретной модели:

```jsonc
"compatibility": {
  "requireFinishReason": false
}
```

Это заставит OpenCode принять поток без финального маркера; используйте только
если уверены, что обрыв не приводит к потере ответа.

### Долгий первый ответ / обрыв

- DeepSeek «думает» долго. В примере `headerTimeout`/`chunkTimeout` увеличены.
- Проверьте `timeout_seconds` провайдера в `providers.json`; шлюз не будет ждать
  дольше.
- Если upstream отдаёт SSE keep-alive, обрыв маловероятен; если нет — увеличьте
  `chunkTimeout` в OpenCode.

### Пустой ответ

Скорее всего, истекла web-сессия провайдера или он упёрся в лимит.
Проверьте `/readyz` и `freeproxy-auth status`, переавторизуйте аккаунт.

## Docker

- Все провайдеры нативные; `127.0.0.1:3001/3264/9655` больше не нужны.
- `config/providers.docker.json` использует синтетические хосты
  `glm.native`, `qwen.native`, `deepseek.native`.
- Arena в Docker-конфиге выключена (`"enabled": false`). Не включайте её в
  контейнере по умолчанию: без видимого Chrome Cloudflare/reCAPTCHA, скорее
  всего, заблокирует запросы; local opt-in рассчитан на видимый браузер.
- Образ содержит Chromium для Qwen; `secrets/` монтируется writable, потому что
  GLM удаляет израсходованные device-токены из `tokens.sqlite`; `.env` читается
  compose, а не образом.
- Для GLM положите `tokens.sqlite` в `secrets/` и задайте `FP_GLM_TOKENS_DB`
  (значение из `.env` применяется и имеет приоритет над путями по умолчанию).
- Проверка:

```bash
docker compose ps
docker compose logs -f gateway
docker compose exec gateway python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/health').read())"
```

## Windows

- Используйте `curl.exe`, если PowerShell-алиас `curl` ведёт себя странно.
- Для JSON в PowerShell удобнее `Invoke-RestMethod` или файл с телом.
- Если `uv` не находится, перезапустите терминал после установки.
- Порт занят другим процессом — `Get-NetTCPConnection -LocalPort 8080`.

## Логи

По умолчанию JSON в stdout. Каждая запись содержит `request_id`; он же в
заголовке `X-Request-ID`. Ищите по нему:

```bash
# Linux/macOS
uv run freeproxy 2>&1 | grep <request-id>
```

Промпты и ключи не логируются. Если нужен текстовый формат:

```dotenv
FP_LOG_FORMAT=text
FP_LOG_LEVEL=DEBUG
```

`DEBUG` включает access-логи `/health` и `/readyz`, но не тела запросов.

## Сброс состояния

```bash
curl -X POST http://127.0.0.1:8080/admin/providers/glm/reset \
  -H "X-Admin-Key: <admin-key>"
curl -X POST http://127.0.0.1:8080/admin/limits/reset \
  -H "X-Admin-Key: <admin-key>"
```

Если `FP_ADMIN_API_KEY` не задан, `/admin/*` закрыт полностью; при
`FP_LOCAL_UI=1` локальный POST дополнительно требует
`X-FreeProxy-Admin: true` (защита от CSRF). Лучше просто задать admin key.

Перезапуск шлюза сбрасывает все in-memory лимиты и breaker'ы.
