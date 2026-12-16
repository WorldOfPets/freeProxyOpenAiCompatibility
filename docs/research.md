# Исследования провайдеров

## Arena.ai — исследование провайдера

Arena.ai — платформа сравнения и рейтинга AI-моделей, а не поставщик
inference-доступа. Публичного API нет, ToS запрещают автоматизацию; в этом
форке провайдер добавлен только как experimental opt-in с высоким риском для
аккаунта.

> **Дата:** 2026-12-01 · **Обновлено:** 2026-12-03
> **Статус документа:** заморожено (историческое исследование)
> **Решение:** upstream `not planned`; в этом форке провайдер реализован как
> experimental opt-in.

- **Задача:** [#14](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/issues/14)
- **PR исследования:** [#50](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/pull/50)
- **Связанный трекер:** [#2](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/issues/2)
- **Реализация в форке:** [arena-experimental.md](providers/arena-experimental.md)

### Краткий вывод

`arena.ai` — чат «модель против модели», голосование и таблицы лидеров. Публичного self-serve API, API-ключей и документации нет; early-access Max Router API не является публичным документированным API для автоматизированных клиентов.

ToS (обновление **2026-02-23**) запрещают программный и автоматизированный доступ, автозапросы, scraping и коммерческое использование ответов (Output), а также передачу доступа третьим лицам. Технически подключение **возможно** через неофициальные мосты и браузерные адаптеры с реальным аккаунтом и cookies сессии; в этом форке такой адаптер реализован как experimental opt-in. Это обратный инжиниринг приватных endpoint'ов, поэтому доступ **не становится ToS-compliant** от того, что технически работает.

**Итог:** upstream — `not planned`; в этом форке — `implemented (experimental, opt-in)`. Остаточный риск для аккаунта — **высокий**, см. [Оценку риска для аккаунтов](#оценка-риска-для-аккаунтов).

### Матрица проверки

Шкала риска: низкий / средний / высокий. Риск указан для аккаунта Arena, а не для доступности функции.

| Критерий | Результат | Реализация в форке | Риск для аккаунта |
|---|---|---|---|
| Официальный публичный API | Не обнаружен. Early-access Max Router API не является публичным self-serve API | Не используется | Высокий |
| Документация API / SDK | Отсутствует | Нет | Средний |
| Аутентификация для API | API-ключей нет; только аккаунт на сайте | Cookies сессии `arena-auth-prod-v1.*` через Playwright | Высокий |
| Потоковая передача (SSE) | Не документирована | Разбор потока Vercel AI SDK и выдача OpenAI SSE | Средний |
| Вызов инструментов (tool calling) | Не документирован | `supports_tools: false`; запросы с непустым `tools` в Arena не маршрутизируются | Низкий (функциональное ограничение) |
| Опубликованные лимиты запросов | Отсутствуют; нет SLA для автоматизированных запросов | Локальные `max_rpm: 2`, `max_concurrency: 1`, `max_requests_per_day: 100`, `max_retries: 0` | Высокий |
| Автоматизированный доступ по условиям использования | **Запрещён** | Opt-in адаптер с браузерной сессией | Высокий |
| Использование ответов (Output) | Личное или внутреннее деловое использование; коммерческое использование и распространение запрещены | Только локальный шлюз, без публикации и перепродажи | Высокий |
| Риск для аккаунта | Высокий: приостановка или удаление за нарушение правил | Изолированный экспериментальный режим, ручные проверки | Высокий |
| `robots.txt` | `Disallow: /api/`, `Disallow: /nextjs-api/` | Используются `/nextjs-api/*` | Высокий |
| Каталог моделей | Публичный `GET /nextjs-api/model-catalog` без авторизации | Кэш 300 с; `/v1/models` — статический fallback; чат по публичному имени при недоступном каталоге — `503` (UUID принимается) | Средний |
| Коммерческое использование / перепродажа | Запрещены | Не поддерживаются; для дистрибутива рекомендуется `enabled: false` | Высокий |

### Оценка риска для аккаунтов

Оценка для владельца аккаунта Arena и не зависит от качества кода: даже рабочий клиент остаётся автоматизированным доступом, который ToS запрещает.

| Риск | Likelihood | Impact | Residual | Меры снижения |
|---|---|---|---|---|
| Приостановка или удаление аккаунта Arena | Высокая | Высокий | **Высокий** | Выделенный аккаунт в рамках правила «один аккаунт на пользователя»; локальный запуск; остановка при `401`/`403`; не создавать новый аккаунт после блокировки |
| Жёсткие лимиты на новые диалоги (`429`, `Retry-After` до десятков минут) | Высокая | Средний | **Высокий** | `max_rpm: 2`, `max_concurrency: 1`, `max_retries: 0`, очередь и backoff; уважать `Retry-After`; не ретраить штурмом |
| Cloudflare / reCAPTCHA блокирует автоматический запуск | Высокая | Средний | **Средний** | `FP_ARENA_HEADLESS=false` для шлюза; ручное прохождение challenge; повторный login; не автоматизировать captcha |
| Утечка cookies или сессии Arena | Средняя | Высокий | **Средний** | `secrets/` не коммитить и не логировать; local-only; отдельный профиль; очистка; ротация сессии |
| Изменение внутреннего API или формата потока | Высокая | Средний | **Средний** | Тесты парсера и каталога; статический fallback моделей; быстрый disable; fallback-цепочка `arena-ai` |
| Данные уходят третьим AI-сервисам | Высокая | Высокий | **Высокий** | Не отправлять секреты, PII и конфиденциальные данные; минимизировать prompt; удалять историю |
| Нарушение ToS или закона; commercial/resale | Высокая | Высокий | **Высокий** | Только personal/internal use; без продажи, resale, публичного сервиса и зеркалирования |
| Шаринг аккаунта, несколько аккаунтов, обход ban | Средняя | Высокий | **Высокий** | Один аккаунт на пользователя; не делиться паролем; не создавать аккаунт после блокировки |
| Детекция автоматизации | Средняя | Высокий | **Высокий** | Низкая частота, один запрос за раз, ручной challenge, без stealth-обхода |
| Распространение или зеркалирование Output | Высокая | Высокий | **Высокий** | Не публиковать ответы и не отдавать третьим лицам; только локально; не коммерциализировать |

#### Остаточный риск

**Высокий.** Автоматизированный доступ нельзя сделать ToS-compliant без официального разрешения Arena. Лимиты, выделенный аккаунт, local-only и ручной challenge уменьшают вероятность обнаружения и масштаб последствий, но не дают разрешения и не снимают юридический риск. Снизить его может только официальный API и изменение условий.

#### Рекомендации

- **Аккаунт и локальность.** Один выделенный аккаунт на пользователя; только
  loopback, не выставлять в интернет и не подключать к публичному сервису.
- **Секреты и данные.** Не коммитить cookies, `secrets/tokens.json`, профиль и
  логи; не отправлять секреты, PII и конфиденциальный контент (Inputs уходят
  сторонним AI-сервисам).
- **Использование.** Только personal/internal use; без commercial/resale,
  публикации, зеркалирования и передачи Output третьим лицам.
- **Лимиты и challenge.** Держать `max_rpm: 2`, `max_concurrency: 1`, без
  авторетраев, уважать `Retry-After`; Cloudflare/reCAPTCHA проходить вручную,
  без обхода captcha и stealth-автоматизации.
- **Остановка и очистка.** При повторных `401`/`403`, `429` или изменении
  upstream выключать провайдер; после эксперимента удалить cookies, профиль и
  файлы (`freeproxy-auth clear --provider arena --yes`).
- **Мониторинг и дистрибуция.** Следить за ToS, FAQ, `robots.txt` и внутренним
  API; поставлять с `enabled: false` (так в `config/providers.json` и
  `config/providers.docker.json`), включение — локальный opt-in через
  `config/providers.local.json`.

### Детали

#### 1. Официального публичного API нет

На сайте нет документации API, ключей, OAuth или SDK; `/docs` отдаёт клиентское приложение. Endpoint'ы `/api/` и `/nextjs-api/` закрыты в `robots.txt`. В FAQ работа с предприятиями и разработчиками упоминается только в контексте оценки моделей (evaluations), а не публичного API генерации. Early access Max Router API вывод не меняет.

#### 2. Условия использования запрещают автоматизацию

ToS (Arena Intelligence, Inc.; обновление **2026-02-23**) запрещают: «access the
Services through programmatic or automated means or automatically query the
Services»; использование «spiders, robots, scrapers, crawlers, avatars, data
mining tools, or the like» для извлечения данных; «license, sell, rent, lease,
transfer, assign, reproduce, mirror, distribute, host, otherwise commercially
exploit, or cause, authorize, or pay others to access the Service, the Output, or
any portion of the foregoing». Раздел 1 ограничивает использование «solely to
personal or internal business use».

ToS также устанавливают один аккаунт на пользователя, запрещают делиться
аккаунтом и паролем, создавать новый аккаунт после блокировки, и разрешают
компании немедленно приостановить или прекратить доступ при нарушении без
предварительного уведомления.

#### 3. Arena не является поставщиком моделей

ToS указывают, что Arena отдаёт «the raw output of third-party AI Services for
comparison purposes only» и не является поставщиком этих AI-сервисов или их
ответов. ToS допускают мониторинг Content и передачу Inputs сторонним
AI-сервисам с неясной конфиденциальностью; ответственность за их условия и
отправленные данные лежит на пользователе.

#### 4. Ключевые риски

- Нарушение правил даёт право немедленно приостановить или прекратить доступ; возможны удаление аккаунта и потеря данных.
- Нет публичного SLA, лимитов и договора на автоматизированные запросы.
- Действуют условия сторонних AI-сервисов; конфиденциальность Inputs не гарантируется.
- Проксирование ответов третьим лицам может квалифицироваться как распространение Output.
- Автоматизация может быть обнаружена; API и Cloudflare/reCAPTCHA могут измениться без предупреждения.
- Полный risk register — [Оценка риска для аккаунтов](#оценка-риска-для-аккаунтов).

#### 5. Что было реализовано

- нативный провайдер `native/arena.py` с Playwright, cookies `arena-auth-prod-v1.*` из `secrets/tokens.json`, запросы через `page.evaluate(fetch(...))` внутри `arena.ai`;
- reCAPTCHA-токен `chat_submit` best-effort, ручной Cloudflare/reCAPTCHA;
- `POST /nextjs-api/stream/create-evaluation`, разбор потока Vercel AI SDK (`a0:`, `ag:`, `ad:`, `a3:`), каталог `GET /nextjs-api/model-catalog` с кэшем и статическим fallback;
- OpenAI-совместимый фасад JSON/SSE, alias `arena-ai`, fallback-цепочки, тесты с mock transport и документация.

Подробности — [Реализация в этом форке](#реализация-в-этом-форке).

#### 6. Неофициальные мосты: технически это работает

На 2026-12-03 существуют [CloudWaddie/LMArenaBridge](https://github.com/CloudWaddie/LMArenaBridge), [deanxv/lmarena2api](https://github.com/deanxv/lmarena2api) и [dongjuthedeveloper/LMArena-Api](https://github.com/dongjuthedeveloper/LMArena-Api) — OpenAI/Anthropic-совместимые фасады над evaluation API Arena. Типовая схема: вход в реальный аккаунт в браузере; мост забирает cookies `arena-auth-prod-v1.0`/`.1` (иногда `__cf_bm`, `_vcrr_*`), использует Playwright/Camoufox для Cloudflare Turnstile/reCAPTCHA и вызывает внутренний API.

Ограничения подхода:

- нет нативных `tools`, `tool_choice` и стриминга tool-calls; `max_tokens` и `reasoning_effort` не передаются;
- system prompt идёт обычным текстом, история привязана к диалогу Arena;
- новые диалоги жёстко лимитируются (`Retry-After` до десятков минут);
- мосты ломаются при изменениях Cloudflare, авторизации и внутреннего API; аккаунт может быть заблокирован.

Поэтому upstream выбрал `not planned`: код, который автоматически обходит защиты и нарушает ToS, в upstream не добавляется. В этом форке реализации — осознанный experimental opt-in с принятием риска.

#### 7. Реализованный вариант «как Qwen»

Код — [`src/freeproxy/native/arena.py`](../src/freeproxy/native/arena.py), тесты — [`tests/test_native_arena.py`](../tests/test_native_arena.py) и [`tests/test_arena_cookies.py`](../tests/test_arena_cookies.py). Playwright держит страницу `arena.ai`, запросы идут через `page.evaluate`. Отличия от Qwen:

- авторизация **только на cookies**: `arena-auth-prod-v1.0` и `arena-auth-prod-v1.1` (допускается точное имя `arena-auth-prod-v1`); токена в `localStorage` нет;
- reCAPTCHA-токен `chat_submit` через `grecaptcha.enterprise.execute` запрашивается на каждый вызов и может быть пустым, если `grecaptcha` не загрузился;
- каждый запрос создаёт новый диалог через `POST /nextjs-api/stream/create-evaluation`; продолжение не используется;
- payload: UUIDv7 сессии и сообщений, `modelAId` из `/nextjs-api/model-catalog`, текст сообщения, `modality: "chat"`;
- ответ — Vercel AI SDK (`a0:"текст"`, `ag:"рассуждение"` и служебные чанки), адаптер переупаковывает его в OpenAI JSON/SSE;
- новые диалоги лимитируются агрессивнее обычных сообщений; в headless Cloudflare может отдавать `Just a moment...`, а `grecaptcha` — `undefined`; для challenge нужен видимый браузер.

Нужен отдельный адаптер с cookie-авторизацией, reCAPTCHA-токеном, парсером Arena и управлением сессиями. Реализация работает, но остаётся экспериментальной, не поддерживает tools и нарушает ToS.

### Реализация в этом форке

#### Что именно реализовано

- **Транспорт.**
  [`src/freeproxy/native/arena.py`](../src/freeproxy/native/arena.py)
  запускает Playwright (Chrome/Chromium), держит страницу `arena.ai` и
  выполняет `fetch` через `page.evaluate`.
- **Авторизация.** Cookies `arena-auth-prod-v1.*` из `secrets/tokens.json`;
  `has_arena_cookies` требует точное имя `arena-auth-prod-v1` или минимум два
  числовых чанка (`*.0`, `*.1`, ...).
- **reCAPTCHA.** Токен `chat_submit` через `grecaptcha.enterprise.execute`; при
  неудаче — пустой токен, upstream может ответить `401`/`403`.
- **Стриминг.** Поток Vercel AI SDK; парсер собирает content, reasoning и
  finish reason; фасад отдаёт OpenAI JSON или SSE с `[DONE]`.
- **Модели.** `GET /nextjs-api/model-catalog` кэшируется на 300 с, неудачный
  запрос — на 10 с. Пока каталог недоступен, `/v1/models` отдаёт статический
  список из 25 моделей, чат с публичным именем получает `503
  upstream_unavailable`, UUID принимается напрямую.
- **OpenAI-фасад.** `/v1/models`, `/v1/chat/completions`, `/health`; ошибки
  `provider_not_configured`, `model_not_found`, `upstream_rate_limited`,
  `captcha_failed`, `upstream_error`, `upstream_unavailable`.
- **Конфиг и алиасы.** В `config/providers.json` и
  `config/providers.docker.json` `arena` выключен (`enabled: false`); локальный
  opt-in — `config/providers.local.json`. Default — `gemini-3.8-flash-high`.
  Alias `arena-ai`: `arena/gemini-3.8-flash-high` → `qwen/qwen3.7-max` →
  `deepseek/deepseek-chat` (fallback до первого байта). Arena последняя в
  `auto`, `fast`, `coding`; в `reasoning` и `vision` её нет.
- **Лимиты.** `max_rpm: 2`, `max_concurrency: 1`, `max_requests_per_day: 100`,
  `max_retries: 0`, `timeout_seconds: 600`, `queue_timeout_seconds: 120`.

#### Ограничения

- **Headless и Cloudflare.** `FP_ARENA_HEADLESS` по умолчанию `true`; в
  headless Cloudflare может показывать `Just a moment...`, а `grecaptcha` быть
  `undefined`. Для ручного challenge: `FP_ARENA_HEADLESS=false`. Автоматического
  обхода captcha нет.
- **Лимиты upstream.** Создание диалогов лимитируется агрессивно; `429` и
  `Retry-After` (до десятков минут) — обычный сценарий. Локальные лимиты не
  дают квоты.
- **Нет tools.** `supports_tools: false`; gateway исключает Arena из target'ов
  при непустом `tools`; prompt-shim в Arena не отправляется. Демо-провайдер,
  наоборот, вычищает tools сам.
- **Нет `max_tokens`/`reasoning_effort`.** Sampling-параметры не передаются.
- **История.** Один prompt из сообщений и новый диалог на каждый запрос;
  история не переиспользуется. Prompt ограничен 80 000 символов.
- **Idle timeout.** 90 с без SSE-событий обрывают стрим с
  `503 upstream_unavailable`; пустой/HTML `200` отдаётся как SSE-событие
  `error`.
- **Health.** `/health` и `/readyz` проверяют только наличие cookies
  `arena-auth-prod-v1.*`, без валидности. JWT нет, `expires_at=None`; stale
  cookies дают `401`/`403` на запросе.
- **Хрупкость и аккаунт.** API, cookies, Cloudflare и формат потока могут
  меняться; каталог может быть недоступен. Автоматизированный доступ запрещён
  ToS; возможна блокировка. Не production-провайдер и не замена официальному
  API.

#### Тесты и проверки

- [`tests/test_native_arena.py`](../tests/test_native_arena.py) — парсер
  Vercel-потока, OpenAI-чанки, ошибки, каталог, payload, non-stream, stream,
  `503` без cookies, `404` для неизвестной модели, `/v1/models`. Используются
  `httpx.MockTransport`, `httpx.ASGITransport` и fake transport; сети нет.
- [`tests/test_arena_cookies.py`](../tests/test_arena_cookies.py) — detection
  cookies, точное имя и числовые чанки, статус checker'а, stale token без
  cookies.
- [`tests/test_units.py`](../tests/test_units.py) — alias `arena-ai`, порядок
  fallback, отсутствие Arena в `reasoning`/`vision`.
- [`tests/test_doctor.py`](../tests/test_doctor.py) — платформа и браузерные
  зависимости.
- Полный suite: `uv run python -m pytest -q`. Ручная проверка: non-stream
  `HTTP 200`, `content="pong"`; stream `HTTP 200` с OpenAI chunks и `[DONE]` на
  `arena/gemini-3.8-flash-high`.

#### Соответствие acceptance criteria issue #14

| Acceptance criterion | Статус |
|---|---|
| Research doc с выводами и ссылками | ✓ этот документ |
| Решение: реализовать / отложить / not planned | ✓ `implemented (experimental, opt-in) in this fork`; upstream — `not planned` |
| Если реализуем — тесты с mock transport | ✓ `tests/test_native_arena.py`, `tests/test_arena_cookies.py` |
| Docs | ✓ этот документ, [arena-experimental.md](providers/arena-experimental.md), `providers.md`, `opencode.md`, `troubleshooting.md` |
| Конфиг | ✓ `config/providers.json`, `config/providers.docker.json`, alias `arena-ai` |

### Решение

**`implemented (experimental, opt-in)` в этом форке. Upstream остаётся `not planned`.**

Issue #14 закрыт PR #50 с research-документом и решением `not planned` для upstream. Экспериментальная реализация добавлена поверх и не меняет upstream-политику.

Условия эксплуатации:

- не публиковать как production и не полагаться на SLA; не выставлять шлюз в интернет и не подключать к публичному сервису; поставлять `enabled: false`, включение — локальный opt-in через `config/providers.local.json`;
- не использовать для commercial/resale, зеркалирования и передачи Output третьим лицам; не отправлять секреты, PII и конфиденциальные данные;
- ответственность за ToS и риск для аккаунта несёт пользователь; реализация **не является ToS-compliant**; при изменении ToS, Cloudflare или внутреннего API провайдер выключить и пересмотреть решение.

Меры снижения риска — [Рекомендации](#рекомендации).

#### Альтернатива без кода Arena в репозитории

Запустить сторонний мост отдельно и подключить к FreeProxyAPI как обычный OpenAI-совместимый провайдер (пример `local` в [providers.md](providers.md)). Кода, автоматизирующего защиты Arena, в репозитории нет; ответственность за ToS и аккаунт несёт пользователь.

### Альтернативы

Уже поддерживаются нативные GLM, Qwen и DeepSeek, GigaChat — по официальному OpenAI-совместимому API ([providers.md](providers.md)). Разумнее расширяться провайдерами с публичным OpenAI-совместимым API и документированными лимитами: OpenRouter, Groq, Google AI Studio / Gemini OpenAI-compat, Mistral, Cerebras. Они добавляются как обычный HTTP-провайдер в `config/providers.json` (`base_url`, `api_key` через `${ENV_VAR}`, `auth_mode`, `models`, `max_rpm`) и тестируются через `httpx.MockTransport`. В репозитории они **не** интегрированы; это кандидаты.

### Условия пересмотра

Вернуться к официальной интеграции можно при одновременном выполнении условий:

1. Arena публикует официальный API с документацией.
2. Появляется документированная аутентификация (API-ключ или OAuth) для автоматизированных клиентов.
3. ToS явно разрешают автоматизированные запросы и проксирование/передачу ответов третьим лицам.
4. Опубликованы лимиты, streaming и поддержка вызова инструментов.

Текущая реализация **не ждёт** официального API: это risk-accepted experiment. Если API появится, адаптер заменить обычным HTTP-провайдером или выключить. Для upstream: OpenAI-совместимый API — обычный HTTP-провайдер в `config/providers.json` (по образцу `local` из [providers.md](providers.md)); несовместимый — нативный адаптер по образцу `native/giga.py`; тесты с `httpx.MockTransport`, обновление `docs/providers.md` и `README.md`.

### Ссылки

Внешние ссылки проверены 2026-12-03; относительные указывают на файлы этого репозитория. `arena.ai` может отвечать `403` автоматическим HTTP-клиентам из-за Cloudflare — это ожидаемо.

- [Issue #14](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/issues/14) — исходная задача исследования.
- [PR #50](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/pull/50) — research-документ и решение `not planned` для upstream.
- [Arena.ai](https://arena.ai/) — платформа и таблицы лидеров.
- [Условия использования](https://arena.ai/terms-of-use) — запрет автоматизированного доступа и ограничения на ответы (обновление 2026-02-23).
- [FAQ](https://arena.ai/faq) — описание сервиса и направления оценки моделей.
- [robots.txt](https://arena.ai/robots.txt) — `Disallow: /api/`, `Disallow: /nextjs-api/`.
- [Исходник адаптера](../src/freeproxy/native/arena.py).
- [Тесты адаптера](../tests/test_native_arena.py).
- [Тесты cookies](../tests/test_arena_cookies.py).
- [Конфиг `providers.json`](../config/providers.json).
- [Конфиг `providers.docker.json`](../config/providers.docker.json).
- [Экспериментальный провайдер](providers/arena-experimental.md).
- [CloudWaddie/LMArenaBridge](https://github.com/CloudWaddie/LMArenaBridge) — неофициальный OpenAI/Anthropic-совместимый мост.
- [deanxv/lmarena2api](https://github.com/deanxv/lmarena2api) — неофициальный прокси с cookie-пулом.
- [dongjuthedeveloper/LMArena-Api](https://github.com/dongjuthedeveloper/LMArena-Api) — неофициальный прокси.

## Исследование: провайдер без авторизации на 5–10 запросов

Нужен демо/fallback-путь для проверки установки шлюза без браузерной авторизации и секретов. Оставлен только Pollinations Classic — выключенный по умолчанию opt-in, не для реальной работы.

> **Дата:** 2026-11-30 · **Обновлено:** 2026-11-30
> **Статус:** заморожено (историческое исследование)
> **Решение:** оставлен только Pollinations Classic как opt-in демо-провайдер; остальные кандидаты — `not planned`.

Связано с issue #15 и пунктом 13 трекера #2.

### Задача

Нужен **только демонстрационный/fallback** путь для проверки установки шлюза без браузерной авторизации и секретов. Ограничение шлюза — 5–10 запросов; upstream может быть либеральнее. Провайдер не должен включаться случайно и использоваться для реальной работы.

### Кандидаты

| Кандидат | Авторизация | Лимиты и стабильность | ToS и приватность | Решение |
|---|---|---|---|---|
| [Pollinations Classic](https://text.pollinations.ai/) | Нет, ключ не нужен | Официальный [OpenAI-совместимый endpoint](https://github.com/pollinations/pollinations/blob/master/APIDOCS.md) `POST /openai`; один запрос на IP одновременно, не чаще 45 с, до 100 ответов в сутки; сверх лимита `402` (или `429` для `HEAD`) с `Retry-After`. best-effort, без SLA, результаты могут кэшироваться. | [Terms](https://pollinations.ai/terms), [Privacy](https://pollinations.ai/privacy). Публичный сервис: промпты покидают машину и могут логироваться/кэшироваться. | **Реализован** как opt-in демо-провайдер; локальный предохранитель 60 запросов/мин и 1000 запросов/день, чтобы клиент не упирался в собственный `429`. |
| [DuckDuckGo AI Chat](https://duckduckgo.com/?ia=chat) | Нет входа в аккаунт, но есть внутренний handshake-токен | Нет документированного публичного Chat Completions API; протокол веб-страницы меняется без уведомления. | Публичный web-продукт без публичного API; использование внутреннего endpoint через прокси — риск нарушить ToS. | **Not planned**: нестабильный протокол и неясные ToS. |
| [AI Horde](https://aihorde.net/) | Анонимный режим с низким приоритетом; для нормального доступа нужен API key | Ответы зависят от community-воркеров; нет гарантированного OpenAI-совместимого `/chat/completions` с тем же контрактом SSE/tool calls. | [API docs](https://aihorde.net/api/) описывают квоты и ключи; анонимный доступ не гарантирует даже демо-ответа. | **Not planned**: ключ/очередь и несовместимый контракт. |
| [Cloudflare Workers AI](https://developers.cloudflare.com/workers-ai/), [OpenRouter free](https://openrouter.ai/models?max_price=0), [HF Inference](https://huggingface.co/docs/inference-providers) | Нужен аккаунт и API key | Free tier есть, но «без авторизации» нет; лимиты привязаны к аккаунту. | Официальные ToS; ключ нельзя хранить в репозитории. | **Not planned**: не подходят под критерий «без секретов». |

### Почему Pollinations Classic

- Единственный кандидат с **документированным** OpenAI-совместимым endpoint'ом без ключа: `https://text.pollinations.ai/openai`.
- Модель по умолчанию — `openai-fast` (алиас `openai`), из `GET https://text.pollinations.ai/models`.
- В локальном конфиге мягкий предохранитель **60 запросов/мин и 1000 запросов/день**, `concurrency = 1`. Жёсткий лимит 1 запрос/мин давал OpenCode локальный `429`; реальный темп задаёт upstream (не чаще ~45 с).
- Демо-лаунчеры ограничивают анонимного клиента 5 запросами/сутки (`FP_ANONYMOUS_DAILY_REQUESTS=5`); без лаунчера действует `1000`. Квоту клиентов с ключом лаунчеры не меняют.
- При `402`/`429` шлюз сохраняет `Retry-After` и отдаёт ошибку в OpenAI-формате; `401` считается недоступностью провайдера и уходит в fallback. Клиентские `Authorization`/`X-API-Key` upstream не пересылаются; секретов в конфиге нет.

### Ограничения и предупреждения

- Сервис **best-effort**: нет SLA, модели и лимиты могут измениться; не основной провайдер.
- Промпты уходят третьей стороне и могут сохраняться/кэшироваться. Не отправляйте секреты, пароли, ключи и персональные данные.
- Локальный предохранитель не отменяет квоту upstream: при `402`/`429` запрос завершится ошибкой с подсказкой.
- Новый API на `https://gen.pollinations.ai` требует ключ `sk_*` и в этом демо **не используется**.

### Включение

Провайдер поставляется с `"enabled": false`. Явный opt-in:

```dotenv
FP_DEMO_PROVIDER=true
```

Модель доступна как `pollinations/openai-fast`. Подробности: [providers.md](providers.md#pollinations-classic-демо-провайдер).

## Новые провайдеры: исследование доступности в России

Какие провайдеры подходят форку для работы из России без VPN и зарубежных платёжных инструментов. GigaChat и YandexGPT реализованы, Arena осталась experimental, остальные кандидаты — `not planned`.

> **Дата:** 2026-12-07 · **Обновлено:** 2026-12-07
> **Статус:** заморожено (историческое исследование)
> **Решение:** GigaChat и YandexGPT реализованы, Arena — experimental; остальные кандидаты — `not planned`.

Связано с issue #10 и трекером #2.

### Задача: доступность из России

Для #10 нужно было создать под-issues по кандидатам из трекера #2. Фильтр форка: провайдер должен работать из России без VPN и без зарубежных платёжных инструментов (или иметь рабочий бесплатный tier). Документ фиксирует, какие кандидаты проходят фильтр и почему.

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
- Auth: API-ключ (`Authorization: Api-Key <key>`), folder ID через заголовки `OpenAI-Project`/`x-project` (также встречаются `x-folder-id` или `project`); IAM-токен тоже поддерживается.
- Модели: `gpt://<folder_id>/<model>`; примеры — `yandexgpt-5.1`, `yandexgpt-5`, `aliceai-llm`, `aliceai-llm-flash`. Актуальный список — в консоли; YandexGPT Lite 5 отключён 15.11.2026.
- Streaming SSE, tools/function calling, `parallel_tool_calls`, `tool_choice`, `response_format`; `reasoning_effort` зависит от модели.
- Данные в РФ, 152-ФЗ; логирование можно отключить (`x-data-logging-enabled: false`).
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

OpenAI-совместимый endpoint и free tier 10 000 Neurons/день без карты — плюс. Но с 09.06.2025 российские ISP троттлят Cloudflare; Cloudflare официально сообщила, что не может восстановить надёжный доступ для пользователей из РФ ([blog](https://blog.cloudflare.com/russian-internet-users-are-unable-to-access-the-open-internet)). Платные тарифы оплачиваются только через посредников. Нестабильный транспорт; вернуться при изменении условий.

#### OpenRouter free

По сообщениям пользователей и проверкам из РФ, с 11.05.2026 OpenRouter остановил оплату для российских аккаунтов, а с 27.06.2026 запросы с российских IP получают `403`. Официального заявления нет, но риск повторяемости высокий. Not planned до официального восстановления доступа.

#### Hugging Face Inference

Доступ из РФ нестабилен, платные тарифы и Inference Providers требуют зарубежную карту; по данным на декабрь 2026 бесплатные аккаунты не получают ежемесячные кредиты. Not planned.

#### DuckDuckGo AI Chat, Pollinations, Arena.ai

- DuckDuckGo AI Chat доступен из РФ, но публичного API нет; внутренний web-протокол нестабилен и может нарушать ToS. Разобран в #15.
- Pollinations уже используется как demo-провайдер (#15); доступ из РФ нестабилен/по отдельным сообщениям ограничен, поэтому не основной. Проверять вручную при каждом релизе.
- Arena.ai не имеет официального API, а ToS запрещает автоматизированный доступ; остаётся experimental opt-in (#14), не стабильный провайдер.

### Что это значит для #2

Новый provider-issue — YandexGPT (#129). #3–#15 и #129 связаны с #2 как sub-issues; в #2 добавлен список ссылок. Cloudflare/OpenRouter/HF/DuckDuckGo/Pollinations/Arena зафиксированы как not planned/experimental; пересмотр — при изменении доступа или оплаты.

### Источники

- Yandex AI Studio: <https://yandex.cloud/ru/docs/ai-studio/> · [Chat Completions](https://yandex.cloud/ru/docs/ai-studio/chat) · [function calling](https://yandex.cloud/ru/docs/ai-studio/operations/generation/completions-function)
- Yandex limits: <https://yandex.cloud/ru/docs/ai-studio/concepts/limits> · pricing: <https://yandex.cloud/ru/docs/ai-studio/pricing>
- Cloudflare: [OpenAI-compatible](https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/) · [о доступе из РФ](https://blog.cloudflare.com/russian-internet-users-are-unable-to-access-the-open-internet)
- OpenRouter limits: <https://openrouter.ai/docs/api-reference/limits> · Hugging Face Inference Providers: <https://huggingface.co/docs/inference-providers>
- DuckDuckGo AI Chat / Pollinations / Arena: #15, #14 и [demo-research](research.md#исследование-провайдер-без-авторизации-на-510-запросов), [arena-research](research.md#arenaai--исследование-провайдера).
