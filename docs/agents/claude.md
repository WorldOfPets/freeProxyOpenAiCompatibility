# Claude Code

Claude Code не поддерживается нативно: он говорит на Anthropic Messages API (`POST /v1/messages`), а шлюз
отдаёт OpenAI-совместимые `/v1/chat/completions` и `/v1/responses`. Workaround — мост LiteLLM 1.112.2:
чат, streaming и tool use работают на DeepSeek. Мост внешний и может сломаться при обновлении LiteLLM.

Проверка 2026-12-12: macOS 26.7.1, Claude Code 2.1.304, LiteLLM 1.112.2, FreeProxyAPI 0.1.0, upstream DeepSeek.
Ранее 2026-12-05 (Windows 11 Pro, Claude Code 2.1.337): чат и streaming работают, tool use не проверялся. Общие
требования, ключ, модели и ошибки — в [гайде](../agents.md). История — [#41](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/issues/41).

```text
Claude Code  ──Anthropic Messages──▶  LiteLLM  ──OpenAI──▶  FreeProxyAPI
```

## Настройка Claude Code

Нужны Node.js 22+ и npm для Claude Code; для LiteLLM — `uv` и Python 3.12. Закрепите проверенную версию:

```bash
uv tool install "litellm[proxy]==1.112.2"
```

Если `pypi.org` недоступен:

```bash
uv tool install --default-index https://mirrors.aliyun.com/pypi/simple/ "litellm[proxy]==1.112.2"
```

`bridge.yaml` — ключ шлюза только через окружение:

```yaml
model_list:
  - model_name: claude-sonnet-4-5
    litellm_params: {model: openai/deepseek/deepseek-chat, api_base: http://127.0.0.1:8080/v1, api_key: os.environ/FREEPROXY_API_KEY, timeout: 600}
  - model_name: claude-haiku-4-5
    litellm_params: {model: openai/deepseek/deepseek-chat, api_base: http://127.0.0.1:8080/v1, api_key: os.environ/FREEPROXY_API_KEY, timeout: 600}
general_settings:
  master_key: sk-bridge-local-change-me
```

`master_key` — пароль моста (Claude Code ходит с ним, не с ключом шлюза). Смените значение и не коммитьте
`bridge.yaml`: `/bridge.yaml` и `/bridge.yaml.bak*` в `.gitignore`. То же значение — в `ANTHROPIC_AUTH_TOKEN`.

```bash
export FREEPROXY_API_KEY="<client key>"
litellm --config bridge.yaml --host 127.0.0.1 --port 4000
npm install -g @anthropic-ai/claude-code@2.1.304
claude --version
```

`claude --version` должен показать `2.1.304`; новые сборки требуют повторной проверки tool use и streaming.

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

`CLAUDE_CODE_MAX_OUTPUT_TOKENS` обязателен (иначе `400`) и не больше `FP_MAX_OUTPUT_TOKENS`.
`ANTHROPIC_MODEL`/`ANTHROPIC_DEFAULT_HAIKU_MODEL` совпадают с `model_name` из `bridge.yaml`; вместо DeepSeek
можно указать любую модель/алиас шлюза (`openai/qwen/qwen3.7-max`, `openai/glm/glm-5.3-flash`, `openai/fast`).
`ANTHROPIC_SMALL_FAST_MODEL` в 2.1.337 работает, но устарел.

## Маршрут запроса

```text
Claude Code  ──POST /v1/messages?beta=true──▶  LiteLLM
             ──POST /v1/responses (JSON/SSE)──▶  FreeProxyAPI  ──▶  native provider
```

LiteLLM 1.112.2 выбирает Responses API (`path=/v1/responses`, в т.ч. при `stream=true`). Шлюз поддерживает его
stateless: история в `input`, без `store` и `previous_response_id`. Блоки `tool_use`/`tool_result` LiteLLM
переводит в `function_call`/`function_call_output`, шлюз — в chat `tool_calls`.

## Проверка Claude Code

```bash
claude -p "Reply with exactly: claude-ok" --output-format text
```

Ожидаемый ответ: `claude-ok`. В `stream-json` без `--include-partial-messages` видны только агрегированные события
(`system`, `assistant`, `user`, `result`); с флагом приходят `stream_event` (`message_start`, `content_block_delta`
с `text_delta`, `message_delta`, `message_stop`).

## Проверка tool use

```bash
mkdir -p /tmp/claude-check
printf 'claude-marker-check\n' > /tmp/claude-check/marker.txt
claude -p "Use the Read tool to read /tmp/claude-check/marker.txt and reply with exactly its contents." \
  --allowedTools Read --output-format stream-json --verbose --max-turns 4
```

`--allowedTools Read` рекомендован для non-interactive запуска (permissions могут заблокировать tool call).
В `stream-json` ожидаются `assistant` с `tool_use` (`name: "Read"`, `input.file_path`), `user` с `tool_result`
и содержимым файла, `result` с `subtype: "success"` и маркером. `Read` возвращает строки с номерами (`1\t...`),
проверяйте подстроку с маркером. Прямой non-stream запрос к `/v1/messages` с tool вернул `stop_reason: "tool_use"` и блок `tool_use` с корректными `name`/`input`.

## Streaming tool call

```bash
curl -sN http://127.0.0.1:4000/v1/messages \
  -H "x-api-key: $ANTHROPIC_AUTH_TOKEN" -H "anthropic-version: 2023-06-01" \
  -H "content-type: application/json" -d @- <<'JSON'
{"model":"claude-sonnet-4-5","max_tokens":1024,"stream":true,
 "messages":[{"role":"user","content":"Call the read_marker tool with path \"marker.txt\"."}],
 "tools":[{"name":"read_marker","description":"Read a marker file.","input_schema":{"type":"object","properties":{"path":{"type":"string"}},"required":["path"]}}]}
JSON
```

`ANTHROPIC_AUTH_TOKEN` должен быть экспортирован, иначе LiteLLM вернёт 401. SSE tool call: `message_start`,
`content_block_start` (`tool_use`), `content_block_delta` (`input_json_delta`), `content_block_stop`,
`message_delta` (`stop_reason: "tool_use"`), `message_stop`. LiteLLM может склеить аргументы в один
`input_json_delta` — клиент аккумулирует `partial_json`; конвертер `/v1/responses` поддерживает multi-chunk
`response.function_call_arguments.delta` (unit-тесты).

## Ошибки и диагностика

- **401 `invalid_api_key`** (`WWW-Authenticate: Bearer`) — неверный клиентский ключ шлюза; 401 от LiteLLM —
  неверный `ANTHROPIC_AUTH_TOKEN`/`master_key`. Это разные ключи.
- **429 `rate_limit_exceeded`** (`client_rpm`) — смотрите `Retry-After` и `X-RateLimit-*`; циклы Claude Code умножают запросы.
- **503 `gateway_paused`** — шлюз на паузе; есть `Retry-After` и `Cache-Control: no-store`.
- **503 `verification_required`** (`auth_required`, `captcha_required`, `waf_challenge`), **503 `provider_unavailable`/`provider_busy`** —
  upstream auth, breaker или HITL. Смотрите `/admin/status`, логи и `freeproxy-auth status`. Fallback может скрыть
  upstream 401 — для диагностики используйте namespaced model (`deepseek/deepseek-chat`).
- **Qwen:** `readyz` может быть ready, но при stale auth запрос паркуется (`reason=auth`, `action=browser_login`) и даёт 503
  после `FP_VERIFICATION_HOLD_SECONDS` (~90 с); нужен `uv run freeproxy-verify --provider qwen`. Qwen и GLM с мостом не подтверждены.
- **400 `max_tokens`** — `CLAUDE_CODE_MAX_OUTPUT_TOKENS` ≤ `FP_MAX_OUTPUT_TOKENS`.

## Ограничения

- Anthropic thinking, prompt caching (`cache_control`), server tools и vision не поддерживаются/не проверены; доступны только клиентские tools.
- Forced `tool_choice` не проверен; `metadata`, `stop_sequences`, `top_k`, блочный `system` не проверялись.
- Tool use подтверждён только на DeepSeek (Qwen/GLM не проверены); мост внешний, обновление LiteLLM может изменить маршрут или формат событий.
- Большие system prompt и tools упираются в `FP_MAX_BODY_BYTES` (`413`); alias fallback зависит от настроек, namespaced model его обходит.
