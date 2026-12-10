# Установка и запуск

Краткий справочник по установке FreeProxyAPI, входу в провайдеры и запуску
шлюза. Отдельные темы вынесены в другие документы:

- portable-сборки: [portable.md](portable.md);
- OpenCode: [opencode.md](opencode.md);
- вход и токены: [auth.md](auth.md);
- ручная верификация: [verification.md](verification.md).

## Требования

- Python **3.12+**
- [uv](https://docs.astral.sh/uv/)
- Google Chrome или Chromium для Qwen (`uv run playwright install chromium`)
- Node.js и Go больше не нужны

## Мастер `freeproxy-init`

Если вы не хотите разбираться с `.env`, ключами, браузерной авторизацией и
запуском шлюза по отдельности, запустите один интерактивный мастер. Он проведёт
вас по всем шагам и на каждом шаге подскажет, что происходит и что делать
дальше. Всё меню, подсказки и сообщения об ошибках — **на русском**.

```bash
uv run freeproxy-init
```

**Зачем это обычному пользователю.** Вместо ручной правки конфигов и
запоминания десятка команд вы запускаете одну команду и просто отвечаете на
вопросы. Мастер:

1. **Проверяет, что всё готово** — Python, зависимости, Playwright/Chrome,
   `.env`, права на каталоги, вход в провайдеры, порт и запущенный шлюз. Если
   чего-то не хватает, он скажет что именно и как это исправить.
2. **Готовит конфигурацию сам** — создаёт `.env` из шаблона и генерирует
   клиентский и admin ключи. Публичная заглушка любого ключа заменяется новым
   случайным значением. Режим без admin key включается только явным
   `freeproxy-up --local-ui` (с бэкапом): команда очищает `FP_ADMIN_API_KEY` и
   записывает `FP_LOCAL_UI=1`. Ключи **никогда не показываются на экране**, а
   прежний `.env` перед заменой сохраняется в бэкап.
3. **Помогает войти в провайдеры** — DeepSeek, Qwen, GLM через обычный браузер
   (CAPTCHA проходите вручную, ничего не обходится). Для GigaChat мастер
   напомнит, какие поля `GIGA_*` заполнить.
4. **Настраивает ваш AI-клиент** (Codex, OpenCode и др.) через существующий
   `freeproxy-setup` — с бэкапом и подтверждением, ничего не перезаписывая
   молча.
5. **Запускает шлюз** — и не поднимает второй экземпляр, если он уже работает.
6. **Проверяет, что всё реально работает** — `health`, `readyz`, список моделей
   и тестовый запрос к чату.

**Что вас защищает:**

- секреты и токены не печатаются и не пишутся в логи;
- перед изменением файлов делаются бэкапы;
- публичный доступ не включается, TLS не отключается;
- удаление/замена токенов, сертификатов и конфигов — только после вашего явного
  подтверждения;
- мастер корректно работает без цветного терминала и по `Ctrl+C` аккуратно
  завершается, ничего не ломая.

Полезные режимы:

- `uv run freeproxy-init --check` — только проверить, ничего не менять: без
  временных файлов и без реального запроса в чат; добавьте `--chat`, если нужен
  сквозной тест до провайдера;
- `uv run freeproxy-init --dry-run` — показать план без записи файлов и запуска;
- `uv run freeproxy-init --yes` — без вопросов: используются безопасные значения
  по умолчанию; браузерный вход в провайдеры и настройка AI-клиентов
  пропускаются (для CI). Опасные действия этим флагом не подтверждаются.

Повторный запуск на уже установленной системе открывает меню восстановления
(проверить / исправить безопасное / добавить провайдера / новый клиент / модели /
API / расширенная диагностика) — удобно, чтобы «подлечить» установку без
переустановки с нуля.

Публичные заглушки (`replace-with-...`, `sk-your-...` и т.п.) считаются
отсутствующими: `--check` завершается с кодом `1`, а первичная настройка
`freeproxy-init`/`freeproxy-up` заменяет их с бэкапом. В recovery-режиме
`freeproxy-init` только показывает issue; `.env` исправляет
`freeproxy-up --force-env`.

Диагностика через `freeproxy-init --check` описана в
[diagnostics.md](troubleshooting/diagnostics.md).

## Одна команда `freeproxy-up`

```bash
uv run freeproxy-up
```

`freeproxy-up` создаёт `.env` с клиентским и admin ключами (0600, значения не
печатаются), прогоняет `freeproxy-doctor`, при необходимости ставит CA
Минцифры для GigaChat и запускает gateway. По умолчанию UI и `/admin/*`
защищены admin ключом. OpenCode по умолчанию **не**
запускается: добавьте `--opencode` или стартуйте `opencode` отдельно. Если у
уже существующего обычного `.env` были права шире `0600`, `up` ужимает их до
`0600` и сообщает об этом. Невалидный `GIGA_CA_BUNDLE` переустанавливается и
заменяется; загружаемый существующий путь сохраняется. Полезные режимы:
`--dry-run` (только план), `--opencode` (запустить OpenCode), `--no-opencode`
(совместимый синоним пропуска), `--no-start`, `--yes` (установить
CA-бандл GigaChat без вопроса), `--force-env` (пересоздать `.env` с бэкапом и
новыми ключами), `--local-ui` (очистить `FP_ADMIN_API_KEY` в `.env` с бэкапом
и записать `FP_LOCAL_UI=1` для localhost).

`.env` должен быть обычным файлом: симлинк (висячий или рабочий) отклоняется
без `--force-env`. С `--force-env` сама ссылка сохраняется как `.env.bak-*`,
а новый обычный `.env` пишется с правами `0600`; цель ссылки не читается и не
меняется. Бэкап обычного `.env` создаётся с правами `0600`; висячее имя
`.env.bak-*` пропускается в пользу `-1`, `-2`, .... Если бэкап не удался,
`up` не перезаписывает `.env`. В не-TTY терминале (захват вывода, запуск из
другого приложения) OpenCode не запускается даже с `--opencode`: `up` печатает
сводку и подсказывает запустить `opencode` отдельно.

`--force-env` также заменяет публичную заглушку в `.env` (с бэкапом), но не
исправляет значение, экспортированное в process environment: такую переменную
нужно удалить или заменить вручную. Оба ключа, включая `FP_ADMIN_API_KEY`,
генерируются заново. Команда выставляет
`FP_ALLOW_ANONYMOUS=false`; для явного анонимного loopback-режима оставьте
`FP_API_KEYS` пустым и задайте `FP_ALLOW_ANONYMOUS=true` вручную. Отдельный
флаг `--local-ui` очищает уже заданный `FP_ADMIN_API_KEY` в существующем
`.env` (с бэкапом), записывает `FP_LOCAL_UI=1` и сохраняет остальные
настройки; на новом `.env` он создаёт файл без admin key. Он отказывается
работать, если ключ задан в окружении процесса, а без `--force` — если
`FP_HOST` в `.env` или в окружении процесса либо хост из `--base-url` не
loopback, либо при `FP_TRUST_PROXY_HEADERS=true`. Один и тот же хост reverse
proxy не определяется: он может подставить loopback `Host` и открыть
`/admin` без ключа, поэтому на общем или проксируемом хосте admin key
нужно оставить.
Если gateway уже запущен, перезапустите его, чтобы он перечитал `.env`.

Если в существующем `.env` включён `FP_ALLOW_ANONYMOUS=true`, а `FP_API_KEYS`
пуст, `freeproxy-up` сохраняет анонимный loopback-режим: ключ не генерируется,
`/v1/models` проверяется без `Authorization`, а OpenCode без ключа не
запускается. При создании нового `.env` ключ генерируется, а
`FP_ALLOW_ANONYMOUS` выставляется в `false` — это безопасный дефолт.
Имена `FP_*` и `GIGA_*` в `.env` читаются без учёта регистра — так же, как их
читает сам gateway.

Ручной путь — ниже.

## Справка `freeproxy-help`

`freeproxy-help` — офлайн-справка по всем консольным скриптам из
`pyproject.toml`: шлюз она не запускает и секретов не читает.

```bash
uv run freeproxy-help              # список всех команд с краткими описаниями
uv run freeproxy-help doctor       # argparse-справка команды (можно freeproxy-doctor)
uv run freeproxy-help --json       # стабильный реестр {"commands": [...]}
```

Вывод `--json` у всех команд ASCII-safe: не-ASCII символы экранируются как
`\uXXXX`, поэтому его можно перенаправлять в файл даже на консоли с cp1252.
На не-UTF консоли обычный вывод продолжает работать: символы, которые не может
закодировать её кодовая страница, заменяются на `?` в stdout и на `\uXXXX` в
stderr; JSON остаётся валидным. Потоки UTF-16 и UTF-32 не трогаются. Для
полного текста используйте `chcp 65001` или `PYTHONIOENCODING=utf-8`.
Отдельно: поток UTF-8 с `errors="strict"` по-прежнему падает на одиночном
суррогате (например, в битом имени файла); это было и до исправления и в него
не входит.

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

CLI откроет обычный Chrome (без automation-флагов Playwright) для DeepSeek,
Qwen, GLM и Arena. Войдите в аккаунт, при необходимости пройдите слайдер Access
Verification вручную, отправьте тестовое сообщение и **вернитесь в терминал —
нажмите Enter** как подтверждение авторизации. Для Arena нужен ручной проход
Cloudflare/reCAPTCHA и тестовое сообщение в чате; `login all --headless`
пропускает Arena, потому что для проверки нужен видимый Chrome. Только после
этого CLI забирает креденшелы (токен, cookies, заголовки). YandexGPT
авторизуется отдельно: `uv run freeproxy-auth login yandex` спрашивает
API-ключ и folder ID без браузерной сессии; `login all` включает Yandex, если
он настроен. Подробно: [auth.md](auth.md).

Проверить захват:

```bash
uv run freeproxy-auth status
```

Если шлюз вернул `503 captcha_required`/`waf_challenge`/`auth_required`,
пройдите проверку вручную по сессии:

```bash
uv run freeproxy-verify --list
uv run freeproxy-verify --provider glm
# или: uv run freeproxy-verify --session ver_...
```

CLI откроет обычный Chrome с сохранённым профилем только после подтверждения.
`--dry-run` и `--no-open` браузер не открывают. Подробно:
[verification.md](verification.md).

Удалить сохранённые креденшелы можно командой
`uv run freeproxy-auth clear --provider <glm|qwen|deepseek|arena|yandex|giga|all>` (см.
[auth.md](auth.md#7-отзыв-доступа-и-очистка)). Для `all` команда также убирает
`*.bak-*` профилей/экспортов и `secrets/*.vault` внутри `secrets/`,
`tokens.json.bak-*`, `.env.bak-*`, staging-каталоги и `FP_AUTH_PASSPHRASE`
рядом с ними.

Перенести авторизацию на другую машину можно зашифрованным архивом:

```bash
uv run freeproxy-auth profile export --provider all --out secrets/auth-profile.vault
# на другой машине:
uv run freeproxy-auth profile import --in secrets/auth-profile.vault
# на той же машине, где профиль уже есть:
uv run freeproxy-auth profile import --in secrets/auth-profile.vault --force
```

Подробности, включая парольную фразу, ограничения Windows/Chrome и журнал
`secrets/audit.log`: [auth.md](auth.md#8-шифрованный-экспорт-и-импорт-профиля).

### 3. Ключ и запуск

```bash
cp .env.example .env
uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
```

В шаблоне `FP_API_KEYS` намеренно пуст: `freeproxy-up` и `freeproxy-init`
сгенерируют ключ сами, а прямой запуск шлюза с пустым или публичным ключом
завершится ошибкой.

Минимум, что нужно изменить в `.env`:

```dotenv
FP_API_KEYS=<ваш-длинный-ключ>
FP_ALLOW_ANONYMOUS=false
```

Автоматический GLM captcha solver по умолчанию **выключен**. Он собирает
Aliyun captcha без человека, считается legacy и не поддерживается; рабочего
HITL-пути, который выдаёт `captcha_verify_param`, нет. При настроенном
GLM-токене и `FP_VERIFICATION_MODE != off` без флага GLM отвечает `503` с
`error.code=captcha_failed` и `verification_action=env_config`. Через gateway та
же ошибка выглядит как `503 captcha_required` с
`error.verification.action=env_config`. Без GLM-токена native отвечает
`provider_not_configured` (`auth`/`browser_login`), а в `mode=off` gateway
возвращает обычный `provider_unavailable`/fallback. Если у alias есть следующий
target, non-parkable GLM-сигнал может уйти в fallback, и ошибка будет не видна
клиенту.

Legacy-поведение можно вернуть только явным операторским исключением:

```dotenv
FP_GLM_CAPTCHA_SOLVER=1
FP_ALIYUN_CAPTCHA_ACCESS_KEY=...
FP_ALIYUN_CAPTCHA_SECRET_KEY=...
```

При включённом solver нужны креденшелы Aliyun captcha SDK
(`FP_ALIYUN_CAPTCHA_ACCESS_KEY`, `FP_ALIYUN_CAPTCHA_SECRET_KEY`; в репозиторий
они не попадают), а при наличии `tokens.sqlite` от старого token-collector —
`FP_GLM_TOKENS_DB=...`. `FP_VERIFICATION_MODE` управляет HITL отдельно и solver
не включает.

**Риск.** Включение solver может нарушать условия upstream и привести к
ограничению аккаунта. Используйте только собственный Aliyun-аккаунт, не берите
и не передавайте чужие credentials. `tokens.sqlite` содержит живые токены
аккаунта: храните его вне репозитория, ограничьте доступ и ротируйте токены
после любого подозрения на утечку.

Достаточно авторизовать **один** провайдер: `/readyz` вернёт `200`, если хотя бы
один провайдер здоров, а алиасы с fallback обойдут недоступные. `FP_API_KEYS`
при этом — клиентский ключ для OpenCode/curl, а не токен провайдера.

```bash
uv run python scripts/check_upstreams.py
uv run freeproxy
```

`uv run freeproxy --help` и `--version` печатают справку или версию и
завершаются, не запуская uvicorn и не создавая приложение. То же работает через
`uv run python -m freeproxy --help`. Неизвестный аргумент или некорректный
`--port` завершаются с кодом `2`.

`--host HOST` и `--port PORT` (1..65535) переопределяют адрес привязки только
для текущего процесса и имеют приоритет над `FP_HOST`/`FP_PORT`; остальная
конфигурация по-прежнему читается из окружения и `.env`. Например,
`uv run freeproxy --host 127.0.0.1 --port 8090` не меняет `.env`, а следующий
запуск без флагов снова использует `FP_HOST`/`FP_PORT`.

`scripts/run_upstreams.py` — deprecated-алиас: bridge-портов
`3001`/`3264`/`9655` больше нет, скрипт просто запускает `freeproxy`. Его
`--help` ничего не запускает, неизвестные аргументы отклоняются с кодом `2`.

Для демо-проверки без ключа и без ручного ввода команд есть отдельные
демо-лаунчеры (см. [providers/pollinations.md](providers/pollinations.md#pollinations-classic-демо-провайдер)).
У `freeproxy-demo` есть `--help` и `--version`: они безопасны, завершаются до
поиска checkout, чтения `.env` и перезаписи `opencode.jsonc`; неизвестные
аргументы отклоняются с кодом `2`. Обычный `uv run freeproxy` оставляет
демо-провайдера выключенным.

### 4. Проверка

```bash
curl http://127.0.0.1:8080/health
curl -H "Authorization: Bearer <ваш-ключ>" http://127.0.0.1:8080/v1/models
uv run python scripts/smoke.py --api-key <ваш-ключ>
```

Swagger: `http://127.0.0.1:8080/docs`.

Локальный UI: `http://127.0.0.1:8080/ui`. По умолчанию установка создаёт
admin key, и UI попросит его. Режим без ключа включается только явно:
`uv run freeproxy-up --local-ui` очищает `FP_ADMIN_API_KEY` в `.env` с
бэкапом и записывает `FP_LOCAL_UI=1`; после этого UI открывается только с
loopback, а `/admin/*` тоже доступен только с loopback. Один и тот же хост
reverse proxy не определяется, поэтому на общем или проксируемом хосте
оставьте ключ. Подробности: [ui.md](ui.md).

## Portable-сборки

Если не хочется ставить Python, uv и зависимости вручную, используйте готовые
архивы из Releases. Права администратора/`sudo` не нужны. Полная инструкция,
таблица архивов, проверка `SHA256SUMS`, systemd и чек-лист чистой VM:
[portable.md](portable.md).

## OpenCode и другие агенты

Подключение OpenCode, готовый `opencode.jsonc`, лаунчер
`freeproxy-opencode` и мульти-агентная схема описаны в
[opencode.md](opencode.md). Codex, Continue, Cline, Roo, Cursor и Claude Code —
в [agents.md](agents.md).

## Дальше

- [configuration.md](configuration.md) — переменные окружения и
  `config/providers.json`.
- [troubleshooting.md](troubleshooting.md) — диагностика и типовые ошибки.
- [api.md](api.md) — endpoints, ошибки и примеры.
- [rate-limiting.md](rate-limiting.md) — лимиты и заголовки.
