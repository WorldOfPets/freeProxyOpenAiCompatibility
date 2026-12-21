<h2 align="center">
  <a href="https://github.com/WorldOfPets/freeProxyOpenAiCompatibility"><img height="100" alt="FreeProxyAPI" src="docs/images/logo.svg" /></a>
  <br>
  Локальный OpenAI-совместимый шлюз к веб-чатам и официальным API
</h2>

<p align="center">
  <a href="https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/actions/workflows/ci.yml/badge.svg"></a>
  <a href="pyproject.toml"><img alt="Python 3.12+" src="https://img.shields.io/badge/python-3.12%2B-3776AB"></a>
  <a href="docs/api.md"><img alt="OpenAI-compatible" src="https://img.shields.io/badge/OpenAI-compatible-10a37f"></a>
  <a href="LICENSE"><img alt="License MIT" src="https://img.shields.io/badge/license-MIT-green"></a>
</p>

<p align="center">
  <a href="#быстрый-старт">Быстрый старт</a> · <a href="#установка">Установка</a> ·
  <a href="docs/providers.md">Провайдеры</a> · <a href="docs/api.md">API</a> ·
  <a href="#документация">Документация</a> · <a href="#ограничения-и-безопасность">Безопасность</a>
</p>

**FreeProxyAPI**: локальный OpenAI-совместимый шлюз к веб-чатам GLM, Qwen, DeepSeek и официальным API GigaChat/YandexGPT (и Arena), без bridge-портов, Node.js/Go. Qwen нужен Chrome/Chromium; GLM fail-closed (captcha не обходится). Термины — [глоссарий](docs/installation.md#глоссарий).

<p align="center">
  <a href="docs/ui.md"><img width="740" alt="Чат FreeProxyAPI: тестовый запрос через шлюз" src="docs/images/getting-started/test-chat.png"></a>
</p>

## Быстрый старт

Linux, DeepSeek (нужны Chrome/Chromium и аккаунт DeepSeek; Windows и подробности — [docs/getting-started.md](docs/getting-started.md)):

Установить `uv`:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Добавить `uv` в PATH:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

Установить OpenCode:

```bash
curl -fsSL https://opencode.ai/v2/install | bash
```

Добавить OpenCode в PATH:

```bash
export PATH="$HOME/.opencode/bin:$PATH"
```

Скачать проект:

```bash
curl -fL https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/archive/refs/heads/master.tar.gz | tar xz
```

Перейти в папку проекта:

```bash
cd freeProxyOpenAiCompatibility-master
```

Установить зависимости:

```bash
uv sync
```

Установить Chromium (если нет Google Chrome):

```bash
uv run playwright install chromium
```

Войти в DeepSeek (откроется Chrome: войдите, отправьте тестовое сообщение и нажмите Enter в терминале):

```bash
uv run freeproxy-auth login deepseek
```

Создать `.env`, запустить шлюз и открыть UI в браузере:

```bash
uv run freeproxy-up
```

На свежем `.env` (и при пустом `FP_ADMIN_API_KEY`) `freeproxy-up` на безопасном loopback по умолчанию готовит keyless UI: очищает
сгенерированный/пустой admin key (с бэкапом для существующего файла), пишет `FP_LOCAL_UI=1` и автоматически открывает
`http://127.0.0.1:8080/ui`; если браузер не открылся — откройте URL вручную. Существующий реальный `FP_ADMIN_API_KEY` в `.env`
**сохраняется** (без бэкапа, keyless не включается); для перехода на keyless запустите `uv run freeproxy-up --keyless-ui` — он очистит ключ
с бэкапом и запишет `FP_LOCAL_UI=1`. На небезопасном хосте/при `FP_TRUST_PROXY_HEADERS=true` keyless по умолчанию не включается
(WARNING, настройки сохраняются), а `--keyless-ui` там требует `--force`. `--keyless-ui` отказывает при непустом `FP_ADMIN_API_KEY` в
окружении процесса или явном ложном `FP_LOCAL_UI`. Для admin-key UI оставьте/задайте `FP_ADMIN_API_KEY` и `FP_LOCAL_UI=false` и запускайте
`uv run freeproxy` напрямую.

Проверить шлюз и чат:

```bash
uv run freeproxy-check --model deepseek/deepseek-chat
```

Запустить OpenCode:

```bash
uv run freeproxy-opencode --model freeproxy/deepseek-chat
```

Windows — [docs/getting-started.md](docs/getting-started.md); ручная установка — [docs/installation.md](docs/installation.md).

Если на Linux Playwright не запускается из-за системных библиотек:

```bash
uv run playwright install-deps chromium
```

## Установка

Python 3.12+, [uv](https://docs.astral.sh/uv/), Chrome/Chromium для входа в веб-чаты и Qwen. Portable/Docker — [docs/portable.md](docs/portable.md), [docker-compose.yml](docker-compose.yml); справка — [docs/installation.md](docs/installation.md).

## Возможности

- OpenAI-совместимые `/v1/chat/completions` и `/v1/responses` (JSON/SSE, `tools`, `reasoning_content`, `usage`);
  провайдеры `glm/`, `qwen/`, `deepseek/`, `giga/`, `yandex/`, `arena/`, алиасы
  `auto`/`fast`/`coding`/`reasoning`/`vision`/`arena-ai` с fallback ([docs/providers.md](docs/providers.md)); ключи
  `Bearer`/`X-API-Key`, лимиты RPM/сутки/concurrency, очередь, circuit breaker, `Retry-After`
  ([docs/rate-limiting.md](docs/rate-limiting.md)); авторизация/HITL ([docs/auth.md](docs/auth.md),
  [docs/verification.md](docs/verification.md)); `/ui` ([docs/ui.md](docs/ui.md): первая кнопка «Чат» с безопасным markdown `**жирный**`/`*курсив*`), egress-прокси
  ([docs/egress-proxy.md](docs/egress-proxy.md)), конфиги OpenCode включая `examples/opencode-multi-agent.jsonc`
  ([docs/opencode.md](docs/opencode.md)), `freeproxy-setup` для других агентов.

## Использование

`curl` через `auto` (base URL `http://127.0.0.1:8080/v1`, ключ из `FP_API_KEYS`):

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <ваш-ключ>" \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"Привет!"}]}'
```

OpenCode: `uv run freeproxy-opencode` (ставит `opencode.jsonc` и плагин `.opencode/plugins/freeproxy-sticky/index.ts`: primary-сессия — один sticky-чат, auxiliary — stateless) или вручную — `cp examples/opencode.jsonc .`, `export FREEPROXY_API_KEY="<ваш-ключ>"`,
`opencode`; далее `/models` → `FreeProxyAPI` → `auto`/`coding`. Мульти-агент — `examples/opencode-multi-agent.jsonc`. Другие
агенты: `uv run freeproxy-setup --agent <name>` ([docs/agents.md](docs/agents.md),
[docs/agents/opencode.md](docs/agents/opencode.md)).

## Модели и алиасы

Пространства имён `glm/`, `qwen/`, `deepseek/`, `giga/`, `yandex/`, `arena/`; напрямую: `"model": "qwen/qwen3.7-max"`.

| Алиас | Fallback |
|---|---|
| `auto` | DeepSeek Chat → Qwen Max → GLM 5.3 Flash → Arena |
| `fast` | DeepSeek Chat → Qwen Plus → GLM 5.3 Flash → Arena |
| `coding` | DeepSeek Chat → Qwen 3.7 Plus → GLM 4.7 → Arena |
| `reasoning` | DeepSeek Reasoner → Qwen Max → GLM 5.3 |
| `vision` | Qwen 3.8 Max → GLM-5v |
| `arena-ai` | Arena → Qwen Max → DeepSeek Chat |

YandexGPT выключен по умолчанию (`uv run freeproxy-auth login yandex` или `YANDEX_*` + `auto_enable`):
[docs/providers/yandexgpt.md](docs/providers/yandexgpt.md). Arena — opt-in с риском для аккаунта (
[docs/providers/arena-experimental.md](docs/providers/arena-experimental.md)); Sticky chat (у DeepSeek включён в поставляемом конфиге; `chat_reuse`, `X-FreeProxy-Stateless`) —
[docs/providers/sticky-chat.md](docs/providers/sticky-chat.md).

## Диагностика

```bash
uv run freeproxy-init --check
uv run freeproxy-doctor
uv run freeproxy-status
uv run freeproxy-check
uv run python scripts/smoke.py --api-key <ваш-ключ>
```

Swagger — `http://127.0.0.1:8080/docs`, UI — `http://127.0.0.1:8080/ui` (свежий loopback-запуск `uv run freeproxy-up` поднимает
keyless UI и открывает браузер; существующий реальный `FP_ADMIN_API_KEY` сохраняется, для keyless — `--keyless-ui`;
[docs/ui.md](docs/ui.md)). `freeproxy-doctor` проверяет браузер реальным коротким запуском с allowlist env. `uv run freeproxy-ca install|check|remove` — CA GigaChat; `freeproxy-down`/`freeproxy-logs` — стоп/логи.
Подробно — [docs/troubleshooting.md](docs/troubleshooting.md).

## Ограничения и безопасность

- Неофициальный инструмент: веб-чаты через прокси могут нарушать ToS; только локально, не production. Вход ручной, captcha не обходится, GLM fail-closed.
- Порты не публикуйте в интернет, шлюз — на loopback. Вне localhost — `FP_API_KEYS` (`FP_ALLOW_ANONYMOUS` только при
  пустом списке). `freeproxy-up` готовит keyless loopback UI по умолчанию только для свежего `.env`/пустого `FP_ADMIN_API_KEY` на
  безопасном loopback; существующий реальный `FP_ADMIN_API_KEY` сохраняется, для его очистки нужен `--keyless-ui`; на
  общем/проксируемом хосте оставьте `FP_ADMIN_API_KEY`, `FP_LOCAL_UI=false` и запускайте `uv run freeproxy` напрямую.
  `FP_TRUST_PROXY_HEADERS` — только для доверенного прокси из `FP_TRUSTED_PROXIES`.
- Не логируйте/не коммитьте `.env`, `secrets/`, browser-профили, токены. GigaChat/YandexGPT — официальные платные API (`GIGA_*`, `YANDEX_*`). Правила — [SECURITY.md](SECURITY.md).
- Ключи не передаются по plaintext HTTP на не-loopback хост без `--allow-insecure-http`
  (`freeproxy-status`/`-check`/`-verify`/`-setup`/`-init`/`-models`/`-doctor`/`-up`/`-opencode` и `scripts/smoke.py`; loopback `http://` —
  предупреждение в stderr, кроме `doctor`; отказ — до запросов/записи, `opencode` выходит с кодом `1`, `smoke.py` печатает `FAIL` и код `1`;
  `opencode` также проверяет `baseURL` провайдера с ключом в локальных и глобальных/системных конфигах OpenCode
  (`opencode.jsonc`/`.opencode/opencode.json(c)`/`opencode.json`, `$XDG_CONFIG_HOME`/`~/.config`) и отказывает на битом JSONC,
  предупреждения — до probe/записи).
  Включённому провайдеру с `auth_mode != none` и `api_key` при `http://` нужен `"allow_insecure_http": true`; значения ключей не
  печатаются ([troubleshooting.md](docs/troubleshooting.md#http-и-ключи-в-диагностике)).

## Документация

- **Авторизация:** `freeproxy-auth login deepseek|qwen|glm` (`login all` — DeepSeek, Qwen, GLM; Arena и Yandex — только явно; `--browser playwright`/`FP_AUTH_BROWSER_CHANNEL=playwright` запускает bundled Chromium без системного Chrome и может не пройти captcha/WAF).
- **Старт:** [С нуля](docs/getting-started.md) · [Установка](docs/installation.md) · [Конфигурация](docs/configuration.md) · [Portable](docs/portable.md)
- **Провайдеры:** [Обзор](docs/providers.md) · [GigaChat](docs/gigachat.md) · [YandexGPT](docs/providers/yandexgpt.md) · [Arena](docs/providers/arena-experimental.md) · [Sticky chat](docs/providers/sticky-chat.md)
- **API и клиенты:** [API](docs/api.md) · [OpenCode](docs/opencode.md) · [Агенты](docs/agents.md) · [UI](docs/ui.md)
- **Эксплуатация:** [Диагностика](docs/troubleshooting.md) · [Лимиты](docs/rate-limiting.md) · [Egress-прокси](docs/egress-proxy.md) · [Архитектура](docs/architecture.md) · [Глоссарий](docs/installation.md#глоссарий)
- **Разработка:** [Contributing](CONTRIBUTING.md) · [Releases](CONTRIBUTING.md#releases) · [CHANGELOG](CHANGELOG.md) · [Security](SECURITY.md)

## Разработка

`uv sync`; `uv run ruff check .`; `uv run pytest -q`. [CONTRIBUTING.md](CONTRIBUTING.md) — правила/проверки PR; уязвимости — приватно по [SECURITY.md](SECURITY.md). Лицензия MIT: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md), [.opencode/ECC-LICENSE](.opencode/ECC-LICENSE).
