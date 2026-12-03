# Claude Code

Статус: несовместим без моста (вживую не проверялось) 2026-11-28. Claude Code
говорит на Anthropic Messages API; FreeProxyAPI предоставляет
OpenAI-совместимый API. Не направляйте Claude Code на шлюз напрямую.

## Предварительные требования

- Claude Code установлен.
- Доступен мост-транслятор (см. ниже).
- FreeProxyAPI запущен на `http://127.0.0.1:8080`.
- У вас есть клиентский ключ из `FP_API_KEYS`.

## Зачем нужен мост

Claude Code отправляет запросы Anthropic Messages на `POST /v1/messages` с
сообщениями в формате Anthropic, tool use и событиями streaming. FreeProxyAPI
обслуживает `POST /v1/chat/completions` с сообщениями в формате OpenAI,
`tool_calls` и SSE-чанками. Протоколы невзаимозаменяемы, поэтому прямая
настройка не работает; шлюз не предоставляет `/v1/messages`.

```text
Claude Code  ──Anthropic Messages──▶  bridge  ──OpenAI chat──▶  FreeProxyAPI
```

## 1. Настройка

`freeproxy-setup` намеренно ничего не пишет для Claude Code:

```bash
uv run freeproxy-setup --agent claude
```

Он печатает информацию о несовместимости и указывает на мост. Два подхода:

1. **Прокси LiteLLM** — запустите локальный прокси, который принимает запросы
   Anthropic Messages и пересылает их на OpenAI-совместимый эндпоинт шлюза.
   См. [документацию LiteLLM](https://docs.litellm.ai/).
2. **claude-code-router** — направляйте запросы Claude Code в
   OpenAI-совместимый провайдер. См.
   [musistudio/claude-code-router](https://github.com/musistudio/claude-code-router).

Общая схема одна и та же:

- Запускайте мост на loopback.
- Направьте мост на `http://127.0.0.1:8080/v1`.
- Настройте Claude Code на использование моста как Anthropic-эндпоинта и
  токена, выданного мостом.

Точные настройки Claude Code и моста зависят от версии моста и **здесь не
проверялись**; следуйте документации моста. Не копируйте непроверенную
конфигурацию с этой страницы.

Нативный эндпоинт `/v1/messages` в шлюзе отмечен как будущая задача; до его
появления поддерживаемый путь — мост.

## 2. Установка ключа API

Мосту нужен ключ шлюза:

```bash
export FREEPROXY_API_KEY="<client key>"
```

Claude Code должен аутентифицироваться в мосте его собственным токеном, а не
ключом шлюза. Храните оба значения в окружении или в secret store моста;
никогда не кладите их в закоммиченный конфиг или на скриншот.

## 3. Проверка

После запуска моста и настройки Claude Code на него отправьте короткий промпт
через Claude Code:

```text
Reply with exactly: claude-ok
```

Ожидаемый ответ: `claude-ok`. Это **ручной, непроверенный** путь; мост и
Claude Code не устанавливались в среде проверки.

## Модели

Мост сопоставляет имена моделей Claude Code с моделями шлюза. Сопоставьте их с:

- `auto` — GLM Flash → Qwen Max → DeepSeek Chat → Arena.
- `fast` — GLM Flash → Qwen Plus → DeepSeek Chat → Arena.
- `coding` — Qwen 3.7 Plus → GLM 4.7 → DeepSeek Chat → Arena.
- `reasoning` — DeepSeek Reasoner → GLM 5.3 → Qwen Max.
- `vision` — Qwen 3.8 Max → GLM-5v.
- `arena-ai` — Arena Gemini 3.8 Flash → Qwen Max → DeepSeek Chat.
  Arena experimental (ToS/аккаунт risk), `tools: false`.

Arena в цепочках `auto`/`fast`/`coding` — local opt-in. Пока она выключена,
эти alias'ы идут в GLM/Qwen/DeepSeek, а `arena-ai` начинается с Qwen.

Namespaced ID, например `deepseek/deepseek-reasoner`, обходят alias-fallback.
Точный синтаксис сопоставления задаёт сам мост.

## Ограничения

- Прямой поддержки нет: Claude Code не может использовать OpenAI-совместимый
  эндпоинт без слоя трансляции.
- Трансляция tool use, блоков thinking/reasoning и событий streaming целиком
  зависит от моста и здесь не проверялась.
- Нативные провайдеры понижают изображения до `[image]`, даже когда мост
  пересылает изображения.
- Специфичные для Anthropic возможности мост может отбрасывать или
  эмулировать.
- Будущий нативный эндпоинт `/v1/messages` может убрать необходимость в мосте;
  сейчас его нет.

## Устранение неполадок

- **404 на `/v1/messages`** — Claude Code направлен прямо на шлюз. Направьте
  его на мост.
- **401 `invalid_api_key`** — мост использует неверный ключ шлюза или Claude
  Code передаёт ключ шлюза туда, где мост ждёт собственный токен.
- **429 `rate_limit_exceeded`** — повторы моста или Claude Code могут умножать
  запросы; смотрите `Retry-After` и `X-RateLimit-*`.
- **503 `provider_unavailable`** — все кандидаты alias'а недоступны или в
  cooldown. Проверьте `/readyz` и лог шлюза.
- **Streaming останавливается или ломаются tool calls** — вероятная причина в
  трансляции Anthropic/OpenAI на стороне моста; прежде чем менять настройки
  шлюза, проверьте шлюз напрямую через `curl`.
