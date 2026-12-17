# Claude Code

Claude Code не нативно: Anthropic Messages API (`POST /v1/messages`) против OpenAI-совместимых
`/v1/chat/completions` и `/v1/responses`. Workaround — мост LiteLLM 1.112.2: чат, streaming, tool use на
DeepSeek. Мост внешний, обновление LiteLLM может сломать. Проверено 2026-12-12 (macOS 26.7.1, Claude Code
2.1.304, LiteLLM 1.112.2, FreeProxyAPI 0.1.0, upstream DeepSeek); 2026-12-05 (Windows 11 Pro, Claude Code
2.1.337): чат/streaming ок, tool use не проверялся. [Гайд](../agents.md); история —
[#41](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/issues/41).

```text
Claude Code  ──Anthropic Messages──▶  LiteLLM  ──OpenAI──▶  FreeProxyAPI
```

## Настройка Claude Code

Node.js 22+ и npm (Claude Code); `uv` и Python 3.12 (LiteLLM). Версия:

```bash
uv tool install "litellm[proxy]==1.112.2"
```

Если `pypi.org` недоступен:

```bash
uv tool install --default-index https://mirrors.aliyun.com/pypi/simple/ "litellm[proxy]==1.112.2"
```

`bridge.yaml` — ключ шлюза только из окружения:

```yaml
model_list:
  - model_name: claude-sonnet-4-5
    litellm_params: {model: openai/deepseek/deepseek-chat, api_base: http://127.0.0.1:8080/v1, api_key: os.environ/FREEPROXY_API_KEY, timeout: 600}
  - model_name: claude-haiku-4-5
    litellm_params: {model: openai/deepseek/deepseek-chat, api_base: http://127.0.0.1:8080/v1, api_key: os.environ/FREEPROXY_API_KEY, timeout: 600}
general_settings:
  master_key: sk-bridge-local-change-me
```

`master_key` — пароль моста (Claude Code ходит с ним, не с ключом шлюза); смените, не коммитьте `bridge.yaml` (`/bridge.yaml`, `/bridge.yaml.bak*` в `.gitignore`). То же значение в `ANTHROPIC_AUTH_TOKEN`.

```bash
export FREEPROXY_API_KEY="<client key>"
litellm --config bridge.yaml --host 127.0.0.1 --port 4000
npm install -g @anthropic-ai/claude-code@2.1.304
claude --version
```

`claude --version` → `2.1.304`; новые сборки требуют повторной проверки tool use/streaming.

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

`CLAUDE_CODE_MAX_OUTPUT_TOKENS` обязателен (иначе `400`), ≤ `FP_MAX_OUTPUT_TOKENS`.
`ANTHROPIC_MODEL`/`ANTHROPIC_DEFAULT_HAIKU_MODEL` = `model_name` из `bridge.yaml`; вместо DeepSeek любая
модель/алиас шлюза (`openai/qwen/qwen3.7-max`, `openai/glm/glm-5.3-flash`, `openai/fast`).
`ANTHROPIC_SMALL_FAST_MODEL` в 2.1.337 работает, устарел.

## Маршрут запроса

```text
Claude Code  ──POST /v1/messages?beta=true──▶  LiteLLM
             ──POST /v1/responses (JSON/SSE)──▶  FreeProxyAPI  ──▶  native provider
```

LiteLLM 1.112.2 выбирает Responses API (`path=/v1/responses`, в т.ч. `stream=true`). Шлюз stateless: история в `input`, без `store`/`previous_response_id`. `tool_use`/`tool_result` → `function_call`/`function_call_output` → chat `tool_calls`.

## Проверка Claude Code

```bash
claude -p "Reply with exactly: claude-ok" --output-format text
```

Ожидается `claude-ok`. `stream-json` без `--include-partial-messages`: только агрегированные события (`system`, `assistant`, `user`, `result`); с флагом `stream_event` (`message_start`, `content_block_delta` с `text_delta`, `message_delta`, `message_stop`).

## Проверка tool use

```bash
mkdir -p /tmp/claude-check
printf 'claude-marker-check\n' > /tmp/claude-check/marker.txt
claude -p "Use the Read tool to read /tmp/claude-check/marker.txt and reply with exactly its contents." \
  --allowedTools Read --output-format stream-json --verbose --max-turns 4
```

`--allowedTools Read` для non-interactive (permissions могут блокировать tool call). В `stream-json`:
`assistant` с `tool_use` (`name: "Read"`, `input.file_path`), `user` с `tool_result` и файлом, `result` с
`subtype: "success"` и маркером. `Read` нумерует строки (`1\t...`); проверяйте подстроку маркера. Прямой
non-stream `/v1/messages` с tool: `stop_reason: "tool_use"` и `tool_use` с корректными `name`/`input`.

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

`ANTHROPIC_AUTH_TOKEN` экспортирован (иначе LiteLLM 401). SSE tool call: `message_start`, `content_block_start`
(`tool_use`), `content_block_delta` (`input_json_delta`), `content_block_stop`, `message_delta`
(`stop_reason: "tool_use"`), `message_stop`. LiteLLM может склеить аргументы в один `input_json_delta`; клиент
аккумулирует `partial_json`; конвертер `/v1/responses` поддерживает multi-chunk
`response.function_call_arguments.delta` (unit-тесты).

## Ошибки и диагностика

- **401 `invalid_api_key`** (`WWW-Authenticate: Bearer`): неверный клиентский ключ шлюза; 401 LiteLLM: неверный `ANTHROPIC_AUTH_TOKEN`/`master_key` (ключи разные).
- **429 `rate_limit_exceeded`** (`client_rpm`): `Retry-After`, `X-RateLimit-*`; циклы Claude Code умножают запросы.
- **503 `gateway_paused`**: пауза шлюза, `Retry-After`, `Cache-Control: no-store`.
- **503 `verification_required`** (`auth_required`, `captcha_required`, `waf_challenge`), **503
  `provider_unavailable`/`provider_busy`**: upstream auth/breaker/HITL; `/admin/status`, логи,
  `freeproxy-auth status`. Fallback скрывает upstream 401: диагностика namespaced model
  (`deepseek/deepseek-chat`).
- **Qwen:** `readyz` ready, но stale auth паркует запрос (`reason=auth`, `action=browser_login`) → 503 через
  `FP_VERIFICATION_HOLD_SECONDS` (~90 с); нужен `uv run freeproxy-verify --provider qwen`. Qwen/GLM с мостом не
  подтверждены.
- **400 `max_tokens`**: `CLAUDE_CODE_MAX_OUTPUT_TOKENS` ≤ `FP_MAX_OUTPUT_TOKENS`.

## Ограничения

- Anthropic thinking, prompt caching (`cache_control`), server tools, vision не поддерживаются/не проверены;
  только клиентские tools. Forced `tool_choice`, `metadata`, `stop_sequences`, `top_k`, блочный `system` не
  проверены.
- Tool use подтверждён только на DeepSeek (Qwen/GLM нет); мост внешний, обновление LiteLLM может сменить маршрут/формат событий.
- Большие system prompt/tools упираются в `FP_MAX_BODY_BYTES` (`413`); alias fallback от настроек, namespaced model обходит.
