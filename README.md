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

- OpenAI-compatible `POST /v1/chat/completions` (JSON и SSE streaming).
- Профили rate-limit `safe` / `balanced` / `max` (`FP_RATE_LIMIT_PROFILE`) и
  per-provider override `rate_limit_profile`; `safe` добавляет jitter и паузы,
  `max` снимает RPM/суточные лимиты шлюза (concurrency ограничена конфигом и
  потолками), но не обходит upstream `429`.
- OpenAI Responses API `POST /v1/responses` (JSON и SSE streaming, function
  calling и custom tools вроде `apply_patch`) для современного Codex CLI —
  stateless-подмножество поверх того же chat-стека.
- Проброс `tools`, `tool_calls` и reasoning-полей без потери структуры.
  Vision-части пока не загружаются нативными провайдерами и заменяются на
  `[image]` (см. `docs/native-port.md`).
- Единый `GET /v1/models` с пространствами имён `glm/...`, `qwen/...`,
  `deepseek/...`, `giga/...`, `yandex/...`, `arena/...`.
- Alias'ы `auto`, `fast`, `coding`, `reasoning`, `vision` с fallback между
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
  [docs/egress-proxy.md](docs/egress-proxy.md#статус-и-обязательная-ручная-проверка).
- Браузерная авторизация: `freeproxy-auth login deepseek|qwen|glm|arena` сама
  забирает токены/cookies (localStorage и cookie jar) в `secrets/tokens.json`.
- YandexGPT авторизуется вручную: `freeproxy-auth login yandex` (или
  `login all`) спрашивает API-ключ и folder ID и кладёт их в тот же token
  store; `auto_enable` включает провайдера при старте, UI playground сразу
  показывает `yandex/...`.
- Шифрованный перенос авторизации: `freeproxy-auth profile export/import`
  (AES-256-GCM + scrypt) и журнал операций `secrets/audit.log` (по умолчанию
  рядом с token store).
- Human-in-the-loop верификация (`freeproxy-verify`): при captcha/WAF/истёкшей
  авторизации шлюз может приостановить запрос, вернуть `503` с
  `verification_id` и дождаться ручного прохода в браузерном профиле. Капча не
  обходится автоматически; режимы `hybrid`/`async`/`off`. Подробно:
  [docs/verification.md](docs/verification.md).
- `freeproxy-setup` подключает OpenCode, Codex и Continue (и печатает шаги для
  Cline/Roo/Cursor), не записывая API-ключи в конфиги.
- JSON-логи с `X-Request-ID`, без логирования промптов и секретов.
- Docker/Compose, smoke-скрипты, pytest-тесты, ruff.
- Готовый конфиг OpenCode V2 в `examples/opencode.jsonc`.
- Демо-конфиг OpenCode V2 без ключа в `examples/opencode.demo.jsonc`.
- Пример мульти-агентной схемы OpenCode V2 в `examples/opencode-multi-agent.jsonc`.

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
провайдеров, но клиентский лимит считает запрос один раз.

## Быстрый старт

### 0. Мастер Smart Setup (рекомендуется)

Если вы не хотите разбираться с `.env`, ключами, браузерной авторизацией и
запуском шлюза по отдельности — запустите один интерактивный мастер. Он сам
проведёт вас за руку по всем шагам и на каждом шаге подскажет, что происходит и
что делать дальше. Всё меню, подсказки и сообщения об ошибках — **на русском**.

```bash
uv run freeproxy-init
```

**Зачем это обычному пользователю.** Вместо ручной правки конфигов и запоминания
десятка команд вы запускаете одну команду и просто отвечаете на вопросы. Мастер:

1. **Проверяет, что всё готово** — Python, зависимости, Playwright/Chrome, `.env`,
   права на каталоги, вход в провайдеры, порт и запущенный шлюз. Если чего-то не
   хватает, он скажет что именно и как это исправить.
2. **Готовит конфигурацию сам** — создаёт `.env` из шаблона и безопасно
   генерирует клиентский/admin ключи. Если в существующем `.env` ключ пустой или
   остался публичной заглушкой из `.env.example`, мастер заменит его на случайный
   (с бэкапом файла). Ключи **никогда не показываются на экране**, а прежний `.env`
   перед заменой сохраняется в бэкап.
3. **Помогает войти в провайдеры** — DeepSeek, Qwen, GLM через обычный браузер
   (CAPTCHA проходите вручную, ничего не обходится). Для GigaChat мастер
   напомнит, какие поля `GIGA_*` заполнить.
4. **Настраивает ваш AI-клиент** (Codex, OpenCode и др.) через существующий
   `freeproxy-setup` — с бэкапом и подтверждением, ничего не перезаписывая молча.
5. **Запускает шлюз** — и не поднимает второй экземпляр, если он уже работает.
6. **Проверяет, что всё реально работает** — `health`, `readyz`, список моделей и
   тестовый запрос к чату.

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
- `uv run freeproxy-init --yes` — без вопросов: используются безопасные значения по
  умолчанию; браузерный вход в провайдеры и настройка AI-клиентов пропускаются
  (для CI). Опасные действия этим флагом не подтверждаются.

Повторный запуск на уже установленной системе открывает меню восстановления
(проверить / исправить безопасное / добавить провайдера / новый клиент / модели /
API / расширенная диагностика) — удобно, чтобы «подлечить» установку без
переустановки с нуля.

### 0b. Одна команда

```bash
uv run freeproxy-up
```

`freeproxy-up` создаёт `.env` с client/admin ключами (0600, значения не
печатаются), прогоняет `freeproxy-doctor`, при необходимости ставит CA
Минцифры для GigaChat и запускает gateway. OpenCode по умолчанию **не**
запускается: добавьте `--opencode` или стартуйте `opencode` отдельно. Если у
уже существующего обычного `.env` были права шире `0600`, `up` ужимает их до
`0600` и сообщает об этом. Невалидный `GIGA_CA_BUNDLE` переустанавливается и
заменяется; загружаемый существующий путь сохраняется. Полезные
режимы: `--dry-run` (только план), `--opencode` (запустить OpenCode),
`--no-opencode` (совместимый синоним пропуска), `--no-start`, `--yes`
(без вопросов), `--force-env` (пересоздать `.env` с бэкапом).
`.env` должен быть обычным файлом: симлинк (висячий или рабочий) отклоняется
без `--force-env`. С `--force-env` сама ссылка сохраняется как `.env.bak-*`,
а новый обычный `.env` пишется с правами `0600`; цель ссылки не читается и не
меняется. Бэкап обычного `.env` создаётся с правами `0600`; висячее имя
`.env.bak-*` пропускается в пользу `-1`, `-2`, .... Если бэкап не удался,
`up` не перезаписывает `.env`. В не-TTY терминале (захват вывода, запуск из
другого приложения) OpenCode не запускается даже с `--opencode`: `up` печатает
сводку и подсказывает запустить `opencode` отдельно.
Если в существующем `.env` включён `FP_ALLOW_ANONYMOUS=true`, а `FP_API_KEYS`
пуст, `freeproxy-up` сохраняет анонимный loopback-режим: ключ не генерируется,
`/v1/models` проверяется без `Authorization`, а OpenCode без ключа не
запускается. При создании нового `.env` ключ генерируется, а
`FP_ALLOW_ANONYMOUS` выставляется в `false` — это безопасный дефолт.
Имена `FP_*` и `GIGA_*` в `.env` читаются без учёта регистра — так же, как их
читает сам gateway.
Ручной путь — ниже.

### Справка по командам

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

### Portable-сборки для Windows и Linux

Если не хочется ставить Python, uv и зависимости вручную, скачайте архив из
раздела **Releases**:

| Платформа | Core | Browser (Chromium внутри) |
| --- | --- | --- |
| Windows | `*-windows-x64-core.zip` | `*-windows-x64-browser.zip` |
| Linux | `*-linux-x64-core.tar.gz` | `*-linux-x64-browser.tar.gz` |

Права администратора/`sudo` не нужны. Core-архив маленький и не содержит
Chromium. Для Qwen установите его отдельно или используйте системный Chrome.
Browser-архив уже содержит Chromium и подходит для офлайн-установки. Если
нужен только Chromium для core-сборки, запустите `install-browser.cmd`
(Windows) или `./install-browser` (Linux).

Windows:

```powershell
# Распакуйте ZIP в любую папку, доступную на запись, затем:
.\freeproxy-up.cmd
```

Первый запуск создаёт приватное окружение в
`%LOCALAPPDATA%\FreeProxyAPI` (данные, `secrets/`, `.env`). Ничего не
записывается в `Program Files` и не требует UAC.
PowerShell требуется для настройки ACL; каталог данных должен быть на NTFS
(стандартный `%LOCALAPPDATA%` подходит). ZIP можно распаковать в другой
доступный каталог, но `FP_HOME` на FAT/exFAT не поддерживается.

Linux:

```bash
tar -xzf freeproxyapi-*-linux-x64-core.tar.gz
./freeproxy-up
```

Данные хранятся в `$XDG_DATA_HOME/freeproxy` (обычно
`~/.local/share/freeproxy`). Для автозапуска без `sudo`:

```bash
./install-systemd.sh
systemctl --user status freeproxy.service
```

Обе сборки перечислены в `SHA256SUMS`, который публикуется рядом с архивами в
релизе; скачайте его и проверьте архив до запуска:

```bash
sha256sum -c SHA256SUMS
```

```powershell
Get-FileHash -Algorithm SHA256 .\freeproxyapi-*-core.zip
```

Секретов внутри архивов нет: `secrets/` создаётся при первом запуске.
Сборка релизов описана в `.github/workflows/release.yml`; локально архивы
собираются командой `uv run python packaging/build_portable.py`. Подробности,
включая чек-лист проверки на чистой VM: [docs/portable.md](docs/portable.md).

### 1. Требования

- Python **3.12+**
- [uv](https://docs.astral.sh/uv/)
- Google Chrome или Chromium для Qwen (`uv run playwright install chromium`)
- Node.js и Go больше не нужны

### 2. Установите зависимости

```bash
uv sync
uv run playwright install chromium   # не нужно, если установлен Google Chrome
```

### 3. Авторизуйте сервисы в браузере

```bash
uv run freeproxy-auth login all
```

CLI откроет обычный Chrome (без automation-флагов Playwright) для DeepSeek,
Qwen, GLM и Arena. Войдите в аккаунт, при необходимости пройдите слайдер Access
Verification вручную, отправьте тестовое сообщение и **вернитесь в терминал —
нажмите Enter** как подтверждение авторизации. Для Arena нужен ручной проход
Cloudflare/reCAPTCHA и тестовое сообщение в чате; `login all --headless`
пропускает Arena, потому что для проверки нужен видимый Chrome. Только после этого CLI
забирает креденшелы (токен, cookies, заголовки). Подробно:
[docs/auth.md](docs/auth.md).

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
[docs/verification.md](docs/verification.md).

Удалить сохранённые креденшелы можно командой
`uv run freeproxy-auth clear --provider <glm|qwen|deepseek|arena|yandex|giga|all>` (см.
[docs/auth.md](docs/auth.md#7-отзыв-доступа-и-очистка)). Для `all` команда также
убирает `*.bak-*` профилей/экспортов и `secrets/*.vault` внутри `secrets/`,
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
`secrets/audit.log`: [docs/auth.md](docs/auth.md#8-шифрованный-экспорт-и-импорт-профиля).

### 4. Настройте и запустите прокси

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
один провайдер здоров, а alias'ы с fallback обойдут недоступные. `FP_API_KEYS`
при этом — клиентский ключ для OpenCode/curl, а не токен провайдера.

```bash
uv run python scripts/check_upstreams.py
uv run freeproxy
```

`scripts/run_upstreams.py` оставлен только как совместимый алиас и просто
запускает `freeproxy`.

Для демо-проверки без ключа и без ручного ввода команд есть отдельные
[демо-лаунчеры](#демо-провайдер-без-авторизации); обычный запуск оставляет
демо-провайдера выключенным.

Проверка:

```bash
curl http://127.0.0.1:8080/health
curl -H "Authorization: Bearer <ваш-ключ>" http://127.0.0.1:8080/v1/models
uv run python scripts/smoke.py --api-key <ваш-ключ>
```

Swagger: `http://127.0.0.1:8080/docs`.

Локальный UI: `http://127.0.0.1:8080/ui`. Если задан `FP_ADMIN_API_KEY`,
потребуется вход; без ключа UI доступен только с loopback. Подробности:
[docs/ui.md](docs/ui.md).

### 6. Подключите OpenCode

Скопируйте пример в корень проекта, откуда запускается OpenCode:

```bash
cp examples/opencode.jsonc ./opencode.jsonc
```

Задайте ключ в окружении **до** запуска OpenCode:

```powershell
# PowerShell
$env:FREEPROXY_API_KEY = "<ваш-ключ>"
opencode
```

```bash
# bash
export FREEPROXY_API_KEY="<ваш-ключ>"
opencode
```

Затем `/models` → `FreeProxyAPI` → `auto` или `coding`. Подробная инструкция:
[docs/opencode.md](docs/opencode.md).

Для распределения нагрузки между провайдерами есть готовый пример
`examples/opencode-multi-agent.jsonc`: primary работает на `auto`, а субагенты
`explore`, `review` и `docs` — на `fast`, `reasoning` и `glm-flash`. Как это
сочетается с fallback и лимитами: [docs/agents/opencode.md](docs/agents/opencode.md).

Другие агенты (Codex, Continue, Cline, Roo, Cursor) настраиваются командой
`uv run freeproxy-setup --agent <name>`; матрица поддержки и ограничения —
[docs/agents.md](docs/agents.md). Для Codex CLI `freeproxy-setup` выбирает
wire-протокол по версии: современные версии (0.81+) получают
`wire_api = "responses"` и работают через нативный `POST /v1/responses`; старые
(≤ 0.80.x) — совместимый `wire_api = "chat"`.

Гайды по агентам: [OpenCode](docs/agents/opencode.md),
[Codex](docs/agents/codex.md), [Continue](docs/agents/continue.md),
[Cline](docs/agents/cline.md), [Roo Code](docs/agents/roo.md),
[Cursor](docs/agents/cursor.md), [Claude Code](docs/agents/claude.md).

### Быстрый запуск: `freeproxy-opencode`

При обычном запуске лаунчер делает всё перечисленное выше за один шаг:
проверяет запущенный шлюз (`/health` и `/v1/models` с ключом), создаёт
`opencode.jsonc` из `examples/opencode.jsonc`, если файла ещё нет, экспортирует
первый клиентский ключ из `FP_API_KEYS` в `FREEPROXY_API_KEY` и запускает
`opencode --standalone`. Значение ключа нигде не печатается.

TUI запускается только из интерактивного терминала: stdin и stdout должны быть
TTY. В неинтерактивном окружении (CI, pipe) без `--dry-run` команда завершится
с кодом `1` и подсказкой; `--dry-run` работает и без TTY.

```bash
uv run freeproxy-opencode                  # проверить шлюз и запустить OpenCode
uv run freeproxy-opencode --dry-run        # показать команду, адрес и имя env-переменной
uv run freeproxy-opencode --model freeproxy/giga-ultra
uv run freeproxy-opencode --base-url http://127.0.0.1:8080/v1
uv run freeproxy-opencode --force          # перезаписать opencode.jsonc (с бэкапом)
```

Шлюз лаунчер не запускает: если `/health` недоступен, он подскажет
`uv run freeproxy`. Обычный запуск создаёт отсутствующий `opencode.jsonc`;
существующий файл не перезаписывается без `--force`, а с `--force` рядом
остаётся бэкап `opencode.jsonc.bak-YYYYmmdd-HHMMSS`. `--dry-run` печатает
команду запуска, адрес шлюза и имя env-переменной: он не создаёт, не
перезаписывает и не бэкапит `opencode.jsonc`, поэтому `--dry-run --force`
работает как обычный dry-run (`--force` игнорируется). Аргументы после `--`
передаются OpenCode как есть. Exit code: `0` — запуск или `--dry-run`, `1` —
ошибка конфигурации/шлюза/бинарника или неинтерактивный терминал, `2` — неверные
аргументы. Полная генерация конфига остаётся за
`freeproxy-setup --agent opencode`; этот лаунчер только использует готовый
пример.

## Диагностика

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

Пространства имён:

| Модель | Провайдер |
|---|---|
| `glm/glm-5.3-flash`, `glm/glm-4.7`, ... | GLM |
| `qwen/qwen3.8-max`, `qwen/qwen3.7-plus`, ... | Qwen |
| `deepseek/deepseek-chat`, `deepseek/deepseek-reasoner`, ... | DeepSeek |
| `giga/GigaChat-3-Ultra`, `giga/GigaChat-3-Pro`, ... | GigaChat |
| `yandex/yandexgpt-5.1`, `yandex/aliceai-llm`, ... | YandexGPT (после `freeproxy-auth login yandex` или `YANDEX_*`) |
| `pollinations/openai-fast` | Pollinations Classic (только при `FP_DEMO_PROVIDER=true`) |

YandexGPT выключен по умолчанию и не входит в alias'ы. Основной путь —
`uv run freeproxy-auth login yandex` (или `login all`): ключ и folder ID
попадают в token store, а `auto_enable: true` включает провайдера при старте.
`YANDEX_API_KEY`/`YANDEX_FOLDER_ID` в env — альтернатива с приоритетом над
store. Без этих credentials `yandex/...` отвечает `404 model_not_found`.
`config/providers.local.json` нужен только чтобы переопределить поля/лимиты.
Настройка: [docs/providers/yandexgpt.md](docs/providers/yandexgpt.md).

Alias'ы из `config/providers.json`:

| Alias | Порядок fallback | Когда использовать |
|---|---|---|
| `auto` | GLM Flash → Qwen Max → DeepSeek Chat → Arena | обычный чат по умолчанию |
| `fast` | GLM Flash → Qwen Plus → DeepSeek Chat → Arena | короткие ответы |
| `coding` | Qwen 3.7 Plus → GLM 4.7 → DeepSeek Chat → Arena | код и tool calling |
| `reasoning` | DeepSeek Reasoner → GLM 5.3 → Qwen Max | сложные рассуждения |
| `vision` | Qwen 3.8 Max → GLM-5v | изображения |
| `arena-ai` | Arena → Qwen Max → DeepSeek Chat | экспериментальный Arena; ToS и риск блокировки аккаунта |

Arena по умолчанию выключена: пока она не включена в
`config/providers.local.json`, alias `arena-ai` сразу уходит в Qwen/DeepSeek.
Запросы с непустым `tools` никогда не маршрутизируются в провайдеров с
`supports_tools: false` (Arena), даже если они включены. Пустой `tools: []` и
`tool_choice` без `tools` фильтр не включают. Локальный opt-in
описан в [docs/providers/arena-experimental.md](docs/providers/arena-experimental.md#локальный-opt-in).

Любую модель можно вызвать и напрямую: `"model": "qwen/qwen3.7-max"`.
Для Qwen explicit-имя не подменяется на `DEFAULT_MODEL`: account-only модель
сохраняется на холодном старте, а неизвестная/опечатка получает
`404 model_not_found` после проверки по списку аккаунта.
Заголовок `X-FreeProxy-Provider: qwen` принудительно сужает alias до одного
провайдера.

### Демо-провайдер без авторизации

Для короткой проверки установки есть отдельные демо-лаунчеры. Они включают
Pollinations Classic, разрешают анонимные запросы и слушают только loopback:

- Windows: двойной клик по `Запустить_демо.cmd`;
- Linux/macOS: `./start-demo.sh` (или `sh start-demo.sh`).

Лаунчеры читают `.env` так же, как сам шлюз (`python-dotenv`: допускаются
`export KEY=value`, BOM и отступы табами), всегда из корня чекаута — даже при
запуске из подкаталога; относительные пути из `.env` поэтому считаются от корня,
а не от текущего каталога. Любое значение `FP_DEMO_PROVIDER`,
кроме `1`/`true`/`yes`/`on`/`t`/`y`, — это отказ: лаунчер сообщит об этом и
завершится, ничего не устанавливая. Остальные значения `.env` уважаются, но для
своего процесса лаунчер принудительно ставит loopback, анонимный доступ, квоту
5/сутки, очищает `FP_API_KEYS` и CORS и включает `FP_DEMO_ONLY=1`: доступен
только демо-провайдер, а не реальные GLM/Qwen/DeepSeek/GigaChat. Порт
(`FP_PORT`) и файл реестра (`FP_PROVIDERS_FILE`) лаунчер намеренно не
переопределяет: заданные в `.env` значения дочерний шлюз использует как обычно.
Обычный запуск `uv run freeproxy` оставляет демо-провайдера выключенным; включить
его вручную можно так:

```dotenv
FP_DEMO_PROVIDER=true
```

Модель `pollinations/openai-fast` тогда доступна напрямую; она **не входит** в
alias `auto`. Локальный предохранитель шлюза для демо — 60 запросов/мин и
1000 запросов/день, чтобы не превращать короткую проверку в ожидание локального
`429`. Сам upstream бесплатный и best-effort: практический лимит — примерно один
текстовый запрос в 45 секунд. Upstream-ключи и браузерный вход не нужны.
Промпты уходят третьей стороне и могут логироваться, поэтому используйте модель
только для короткой проверки. **Не отправляйте через демо секреты и персональные
данные.**

Демо-лаунчеры принудительно ставят `FP_ANONYMOUS_DAILY_REQUESTS=5` для своего
процесса: анонимный клиент без ключа получает **5 запросов в сутки** на
демо-модели. Это отдельная настройка, её обычное значение по умолчанию —
`1000`. Клиенты с ключом сохраняют `FP_CLIENT_DAILY_REQUESTS` (по умолчанию
1000), но в демо-процессе `FP_API_KEYS` очищены, поэтому клиент OpenCode идёт
как анонимный. При ручном запуске без лаунчера анонимная квота также остаётся
`1000`, если не задать её явно.
Перед отправкой в Pollinations шлюз автоматически
убирает `tools` и обрезает длинные системные промпты/историю демо-запроса, чтобы
не получать `413` от публичного API с лимитом 16 000 символов. Готовый конфиг OpenCode для демо —
[`examples/opencode.demo.jsonc`](examples/opencode.demo.jsonc). Демо-лаунчеры
устанавливают его в корень как `opencode.jsonc` сами и сохраняют каждый
заменяемый конфиг как `opencode.jsonc.normal-backup-N`; при ручном запуске
сделайте то же вручную.
Откройте папку в OpenCode и просто напишите сообщение — модель
`freeproxy-demo/pollinations-demo` выбрана по умолчанию, а агент настроен на
короткие ответы без инструментов. В репозитории корневой `opencode.jsonc` и
[`examples/opencode.jsonc`](examples/opencode.jsonc) демо-провайдера не содержат:
он остаётся только в демо-конфиге.

В демо-конфиге есть отдельные пункты `demo-glm`, `demo-qwen`, `demo-deepseek` и
`demo-giga`. Это **не настоящие GLM/Qwen/DeepSeek/GigaChat**: все четыре
посылают запрос в один и тот же публичный Pollinations и явно помечены как демо.
Настоящие модели требуют соответственно вход в свои сервисы и токены
(`freeproxy-auth login ...`, `GIGA_AUTH_KEY`); шлюз не может выдать их работы без
авторизации upstream.
Подробности и причины, почему остальные кандидаты не интегрированы:
[docs/providers/demo-research.md](docs/providers/demo-research.md).

Пошаговая инструкция для десктопного OpenCode без входа и ключа:
[docs/opencode-demo-desktop.md](docs/opencode-demo-desktop.md).

### Смотреть модели: `freeproxy-models`

`freeproxy-models` показывает alias'ы, провайдеров, префиксы и списки моделей
без догадок. Локальные данные берутся из `Settings` и
`config/providers.json`; если шлюз запущен, команда дополнительно читает
`GET /v1/models` (первый клиентский ключ, 3 с, без redirects) и показывает,
что реально рекламируется клиентам. Если шлюз недоступен, выводится
примечание и локальный конфиг.

```bash
uv run freeproxy-models              # alias'ы, провайдеры и /v1/models
uv run freeproxy-models --json       # машиночитаемый вывод
uv run freeproxy-models --no-network # только локальный конфиг, без HTTP
uv run freeproxy-models --provider giga
uv run freeproxy-models --aliases    # только alias'ы (человекочитаемый вывод)
```

`--json` отдаёт `aliases`, `providers` (`id`, `prefix`, `enabled`, `models`,
`default_model`), `advertised`, `source` (`gateway`/`local`) и `default_alias`.
Значения ключей не печатаются. Exit code: `0` — успех, `1` — ошибка
настроек/конфига, `2` — неверные аргументы (включая неизвестный
`--provider`).

Список моделей обновляется из upstream'ов в фоне (`/models`), TTL задаётся
`FP_MODEL_DISCOVERY_TTL_SECONDS`. После успешного discovery `/v1/models`
показывает только модели upstream'а; если он недоступен, используются
статически прописанные модели из конфига. Для Qwen список аккаунта появляется
только после первого чата, который запускает браузер: до этого `/v1/models`
отдаёт статический список.

## Лимиты

Слои ограничений:

1. **Клиент**: `FP_CLIENT_RPM` запросов/мин, `FP_CLIENT_MAX_CONCURRENCY`
   одновременных запросов и `FP_CLIENT_DAILY_REQUESTS` в сутки (UTC).
   Идентификатор — хэш API-ключа; в анонимном режиме — IP.
2. **Шлюз**: `FP_GLOBAL_RPM` и `FP_GLOBAL_MAX_CONCURRENCY`.
3. **Провайдер**: `max_rpm`, `max_requests_per_day`, `max_concurrency` в
   `config/providers.json`.
4. **Очередь**: запрос ждёт слот провайдера `queue_timeout_seconds`; не
   дождался — `503` + `Retry-After`.
5. **Circuit breaker**: после серии ошибок/`429` провайдер временно исключается,
   остальные alias-кандидаты продолжают работать.
6. **Размер запроса/ответа**: `FP_MAX_BODY_BYTES`, `FP_MAX_OUTPUT_TOKENS`,
   `FP_DEFAULT_MAX_TOKENS`.

При превышении клиентского лимита возвращается `429`:

```json
{
  "error": {
    "message": "Client rate limit exceeded (30 requests/minute)",
    "type": "rate_limit_error",
    "code": "rate_limit_exceeded",
    "param": null
  }
}
```

Заголовки ответа:

```text
X-RateLimit-Limit: 30
X-RateLimit-Remaining: 27
X-RateLimit-Reset: 1760000000
X-RateLimit-Daily-Limit: 1000
X-RateLimit-Daily-Remaining: 997
X-RateLimit-Global-Limit: 60
X-RateLimit-Global-Remaining: 58
Retry-After: 60          # только при 429/503
```

Значения по умолчанию в `config/providers.json` — консервативная стартовая
точка, а не официальные квоты провайдеров. Подробнее:
[docs/rate-limiting.md](docs/rate-limiting.md).

## API

Основные endpoints:

| Метод | Путь | Авторизация | Назначение |
|---|---|---|---|
| `GET` | `/health` | нет | liveness |
| `GET` | `/readyz` | нет | проверка upstream'ов |
| `GET` | `/ui` | admin key / loopback | локальный веб-интерфейс (вне OpenAPI) |
| `*` | `/ui/api/*` | GET — сессия UI; POST — сессия UI + CSRF | JSON/SSE API интерфейса (вне OpenAPI) |
| `GET` | `/v1/models` | да | список моделей |
| `POST` | `/v1/chat/completions` | да | чат, JSON или SSE |
| `POST` | `/v1/responses` | да | Responses API (Codex), JSON или SSE |
| `GET` | `/admin/status` | admin | состояние провайдеров |
| `GET` | `/admin/stats` | admin | счётчики |
| `GET` | `/admin/limits` | admin | использование лимитов |
| `GET` | `/admin/auth` | admin | статус захваченных токенов/cookies (`glm`, `qwen`, `deepseek`, `arena`, `yandex`) |
| `GET` | `/admin/verifications` | admin | сессии ручной верификации без секретов |
| `GET` | `/admin/verifications/{id}` | admin | детали сессии и инструкция |
| `POST` | `/admin/verifications/{id}/prepare` | admin | подготовить профиль и показать инструкцию |
| `POST` | `/admin/verifications/{id}/complete` | admin | подтвердить ручное завершение |
| `POST` | `/admin/verifications/{id}/cancel` | admin | отменить сессию |
| `POST` | `/admin/auth/export` | admin | повторный экспорт auth-файлов |
| `POST` | `/admin/providers/{id}/reset` | admin | сброс breaker/лимитов |

Пример:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <ваш-ключ>" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "auto",
    "messages": [{"role": "user", "content": "Привет! Кто ты?"}],
    "max_tokens": 256
  }'
```

Streaming:

```bash
curl -N http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <ваш-ключ>" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "coding",
    "messages": [{"role": "user", "content": "Напиши Hello World на Python"}],
    "stream": true
  }'
```

OpenAI Python SDK:

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8080/v1",
    api_key="<ваш-ключ>",
)

response = client.chat.completions.create(
    model="auto",
    messages=[{"role": "user", "content": "Привет!"}],
)
print(response.choices[0].message.content)
```

Полное описание полей, ошибок и заголовков: [docs/api.md](docs/api.md).

## Конфигурация

### Переменные окружения

Все настройки шлюза имеют префикс `FP_`, кроме `GIGA_*` и провайдерских
`YANDEX_*`, и читаются из `.env`:

| Переменная | По умолчанию | Описание |
|---|---|---|
| `FP_HOST` | `127.0.0.1` | адрес прослушивания |
| `FP_PORT` | `8080` | порт |
| `FP_SERVER_LIMIT_CONCURRENCY` | `128` | лимит соединений uvicorn |
| `FP_API_KEYS` | пусто | клиентские ключи через запятую, минимум 16 символов |
| `FP_ALLOW_ANONYMOUS` | `false` | разрешить без ключа при пустом `FP_API_KEYS`; только для loopback-хоста |
| `FP_ADMIN_API_KEY` | пусто | ключ для `/admin/*`; без него админка только с loopback |
| `FP_TRUST_PROXY_HEADERS` | `false` | доверять `X-Forwarded-Proto`/`X-Forwarded-For`/`X-Real-IP` от reverse proxy; включать только для доверенного прокси, очищающего клиентские заголовки |
| `FP_RATE_LIMIT_PROFILE` | `balanced` | `safe` / `balanced` / `max`; см. [docs/rate-limiting.md](docs/rate-limiting.md) |
| `FP_CLIENT_RPM` | `30` | запросов/мин на клиента |
| `FP_CLIENT_MAX_CONCURRENCY` | `2` | одновременных запросов на клиента |
| `FP_CLIENT_DAILY_REQUESTS` | `1000` | запросов/сутки на клиента с ключом |
| `FP_ANONYMOUS_DAILY_REQUESTS` | `1000` | запросов/сутки на анонимного клиента (демо-лаунчеры ставят `5`) |
| `FP_GLOBAL_RPM` | `60` | запросов/мин на весь шлюз |
| `FP_GLOBAL_MAX_CONCURRENCY` | `8` | одновременных запросов |
| `FP_GLOBAL_QUEUE_TIMEOUT_SECONDS` | `10` | сколько ждать общий слот |
| `FP_REQUEST_CONNECT_TIMEOUT_SECONDS` | `10` | connect-таймаут сетевых клиентов провайдеров (read — `timeout_seconds`; у in-process ASGI-транспорта фазы connect нет) |
| `FP_MODEL_DISCOVERY_TTL_SECONDS` | `300` | период обновления `/models` |
| `FP_MAX_BODY_BYTES` | `8000000` | максимум тела запроса `/v1` |
| `FP_CONTROL_MAX_BODY_BYTES` | `524288` | максимум JSON-тела `/ui/api` и `/admin` (не больше `FP_MAX_BODY_BYTES`) |
| `FP_BODY_READ_TIMEOUT_SECONDS` | `30` | таймаут чтения тела |
| `FP_MAX_UPSTREAM_BYTES` | `16000000` | максимум ответа upstream |
| `FP_MAX_OUTPUT_TOKENS` | `8192` | максимум `max_tokens` |
| `FP_DEFAULT_MAX_TOKENS` | `4096` | подставляется, если клиент не указал |
| `FP_STRICT_MODELS` | `false` | запрещать неизвестные bare-модели |
| `FP_PROVIDERS_FILE` | `config/providers.json` | реестр провайдеров |
| `FP_DEMO_PROVIDER` | `false` | включает демо-провайдера Pollinations (без ключа; локальный лимит 60/мин, 1000/день) |
| `FP_DEMO_ONLY` | `false` | отключает всех не-демо провайдеров; требует включённого демо-провайдера (демо-лаунчеры ставят `1`) |
| `FP_AUTH_STORE_PATH` | `secrets/tokens.json` | хранилище захваченных токенов (`FP_AUTH_STORE` — устаревший псевдоним, `FP_AUTH_STORE_PATH` важнее) |
| `FP_AUTH_BROWSER_DIR` | `secrets/browser` | профили Playwright |
| `FP_AUTH_BROWSER_CHANNEL` | `chrome` | `chrome` или `chromium` |
| `FP_AUTH_CHROME_PATH` | пусто | путь к Chrome/Edge для auth |
| `FP_AUTH_TIMEOUT_SECONDS` | `600` | таймаут входа |
| `FP_AUTH_PASSPHRASE` | пусто | парольная фраза для `freeproxy-auth profile export/import` (окружение или `.env`); если не задана, CLI спросит скрыто. `clear --provider all` удаляет её из `.env`; лучше не держать фразу рядом с архивом |
| `FP_VERIFICATION_MODE` | `hybrid` | `hybrid`, `async` или `off` для human-in-the-loop |
| `FP_VERIFICATION_HOLD_SECONDS` | `90` | сколько держать запрос в `hybrid` (меньше TTL) |
| `FP_VERIFICATION_MAX_PARKED_PER_CLIENT` | `2` | сколько удерживаемых запросов один ключ может держать одновременно |
| `FP_VERIFICATION_TTL_SECONDS` | `600` | срок жизни сессии верификации |
| `FP_VERIFICATION_MAX_ATTEMPTS` | `3` | максимум раундов проверки до `failed` |
| `FP_VERIFICATION_RETRY_AFTER_SECONDS` | `5` | `Retry-After` для `503 verification_required` |
| `FP_VERIFICATION_FALLBACK_ON_TIMEOUT` | `false` | продолжить alias fallback после hold-timeout |
| `FP_QWEN_HEADLESS` | `true` | запускать внутренний браузер Qwen без окна |
| `FP_ARENA_HEADLESS` | `true` | запускать экспериментальный браузер Arena без окна; в `.env.example` стоит `false` — видимый Chrome для Cloudflare/reCAPTCHA (headless можно вернуть вручную) |
| `FP_GLM_TOKENS_DB` | пусто | путь к `tokens.sqlite`; используется только при включённом legacy solver, значение из `.env` важнее путей по умолчанию (`../GLM-Free-API/tokens.sqlite`, `secrets/glm-tokens.sqlite`) |
| `FP_GLM_CAPTCHA_SOLVER` | `false` | legacy-исключение: включает автоматический GLM captcha solver (неподдерживаемо). При настроенном GLM-токене и `FP_VERIFICATION_MODE != off` без него GLM возвращает `503`: native `captcha_failed`, через gateway `captcha_required`; без токена native отдаёт `provider_not_configured`, а non-parkable сигнал с следующим target может уйти в fallback |
| `FP_ALIYUN_CAPTCHA_ACCESS_KEY` | пусто | Aliyun AccessKey ID для legacy GLM captcha solver |
| `FP_ALIYUN_CAPTCHA_SECRET_KEY` | пусто | Aliyun AccessKey Secret для legacy GLM captcha solver |
| `GIGA_AUTH_KEY` | пусто | authorization key GigaChat; псевдоним `FP_GIGA_AUTH_KEY` тоже принимается |
| `GIGA_CLIENT_ID` | пусто | client id для Basic-авторизации (альтернатива ключу) |
| `GIGA_CLIENT_SECRET` | пусто | client secret (пара к `GIGA_CLIENT_ID`) |
| `GIGA_SCOPE` | `GIGACHAT_API_PERS` | OAuth scope (`..._PERS`, `..._B2B`, `..._CORP`) |
| `GIGA_MODEL` | `GigaChat-3-Ultra` | модель по умолчанию (применяется, только если есть в `models` провайдера) |
| `GIGA_BASE_URL` | `https://api.giga.chat/v1` | OpenAI-compatible base URL |
| `GIGA_TOKEN_URL` | `https://ngw.devices.sberbank.ru:9443/api/v2/oauth` | OAuth endpoint |
| `GIGA_CA_BUNDLE` | пусто | объединённый PEM с российскими Root+Sub CA |
| `GIGA_VERIFY_SSL` | `true` | `false` отключает проверку TLS (небезопасно) |
| `GIGA_TIMEOUT_SECONDS` | `120` | таймаут HTTP-клиента GigaChat |
| `YANDEX_API_KEY` | пусто | API-ключ Yandex AI Studio (`Authorization: Api-Key`); альтернатива `freeproxy-auth login yandex`, env важнее token store |
| `YANDEX_FOLDER_ID` | пусто | folder ID для model URI `gpt://<folder>/<model>` и project-заголовков; альтернатива token store |
| `YANDEX_BASE_URL` | `https://llm.api.cloud.yandex.net/v1` | base URL Yandex AI Studio; в консоли может быть `ai.api.cloud.yandex.net` |
| `FP_DEEPSEEK_REPO` | `../FreeDeepseekAPI` | только для `freeproxy-auth export` |
| `FP_QWEN_REPO` | `../FreeQwenApi` | только для `freeproxy-auth export` |
| `FP_GLM_REPO` | `../GLM-Free-API` | только для `freeproxy-auth export` |
| `FP_LOG_LEVEL` | `INFO` | уровень логов |
| `FP_LOG_FORMAT` | `json` | `json` или `text` |
| `FP_CORS_ORIGINS` | пусто | origins через запятую |

Для всех переменных `GIGA_*` выше принимаются псевдонимы `FP_GIGA_*` во всех
командах, включая `freeproxy-up`, `freeproxy-status` и doctor.

Порядок важнее всего перечисленного:

1. переменная процесса важнее значения из `.env`;
2. внутри одного источника каноническое `GIGA_*` важнее псевдонима `FP_GIGA_*`;
3. пустое значение в `.env` означает «не задано»: поиск продолжается к
   псевдониму, затем к следующему источнику;
4. пустое значение в окружении процесса это явное пустое значение, и оно
   важнее `.env`. Пустые `GIGA_AUTH_KEY`, `GIGA_CLIENT_ID` или
   `GIGA_CLIENT_SECRET` выключают GigaChat, например в systemd или Docker, без
   редактирования `.env`; пустой `GIGA_CA_BUNDLE` означает «без своего
   CA-бандла»; пустые `GIGA_VERIFY_SSL`, `GIGA_TIMEOUT_SECONDS` или `GIGA_MODEL`
   это ошибка конфигурации, в которой названо имя переменной.

Пустая строка `GIGA_TIMEOUT_SECONDS=` в `.env` теперь даёт значение по
умолчанию `120`, а не ошибку валидации. Ошибкой остаются только нечисловые
значения и значения вне диапазона.

Пошаговое подключение GigaChat (Sber ID, scope, CA Минцифры, `.env`, проверка):
[docs/gigachat.md](docs/gigachat.md).

Веб-провайдеры (GLM, Qwen, DeepSeek) работают в процессе и не требуют внешних
upstream-ключей. GigaChat — официальный API, поэтому ему нужны креденшелы
`GIGA_*` из окружения (см. выше). YandexGPT — официальный API Yandex AI Studio:
включённому провайдеру нужны `YANDEX_API_KEY` и `YANDEX_FOLDER_ID`.

### `config/providers.json`

Для каждого провайдера задаются:

```json
{
  "id": "glm",
  "base_url": "http://glm.native",
  "api_key": "",
  "auth_mode": "none",
  "auth_required": false,
  "native": "glm",
  "prefix": "glm",
  "models": ["glm-5.3-flash"],
  "default_model": "glm-5.3-flash",
  "models_path": "/v1/models",
  "chat_path": "/v1/chat/completions",
  "max_rpm": 6,
  "max_requests_per_day": 300,
  "max_concurrency": 1,
  "timeout_seconds": 600,
  "verification": true
}
```

`auth_mode`: `bearer`, `x-api-key`, `api-key` (Yandex: `Authorization: Api-Key`)
или `none`. `auth_required` (по умолчанию `true`) не даёт запуститься с пустым
ключом; для нативных провайдеров
используется `false` и `auth_mode: none`. Поле `"native": "glm" | "qwen" |
"deepseek" | "giga"` включает встроенный провайдер; его `base_url` — только
синтетический хост для внутреннего `StreamingASGITransport`, который отдаёт SSE
по мере генерации. `timeout_seconds` задаёт read-таймаут запроса;
`FP_REQUEST_CONNECT_TIMEOUT_SECONDS` относится к сетевым клиентам, а у
in-process ASGI-транспорта фазы connect нет. `health_url` для нативных
провайдеров не нужен: health проверяет token store (для `giga` — наличие
`GIGA_*` креденшелов). Алиасы находятся в конце файла в `aliases`.

Ключи в JSON можно не хранить: используйте `${ENV_VAR}` или
`${ENV_VAR:-default}`. При отсутствии переменной без default старт завершится
понятной ошибкой.

## Docker

```bash
cp .env.example .env
# отредактируйте .env
uv run freeproxy-auth login all   # токены/cookies; Yandex — API key + folder ID
docker compose up --build -d
docker compose logs -f gateway
```

Compose монтирует `./secrets` в контейнер: веб-провайдеры читают токены оттуда,
а GLM удаляет израсходованные device-токены из `tokens.sqlite`. GigaChat
работает без `secrets/`: его `GIGA_*` креденшелы и CA bundle передаются через
окружение/volume. Образ собирается с Chromium для нативного Qwen. Если
используете внешний `tokens.sqlite` для GLM, положите его в `secrets/` и задайте
`FP_GLM_TOKENS_DB`. Прокси слушает только `127.0.0.1:8080`; не меняйте это без
reverse proxy и TLS/аутентификации.

Arena в `config/providers.docker.json` выключена (`"enabled": false`). Не
включайте её в Docker по умолчанию: в контейнере нет видимого Chrome, а
Cloudflare/reCAPTCHA требует ручного прохождения, поэтому headless-запросы
скорее всего получат challenge. Docker-путь не рекомендуется для Arena;
локальный opt-in с видимым браузером описан в
[docs/providers/arena-experimental.md](docs/providers/arena-experimental.md#локальный-opt-in).

## Разработка

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
uv run pytest --cov=freeproxy --cov-report=term-missing
```

Структура:

```text
src/freeproxy/
├── main.py              # create_app, lifespan, exception handlers
├── config.py            # pydantic-settings + providers.json
├── rate_limit.py        # sliding window, daily quota, client limiter
├── middleware.py        # request id, security headers, access log
├── metrics.py
├── providers/           # HTTP-адаптер и runtime провайдера
├── native/              # GLM/Qwen/DeepSeek/GigaChat in-process providers
├── verification/        # HITL captcha/WAF/auth broker, CLI and profile handoff
├── services/            # routing + proxy/streaming + shared admin operations
├── auth/                # Playwright capture, token store, encrypted profile export/import
├── ui/                  # /ui router, session/CSRF/CSP, payloads, SSE test chat
├── templates/ui/        # Jinja2 pages (русский интерфейс)
├── static/ui/           # локальные app.css/app.js без CDN
└── api/                 # chat, models, health, admin
tests/                   # pytest + mock upstream transport
scripts/                 # smoke, check_upstreams, run_upstreams
config/                  # реестр провайдеров
examples/opencode.jsonc  # готовый provider для OpenCode V2
examples/opencode.demo.jsonc  # демо-конфиг без ключа (Pollinations)
examples/opencode-multi-agent.jsonc  # primary + субагенты на разных моделях
```

## Участие в разработке

Как настроить окружение, прогнать проверки и оформить PR, описано в
[CONTRIBUTING.md](CONTRIBUTING.md). Об уязвимостях сообщайте приватно по
[SECURITY.md](SECURITY.md), а не через публичные issues.

## Оригинальные проекты

FreeProxyAPI вырос из трёх прокси-серверов для веб-чатов. Их протоколы
портированы в `src/freeproxy/native/`, но сами проекты остаются полезным
референсом и обновляются при изменениях веб-API:

| Провайдер | Оригинальный прокси | Лицензия |
|---|---|---|
| DeepSeek Web | [ForgetMeAI/FreeDeepseekAPI](https://github.com/ForgetMeAI/FreeDeepseekAPI) | MIT |
| Qwen Chat | [y13sint/FreeQwenApi](https://github.com/y13sint/FreeQwenApi) | не указана |
| GLM / Z.AI | [izaart95-jpg/GLM-Free-API](https://github.com/izaart95-jpg/GLM-Free-API) | MIT |

Запускать их вместе с FreeProxyAPI больше не нужно: все три провайдера
работают внутри одного процесса. Код GLM captcha портирован из
[GLM-Free-API](https://github.com/izaart95-jpg/GLM-Free-API) с сохранением
MIT-атрибуции в
[`src/freeproxy/native/glm_captcha/LICENSE.glm-free-api`](src/freeproxy/native/glm_captcha/LICENSE.glm-free-api).
Пакет оставлен для совместимости, но legacy solver по умолчанию выключен
(`FP_GLM_CAPTCHA_SOLVER=false`).

## GitHub Wiki

Документация из `docs/` автоматически публикуется в
[GitHub Wiki](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/wiki)
workflow-ом [`.github/workflows/wiki.yml`](.github/workflows/wiki.yml) при
пуше в `master` (и вручную через `workflow_dispatch`).

- Источник истины — `docs/*.md`; страницы вики генерируются, не редактируйте
  их вручную.
- `Home.md` и `_Sidebar.md` собираются автоматически.
- Ссылки между документами превращаются в ссылки вики, ссылки на файлы
  репозитория — в абсолютные GitHub URL.
- Удалённые из `docs/` страницы удаляются из вики; страницы, созданные
  вручную, не трогаются.
- Нужно один раз включить **Settings → Actions → General → Workflow
  permissions → Read and write permissions**, иначе `GITHUB_TOKEN` не сможет
  запушить вики. Первую страницу вики GitHub создаёт только через веб-интерфейс
  (она уже создана).

Локальная проверка:

```bash
git clone https://github.com/WorldOfPets/freeProxyOpenAiCompatibility.wiki.git /tmp/wiki
python scripts/sync_wiki.py --source docs --dest /tmp/wiki \
  --repo-url https://github.com/WorldOfPets/freeProxyOpenAiCompatibility
```

## ECC (skills / agents / plugins)

Проект использует подход и материалы
[affaan-m/ECC](https://github.com/affaan-m/ecc) (MIT):

- В `.opencode/skills/` лежат адаптированные ECC-навыки:
  `fastapi-patterns`, `python-patterns`, `api-design`, `security-review`,
  `error-handling`, `verification-loop`.
- В `.opencode/agents/` лежат read-only субагенты ECC:
  `fastapi-reviewer`, `python-reviewer`, `security-reviewer`. Их frontmatter
  переведён на формат OpenCode V2, модель наследуется от родителя, edit/shell
  ограничены.
- `AGENTS.md` содержит проектные правила для агентов.
- Полный ECC OpenCode plugin не вендорится: он тянет Node/TypeScript runtime и
  hooks, которые не нужны Python-сервису. Если нужен полный ECC, установите его
  по инструкции upstream-репозитория и не дублируйте skills.

Атрибуция и лицензия: [.opencode/README.md](.opencode/README.md),
`.opencode/ECC-LICENSE`.

## Ограничения и безопасность

- Это неофициальный инструмент. Использование веб-чатов через прокси может
  нарушать ToS провайдеров; аккаунты могут получить ограничения. Решение для
  локальных экспериментов, а не для production.
- Upstream'ы должны быть авторизованы вручную; шлюз не открывает браузер и по
  умолчанию не обходит captcha. Единственное исключение — legacy GLM solver,
  включаемый явно через `FP_GLM_CAPTCHA_SOLVER=1` (неподдерживаемо). Для
  просроченной сессии/captcha используйте `freeproxy-verify`: он открывает
  профиль только после вашего подтверждения.
- GLM, Qwen, DeepSeek, GigaChat и YandexGPT могут менять внутренние API,
  лимиты и названия моделей. При поломке сначала проверяйте upstream, затем
  `scripts/check_upstreams.py`.
- GigaChat — официальный платный API: нужны `GIGA_*` креденшелы и российский
  CA bundle; квоты и биллинг определяет аккаунт GigaChat.
- YandexGPT — официальный платный API: включённый провайдер требует
  `YANDEX_API_KEY` и `YANDEX_FOLDER_ID`; квоты и биллинг определяет аккаунт
  Yandex Cloud.
- Не публикуйте upstream-порты в интернет. Держите их на loopback.
- Всегда задавайте `FP_API_KEYS`, если шлюз доступен не только с localhost.
  `FP_ALLOW_ANONYMOUS` действует только при пустом списке ключей.
- За reverse proxy задавайте `FP_ADMIN_API_KEY`: без него админка разрешена
  только для прямого loopback-запроса с loopback `Host`; запросы с
  `X-Forwarded-For` блокируются, а POST дополнительно требует
  `X-FreeProxy-Admin: true` (защита от CSRF).
- Для TLS-прокси перед `/ui` задайте `FP_ADMIN_API_KEY` и, если прокси не на
  loopback-peer, `FP_TRUST_PROXY_HEADERS=true`. Включайте флаг только если
  прокси сам удаляет клиентские `X-Forwarded-Proto`/`X-Forwarded-For`/
  `X-Real-IP`; иначе scheme/Origin и throttle можно подделать.
- Не логируйте `.env`, `secrets/tokens.json`, `deepseek-auth.json`, `session/`,
  `tokens.sqlite` и browser-профили. `secrets/` исключён через `.gitignore`.
- `X-Forwarded-For` не используется для идентификации API-клиента: `freeproxy` и
  Docker-образ запускают uvicorn с `--no-proxy-headers`. За reverse proxy
  анонимный режим будет считать всех одним клиентом. Используйте API-ключи.
  Если запускаете uvicorn вручную и доверяете прокси, включайте proxy headers
  явно и ограничивайте `--forwarded-allow-ips`. Для UI/admin throttle и
  `X-Forwarded-Proto` есть отдельный opt-in `FP_TRUST_PROXY_HEADERS` (только с
  admin key и только для доверенного прокси).

## Документация

- [docs/auth.md](docs/auth.md) — вход в браузере, захват токенов/cookies и экспорт.
- [docs/verification.md](docs/verification.md) — human-in-the-loop captcha/WAF/auth.
- [docs/opencode.md](docs/opencode.md) — подключение к OpenCode V2.
- [docs/agents.md](docs/agents.md) — `freeproxy-setup` для Codex, Continue и других агентов.
- [docs/providers.md](docs/providers.md) — запуск и настройка провайдеров.
- [docs/providers/arena-research.md](docs/providers/arena-research.md) — исследование и оценка риска Arena.ai: upstream `not planned`, в этом форке — experimental opt-in.
- [docs/providers/arena-experimental.md](docs/providers/arena-experimental.md) — экспериментальный браузерный провайдер Arena в этом форке.
- [docs/gigachat.md](docs/gigachat.md) — подключение GigaChat: доступ, CA, `.env`, проверка.
- [docs/providers/yandexgpt.md](docs/providers/yandexgpt.md) — YandexGPT: ключ/folder ID, model URI, `max_completion_tokens`, tools, лимиты.
- [docs/rate-limiting.md](docs/rate-limiting.md) — лимиты, заголовки, тюнинг.
- [docs/api.md](docs/api.md) — endpoints, ошибки, примеры.
- [docs/ui.md](docs/ui.md) — локальный `/ui`: доступ, сессии/CSRF/CSP, API, SSE, логи.
- [docs/architecture.md](docs/architecture.md) — устройство и поток запроса.
- [docs/egress-proxy.md](docs/egress-proxy.md) — opt-in egress-прокси пул: HTTP/browser флаги, режимы, матрица провайдеров, безопасность и диагностика.
- [docs/troubleshooting.md](docs/troubleshooting.md) — диагностика.

## Лицензия

MIT. Сторонние проекты и ECC-материалы сохраняют свои лицензии; см. ссылки
выше и `.opencode/ECC-LICENSE`.
