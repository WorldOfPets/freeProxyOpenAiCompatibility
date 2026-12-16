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

**FreeProxyAPI** — локальный OpenAI-совместимый шлюз к веб-чатам GLM, Qwen, DeepSeek и официальным API GigaChat/YandexGPT (плюс Arena), без bridge-портов и Node.js/Go. Qwen требует Chrome/Chromium; GLM работает fail-closed (captcha вручную). Термины — [глоссарий](docs/getting-started.md#глоссарий).

<p align="center">
  <a href="docs/ui.md"><img width="740" alt="Playground FreeProxyAPI: тестовый запрос через шлюз" src="docs/images/getting-started/test-chat.png"></a>
</p>

## Быстрый старт

Linux, от установки `uv` до запуска OpenCode:

```bash
# 1. uv
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"

# 2. OpenCode V2
curl -fsSL https://opencode.ai/v2/install | bash
export PATH="$HOME/.opencode/bin:$PATH"

# 3. FreeProxyAPI
git clone https://github.com/WorldOfPets/freeProxyOpenAiCompatibility.git
cd freeProxyOpenAiCompatibility
uv sync
uv run playwright install chromium   # если нет Google Chrome

# 4. вход в провайдеры (откроется Chrome; войдите и нажмите Enter)
uv run freeproxy-auth login all

# 5. шлюз: создаст .env с ключами и поднимет http://127.0.0.1:8080
uv run freeproxy-up

# 6. OpenCode через шлюз (сам подставит FREEPROXY_API_KEY из .env)
uv run freeproxy-opencode
```

`freeproxy-auth login` открывает Chrome: войдите, отправьте тестовое сообщение и нажмите Enter. `freeproxy-up` создаёт
`.env` с ключами (не печатает значения, права `0600`) и поднимает шлюз в фоне (`uv run freeproxy-down` остановит).
Мастер: `uv run freeproxy-init`; Windows — [docs/getting-started.md](docs/getting-started.md).

## Установка

Python 3.12+, [uv](https://docs.astral.sh/uv/) и Chrome/Chromium для Qwen. Portable и Docker — [docs/portable.md](docs/portable.md), [docker-compose.yml](docker-compose.yml); справочник — [docs/installation.md](docs/installation.md).

## Возможности

- OpenAI-совместимый `/v1/chat/completions` и `/v1/responses` (JSON/SSE, `tools`, `reasoning_content`, `usage`);
  провайдеры `glm/`, `qwen/`, `deepseek/`, `giga/`, `yandex/`, `arena/` и алиасы
  `auto`/`fast`/`coding`/`reasoning`/`vision`/`arena-ai` с fallback ([docs/providers.md](docs/providers.md)); ключи
  `Bearer`/`X-API-Key`, лимиты RPM/сутки/concurrency, очередь, circuit breaker, `Retry-After`
  ([docs/rate-limiting.md](docs/rate-limiting.md)); авторизация и HITL
  ([docs/auth.md](docs/auth.md), [docs/verification.md](docs/verification.md)); `/ui` ([docs/ui.md](docs/ui.md)),
  egress-прокси ([docs/egress-proxy.md](docs/egress-proxy.md)), конфиги OpenCode включая
  `examples/opencode-multi-agent.jsonc` ([docs/opencode.md](docs/opencode.md)) и `freeproxy-setup` для других агентов.

## Использование

`curl` через алиас `auto` (base URL `http://127.0.0.1:8080/v1`, ключ — любой из `FP_API_KEYS`):

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <ваш-ключ>" \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"Привет!"}]}'
```

OpenCode: `uv run freeproxy-opencode` (быстрый старт) или вручную — `cp examples/opencode.jsonc .`,
`export FREEPROXY_API_KEY="<ваш-ключ>"`, `opencode`. Затем `/models` → `FreeProxyAPI` → `auto`/`coding`; мульти-агентный
пример: `examples/opencode-multi-agent.jsonc`. Другие агенты: `uv run freeproxy-setup --agent <name>`
([docs/agents.md](docs/agents.md), [docs/agents/opencode.md](docs/agents/opencode.md)).

## Модели и алиасы

Пространства имён `glm/`, `qwen/`, `deepseek/`, `giga/`, `yandex/`, `arena/`; напрямую: `"model": "qwen/qwen3.7-max"`.

| Алиас | Fallback |
|---|---|
| `auto` | GLM Flash → Qwen Max → DeepSeek Chat → Arena |
| `fast` | GLM Flash → Qwen Plus → DeepSeek Chat → Arena |
| `coding` | Qwen 3.7 Plus → GLM 4.7 → DeepSeek Chat → Arena |
| `reasoning` | DeepSeek Reasoner → GLM 5.3 → Qwen Max |
| `vision` | Qwen 3.8 Max → GLM-5v |
| `arena-ai` | Arena → Qwen Max → DeepSeek Chat |

YandexGPT выключен по умолчанию (`uv run freeproxy-auth login yandex` или `YANDEX_*` + `auto_enable`):
[docs/providers/yandexgpt.md](docs/providers/yandexgpt.md). Arena — opt-in с риском для аккаунта
([docs/providers/arena-experimental.md](docs/providers/arena-experimental.md)); Sticky chat:
[docs/providers/sticky-chat.md](docs/providers/sticky-chat.md).

## Диагностика

```bash
uv run freeproxy-init --check
uv run freeproxy-doctor
uv run freeproxy-status
uv run freeproxy-check
uv run python scripts/smoke.py --api-key <ваш-ключ>
```

Swagger — `http://127.0.0.1:8080/docs`, UI — `http://127.0.0.1:8080/ui`
(admin key или `--local-ui`; [docs/ui.md](docs/ui.md)). `uv run freeproxy-ca install|check|remove` управляет CA
GigaChat; `freeproxy-down`/`freeproxy-logs` — остановка и логи. Подробно:
[docs/troubleshooting.md](docs/troubleshooting.md).

## Ограничения и безопасность

- Неофициальный инструмент: веб-чаты через прокси могут нарушать ToS; только локально, не production. Вход ручной, captcha не обходится автоматически, GLM fail-closed.
- Не публикуйте порты в интернет, держите шлюз на loopback. Вне localhost задавайте `FP_API_KEYS`
  (`FP_ALLOW_ANONYMOUS` — только при пустом списке ключей). Admin key защищает `/ui` и `/admin/*`; за reverse proxy
  задавайте `FP_ADMIN_API_KEY`, `FP_TRUST_PROXY_HEADERS` — только для доверенного прокси из `FP_TRUSTED_PROXIES`.
- Не логируйте и не коммитьте `.env`, `secrets/`, browser-профили и токены. GigaChat и YandexGPT — официальные платные API (`GIGA_*`, `YANDEX_*`). Правила: [SECURITY.md](SECURITY.md).

## Документация

- **Старт:** [С нуля](docs/getting-started.md) · [Установка](docs/installation.md) · [Конфигурация](docs/configuration.md) · [Portable](docs/portable.md)
- **Провайдеры:** [Обзор](docs/providers.md) · [GigaChat](docs/gigachat.md) · [YandexGPT](docs/providers/yandexgpt.md) · [Arena](docs/providers/arena-experimental.md) · [Sticky chat](docs/providers/sticky-chat.md)
- **API и клиенты:** [API](docs/api.md) · [OpenCode](docs/opencode.md) · [Агенты](docs/agents.md) · [UI](docs/ui.md)
- **Эксплуатация:** [Диагностика](docs/troubleshooting.md) · [Лимиты](docs/rate-limiting.md) · [Egress-прокси](docs/egress-proxy.md) · [Архитектура](docs/architecture.md) · [Глоссарий](docs/getting-started.md#глоссарий)
- **Разработка:** [Contributing](CONTRIBUTING.md) · [Releases](CONTRIBUTING.md#releases) · [CHANGELOG](CHANGELOG.md) · [Security](SECURITY.md)

## Разработка

`uv sync`; `uv run ruff check .`; `uv run pytest -q`. [CONTRIBUTING.md](CONTRIBUTING.md) — правила и проверки PR; об уязвимостях — приватно по [SECURITY.md](SECURITY.md). Лицензия — MIT: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md), [.opencode/ECC-LICENSE](.opencode/ECC-LICENSE).
