# OpenCode

OpenCode 2.3.2 проверен (2026-11-28): чат, streaming и алиасы `auto`, `fast`,
`coding`, `reasoning`, `vision` работают. Общие требования, ключ, модели и
ошибки — в [гайде](../agents.md).

## Настройка OpenCode

CLI пишет `$XDG_CONFIG_HOME/opencode/opencode.jsonc` (запасной путь —
`~/.config/opencode/opencode.jsonc`):

```bash
uv run freeproxy-setup --agent opencode --dry-run
uv run freeproxy-setup --agent opencode
```

Существующий файл не трогается без `--force`; `--force` делает backup и
заменяет файл целиком, включая комментарии. Другой путь задаётся `--path`.

Минимальный точный конфиг (CLI также добавляет `fast`, `coding`, `reasoning`,
`vision`, `arena-ai` и их `capabilities`; полный блок — `--print`):

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "model": "freeproxy/auto",
  "providers": {
    "freeproxy": {
      "name": "FreeProxyAPI",
      "env": ["FREEPROXY_API_KEY"],
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "http://127.0.0.1:8080/v1",
        "headerTimeout": 660000,
        "chunkTimeout": 660000
      },
      "compatibility": {
        "maxTokensField": "max_tokens",
        "streamUsage": false
      },
      "models": {
        "auto": {
          "name": "Auto (GLM → Qwen → DeepSeek → Arena)",
          "modelID": "auto",
          "capabilities": {
            "tools": true,
            "input": ["text"],
            "output": ["text"],
            "freeform": []
          },
          "limit": { "context": 128000, "output": 8192 }
        }
      }
    }
  }
}
```

Поля, которые CLI добавляет к отдельным моделям:

| Модель | `capabilities` / `compatibility` |
| --- | --- |
| `coding` | `compatibility.reasoningField: "reasoning_content"` |
| `reasoning` | `reasoningField`, `requireReasoning: true`, `capabilities.reasoning: {"supported": true}` |
| `vision` | `capabilities.input: ["text", "image"]` |
| `arena-ai` | `capabilities.tools: false` |
| остальные | `tools: true`, `input: ["text"]` |

### Мульти-агентная схема

Готовый пример — `examples/opencode-multi-agent.jsonc`. Скопируйте его в корень
проекта как `opencode.jsonc`: primary `build` работает на `freeproxy/auto`, а
`explore`, `review` и `docs` получают собственные модели через блок `agents`.

- `model` у субагента обязателен, иначе он наследует модель родителя и вся
  схема упирается в один лимит.
- `review` и `docs` не вызывают других субагентов, иначе через встроенного
  `general` можно обойти запрет `edit`/`shell`. `docs` редактирует только
  `docs/**`.
- `docs` использует `glm-flash` напрямую и не переезжает на Qwen при
  недоступности GLM.
- Поле верхнего уровня `model` задаёт модель для новой сессии. Если сессия уже
  сохранила модель, переключитесь через `/models`.
- Плагин, выбирающий провайдера по имени агента/задачи, в пример не входит
  (issue #6).

## Проверка OpenCode

```bash
opencode run --model freeproxy/reasoning \
  "Reply with exactly: opencode-ok"
```

Ожидаемый вывод содержит `opencode-ok`; та же команда проверяет и
мульти-агентную схему после копирования примера.
