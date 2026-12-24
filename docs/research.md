# Исследования провайдеров

Исторические исследования кандидатов в провайдеры: Arena.ai, демо-провайдер без авторизации и доступность из России.
Разделы заморожены; актуальное состояние - в [providers.md](providers.md).

## Arena.ai — исследование провайдера

Arena.ai - платформа сравнения и рейтинга AI-моделей (чат «модель против модели», голосование, таблицы лидеров), не
поставщик inference-доступа. Публичного API нет, ToS запрещают автоматизацию; в форке - experimental opt-in с высоким
риском для аккаунта.

> **Дата:** 2026-12-01 · **Обновлено:** 2026-12-03
> **Статус документа:** заморожено (историческое исследование)
> **Решение:** upstream `not planned`; в этом форке провайдер реализован как experimental opt-in.

- **Задача:** [#14](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/issues/14)
- **PR исследования:** [#50](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/pull/50)
- **Связанный трекер:** [#2](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/issues/2)
- **Реализация в форке:** [arena-experimental.md](providers/arena-experimental.md)

### Матрица проверки

Шкала риска: низкий / средний / высокий; риск указан для аккаунта Arena, а не для доступности функции.

| Критерий | Результат | Реализация в форке | Риск для аккаунта |
|---|---|---|---|
| Официальный публичный API | Нет; Max Router API не публичный self-serve | Не используется | Высокий |
| Документация и ключи | API/SDK и API-ключей нет; только аккаунт | Cookies сессии `arena-auth-prod-v1.*` через Playwright | Высокий |
| SSE и tool calling | Не документированы | Vercel AI SDK → OpenAI SSE; `supports_tools: false` | Средний / низкий |
| Лимиты | Нет; SLA нет | `max_rpm: 2`, `max_concurrency: 1`, `max_requests_per_day: 100`, `max_retries: 0` | Высокий |
| ToS и Output | Автоматизация и распространение запрещены | Opt-in адаптер с браузерной сессией; только локально | Высокий |
| `robots.txt` | `Disallow: /api/`, `/nextjs-api/` | Используются `/nextjs-api/*` | Высокий |
| Каталог моделей | Публичный `GET /nextjs-api/model-catalog` | Кэш 300 с; статический fallback на 25 моделей; чат по имени без каталога - `503` | Средний |

### Оценка риска для аккаунтов

Оценка для владельца аккаунта Arena, не зависит от качества кода: даже рабочий клиент - запрещённый ToS
автоматизированный доступ. Риски: блокировка аккаунта, лимиты `429`, Cloudflare/reCAPTCHA, утечка cookies, изменение
API, уход данных третьим AI-сервисам, нарушение ToS/закона, распространение Output, детекция автоматизации.

#### Остаточный риск

**Высокий:** без официального разрешения Arena доступ не ToS-compliant; помочь может только официальный API и изменение
условий.

#### Рекомендации

- Один аккаунт; только loopback, не в публичный сервис; без шаринга пароля и новых аккаунтов после блокировки.
- Не коммитить cookies, `secrets/tokens.json`, профиль и логи; не отправлять секреты, PII и конфиденциальный контент;
  только personal/internal use, без commercial/resale, зеркалирования и передачи Output.
- `max_rpm: 2`, `max_concurrency: 1`, без авторетраев, уважать `Retry-After`; Cloudflare/reCAPTCHA - вручную, без обхода.
- При `401`/`403`/`429` или изменении upstream выключать; удалить cookies/профиль (`freeproxy-auth clear --provider arena
  --yes`); `enabled: false` в `config/providers.json`/`providers.docker.json`, локально - `config/providers.local.json`.

### Детали

#### API и ToS

Документации API, ключей, OAuth и SDK нет; `/docs` - клиентское приложение, `/api/` и `/nextjs-api/` закрыты в
`robots.txt`. ToS (Arena Intelligence, Inc.; **2026-02-23**) запрещают автоматизацию, scraping, commercial exploitation,
mirror/distribute/host, передачу доступа и Output третьим лицам; только personal/internal use. Подключение - reverse
engineering приватных endpoint'ов с cookies, **не ToS-compliant**; Arena не поставщик моделей, Inputs уходят сторонним
AI-сервисам, SLA и договора нет, API/Cloudflare меняются.

#### Неофициальные мосты: технически это работает

Существуют [CloudWaddie/LMArenaBridge](https://github.com/CloudWaddie/LMArenaBridge),
[deanxv/lmarena2api](https://github.com/deanxv/lmarena2api) и [dongjuthedeveloper/LMArena-Api](https://github.com/dongjuthedeveloper/LMArena-Api):
OpenAI/Anthropic-фасады над evaluation API с cookies `arena-auth-prod-v1.0`/`.1`, Playwright/Camoufox для Cloudflare.
Ограничения: нет нативных `tools`/стриминга tool-calls, `max_tokens`/`reasoning_effort` не передаются, история привязана
к диалогу, новые диалоги жёстко лимитируются, мосты ломаются при изменениях, аккаунт могут заблокировать. Поэтому upstream -
`not planned`, а в форке - осознанный experimental opt-in.

### Реализация в этом форке

#### Что именно реализовано

- **Транспорт и авторизация.** [`src/freeproxy/native/arena.py`](../src/freeproxy/native/arena.py) - Playwright, страница
  `arena.ai`, `fetch` через `page.evaluate`; cookies `arena-auth-prod-v1.*` из `secrets/tokens.json` (точное имя или ≥2
  числовых чанка `*.0`, `*.1`; токена в `localStorage` нет). reCAPTCHA: токен `chat_submit` через
  `grecaptcha.enterprise.execute` на каждый вызов (может быть пустым); ответы `401`/`403` возможны.
- **Стриминг и диалоги.** Vercel AI SDK (`a0:"текст"`, `ag:"рассуждение"`, `ad:`, `a3:`) → OpenAI JSON/SSE с `[DONE]`;
  каждый запрос - новый диалог `POST /nextjs-api/stream/create-evaluation` (UUIDv7 сессии/сообщений, `modelAId`,
  `modality: "chat"`).
- **Модели и фасад.** `GET /nextjs-api/model-catalog` кэшируется 300 с (ошибка - 10 с); без каталога `/v1/models` отдаёт
  статический список 25 моделей, чат по имени - `503 upstream_unavailable`, UUID принимается. `/v1/models`,
  `/v1/chat/completions`, `/health`; ошибки `provider_not_configured`, `model_not_found`, `upstream_rate_limited`,
  `captcha_failed`, `upstream_error`, `upstream_unavailable`.
- **Конфиг и алиасы.** `arena` выключен в `config/providers.json` и `providers.docker.json`, opt-in через
  `config/providers.local.json`; default `gemini-3.8-flash-high`. `arena-ai`: `arena/gemini-3.8-flash-high` →
  `qwen/qwen3.7-max` → `deepseek/deepseek-chat` (fallback до первого байта); Arena последняя в `auto`, `fast`, `coding`, нет
  в `reasoning`/`vision`.
- **Лимиты.** `max_rpm: 2`, `max_concurrency: 1`, `max_requests_per_day: 100`, `max_retries: 0`, `timeout_seconds: 600`,
  `queue_timeout_seconds: 120`.

#### Ограничения

- **Headless/Cloudflare.** `FP_ARENA_HEADLESS=true` может дать `Just a moment...` и `grecaptcha=undefined`; ручной
  challenge - `FP_ARENA_HEADLESS=false`, автообхода captcha нет.
- **Лимиты upstream.** Новые диалоги лимитируются агрессивно, `429`/`Retry-After` (до десятков минут) обычны; локальные
  лимиты квоты не дают.
- **Нет tools/`max_tokens`/`reasoning_effort`.** `supports_tools: false`; при непустом `tools` Arena исключается из
  target'ов, prompt-shim не отправляется; sampling-параметры не передаются.
- **История.** Новый диалог и один prompt на запрос, история не переиспользуется; prompt ≤80 000 символов.
- **Idle timeout и health.** 90 с без SSE - `503 upstream_unavailable`, пустой/HTML `200` - SSE `error`; `/health` и
  `/readyz` проверяют только наличие cookies (`401`/`403` на stale); JWT нет, `expires_at=None`.
- **Хрупкость и аккаунт.** API, cookies, Cloudflare и поток меняются, каталог может быть недоступен; доступ запрещён ToS,
  возможна блокировка; не production-провайдер и не замена официальному API.

#### Тесты и проверки

[`tests/test_native_arena.py`](../tests/test_native_arena.py) (парсер, чанки, ошибки, каталог, payload, stream, `503` без
cookies, `404`, `/v1/models`), [`tests/test_arena_cookies.py`](../tests/test_arena_cookies.py) (cookies), `test_units.py`
(alias/fallback); всё на `httpx.MockTransport`/`ASGITransport` без сети. Вручную: non-stream `200 content="pong"`, stream
`200` с chunks и `[DONE]` на `arena/gemini-3.8-flash-high`. Suite: `uv run python -m pytest -q`.

#### Соответствие acceptance criteria issue #14

Research и ссылки - этот документ; решение: `implemented (experimental, opt-in) in this fork`, upstream `not planned`;
mock-тесты, конфиг с alias `arena-ai` и документация: [arena-experimental.md](providers/arena-experimental.md),
[providers.md](providers.md), [opencode.md](opencode.md), [troubleshooting.md](troubleshooting.md).

### Решение

**`implemented (experimental, opt-in)` в этом форке; upstream остаётся `not planned`.** Issue #14 закрыт PR #50
(research, upstream `not planned`). Условия - [Рекомендации](#рекомендации): не production, без SLA; только loopback;
`enabled: false` + локальный `config/providers.local.json`; без commercial/resale, зеркалирования и передачи Output;
ответственность за ToS и аккаунт на пользователе, **не ToS-compliant**; при изменении ToS/Cloudflare/API выключить.

#### Альтернатива без кода Arena в репозитории

Сторонний мост отдельно как OpenAI-совместимый провайдер (пример `local` в [providers.md](providers.md)); ответственность
за ToS и аккаунт - на пользователе.

### Альтернативы

Нативные GLM, Qwen, DeepSeek и GigaChat уже есть. Разумнее добавлять провайдеров с публичным OpenAI-совместимым API и
документированными лимитами (OpenRouter, Groq, Google AI Studio, Mistral, Cerebras) как HTTP-провайдер в
`config/providers.json` (`base_url`, `api_key` через `${ENV_VAR}`, `auth_mode`, `models`, `max_rpm`) с тестами
`httpx.MockTransport`; в репозитории они **не** интегрированы.

### Условия пересмотра

Официальная интеграция возможна при одновременных условиях: официальный API Arena с документацией; документированная
аутентификация (API-ключ/OAuth); ToS явно разрешают автоматизацию и проксирование/передачу ответов третьим лицам;
опубликованы лимиты, streaming и tool calling. Реализация **не ждёт** официального API (risk-accepted experiment): при
его появлении заменить адаптер HTTP-провайдером (`local` из [providers.md](providers.md)) или нативным по образцу
`native/giga.py`, тесты `httpx.MockTransport`, обновить [providers.md](providers.md) и [README.md](../README.md).

### Ссылки

Проверено 2026-12-03; `arena.ai` может отвечать `403` из-за Cloudflare.
[Issue #14](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/issues/14),
[PR #50](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/pull/50),
[Arena.ai](https://arena.ai/), [ToS](https://arena.ai/terms-of-use) (2026-02-23), [FAQ](https://arena.ai/faq),
[robots.txt](https://arena.ai/robots.txt), [адаптер](../src/freeproxy/native/arena.py),
[тесты](../tests/test_native_arena.py), [тесты cookies](../tests/test_arena_cookies.py),
[providers.json](../config/providers.json), [providers.docker.json](../config/providers.docker.json),
[arena-experimental.md](providers/arena-experimental.md).

## Исследование: провайдер без авторизации на 5–10 запросов

Нужен демо/fallback-путь проверки установки шлюза без браузерной авторизации и секретов. Оставлен только Pollinations
Classic - выключенный по умолчанию opt-in, не для реальной работы; ограничение шлюза - 5–10 запросов, upstream может быть
либеральнее, случайное включение недопустимо.

> **Дата:** 2026-11-30 · **Обновлено:** 2026-11-30
> **Статус:** заморожено (историческое исследование)
> **Решение:** оставлен только Pollinations Classic как opt-in демо-провайдер; остальные кандидаты - `not planned`.

Связано с issue #15 и пунктом 13 трекера #2.

### Кандидаты

| Кандидат | Авторизация | Лимиты и стабильность | ToS и приватность | Решение |
|---|---|---|---|---|
| [Pollinations Classic](https://text.pollinations.ai/) | Нет | [OpenAI-совместимый endpoint](https://github.com/pollinations/pollinations/blob/master/APIDOCS.md) `POST /openai`: 1 запрос/IP, ≥45 с, до 100/сутки; сверх - `402` (`429` для `HEAD`), `Retry-After`; без SLA, возможен кэш. | [Terms](https://pollinations.ai/terms), [Privacy](https://pollinations.ai/privacy); промпты покидают машину, могут логироваться/кэшироваться. | **Реализован** opt-in demo; локальный предохранитель 60/мин и 1000/день. |
| [DuckDuckGo AI Chat](https://duckduckgo.com/?ia=chat) | Без входа, внутренний handshake-токен | Публичного API нет; протокол меняется. | Внутренний endpoint - риск нарушить ToS. | **Not planned**. |
| [AI Horde](https://aihorde.net/) | Анонимно низкий приоритет; API key | Community-воркеры; нет гарантированного OpenAI SSE/tool calls. | [API docs](https://aihorde.net/api/): квоты/ключи. | **Not planned**. |
| [Cloudflare Workers AI](https://developers.cloudflare.com/workers-ai/), [OpenRouter free](https://openrouter.ai/models?max_price=0), [HF Inference](https://huggingface.co/docs/inference-providers) | Аккаунт и API key | Free tier привязан к аккаунту; «без авторизации» нет. | Официальные ToS; ключ не в репозитории. | **Not planned**. |

### Почему Pollinations Classic

- Единственный **документированный** OpenAI-совместимый endpoint без ключа `https://text.pollinations.ai/openai`; default -
  `openai-fast` (алиас `openai`) из `GET https://text.pollinations.ai/models`.
- Локальный предохранитель **60 запросов/мин и 1000/день**, `concurrency = 1`: лимит 1 запрос/мин давал OpenCode локальный
  `429`; реальный темп задаёт upstream (не чаще ~45 с).
- Демо-лаунчеры: 5 запросов/сутки анонимному (`FP_ANONYMOUS_DAILY_REQUESTS=5`), без лаунчера `1000`; квота клиентов с ключом
  не меняется.
- При `402`/`429` шлюз сохраняет `Retry-After` и отдаёт ошибку в OpenAI-формате; `401` - недоступность провайдера и fallback;
  клиентские `Authorization`/`X-API-Key` upstream не пересылаются, секретов нет.

### Ограничения и предупреждения

- **Best-effort**: нет SLA, модели/лимиты могут измениться; не основной провайдер.
- Промпты уходят третьей стороне и могут сохраняться/кэшироваться; не отправляйте секреты, пароли, ключи и персональные данные.
- Предохранитель не отменяет квоту upstream: при `402`/`429` запрос завершится ошибкой с подсказкой.
- Новый API `https://gen.pollinations.ai` требует ключ `sk_*` и в демо **не используется**.

### Включение

Провайдер поставляется с `"enabled": false`. Явный opt-in:

```dotenv
FP_DEMO_PROVIDER=true
```

Модель доступна как `pollinations/openai-fast`. Подробности: [providers.md](providers.md#pollinations-classic-демо-провайдер).

## Новые провайдеры: исследование доступности в России

Какие провайдеры подходят форку для работы из России без VPN и зарубежных платёжных инструментов (или с рабочим бесплатным
tier). Для #10 созданы под-issues по кандидатам трекера #2; документ фиксирует, кто проходит фильтр и почему. GigaChat и
YandexGPT реализованы, Arena - experimental, остальные - `not planned`.

> **Дата:** 2026-12-07 · **Обновлено:** 2026-12-07
> **Статус:** заморожено (историческое исследование)
> **Решение:** GigaChat и YandexGPT реализованы, Arena - experimental; остальные кандидаты - `not planned`.

Связано с issue #10 и трекером #2.

### Краткий вывод по кандидатам

Реализованы GigaChat и YandexGPT (официальные API); Arena.ai - experimental (#14) без официального API; остальные -
`not planned`: Cloudflare Workers AI (доступ из РФ ограничен), OpenRouter free (нет доступа/оплаты из РФ), Hugging Face
Inference (нестабильно, нужна зарубежная карта), DuckDuckGo AI Chat (публичного API нет, #15), Pollinations (demo #15,
доступ нестабилен, проверять вручную).

### YandexGPT (Yandex AI Studio)

#### Подтверждено

- OpenAI-совместимые Chat Completions/Responses API; base URL из консоли AI Studio (`https://llm.api.cloud.yandex.net/v1`).
- Auth: `Authorization: Api-Key <key>`; folder ID через `OpenAI-Project`/`x-project` (`x-folder-id`/`project`) или IAM-токен.
- Модели `gpt://<folder_id>/<model>`: `yandexgpt-5.1`, `yandexgpt-5`, `aliceai-llm`, `aliceai-llm-flash`; Lite 5 отключён
  15.11.2026. SSE, tools/function calling, `parallel_tool_calls`, `tool_choice`, `response_format`.
- Данные в РФ, 152-ФЗ; логирование отключается (`x-data-logging-enabled: false`). Платно: грант 4000 ₽ / 60 дней новым
  аккаунтам, постоянного бесплатного тарифа нет, оплата картой РФ.

#### Ограничения YandexGPT

- YandexGPT - текстовая, без image input; в AI Studio image input - отдельная Qwen3.6, генерация - Alice AI ART;
  `supports_vision: false`.
- Лимиты зависят от модели/аккаунта: sync concurrency 10, квоты токенов/мин; сверх - `429`; нужны консервативные
  `max_rpm`/`max_concurrency`.
- `auth_mode: api-key` в HTTP-слое; native adapter для `Api-Key` не нужен; Model URI требует folder ID, gateway подставляет
  из env, клиент видит `yandex/<model>`.

#### Интеграция

- HTTP-провайдер `yandex` (namespace `yandex/...`) поверх OpenAI-совместимого endpoint; native adapter не требуется.
  Env: `YANDEX_API_KEY`, `YANDEX_FOLDER_ID`; в `config/providers.json` только `${ENV}`-подстановки.
- Тесты: `httpx.MockTransport` - auth header, model URI, SSE, tools, `401`/`403`/`429`; реальные запросы только в ручном
  чек-листе.

### Почему остальные not planned

#### Cloudflare Workers AI

OpenAI-совместимый endpoint и free tier 10 000 Neurons/день без карты; но с 09.06.2025 российские ISP троттлят Cloudflare,
и Cloudflare не может восстановить доступ из РФ
([blog](https://blog.cloudflare.com/russian-internet-users-are-unable-to-access-the-open-internet)), платные тарифы - через
посредников. Not planned до изменения условий.

#### OpenRouter free

С 11.05.2026 OpenRouter остановил оплату для российских аккаунтов, а с 27.06.2026 запросы с российских IP получают `403`
(по сообщениям пользователей и проверкам из РФ). Официального заявления нет, риск повторяемости высокий. Not planned до
восстановления доступа.

#### Hugging Face Inference

Доступ из РФ нестабилен, платные тарифы и Inference Providers требуют зарубежную карту; на декабрь 2026 бесплатные аккаунты
не получают ежемесячные кредиты. Not planned.

#### DuckDuckGo AI Chat, Pollinations, Arena.ai

- DuckDuckGo AI Chat доступен из РФ, но публичного API нет; внутренний web-протокол нестабилен и может нарушать ToS
  (#15).
- Pollinations уже demo-провайдер (#15); доступ из РФ нестабилен/по отдельным сообщениям ограничен, поэтому не основной;
  проверять вручную при каждом релизе.
- Arena.ai без официального API, ToS запрещает автоматизацию; остаётся experimental opt-in (#14), не стабильный провайдер.

### Что это значит для #2

YandexGPT - новый provider-issue (#129); #3–#15 и #129 связаны с #2 как sub-issues. Cloudflare/OpenRouter/HF/DuckDuckGo/
Pollinations/Arena зафиксированы как not planned/experimental; пересмотр - при изменении доступа или оплаты.

### Источники

- Yandex AI Studio: <https://yandex.cloud/ru/docs/ai-studio/> и
  [Chat Completions](https://yandex.cloud/ru/docs/ai-studio/chat), [function calling](https://yandex.cloud/ru/docs/ai-studio/operations/generation/completions-function),
  [limits](https://yandex.cloud/ru/docs/ai-studio/concepts/limits), [pricing](https://yandex.cloud/ru/docs/ai-studio/pricing).
- Cloudflare: [OpenAI-compatible](https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/) и
  [блог о доступе из РФ](https://blog.cloudflare.com/russian-internet-users-are-unable-to-access-the-open-internet);
  [OpenRouter limits](https://openrouter.ai/docs/api-reference/limits);
  [Hugging Face Inference Providers](https://huggingface.co/docs/inference-providers).
- DuckDuckGo AI Chat / Pollinations / Arena: #15, #14 и разделы этого документа.
