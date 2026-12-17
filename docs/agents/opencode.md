# OpenCode

OpenCode 2.3.2 проверен (2026-11-28): чат, streaming, алиасы `auto`, `fast`, `coding`, `reasoning`, `vision` работают. Общее — [гид](../agents.md).

## Настройка OpenCode

CLI пишет `$XDG_CONFIG_HOME/opencode/opencode.jsonc` (запасной — `~/.config/opencode/opencode.jsonc`):

```bash
uv run freeproxy-setup --agent opencode --dry-run
uv run freeproxy-setup --agent opencode
```

Существующий файл не трогается без `--force` (backup + полная замена с комментариями); другой путь — `--path`. Минимальный конфиг (CLI добавляет `fast`, `coding`, `reasoning`, `vision`, `arena-ai` и их `capabilities`; полный блок — `--print`):

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "model": "freeproxy/auto",
  "providers": { "freeproxy": {
    "name": "FreeProxyAPI", "env": ["FREEPROXY_API_KEY"],
    "package": "@opencode/ai/providers/openai-compatible",
    "settings": { "baseURL": "http://127.0.0.1:8080/v1", "headerTimeout": 660000, "chunkTimeout": 660000 },
    "compatibility": { "maxTokensField": "max_tokens", "streamUsage": false },
    "models": { "auto": { "name": "Auto (DeepSeek → Qwen → GLM → Arena)", "modelID": "auto",
      "capabilities": { "tools": true, "input": ["text"], "output": ["text"], "freeform": [] },
      "limit": { "context": 128000, "output": 8192 } } }
  } } }
```

Поля, которые CLI добавляет к моделям:

| Модель | `capabilities` / `compatibility` |
| --- | --- |
| `coding` | `compatibility.reasoningField: "reasoning_content"` |
| `reasoning` | `reasoningField`, `requireReasoning: true`, `capabilities.reasoning: {"supported": true}` |
| `vision` | `capabilities.input: ["text", "image"]` |
| `arena-ai` | `capabilities.tools: false` |
| остальные | `tools: true`, `input: ["text"]` |

### Мульти-агентная схема

Пример — `examples/opencode-multi-agent.jsonc`; скопируйте в корень как `opencode.jsonc`. Primary `build` на `freeproxy/auto`; `explore`, `review`, `docs` получают модели через `agents`.

- `model` субагента обязателен, иначе наследуется модель родителя.
- `review`/`docs` не вызывают субагентов (через `general` обход запрета `edit`/`shell`); `docs` правит только `docs/**`, использует `glm-flash` напрямую, не переезжает на Qwen при недоступности GLM.
- Верхний `model` — для новой сессии; в существующей переключение через `/models`. Плагина выбора провайдера по агенту/задаче нет (issue #6).

## Проверка OpenCode

```bash
opencode run --model freeproxy/reasoning "Reply with exactly: opencode-ok"
```

Ожидается `opencode-ok`; так же проверяется мульти-агентная схема после копирования примера.
