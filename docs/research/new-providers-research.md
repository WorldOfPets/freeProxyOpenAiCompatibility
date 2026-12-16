# Новые провайдеры: исследование доступности в России

Какие провайдеры подходят форку, рассчитанному на работу из России без VPN и
зарубежных платёжных инструментов. GigaChat и YandexGPT реализованы, Arena
осталась experimental, остальные кандидаты — `not planned`.

> **Дата:** 2026-12-07 · **Обновлено:** 2026-12-07
> **Статус:** заморожено (историческое исследование)
> **Решение:** GigaChat и YandexGPT реализованы, Arena — experimental;
> остальные кандидаты — `not planned`.

Связано с issue #10 и трекером #2.

## Задача

Для #10 нужно было создать под-issues по кандидатам из трекера #2. Фильтр
этого форка — провайдер должен работать из России без VPN и без зарубежных
платёжных инструментов (или иметь рабочий бесплатный tier). Документ фиксирует,
какие кандидаты проходят фильтр, какие нет и почему.

## Краткий вывод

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

## YandexGPT (Yandex AI Studio)

### Подтверждено

- OpenAI-совместимые Chat Completions и Responses API; base URL из консоли
  AI Studio (`https://llm.api.cloud.yandex.net/v1`, в примерах —
  `YANDEX_AI_ENDPOINT + "/v1"`).
- Auth: API-ключ (`Authorization: Api-Key <key>`), folder ID через заголовки
  `OpenAI-Project`/`x-project` (в примерах также встречается `x-folder-id`
  или `project`); IAM-токен тоже поддерживается.
- Модели: `gpt://<folder_id>/<model>`; примеры — `yandexgpt-5.1`,
  `yandexgpt-5`, `aliceai-llm`, `aliceai-llm-flash`. Актуальный список — в
  консоли; YandexGPT Lite 5 отключён 15.11.2026.
- Streaming SSE, tools/function calling, `parallel_tool_calls`,
  `tool_choice`, `response_format`; `reasoning_effort` зависит от модели.
- Данные в РФ, 152-ФЗ; логирование запросов можно отключить
  (`x-data-logging-enabled: false`).
- Платно: пробный грант новым аккаунтам (4000 ₽ / 60 дней), постоянного
  бесплатного тарифа нет; оплата картой РФ.

### Ограничения

- YandexGPT — текстовая модель, изображения на вход не принимает. В AI Studio
  для image input есть отдельная Qwen3.6, для генерации — Alice AI ART;
  поэтому `supports_vision: false` для YandexGPT.
- Лимиты зависят от модели и аккаунта: sync concurrency 10, квоты токенов в
  минуту; сверх квоты — 429. Нужны консервативные `max_rpm` и
  `max_concurrency`.
- `auth_mode: api-key` добавлен в HTTP-слой; native adapter для `Api-Key`
  больше не нужен.
- Model URI требует folder ID; gateway подставляет его из env, клиент видит
  `yandex/<model>`.

### Интеграция

- Реализован HTTP-провайдер `yandex` (namespace `yandex/...`) поверх
  OpenAI-совместимого endpoint; native adapter не требуется.
- Env: `YANDEX_API_KEY`, `YANDEX_FOLDER_ID`; в `config/providers.json` только
  `${ENV}`-подстановки.
- Тесты: `httpx.MockTransport` — auth header, model URI, SSE, tools,
  401/403/429; реальные запросы только в ручном чек-листе.

## Почему остальные not planned

### Cloudflare Workers AI

OpenAI-совместимый endpoint и free tier 10 000 Neurons/день без карты — плюс.
Но с 09.06.2025 российские ISP троттлят Cloudflare; Cloudflare официально
сообщила, что не может восстановить надёжный доступ для пользователей из РФ
([blog](https://blog.cloudflare.com/russian-internet-users-are-unable-to-access-the-open-internet)).
Платные тарифы оплачиваются только через посредников. Для шлюза это
нестабильный транспорт; вернуться к вопросу при изменении условий.

### OpenRouter free

По сообщениям пользователей и проверкам из РФ, с 11.05.2026 OpenRouter
остановил оплату для российских аккаунтов, а с 27.06.2026 запросы с
российских IP получают 403. Официального заявления нет, но риск повторяемости
высокий. Not planned до официального восстановления доступа.

### Hugging Face Inference

Доступ из РФ нестабилен, платные тарифы и Inference Providers требуют
зарубежную карту; по данным на декабрь 2026 бесплатные аккаунты не получают
ежемесячные кредиты. Not planned.

### DuckDuckGo AI Chat, Pollinations, Arena.ai

- DuckDuckGo AI Chat доступен из РФ, но публичного API нет; внутренний
  web-протокол нестабилен и может нарушать ToS. Уже разобран в #15.
- Pollinations уже используется как demo-провайдер (#15); доступ из РФ
  нестабилен/по отдельным сообщениям ограничен, поэтому его нельзя считать
  основным. Проверять вручную при каждом релизе.
- Arena.ai не имеет официального API, а ToS запрещает автоматизированный
  доступ; остаётся experimental opt-in (#14), не стабильный провайдер.

## Что это значит для #2

- Новый provider-issue: YandexGPT (#129).
- #3–#15 и #129 связаны с #2 как sub-issues; в #2 добавлен список ссылок.
- Cloudflare/OpenRouter/HF/DuckDuckGo/Pollinations/Arena зафиксированы как
  not planned/experimental; пересмотр — при изменении доступа или оплаты.

## Источники

- Yandex AI Studio: <https://yandex.cloud/ru/docs/ai-studio/>
- Yandex Chat Completions: <https://yandex.cloud/ru/docs/ai-studio/chat>
- Yandex function calling: <https://yandex.cloud/ru/docs/ai-studio/operations/generation/completions-function>
- Yandex limits: <https://yandex.cloud/ru/docs/ai-studio/concepts/limits>
- Yandex pricing: <https://yandex.cloud/ru/docs/ai-studio/pricing>
- Cloudflare OpenAI-compatible: <https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/>
- Cloudflare о доступе из РФ: <https://blog.cloudflare.com/russian-internet-users-are-unable-to-access-the-open-internet>
- OpenRouter limits: <https://openrouter.ai/docs/api-reference/limits>
- Hugging Face Inference Providers: <https://huggingface.co/docs/inference-providers>
- DuckDuckGo AI Chat / Pollinations / Arena: #15, #14 и
  `docs/research/demo-research.md`, `docs/research/arena-research.md`.
