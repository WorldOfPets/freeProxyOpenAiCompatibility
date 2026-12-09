# Claude Code

Статус: проверено через мост 2026-12-05. Claude Code 2.1.337, LiteLLM 1.112.2,
Windows 11 Pro, FreeProxyAPI 0.1.0 на loopback. Чат и streaming работают; tool
use в Claude Code пока не подтверждён живой проверкой. Общие требования, ключ,
модели и ошибки — в [гайде](../agents.md).

Claude Code говорит на Anthropic Messages API (`POST /v1/messages`), а шлюз
отдаёт OpenAI-совместимые `/v1/chat/completions` и `/v1/responses`. Нужен
мост-переводчик:

```text
Claude Code  ──Anthropic Messages──▶  LiteLLM  ──OpenAI──▶  FreeProxyAPI
```

## Конфиг

Нужны Node.js 22+ и npm для Claude Code; для LiteLLM — `uv` и Python 3.12.

```bash
uv tool install "litellm[proxy]"
```

Если `pypi.org` недоступен, используйте зеркало:

```bash
uv tool install --default-index https://mirrors.aliyun.com/pypi/simple/ "litellm[proxy]"
```

`bridge.yaml` — ключ шлюза передаётся только через окружение:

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

`master_key` — пароль самого моста; Claude Code ходит с ним, а не с ключом
шлюза. Смените значение и не коммитьте `bridge.yaml`. То же значение
указывается в `ANTHROPIC_AUTH_TOKEN`, меняйте оба места.

```bash
export FREEPROXY_API_KEY="<client key>"
litellm --config bridge.yaml --host 127.0.0.1 --port 4000
npm install -g @anthropic-ai/claude-code
```

Переменные окружения:

```text
ANTHROPIC_BASE_URL=http://127.0.0.1:4000
ANTHROPIC_AUTH_TOKEN=sk-bridge-local-change-me
ANTHROPIC_MODEL=claude-sonnet-4-5
ANTHROPIC_DEFAULT_HAIKU_MODEL=claude-haiku-4-5
CLAUDE_CODE_MAX_OUTPUT_TOKENS=8192
CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
DISABLE_TELEMETRY=1
DISABLE_AUTOUPDATER=1
```

`CLAUDE_CODE_MAX_OUTPUT_TOKENS` обязателен: без него Claude Code запрашивает
больше 8192 токенов, и шлюз отвечает `400`. Значение не должно превышать
`FP_MAX_OUTPUT_TOKENS`. `ANTHROPIC_MODEL` и `ANTHROPIC_DEFAULT_HAIKU_MODEL`
должны совпадать с `model_name` из `bridge.yaml`. Вместо DeepSeek можно указать
любую модель шлюза или алиас, например `openai/qwen/qwen3.7-max`,
`openai/glm/glm-5.3-flash` или `openai/fast`. Старое имя
`ANTHROPIC_SMALL_FAST_MODEL` в 2.1.337 ещё работает, но в документации Claude
Code помечено как устаревшее.

## Проверка

```bash
claude -p "Reply with exactly: claude-ok" --output-format text
```

Ожидаемый ответ: `claude-ok`. Streaming проверен отдельно: в `stream-json`
видны `message_start`, `content_block_delta` с `text_delta`, `message_delta` и
`message_stop`.

## Лимиты и особенности

- **Tool use.** DeepSeek DSML теперь разбирается в `tool_calls` (#89), поэтому
  tool use должен работать; свежей живой проверки с Claude Code после
  исправления не было.
- Qwen и GLM на момент проверки не были авторизованы; их поведение с мостом не
  проверено.
- Windows: инструмент Bash требует Git Bash; Read и Write работают без него.
- Claude Code отправляет собственный системный промпт и много инструментов,
  поэтому запросы крупные. Учитывайте `FP_MAX_BODY_BYTES` и
  `FP_MAX_OUTPUT_TOKENS`.
- Anthropic-специфичные возможности (thinking, кэширование промптов, server
  tools) мост может отбрасывать или эмулировать.

## Ошибки

- **`400 'max_tokens' exceeds the gateway limit`** — задайте
  `CLAUDE_CODE_MAX_OUTPUT_TOKENS` не больше `FP_MAX_OUTPUT_TOKENS`.
- **`400 Invalid model name passed in model=...`** — `ANTHROPIC_MODEL` или
  `ANTHROPIC_DEFAULT_HAIKU_MODEL` не совпадает с `model_name` из `bridge.yaml`.
- **`401 invalid_api_key`** — перепутаны ключи: Claude Code должен получать
  `master_key` моста, а мост в `FREEPROXY_API_KEY` — ключ шлюза.
