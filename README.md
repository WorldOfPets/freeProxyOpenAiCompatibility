<h2 align="center">
  <a href="https://github.com/WorldOfPets/freeProxyOpenAiCompatibility">
    <img height="100" alt="FreeProxyAPI" src="docs/images/logo.svg" />
  </a>
  <br>
  Локальный OpenAI-совместимый шлюз к веб-чатам и официальным API
</h2>

<p align="center">
  <a href="https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/actions/workflows/ci.yml">
    <img alt="CI" src="https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/actions/workflows/ci.yml/badge.svg">
  </a>
  <a href="pyproject.toml">
    <img alt="Python 3.12+" src="https://img.shields.io/badge/python-3.12%2B-3776AB">
  </a>
  <a href="docs/api.md">
    <img alt="OpenAI-compatible" src="https://img.shields.io/badge/OpenAI-compatible-10a37f">
  </a>
  <a href="LICENSE">
    <img alt="License MIT" src="https://img.shields.io/badge/license-MIT-green">
  </a>
</p>

<p align="center">
  <a href="#быстрый-старт">Быстрый старт</a> ·
  <a href="#установка">Установка</a> ·
  <a href="docs/providers.md">Провайдеры</a> ·
  <a href="docs/api.md">API</a> ·
  <a href="#документация">Документация</a> ·
  <a href="#ограничения-и-безопасность">Безопасность</a>
</p>

**FreeProxyAPI** — локальный OpenAI-совместимый шлюз к веб-чатам GLM, Qwen,
DeepSeek и официальным API GigaChat/YandexGPT (плюс экспериментальная Arena).
Все провайдеры работают в одном процессе: без внешних bridge-портов, Node.js и Go.

Qwen требует Chrome/Chromium. Native GLM работает fail-closed: captcha не
решается автоматически, и шлюз не выдаёт `captcha_verify_param` — используйте
DeepSeek, Qwen или другого провайдера.

<p align="center">
  <img src="docs/images/getting-started/test-chat.png" alt="Playground FreeProxyAPI: тестовый запрос через шлюз" width="800">
</p>

<p align="center"><a href="docs/ui.md">Playground в локальном /ui</a>: тестовый запрос через шлюз</p>

## Быстрый старт

```bash
uv run freeproxy-up
```

Одна команда создаёт `.env` с ключами (значения не печатаются), проверяет
окружение и поднимает шлюз на `http://127.0.0.1:8080`.

Перед запросами войдите в провайдеры: `uv run freeproxy-auth login all` (или
`uv run freeproxy-auth login deepseek`, `login qwen`). Новичку проще
интерактивный мастер `uv run freeproxy-init`.

Из свежего клона сначала выполните установку ниже. Полный справочник:
[docs/installation.md](docs/installation.md), пошагово с нуля:
[docs/getting-started.md](docs/getting-started.md).

## Установка

Нужны Python 3.12+, [uv](https://docs.astral.sh/uv/) и Chrome/Chromium, если
Google Chrome не установлен.

```bash
git clone https://github.com/WorldOfPets/freeProxyOpenAiCompatibility.git
cd freeProxyOpenAiCompatibility
uv sync
uv run playwright install chromium   # не нужно при установленном Google Chrome
uv run freeproxy-auth login all      # или login deepseek / login qwen
```

`freeproxy-auth login` открывает обычный Chrome: войдите в аккаунт, отправьте
тестовое сообщение и нажмите Enter в терминале.

Portable-архивы: [docs/portable.md](docs/portable.md) · Docker/Compose:
[docker-compose.yml](docker-compose.yml) · полный справочник:
[docs/installation.md](docs/installation.md).

## Возможности

- OpenAI-compatible `/v1/chat/completions` и `/v1/responses`: JSON/SSE, `tools`,
  `reasoning_content`, `usage`.
- Провайдеры и namespace: `glm/`, `qwen/`, `deepseek/`, `giga/`, `yandex/`,
  `arena/` ([docs/providers.md](docs/providers.md)).
- Алиасы `auto`, `fast`, `coding`, `reasoning`, `vision`, `arena-ai` с fallback
  до первого байта ответа.
- Ключи `Bearer` / `X-API-Key`, лимиты RPM/сутки/concurrency, очередь,
  circuit breaker, `Retry-After`
  ([docs/rate-limiting.md](docs/rate-limiting.md)).
- Браузерная авторизация и HITL-верификация captcha/WAF/auth
  ([docs/auth.md](docs/auth.md), [docs/verification.md](docs/verification.md)).
- Локальный `/ui` без CDN и сборки ([docs/ui.md](docs/ui.md)); opt-in
  egress-прокси пул ([docs/egress-proxy.md](docs/egress-proxy.md)).
- Готовые конфиги OpenCode, включая `examples/opencode-multi-agent.jsonc`
  ([docs/opencode.md](docs/opencode.md)); `freeproxy-setup` для других агентов.

Детали API, ошибок и стриминга: [docs/api.md](docs/api.md).

## Использование

`curl` через алиас `auto`:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <ваш-ключ>" \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"Привет!"}]}'
```

OpenAI-совместимые клиенты: base URL `http://127.0.0.1:8080/v1`, ключ —
любой из `FP_API_KEYS` в `.env`.

OpenCode:

```bash
cp examples/opencode.jsonc ./opencode.jsonc
export FREEPROXY_API_KEY="<ваш-ключ>"
opencode
```

Затем `/models` → `FreeProxyAPI` → `auto` или `coding`. Мульти-агентный пример:
`examples/opencode-multi-agent.jsonc`. Другие агенты:
`uv run freeproxy-setup --agent <name>` ([docs/agents.md](docs/agents.md),
[docs/agents/opencode.md](docs/agents/opencode.md)).

### Проверка

```bash
uv run freeproxy-init --check
curl http://127.0.0.1:8080/health
uv run python scripts/smoke.py --api-key <ваш-ключ>
```

Swagger: `http://127.0.0.1:8080/docs`. UI: `http://127.0.0.1:8080/ui` (admin
key или `--local-ui`; [docs/ui.md](docs/ui.md)).

## Модели и алиасы

Пространства имён: `glm/...`, `qwen/...`, `deepseek/...`, `giga/...`,
`yandex/...`, `arena/...`. Любую модель можно вызвать напрямую:
`"model": "qwen/qwen3.7-max"`.

| Алиас | Fallback |
|---|---|
| `auto` | GLM Flash → Qwen Max → DeepSeek Chat → Arena |
| `fast` | GLM Flash → Qwen Plus → DeepSeek Chat → Arena |
| `coding` | Qwen 3.7 Plus → GLM 4.7 → DeepSeek Chat → Arena |
| `reasoning` | DeepSeek Reasoner → GLM 5.3 → Qwen Max |
| `vision` | Qwen 3.8 Max → GLM-5v |
| `arena-ai` | Arena → Qwen Max → DeepSeek Chat |

YandexGPT выключен по умолчанию: `uv run freeproxy-auth login yandex` (или
`YANDEX_*` в окружении и `auto_enable`) включает его при старте
([docs/providers/yandexgpt.md](docs/providers/yandexgpt.md)). Arena — opt-in с
риском для аккаунта
([docs/providers/arena-experimental.md](docs/providers/arena-experimental.md)).
Sticky chat: [docs/providers/sticky-chat.md](docs/providers/sticky-chat.md).

## Диагностика

```bash
uv run freeproxy-init --check
uv run freeproxy-doctor
uv run freeproxy-status
uv run freeproxy-check
```

`uv run freeproxy-ca install|check|remove` управляет CA GigaChat;
`uv run freeproxy-down` и `uv run freeproxy-logs` останавливают шлюз и
показывают логи. Подробно: [docs/troubleshooting.md](docs/troubleshooting.md),
[docs/troubleshooting/diagnostics.md](docs/troubleshooting/diagnostics.md).

## Ограничения и безопасность

- Неофициальный инструмент: веб-чаты через прокси могут нарушать ToS
  провайдеров, аккаунты — получить ограничения; провайдеры могут менять API и
  лимиты. Только локально, не production.
- Вход в провайдеры ручной; captcha не обходится автоматически, GLM работает
  fail-closed.
- Не публикуйте порты в интернет, держите шлюз на loopback. Вне localhost
  задавайте `FP_API_KEYS`; `FP_ALLOW_ANONYMOUS` работает только при пустом
  списке ключей. Admin key защищает `/ui` и `/admin/*`.
- За reverse proxy задавайте `FP_ADMIN_API_KEY`; `FP_TRUST_PROXY_HEADERS`
  включайте только для доверенного прокси и добавляйте его в
  `FP_TRUSTED_PROXIES`.
- Не логируйте и не коммитьте `.env`, `secrets/`, browser-профили и токены.
- GigaChat и YandexGPT — официальные платные API (`GIGA_*`, `YANDEX_*`): квоты
  и биллинг определяет аккаунт.

Полные правила: [SECURITY.md](SECURITY.md).

## Документация

| | | |
|---|---|---|
| [С нуля](docs/getting-started.md) | [Установка](docs/installation.md) | [Конфигурация](docs/configuration.md) |
| [Авторизация](docs/auth.md) | [Верификация](docs/verification.md) | [Провайдеры](docs/providers.md) |
| [Sticky chat](docs/providers/sticky-chat.md) | [YandexGPT](docs/providers/yandexgpt.md) | [Arena](docs/providers/arena-experimental.md) |
| [GigaChat](docs/gigachat.md) | [API](docs/api.md) | [UI](docs/ui.md) |
| [Лимиты](docs/rate-limiting.md) | [Архитектура](docs/architecture.md) | [Egress-прокси](docs/egress-proxy.md) |
| [Portable](docs/portable.md) | [Диагностика](docs/troubleshooting.md) | [Агенты](docs/agents.md) |
| [OpenCode](docs/opencode.md) | [Глоссарий](docs/glossary.md) | [Release](docs/release.md) |
| [CHANGELOG](CHANGELOG.md) | [Contributing](CONTRIBUTING.md) | [Security](SECURITY.md) |

## Разработка

```bash
uv sync
uv run ruff check .
uv run pytest -q
```

Правила и проверки PR: [CONTRIBUTING.md](CONTRIBUTING.md). Об уязвимостях
сообщайте приватно по [SECURITY.md](SECURITY.md).

## Лицензия

MIT. Сторонние проекты и ECC-материалы сохраняют свои лицензии:
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) и
[.opencode/ECC-LICENSE](.opencode/ECC-LICENSE).
