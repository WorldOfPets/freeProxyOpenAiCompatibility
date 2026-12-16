# OpenCode

## После `freeproxy-up` терминал заполняется буквами/символами

`freeproxy-up` по умолчанию OpenCode не запускает. С `--opencode` без настоящего
TTY (захваченный вывод, запуск из OpenCode) запуск пропускается с подсказкой;
стартуйте `opencode` отдельно в терминале (`--no-opencode` — синоним пропуска).
Настройка и конфиг — [opencode.md](../opencode.md).

## Провайдер не появился

- `opencode.jsonc` в проекте или `~/.config/opencode/`; V2-поле `providers`, а
  не `provider`; `package` — `@opencode/ai/providers/openai-compatible`;
  `settings.baseURL` заканчивается на `/v1`.
- После изменения env перезапустите OpenCode (конфиг перечитывается сам, env —
  нет).

## `Model unavailable: freeproxy/auto`

В `models` нет ключа `auto` или ошибка в `modelID`; скопируйте
[examples/opencode.jsonc](../../examples/opencode.jsonc) целиком.

## `Cannot initialize provider ... baseURL`

Пустая/битая переменная в `baseURL` или OpenCode не видит `FREEPROXY_API_KEY`
(в PowerShell: `$env:FREEPROXY_API_KEY`).

## Модель отвечает, но tools не работают

- Нативные провайдеры используют prompt-shim: сломанный JSON даёт
  `malformed_tool_call`, а не текст; Arena при непустом `tools` не выбирается,
  демо-провайдер вычищает `tools`. Пробуйте `coding`/`qwen-coder`/`deepseek-chat`.
- DeepSeek DSML разбирается в `tool_calls`; повторный `malformed_tool_call` —
  сломанная разметка, повторите запрос. У модели должно быть `"tools": true`.

## `OpenAI Chat stream ended without finish_reason`

Upstream не прислал финальный chunk с `finish_reason`; обновите upstream.
Временная мера в `opencode.jsonc` у модели (только если обрыв не теряет ответ):

```jsonc
"compatibility": { "requireFinishReason": false }
```

## Долгий первый ответ / обрыв

DeepSeek «думает» долго; в примере `headerTimeout`/`chunkTimeout` увеличены.
Проверьте `timeout_seconds` провайдера в `providers.json`; без SSE keep-alive от
upstream увеличьте `chunkTimeout`.

## Пустой ответ

Истекла web-сессия провайдера или лимит. Проверьте `/readyz` и
`freeproxy-auth status`, переавторизуйте аккаунт.
