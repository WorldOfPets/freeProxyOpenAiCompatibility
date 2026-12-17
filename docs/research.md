# Исследования провайдеров

Исторические исследования кандидатов в провайдеры: Arena.ai, демо-провайдер без авторизации и доступность из России.
Разделы заморожены; актуальное состояние — в [providers.md](providers.md).

## Arena.ai — исследование провайдера

Arena.ai — платформа сравнения и рейтинга AI-моделей, не поставщик inference-доступа. Публичного API нет, ToS запрещают автоматизацию;
в форке — только experimental opt-in с высоким риском для аккаунта.

> **Дата:** 2026-12-01 · **Обновлено:** 2026-12-03
> **Статус документа:** заморожено (историческое исследование)
> **Решение:** upstream `not planned`; в этом форке провайдер реализован как experimental opt-in.

- **Задача:** [#14](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/issues/14)
- **PR исследования:** [#50](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/pull/50)
- **Связанный трекер:** [#2](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/issues/2)
- **Реализация в форке:** [arena-experimental.md](providers/arena-experimental.md)

### Краткий вывод

`arena.ai` — чат «модель против модели», голосование и таблицы лидеров. Публичного self-serve API, API-ключей и документации нет;
early-access Max Router API не является публичным документированным API для автоматизированных клиентов.

ToS (обновление **2026-02-23**) запрещают программный/автоматизированный доступ, автозапросы, scraping, commercial use Output и передачу доступа третьим лицам.
Подключение технически **возможно** через неофициальные мосты и браузерные адаптеры с реальным аккаунтом и cookies сессии; в форке это experimental opt-in.
Это reverse engineering приватных endpoint'ов, и доступ **не становится ToS-compliant** от работоспособности.

**Итог:** upstream — `not planned`; в форке — `implemented (experimental, opt-in)`. Остаточный риск — **высокий**, см.
[Оценку риска для аккаунтов](#оценка-риска-для-аккаунтов).

### Матрица проверки

Шкала риска: низкий / средний / высокий. Риск указан для аккаунта Arena, а не для доступности функции.

| Критерий | Результат | Реализация в форке | Риск для аккаунта |
|---|---|---|---|
| Официальный публичный API | Не обнаружен; early-access Max Router API не публичный self-serve | Не используется | Высокий |
| Документация API / SDK | Отсутствует | Нет | Средний |
| Аутентификация для API | API-ключей нет; только аккаунт на сайте | Cookies сессии `arena-auth-prod-v1.*` через Playwright | Высокий |
| Потоковая передача (SSE) | Не документирована | Разбор потока Vercel AI SDK → OpenAI SSE | Средний |
| Вызов инструментов (tool calling) | Не документирован | `supports_tools: false`; непустой `tools` в Arena не маршрутизируется | Низкий (функциональное ограничение) |
| Опубликованные лимиты запросов | Отсутствуют; SLA для автоматизации нет | `max_rpm: 2`, `max_concurrency: 1`, `max_requests_per_day: 100`, `max_retries: 0` | Высокий |
| Автоматизированный доступ по условиям использования | **Запрещён** | Opt-in адаптер с браузерной сессией | Высокий |
| Использование ответов (Output) | Личное/внутреннее; commercial use и распространение запрещены | Локальный шлюз, без публикации и перепродажи | Высокий |
| Риск для аккаунта | Высокий: приостановка или удаление за нарушение правил | Изолированный экспериментальный режим, ручные проверки | Высокий |
| `robots.txt` | `Disallow: /api/`, `Disallow: /nextjs-api/` | Используются `/nextjs-api/*` | Высокий |
| Каталог моделей | Публичный `GET /nextjs-api/model-catalog` без авторизации | Кэш 300 с; `/v1/models` — статический fallback; чат по публичному имени при недоступном каталоге — `503` (UUID принимается) | Средний |
| Коммерческое использование / перепродажа | Запрещены | Не поддерживаются; рекомендуется `enabled: false` | Высокий |

### Оценка риска для аккаунтов

Оценка для владельца аккаунта Arena и не зависит от качества кода: даже рабочий клиент остаётся автоматизированным доступом, запрещённым ToS.

| Риск | Likelihood | Impact | Residual | Меры снижения |
|---|---|---|---|---|
| Приостановка или удаление аккаунта Arena | Высокая | Высокий | **Высокий** | Выделенный аккаунт (один на пользователя); local-запуск; стоп при `401`/`403`; не создавать аккаунт после блокировки |
| Жёсткие лимиты на новые диалоги (`429`, `Retry-After` до десятков минут) | Высокая | Средний | **Высокий** | `max_rpm: 2`, `max_concurrency: 1`, `max_retries: 0`, очередь и backoff; уважать `Retry-After` |
| Cloudflare / reCAPTCHA блокирует автоматический запуск | Высокая | Средний | **Средний** | `FP_ARENA_HEADLESS=false` для шлюза; ручной challenge; повторный login; captcha не автоматизировать |
| Утечка cookies или сессии Arena | Средняя | Высокий | **Средний** | `secrets/` не коммитить и не логировать; local-only; отдельный профиль; очистка; ротация |
| Изменение внутреннего API или формата потока | Высокая | Средний | **Средний** | Тесты парсера и каталога; статический fallback; быстрый disable; fallback `arena-ai` |
| Данные уходят третьим AI-сервисам | Высокая | Высокий | **Высокий** | Не отправлять секреты, PII и конфиденциальные данные; минимизировать prompt; удалять историю |
| Нарушение ToS или закона; commercial/resale | Высокая | Высокий | **Высокий** | Только personal/internal use; без продажи, resale, публичного сервиса и зеркалирования |
| Шаринг аккаунта, несколько аккаунтов, обход ban | Средняя | Высокий | **Высокий** | Один аккаунт на пользователя; не делиться паролем; не создавать аккаунт после блокировки |
| Детекция автоматизации | Средняя | Высокий | **Высокий** | Низкая частота, один запрос за раз, ручной challenge, без stealth |
| Распространение или зеркалирование Output | Высокая | Высокий | **Высокий** | Не публиковать и не отдавать третьим лицам; только локально; не коммерциализировать |

#### Остаточный риск

**Высокий.** Без официального разрешения Arena автоматизированный доступ не сделать ToS-compliant. Лимиты, выделенный аккаунт, local-only и ручной challenge
снижают вероятность обнаружения и масштаб последствий, но не дают разрешения и не снимают юридический риск; помочь может только официальный API и изменение условий.

#### Рекомендации

- **Аккаунт и локальность.** Один аккаунт; только loopback, не в интернет и не к публичному сервису.
- **Секреты и данные.** Не коммитить cookies, `secrets/tokens.json`, профиль и логи; не отправлять секреты, PII и конфиденциальный контент (Inputs уходят сторонним AI-сервисам).
- **Использование.** Только personal/internal use; без commercial/resale, публикации, зеркалирования и передачи Output.
- **Лимиты и challenge.** `max_rpm: 2`, `max_concurrency: 1`, без авторетраев, уважать `Retry-After`; Cloudflare/reCAPTCHA — вручную, без captcha-обхода и stealth.
- **Остановка.** При повторных `401`/`403`, `429` или изменении upstream выключать; после эксперимента удалить cookies, профиль и файлы (`freeproxy-auth clear --provider arena --yes`).
- **Мониторинг и дистрибуция.** Следить за ToS, FAQ, `robots.txt`, внутренним API; поставлять `enabled: false` (`config/providers.json`, `config/providers.docker.json`), включать локально через `config/providers.local.json`.

### Детали

#### 1. Официального публичного API нет

На сайте нет документации API, ключей, OAuth и SDK; `/docs` отдаёт клиентское приложение, `/api/` и `/nextjs-api/` закрыты в `robots.txt`.
FAQ упоминает разработчиков и предприятия только в контексте evaluations. Early access Max Router API вывод не меняет.

#### 2. Условия использования запрещают автоматизацию

ToS (Arena Intelligence, Inc.; **2026-02-23**) запрещают автоматизированный доступ, scraping, commercial exploitation, mirror/distribute/host,
передачу доступа и Output третьим лицам; только «solely to personal or internal business use». Один аккаунт на пользователя, без шаринга пароля
и нового аккаунта после блокировки; нарушение — немедленная приостановка.

#### 3. Arena не является поставщиком моделей

ToS: Arena отдаёт «the raw output of third-party AI Services for comparison purposes only» и не является их поставщиком; Inputs уходят сторонним
AI-сервисам с неясной конфиденциальностью, их условия — на пользователе.

#### 4. Ключевые риски

Нарушение правил → приостановка/удаление аккаунта; нет SLA, лимитов и договора на автоматизацию; действуют условия сторонних AI-сервисов,
конфиденциальность Inputs не гарантируется; проксирование ответов третьим лицам может считаться распространением Output; автоматизацию могут
обнаружить, API и Cloudflare/reCAPTCHA меняются без предупреждения. Полный risk register — [Оценка риска для аккаунтов](#оценка-риска-для-аккаунтов).

#### 5. Что было реализовано

`native/arena.py` с Playwright и cookies `arena-auth-prod-v1.*`; `POST /nextjs-api/stream/create-evaluation`, поток Vercel AI SDK
(`a0:`, `ag:`, `ad:`, `a3:`) и каталог `GET /nextjs-api/model-catalog` с кэшем и статическим fallback; OpenAI-фасад JSON/SSE, alias `arena-ai`,
fallback-цепочки, тесты с mock transport, документация. Подробности — [Реализация в этом форке](#реализация-в-этом-форке).

#### 6. Неофициальные мосты: технически это работает

На 2026-12-03 существуют [CloudWaddie/LMArenaBridge](https://github.com/CloudWaddie/LMArenaBridge),
[deanxv/lmarena2api](https://github.com/deanxv/lmarena2api) и [dongjuthedeveloper/LMArena-Api](https://github.com/dongjuthedeveloper/LMArena-Api) —
OpenAI/Anthropic-совместимые фасады над evaluation API Arena: вход в реальный аккаунт, cookies `arena-auth-prod-v1.0`/`.1` (иногда `__cf_bm`, `_vcrr_*`),
Playwright/Camoufox для Cloudflare Turnstile/reCAPTCHA. Ограничения: нет нативных `tools`/стриминга tool-calls, `max_tokens` и `reasoning_effort`
не передаются; system prompt текстом, история привязана к диалогу; новые диалоги жёстко лимитируются (`Retry-After` до десятков минут); мосты ломаются
при изменениях Cloudflare/API, аккаунт могут заблокировать. Поэтому upstream — `not planned` (код, обходящий защиты и нарушающий ToS, не добавляется),
а в форке — осознанный experimental opt-in.

#### 7. Реализованный вариант «как Qwen»

Код — [`src/freeproxy/native/arena.py`](../src/freeproxy/native/arena.py), тесты — [`tests/test_native_arena.py`](../tests/test_native_arena.py)
и [`tests/test_arena_cookies.py`](../tests/test_arena_cookies.py). Playwright держит страницу `arena.ai`, запросы идут через `page.evaluate`;
отличия от Qwen:

- авторизация **только на cookies**: `arena-auth-prod-v1.0` и `arena-auth-prod-v1.1` (допускается точное имя `arena-auth-prod-v1`); токена в `localStorage` нет;
- reCAPTCHA-токен `chat_submit` через `grecaptcha.enterprise.execute` на каждый вызов; может быть пустым, если `grecaptcha` не загрузился;
- каждый запрос — новый диалог через `POST /nextjs-api/stream/create-evaluation`; payload — UUIDv7 сессии и сообщений, `modelAId` из `/nextjs-api/model-catalog`, текст, `modality: "chat"`;
- ответ — Vercel AI SDK (`a0:"текст"`, `ag:"рассуждение"` и служебные чанки) → OpenAI JSON/SSE; новые диалоги лимитируются агрессивнее обычных сообщений;
- в headless Cloudflare может отдавать `Just a moment...`, а `grecaptcha` — `undefined`; для challenge нужен видимый браузер.

Реализация работает, но экспериментальна, не поддерживает tools и нарушает ToS.

### Реализация в этом форке

#### Что именно реализовано

- **Транспорт.** [`src/freeproxy/native/arena.py`](../src/freeproxy/native/arena.py) — Playwright (Chrome/Chromium), страница `arena.ai`, `fetch` через `page.evaluate`.
- **Авторизация.** Cookies `arena-auth-prod-v1.*` из `secrets/tokens.json`; `has_arena_cookies` требует точное имя `arena-auth-prod-v1` или минимум два числовых чанка (`*.0`, `*.1`, ...).
- **reCAPTCHA.** Токен `chat_submit` через `grecaptcha.enterprise.execute`; при неудаче пустой токен, upstream может ответить `401`/`403`.
- **Стриминг.** Vercel AI SDK; парсер собирает content, reasoning и finish reason; фасад отдаёт OpenAI JSON или SSE с `[DONE]`.
- **Модели.** `GET /nextjs-api/model-catalog` кэшируется 300 с, ошибка — 10 с. Без каталога `/v1/models` отдаёт статический список из 25 моделей, чат по публичному имени получает `503 upstream_unavailable`, UUID принимается напрямую.
- **OpenAI-фасад.** `/v1/models`, `/v1/chat/completions`, `/health`; ошибки `provider_not_configured`, `model_not_found`, `upstream_rate_limited`, `captcha_failed`, `upstream_error`, `upstream_unavailable`.
- **Конфиг и алиасы.** `arena` выключен (`enabled: false`) в `config/providers.json` и `config/providers.docker.json`; локальный
  opt-in — `config/providers.local.json`. Default — `gemini-3.8-flash-high`. Alias `arena-ai`: `arena/gemini-3.8-flash-high` →
  `qwen/qwen3.7-max` → `deepseek/deepseek-chat` (fallback до первого байта). Arena последняя в `auto`, `fast`, `coding`; в
  `reasoning` и `vision` её нет.
- **Лимиты.** `max_rpm: 2`, `max_concurrency: 1`, `max_requests_per_day: 100`, `max_retries: 0`, `timeout_seconds: 600`, `queue_timeout_seconds: 120`.

#### Ограничения

- **Headless и Cloudflare.** `FP_ARENA_HEADLESS` по умолчанию `true`; headless может дать `Just a moment...` и `grecaptcha` = `undefined`. Ручной challenge: `FP_ARENA_HEADLESS=false`; автообхода captcha нет.
- **Лимиты upstream.** Новые диалоги лимитируются агрессивно, `429` и `Retry-After` (до десятков минут) обычны; локальные лимиты квоты не дают.
- **Нет tools.** `supports_tools: false`; при непустом `tools` Arena исключается из target'ов, prompt-shim не отправляется; демо-провайдер вычищает tools сам.
- **Нет `max_tokens`/`reasoning_effort`.** Sampling-параметры не передаются.
- **История.** Новый диалог и один prompt из сообщений на запрос; история не переиспользуется; prompt ограничен 80 000 символов.
- **Idle timeout.** 90 с без SSE-событий — стрим обрывается с `503 upstream_unavailable`; пустой/HTML `200` — SSE-событие `error`.
- **Health.** `/health` и `/readyz` проверяют только наличие cookies `arena-auth-prod-v1.*` без валидности; JWT нет, `expires_at=None`, stale cookies дают `401`/`403`.
- **Хрупкость и аккаунт.** API, cookies, Cloudflare и поток могут меняться, каталог — быть недоступен; доступ запрещён ToS, возможна блокировка. Не production-провайдер и не замена официальному API.

#### Тесты и проверки

- [`tests/test_native_arena.py`](../tests/test_native_arena.py) — парсер Vercel-потока, OpenAI-чанки, ошибки, каталог, payload, non-stream, stream, `503` без cookies, `404` для неизвестной модели, `/v1/models`; `httpx.MockTransport`, `httpx.ASGITransport`, fake transport, сети нет.
- [`tests/test_arena_cookies.py`](../tests/test_arena_cookies.py) — detection cookies, точное имя и числовые чанки, статус checker'а, stale token без cookies.
- [`tests/test_units.py`](../tests/test_units.py) — alias `arena-ai`, порядок fallback, отсутствие Arena в `reasoning`/`vision`; [`tests/test_doctor.py`](../tests/test_doctor.py) — платформа и браузерные зависимости.
- Suite: `uv run python -m pytest -q`. Ручная проверка: non-stream `HTTP 200`, `content="pong"`; stream `HTTP 200` с OpenAI chunks и `[DONE]` на `arena/gemini-3.8-flash-high`.

#### Соответствие acceptance criteria issue #14

| Acceptance criterion | Статус |
|---|---|
| Research doc с выводами и ссылками | ✓ этот документ |
| Решение: реализовать / отложить / not planned | ✓ `implemented (experimental, opt-in) in this fork`; upstream — `not planned` |
| Если реализуем — тесты с mock transport | ✓ `tests/test_native_arena.py`, `tests/test_arena_cookies.py` |
| Docs | ✓ этот документ, [arena-experimental.md](providers/arena-experimental.md), `providers.md`, `opencode.md`, `troubleshooting.md` |
| Конфиг | ✓ `config/providers.json`, `config/providers.docker.json`, alias `arena-ai` |

### Решение

**`implemented (experimental, opt-in)` в этом форке. Upstream остаётся `not planned`.** Issue #14 закрыт PR #50 с research и решением `not planned`
для upstream; experimental-реализация добавлена поверх и upstream-политику не меняет.

Условия: не production и без SLA; только loopback, не в интернет и не к публичному сервису; поставлять `enabled: false`, включать локально через
`config/providers.local.json`; без commercial/resale, зеркалирования и передачи Output третьим лицам; не отправлять секреты, PII и конфиденциальные
данные. Ответственность за ToS и аккаунт — на пользователе; реализация **не ToS-compliant**; при изменении ToS, Cloudflare или внутреннего API
выключить и пересмотреть. Меры — [Рекомендации](#рекомендации).

#### Альтернатива без кода Arena в репозитории

Запустить сторонний мост отдельно и подключить к FreeProxyAPI как обычный OpenAI-совместимый провайдер (пример `local` в [providers.md](providers.md)).
Кода, автоматизирующего защиты Arena, в репозитории нет; ответственность за ToS и аккаунт — на пользователе.

### Альтернативы

Нативные GLM, Qwen, DeepSeek и GigaChat (официальный OpenAI-совместимый API) уже есть ([providers.md](providers.md)). Разумнее добавлять
провайдеров с публичным OpenAI-совместимым API и документированными лимитами: OpenRouter, Groq, Google AI Studio / Gemini OpenAI-compat,
Mistral, Cerebras — как HTTP-провайдер в `config/providers.json` (`base_url`, `api_key` через `${ENV_VAR}`, `auth_mode`, `models`, `max_rpm`)
с тестами `httpx.MockTransport`. В репозитории они **не** интегрированы; это кандидаты.

### Условия пересмотра

Вернуться к официальной интеграции можно при одновременном выполнении условий:

1. Arena публикует официальный API с документацией.
2. Появляется документированная аутентификация (API-ключ или OAuth) для автоматизированных клиентов.
3. ToS явно разрешают автоматизированные запросы и проксирование/передачу ответов третьим лицам.
4. Опубликованы лимиты, streaming и поддержка вызова инструментов.

Реализация **не ждёт** официального API (risk-accepted experiment): при его появлении адаптер заменить HTTP-провайдером или выключить. Upstream:
OpenAI-совместимый API — HTTP-провайдер в `config/providers.json` (образец `local` из [providers.md](providers.md)); несовместимый — нативный
адаптер по образцу `native/giga.py`; тесты `httpx.MockTransport`, обновить `docs/providers.md` и `README.md`.

### Ссылки

Внешние ссылки проверены 2026-12-03; относительные указывают на файлы репозитория. `arena.ai` может отвечать `403` автоматическим
HTTP-клиентам из-за Cloudflare — это ожидаемо.

- [Issue #14](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/issues/14)
- [PR #50](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/pull/50)
- [Arena.ai](https://arena.ai/)
- [Условия использования](https://arena.ai/terms-of-use) — обновление 2026-02-23.
- [FAQ](https://arena.ai/faq)
- [robots.txt](https://arena.ai/robots.txt) — `Disallow: /api/`, `Disallow: /nextjs-api/`.
- [Исходник адаптера](../src/freeproxy/native/arena.py)
- [Тесты адаптера](../tests/test_native_arena.py)
- [Тесты cookies](../tests/test_arena_cookies.py)
- [Конфиг `providers.json`](../config/providers.json)
- [Конфиг `providers.docker.json`](../config/providers.docker.json)
- [Экспериментальный провайдер](providers/arena-experimental.md)
- [CloudWaddie/LMArenaBridge](https://github.com/CloudWaddie/LMArenaBridge)
- [deanxv/lmarena2api](https://github.com/deanxv/lmarena2api)
- [dongjuthedeveloper/LMArena-Api](https://github.com/dongjuthedeveloper/LMArena-Api)

## Исследование: провайдер без авторизации на 5–10 запросов

Нужен демо/fallback-путь для проверки установки шлюза без браузерной авторизации и секретов. Оставлен только Pollinations Classic — выключенный по умолчанию opt-in, не для реальной работы.

> **Дата:** 2026-11-30 · **Обновлено:** 2026-11-30
> **Статус:** заморожено (историческое исследование)
> **Решение:** оставлен только Pollinations Classic как opt-in демо-провайдер; остальные кандидаты — `not planned`.

Связано с issue #15 и пунктом 13 трекера #2.

### Задача

Нужен **только демонстрационный/fallback** путь проверки установки шлюза без браузерной авторизации и секретов. Ограничение шлюза — 5–10 запросов;
upstream может быть либеральнее. Провайдер не должен включаться случайно и использоваться для реальной работы.

### Кандидаты

| Кандидат | Авторизация | Лимиты и стабильность | ToS и приватность | Решение |
|---|---|---|---|---|
| [Pollinations Classic](https://text.pollinations.ai/) | Нет, ключ не нужен | Официальный [OpenAI-совместимый endpoint](https://github.com/pollinations/pollinations/blob/master/APIDOCS.md) `POST /openai`; 1 запрос на IP, не чаще 45 с, до 100 ответов/сутки; сверх лимита `402` (`429` для `HEAD`) с `Retry-After`; best-effort, без SLA, возможное кэширование. | [Terms](https://pollinations.ai/terms), [Privacy](https://pollinations.ai/privacy). Промпты покидают машину, могут логироваться/кэшироваться. | **Реализован** opt-in демо-провайдер; локальный предохранитель 60 запросов/мин и 1000 запросов/день, чтобы клиент не упирался в собственный `429`. |
| [DuckDuckGo AI Chat](https://duckduckgo.com/?ia=chat) | Без входа, но есть внутренний handshake-токен | Публичного Chat Completions API нет; протокол веб-страницы меняется без уведомления. | Web-продукт без публичного API; внутренний endpoint через прокси — риск нарушить ToS. | **Not planned**: нестабильный протокол, неясные ToS. |
| [AI Horde](https://aihorde.net/) | Анонимно с низким приоритетом; нормально — только с API key | Зависит от community-воркеров; нет гарантированного OpenAI-совместимого `/chat/completions` с тем же контрактом SSE/tool calls. | [API docs](https://aihorde.net/api/) описывают квоты и ключи; анонимно даже демо-ответ не гарантирован. | **Not planned**: ключ/очередь, несовместимый контракт. |
| [Cloudflare Workers AI](https://developers.cloudflare.com/workers-ai/), [OpenRouter free](https://openrouter.ai/models?max_price=0), [HF Inference](https://huggingface.co/docs/inference-providers) | Нужны аккаунт и API key | Free tier есть, но «без авторизации» нет; лимиты привязаны к аккаунту. | Официальные ToS; ключ нельзя хранить в репозитории. | **Not planned**: не подходят под критерий «без секретов». |

### Почему Pollinations Classic

- Единственный кандидат с **документированным** OpenAI-совместимым endpoint без ключа: `https://text.pollinations.ai/openai`.
- Модель по умолчанию — `openai-fast` (алиас `openai`), из `GET https://text.pollinations.ai/models`.
- Локальный предохранитель **60 запросов/мин и 1000/день**, `concurrency = 1`: жёсткий лимит 1 запрос/мин давал OpenCode локальный `429`; реальный темп задаёт upstream (не чаще ~45 с).
- Демо-лаунчеры ограничивают анонимного клиента 5 запросами/сутки (`FP_ANONYMOUS_DAILY_REQUESTS=5`); без лаунчера — `1000`; квоту клиентов с ключом не меняют.
- При `402`/`429` шлюз сохраняет `Retry-After` и отдаёт ошибку в OpenAI-формате; `401` — недоступность провайдера и fallback. Клиентские `Authorization`/`X-API-Key` upstream не пересылаются; секретов нет.

### Ограничения и предупреждения

- Сервис **best-effort**: нет SLA, модели и лимиты могут измениться; не основной провайдер.
- Промпты уходят третьей стороне и могут сохраняться/кэшироваться. Не отправляйте секреты, пароли, ключи и персональные данные.
- Локальный предохранитель не отменяет квоту upstream: при `402`/`429` запрос завершится ошибкой с подсказкой.
- Новый API на `https://gen.pollinations.ai` требует ключ `sk_*` и в демо **не используется**.

### Включение

Провайдер поставляется с `"enabled": false`. Явный opt-in:

```dotenv
FP_DEMO_PROVIDER=true
```

Модель доступна как `pollinations/openai-fast`. Подробности: [providers.md](providers.md#pollinations-classic-демо-провайдер).

## Новые провайдеры: исследование доступности в России

Какие провайдеры подходят форку для работы из России без VPN и зарубежных платёжных инструментов. GigaChat и YandexGPT реализованы, Arena осталась experimental, остальные — `not planned`.

> **Дата:** 2026-12-07 · **Обновлено:** 2026-12-07
> **Статус:** заморожено (историческое исследование)
> **Решение:** GigaChat и YandexGPT реализованы, Arena — experimental; остальные кандидаты — `not planned`.

Связано с issue #10 и трекером #2.

### Задача: доступность из России

Для #10 нужно было создать под-issues по кандидатам из трекера #2. Фильтр форка: работа из России без VPN и зарубежных платёжных инструментов
(или рабочий бесплатный tier). Документ фиксирует, какие кандидаты проходят фильтр и почему.

### Краткий вывод по кандидатам

| Кандидат | Доступ из РФ | API | Решение |
|---|---|---|---|
| GigaChat | Да | Официальный, OpenAI-совместимый | Реализован (#4) |
| YandexGPT | Да | Официальный, Chat Completions + Responses | Реализован HTTP (#129) |
| Cloudflare Workers AI | Ограниченно | Официальный, OpenAI-совместимый | Not planned до стабильного доступа |
| OpenRouter free | Нет | Официальный, OpenAI-совместимый | Not planned |
| Hugging Face Inference | Нестабильно | Router, chat-only | Not planned |
| DuckDuckGo AI Chat | Да (web) | Публичного API нет | Not planned (#15) |
| Pollinations | Нестабильно | Demo, OpenAI-совместимый | Уже demo (#15), проверять вручную |
| Arena.ai | Доступ есть, API нет | Нет | Experimental (#14) |

### YandexGPT (Yandex AI Studio)

#### Подтверждено

- OpenAI-совместимые Chat Completions и Responses API; base URL из консоли AI Studio (`https://llm.api.cloud.yandex.net/v1`, в примерах — `YANDEX_AI_ENDPOINT + "/v1"`).
- Auth: API-ключ (`Authorization: Api-Key <key>`), folder ID через заголовки `OpenAI-Project`/`x-project` (также `x-folder-id` или `project`); IAM-токен тоже поддерживается.
- Модели: `gpt://<folder_id>/<model>`; примеры — `yandexgpt-5.1`, `yandexgpt-5`, `aliceai-llm`, `aliceai-llm-flash`; список — в консоли; YandexGPT Lite 5 отключён 15.11.2026.
- Streaming SSE, tools/function calling, `parallel_tool_calls`, `tool_choice`, `response_format`; `reasoning_effort` зависит от модели.
- Данные в РФ, 152-ФЗ; логирование отключается (`x-data-logging-enabled: false`).
- Платно: пробный грант новым аккаунтам (4000 ₽ / 60 дней), постоянного бесплатного тарифа нет; оплата картой РФ.

#### Ограничения YandexGPT

- YandexGPT — текстовая модель, изображения на вход не принимает. В AI Studio для image input есть отдельная Qwen3.6, для генерации — Alice AI ART; поэтому `supports_vision: false`.
- Лимиты зависят от модели и аккаунта: sync concurrency 10, квоты токенов в минуту; сверх квоты — `429`. Нужны консервативные `max_rpm` и `max_concurrency`.
- `auth_mode: api-key` добавлен в HTTP-слой; native adapter для `Api-Key` не нужен. Model URI требует folder ID; gateway подставляет его из env, клиент видит `yandex/<model>`.

#### Интеграция

- Реализован HTTP-провайдер `yandex` (namespace `yandex/...`) поверх OpenAI-совместимого endpoint; native adapter не требуется. Env: `YANDEX_API_KEY`, `YANDEX_FOLDER_ID`; в `config/providers.json` только `${ENV}`-подстановки.
- Тесты: `httpx.MockTransport` — auth header, model URI, SSE, tools, `401`/`403`/`429`; реальные запросы только в ручном чек-листе.

### Почему остальные not planned

#### Cloudflare Workers AI

OpenAI-совместимый endpoint и free tier 10 000 Neurons/день без карты — плюс. Но с 09.06.2025 российские ISP троттлят Cloudflare;
Cloudflare официально сообщила, что не может восстановить надёжный доступ для пользователей из РФ
([blog](https://blog.cloudflare.com/russian-internet-users-are-unable-to-access-the-open-internet)). Платные тарифы оплачиваются только через посредников.
Нестабильный транспорт; вернуться при изменении условий.

#### OpenRouter free

По сообщениям пользователей и проверкам из РФ, с 11.05.2026 OpenRouter остановил оплату для российских аккаунтов, а с 27.06.2026 запросы
с российских IP получают `403`. Официального заявления нет, но риск повторяемости высокий. Not planned до официального восстановления доступа.

#### Hugging Face Inference

Доступ из РФ нестабилен, платные тарифы и Inference Providers требуют зарубежную карту; по данным на декабрь 2026 бесплатные аккаунты
не получают ежемесячные кредиты. Not planned.

#### DuckDuckGo AI Chat, Pollinations, Arena.ai

- DuckDuckGo AI Chat доступен из РФ, но публичного API нет; внутренний web-протокол нестабилен и может нарушать ToS. Разобран в #15.
- Pollinations уже demo-провайдер (#15); доступ из РФ нестабилен/по отдельным сообщениям ограничен, поэтому не основной. Проверять вручную при каждом релизе.
- Arena.ai не имеет официального API, а ToS запрещает автоматизированный доступ; остаётся experimental opt-in (#14), не стабильный провайдер.

### Что это значит для #2

Новый provider-issue — YandexGPT (#129). #3–#15 и #129 связаны с #2 как sub-issues; в #2 добавлен список ссылок.
Cloudflare/OpenRouter/HF/DuckDuckGo/Pollinations/Arena зафиксированы как not planned/experimental; пересмотр — при изменении доступа или оплаты.

### Источники

- Yandex AI Studio: <https://yandex.cloud/ru/docs/ai-studio/> · [Chat Completions](https://yandex.cloud/ru/docs/ai-studio/chat) · [function calling](https://yandex.cloud/ru/docs/ai-studio/operations/generation/completions-function)
- Yandex limits: <https://yandex.cloud/ru/docs/ai-studio/concepts/limits> · pricing: <https://yandex.cloud/ru/docs/ai-studio/pricing>
- Cloudflare: [OpenAI-compatible](https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/) · [о доступе из РФ](https://blog.cloudflare.com/russian-internet-users-are-unable-to-access-the-open-internet)
- OpenRouter limits: <https://openrouter.ai/docs/api-reference/limits> · Hugging Face Inference Providers: <https://huggingface.co/docs/inference-providers>
- DuckDuckGo AI Chat / Pollinations / Arena: #15, #14 и [demo-research](research.md#исследование-провайдер-без-авторизации-на-510-запросов), [arena-research](research.md#arenaai--исследование-провайдера).
