# OpenCode

Статус: проверено с OpenCode 2.3.2 2026-11-28 (chat, streaming и алиасы
`auto`, `fast`, `coding`, `reasoning`, `vision`). Общие требования, ключ, модели
и ошибки — в [гайде](../agents.md).

## Конфиг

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
`model` у субагента обязателен, иначе он наследует модель родителя и вся схема
упирается в один лимит. `review` и `docs` не вызывают других субагентов, иначе
через встроенного `general` можно обойти запрет `edit`/`shell`; `docs`
редактирует только `docs/**`. `docs` использует `glm-flash` напрямую и не
переезжает на Qwen при недоступности GLM. Поле верхнего уровня `model` задаёт
модель для новой сессии; если сессия уже сохранила модель, переключитесь через
`/models`. Плагин, выбирающий провайдера по имени агента/задачи, в пример не
входит (issue #6).

## Проверка

```bash
opencode run --model freeproxy/reasoning \
  "Reply with exactly: opencode-ok"
```

Ожидаемый вывод содержит `opencode-ok`; та же команда проверяет и
мульти-агентную схему после копирования примера.

## Лимиты и особенности

- Проверены чат, streaming и алиасы. Tool calls в живую проверку OpenCode не
  входили; если модель ломает JSON tool calls, начните с `coding`.
- `reasoning_content` появляется только когда модель апстрима его возвращает и
  в записи модели задан `compatibility.reasoningField`.
- OpenCode V1 с этим провайдером не тестировался; используйте формат V2.

## Ошибки

- **401 `invalid_api_key`** — в окружении OpenCode нет `FREEPROXY_API_KEY` или
  значения нет в `FP_API_KEYS`. Проверьте, не печатая значение:
  `test -n "$FREEPROXY_API_KEY" && echo set`.
- **404 `model_not_found`** — ключ не определён в `models`, в
  `settings.baseURL` нет `/v1` или прямой `modelID` указан с ошибкой.
- **Субагент работает не на своей модели** — в его блоке нет `model`; без него
  OpenCode наследует модель родительской сессии.
