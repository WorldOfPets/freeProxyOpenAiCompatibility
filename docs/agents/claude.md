# Claude Code

Статус: проверено через мост 2026-12-05. Claude Code 2.1.337, LiteLLM 1.112.2,
Windows 11 Pro, FreeProxyAPI 0.1.0 на loopback. Чат и streaming работают;
tool use на DeepSeek пока не работает, причина и ссылка на баг ниже.

Claude Code говорит на Anthropic Messages API (`POST /v1/messages`), а
FreeProxyAPI отдаёт OpenAI-совместимые `/v1/chat/completions` и
`/v1/responses`. Напрямую они несовместимы, нужен мост-переводчик.

```text
Claude Code  ──Anthropic Messages──▶  LiteLLM  ──OpenAI──▶  FreeProxyAPI
```

## Предварительные требования

- Node.js 22+ и npm (для Claude Code).
- `uv` и Python 3.12 (для LiteLLM).
- FreeProxyAPI запущен на `http://127.0.0.1:8080`.
- Клиентский ключ из `FP_API_KEYS`.

## 1. Мост LiteLLM

```bash
uv tool install "litellm[proxy]"
```

Если `pypi.org` недоступен, используйте зеркало:

```bash
uv tool install --default-index https://mirrors.aliyun.com/pypi/simple/ "litellm[proxy]"
```

Конфиг `bridge.yaml`. Ключ шлюза передаётся только через переменную окружения,
в файле его нет:

```yaml
model_list:
  - model_name: claude-sonnet-4-5
    litellm_params:
      model: openai/deepseek/deepseek-chat
      api_base: http://127.0.0.1:8080/v1
      api_key: os.environ/FREEPROXY_API_KEY
      timeout: 600

  - model_name: claude-haiku-4-5
    litellm_params:
      model: openai/deepseek/deepseek-chat
      api_base: http://127.0.0.1:8080/v1
      api_key: os.environ/FREEPROXY_API_KEY
      timeout: 600

general_settings:
  master_key: sk-bridge-local-change-me
```

`master_key` это пароль самого моста. Claude Code ходит с ним, а не с ключом
шлюза. Смените значение перед использованием.

Запуск:

```bash
export FREEPROXY_API_KEY="<client key>"
litellm --config bridge.yaml --host 127.0.0.1 --port 4000
```

## 2. Claude Code

```bash
npm install -g @anthropic-ai/claude-code
```

Переменные окружения:

```text
ANTHROPIC_BASE_URL=http://127.0.0.1:4000
ANTHROPIC_AUTH_TOKEN=sk-bridge-local-change-me
ANTHROPIC_MODEL=claude-sonnet-4-5
ANTHROPIC_SMALL_FAST_MODEL=claude-haiku-4-5
CLAUDE_CODE_MAX_OUTPUT_TOKENS=8192
CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
DISABLE_TELEMETRY=1
DISABLE_AUTOUPDATER=1
```

`CLAUDE_CODE_MAX_OUTPUT_TOKENS` обязателен: Claude Code запрашивает больше
8192 токенов, а шлюз отклоняет такой запрос с `400` и текстом
`'max_tokens' exceeds the gateway limit`. Значение должно быть не больше
`FP_MAX_OUTPUT_TOKENS`.

`ANTHROPIC_MODEL` и `ANTHROPIC_SMALL_FAST_MODEL` должны совпадать с
`model_name` из `bridge.yaml`, иначе мост ответит `model not found`.

## 3. Проверка

```bash
claude -p "Reply with exactly: claude-ok" --output-format text
```

Ожидаемый ответ: `claude-ok`. В проверке 2026-12-05 заняло около 3 секунд.

Streaming виден по событиям, без ожидания одного куска:

```bash
claude -p "Count from 1 to 5" --output-format stream-json --include-partial-messages --verbose
```

В выводе присутствуют `message_start`, `content_block_delta` с `text_delta`,
`message_delta` и `message_stop`.

Коды ошибок шлюза доходят до клиента как есть:

| Сценарий | Ответ |
| --- | --- |
| Неверный `ANTHROPIC_AUTH_TOKEN` | `401` от моста |
| Больше 30 запросов в минуту | `429`, `Retry-After: 60`, `rate_limit_exceeded` |
| Провайдер недоступен | `503`, `Retry-After: 5`, заголовки `X-RateLimit-*` |

## Модели

Мост сопоставляет имена Claude Code с моделями шлюза. Проще всего завести
несколько `model_name` в `bridge.yaml` и переключаться через `ANTHROPIC_MODEL`:

```text
claude-sonnet-4-5  ->  deepseek/deepseek-chat
claude-haiku-4-5   ->  deepseek/deepseek-chat
```

Вместо DeepSeek можно указать любую модель шлюза, например
`openai/qwen/qwen3.7-max` или `openai/glm/glm-5.3-flash`, когда эти провайдеры
авторизованы. Alias'ы шлюза (`auto`, `fast`, `coding`, `reasoning`, `vision`)
тоже подходят: `openai/fast`.

## Ограничения

- **Tool use не работает на DeepSeek.** Модель отвечает своим форматом
  `<｜｜DSML｜｜ calls>`, шлюз его не распознаёт и отдаёт клиенту как текст,
  поэтому Claude Code не вызывает инструмент. Подробности и воспроизведение:
  issue #89. Проверяйте после исправления.
- Qwen и GLM на момент проверки не были авторизованы, поэтому их поведение с
  мостом не проверено. Если они войдут, tool use стоит перепроверить.
- Vision: нативные провайдеры заменяют изображения на `[image]`.
- Windows: инструмент Bash требует Git Bash; Read и Write работают без него.
- Claude Code отправляет собственный системный промпт и много инструментов,
  поэтому запросы крупные. Учитывайте `FP_MAX_BODY_BYTES` и
  `FP_MAX_OUTPUT_TOKENS`.
- Anthropic-специфичные возможности (thinking, кэширование промптов, server
  tools) мост может отбрасывать или эмулировать.

## Устранение неполадок

- **`400 'max_tokens' exceeds the gateway limit`** — задайте
  `CLAUDE_CODE_MAX_OUTPUT_TOKENS` не больше `FP_MAX_OUTPUT_TOKENS`.
- **`404 model not found`** — `ANTHROPIC_MODEL` не совпадает ни с одним
  `model_name` из `bridge.yaml`.
- **Вызов инструмента приходит текстом с `｜｜DSML｜｜`** — баг шлюза, issue
  #89. Проверьте шлюз напрямую через `curl` с `tools`, чтобы убедиться, что
  проблема не в мосте.
- **`401 invalid_api_key`** — перепутаны ключи: Claude Code должен получать
  `master_key` моста, а мост в `FREEPROXY_API_KEY` ключ шлюза.
- **`429` с `Retry-After`** — лимит клиента (`FP_CLIENT_RPM`). Подождите
  указанное время.
- **`503` с `Retry-After`** — все кандидаты alias'а недоступны или в cooldown.
  Проверьте `/readyz` и лог шлюза.
- **Streaming обрывается** — сначала проверьте шлюз напрямую (`curl`), затем
  трансляцию на стороне моста.
