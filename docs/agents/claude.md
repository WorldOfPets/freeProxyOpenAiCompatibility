# Claude Code

Статус: **нативно Claude Code не поддерживается.** Claude Code говорит на
Anthropic Messages API (`POST /v1/messages`), а шлюз отдаёт
OpenAI-совместимые `/v1/chat/completions` и `/v1/responses`; прямого
подключения без переводчика нет. Проверенный workaround — мост LiteLLM
1.112.2: чат, streaming и tool use работают на DeepSeek. Мост — внешняя
зависимость, он не входит в гарантии проекта и может сломаться при обновлении
LiteLLM.

Проверка 2026-12-12: macOS 26.7.1, Claude Code 2.1.304, LiteLLM 1.112.2,
FreeProxyAPI 0.1.0, upstream DeepSeek. Ранее, 2026-12-05, на Windows 11 Pro
проверялись Claude Code 2.1.337 и LiteLLM 1.112.2: чат и streaming работали,
tool use на 2.1.337 не проверялся. Общие требования, ключ, модели и
ошибки — в [гайде](../agents.md).

История проверки — [#41](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/issues/41).

```text
Claude Code  ──Anthropic Messages──▶  LiteLLM  ──OpenAI──▶  FreeProxyAPI
```

## Настройка Claude Code

Нужны Node.js 22+ и npm для Claude Code; для LiteLLM — `uv` и Python 3.12.
Проверенная версия моста — 1.112.2; закрепите её для воспроизведения:

```bash
uv tool install "litellm[proxy]==1.112.2"
```

Если `pypi.org` недоступен, используйте зеркало:

```bash
uv tool install --default-index https://mirrors.aliyun.com/pypi/simple/ "litellm[proxy]==1.112.2"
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
шлюза. Смените значение и не коммитьте `bridge.yaml`: корневой файл и его
backup-файлы (`/bridge.yaml`, `/bridge.yaml.bak*`) уже исключены в
`.gitignore`. То же значение указывается в `ANTHROPIC_AUTH_TOKEN`, меняйте оба
места.

```bash
export FREEPROXY_API_KEY="<client key>"
litellm --config bridge.yaml --host 127.0.0.1 --port 4000
npm install -g @anthropic-ai/claude-code@2.1.304
claude --version
```

`claude --version` должен показать `2.1.304`. Это проверенная версия; более
новые сборки требуют повторной проверки tool use и streaming.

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

## Маршрут запроса

```text
Claude Code  ──POST /v1/messages?beta=true──▶  LiteLLM
             ──POST /v1/responses (JSON/SSE)──▶  FreeProxyAPI  ──▶  native provider
```

LiteLLM 1.112.2 в этой связке выбирает Responses API. Логи шлюза в проверке
показывали `path=/v1/responses`, в том числе при `stream=true`. Шлюз
поддерживает Responses API в stateless-режиме: история передаётся в `input`,
`store` и `previous_response_id` не нужны. Блоки `tool_use`/`tool_result`
Claude Code LiteLLM переводит в `function_call`/`function_call_output`, а
gateway дальше конвертирует их в chat `tool_calls` для нативного провайдера.

## Проверка Claude Code

```bash
claude -p "Reply with exactly: claude-ok" --output-format text
```

Ожидаемый ответ: `claude-ok`. Без `--include-partial-messages` в `stream-json`
видны только агрегированные события (`system`, `assistant`, `user` при tool
use, `result`), а не сырые Anthropic-события. Чтобы увидеть `message_start`,
`content_block_delta` с `text_delta`, `message_delta` и `message_stop`,
добавьте `--include-partial-messages`; они приходят как `stream_event` с полем
`event.type`. Прямой SSE-поток `/v1/messages` описан ниже.

## Проверка tool use

```bash
mkdir -p /tmp/claude-check
printf 'claude-marker-check\n' > /tmp/claude-check/marker.txt
claude -p "Use the Read tool to read /tmp/claude-check/marker.txt and reply with exactly its contents." \
  --allowedTools Read --output-format stream-json --verbose --max-turns 4
```

`--allowedTools Read` рекомендован для non-interactive запуска: в некоторых
конфигурациях permissions могут заблокировать tool call. В проверке 2026-12-12
он использовался. В `stream-json` ожидаются:

- `assistant` с блоком `tool_use`: `name: "Read"`, `input.file_path` — путь к
  маркеру;
- `user` с блоком `tool_result`, внутри — содержимое файла;
- `result` с `subtype: "success"` и маркером в ответе.

`Read` возвращает содержимое с номерами строк (`1\t...`), поэтому проверяйте
подстроку с маркером, а не точное равенство.

Отдельно проверялся прямой non-stream запрос к LiteLLM `/v1/messages` с tool:
ответ содержал `stop_reason: "tool_use"` и блок `tool_use` с корректными
`name`/`input`.

## Streaming tool call

Прямой streaming-запрос к LiteLLM `/v1/messages`:

```bash
curl -sN http://127.0.0.1:4000/v1/messages \
  -H "x-api-key: $ANTHROPIC_AUTH_TOKEN" \
  -H "anthropic-version: 2023-06-01" \
  -H "content-type: application/json" \
  -d @- <<'JSON'
{
  "model": "claude-sonnet-4-5",
  "max_tokens": 1024,
  "stream": true,
  "messages": [{"role": "user", "content": "Call the read_marker tool with path \"marker.txt\"."}],
  "tools": [{"name": "read_marker", "description": "Read a marker file.", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}]
}
JSON
```

Переменные из блока выше должны быть экспортированы в текущий shell
(`export ANTHROPIC_AUTH_TOKEN=...`), иначе LiteLLM вернёт 401.

В SSE-потоке Anthropic Messages API tool call выглядит так:

- `message_start`;
- `content_block_start` с `type: "tool_use"`;
- `content_block_delta` с `type: "input_json_delta"`;
- `content_block_stop`;
- `message_delta` с `stop_reason: "tool_use"`;
- `message_stop`.

Прямой streaming-запрос к LiteLLM `/v1/messages` в проверке 2026-12-12 прошёл
через эти события, JSON аргументов собрался корректно. LiteLLM может склеить
аргументы в один `input_json_delta` с полным JSON — так было в этой проверке.
Клиент должен аккумулировать `partial_json` и не предполагать несколько
дельт. Gateway-конвертер `/v1/responses` умеет multi-chunk
`response.function_call_arguments.delta`; это покрыто unit-тестами.

## Ошибки и диагностика

- **401 `invalid_api_key`** с `WWW-Authenticate: Bearer` — неверный или
  отсутствующий клиентский ключ шлюза. Отдельно: 401 от LiteLLM означает
  неверный `ANTHROPIC_AUTH_TOKEN`/`master_key` моста; это разные ключи.
- **429 `rate_limit_exceeded`** со scope `client_rpm` — смотрите `Retry-After`
  и `X-RateLimit-*`. Конкретные значения зависят от настроек шлюза; циклы
  Claude Code умножают запросы.
- **503 `gateway_paused`** — оператор поставил шлюз на паузу; ответ содержит
  `Retry-After` и `Cache-Control: no-store`.
- **503 с `error.type=verification_required`** (коды `auth_required`,
  `captcha_required`, `waf_challenge`), а также **503 `provider_unavailable` /
  `provider_busy`** — upstream auth, breaker или HITL. Смотрите
  `/admin/status`, логи шлюза и `freeproxy-auth status`. Alias fallback может
  скрыть upstream 401; для диагностики используйте namespaced model, например
  `deepseek/deepseek-chat`.
- **Qwen:** `readyz` может показывать ready, но при stale auth запрос
  паркуется (`reason=auth`, `action=browser_login`) и отдаёт 503 после
  `FP_VERIFICATION_HOLD_SECONDS` (в проверке — около 90 с); нужен
  `uv run freeproxy-verify --provider qwen`. В проверке 2026-12-12 Qwen и GLM
  не были подтверждены.
- **400 `max_tokens`** — `CLAUDE_CODE_MAX_OUTPUT_TOKENS` не больше
  `FP_MAX_OUTPUT_TOKENS`.

## Ограничения

- Anthropic thinking, prompt caching (`cache_control`), server tools и vision
  не поддерживаются или не проверены; доступны только клиентские tools.
- Forced `tool_choice` не проверен.
- Прочие Anthropic-поля (`metadata`, `stop_sequences`, `top_k`, блочный
  `system`) не проверялись.
- Tool use подтверждён только на DeepSeek; Qwen и GLM с мостом не проверены.
- Мост внешний: обновление LiteLLM может изменить маршрут или формат событий.
- Большие system prompt и наборы tools упираются в `FP_MAX_BODY_BYTES` (`413`).
- Alias fallback зависит от настроек шлюза; namespaced model его обходит.
