# OpenCode

Типовые сбои при работе FreeProxyAPI с OpenCode. Настройка и конфиг:
[opencode.md](../opencode.md).

## После `freeproxy-up` терминал заполняется буквами/символами

`freeproxy-up` по умолчанию OpenCode не запускает — только gateway. Если вы
добавили `--opencode`, но у терминала нет настоящего TTY (вывод захвачен другой
программой или команда запущена изнутри OpenCode), запуск пропускается: `up`
печатает сводку и подсказку.

Стартуйте `opencode` отдельно в обычном терминале. `--no-opencode` остаётся
совместимым синонимом пропуска.

## Провайдер не появился

Проверьте по порядку:

- `opencode.jsonc` лежит в проекте или `~/.config/opencode/`;
- используется V2-поле `providers`, а не старое `provider`;
- `package` — `@opencode/ai/providers/openai-compatible`;
- `settings.baseURL` заканчивается на `/v1`;
- после изменения env перезапустите OpenCode: конфиг сам перечитывается, env —
  нет.

## `Model unavailable: freeproxy/auto`

В `models` нет ключа `auto` или ошибка в `modelID`. Скопируйте
[examples/opencode.jsonc](../../examples/opencode.jsonc) целиком.

## `Cannot initialize provider ... baseURL`

Пустая/битая переменная в `baseURL`, либо OpenCode не видит
`FREEPROXY_API_KEY`. Проверьте:

```powershell
$env:FREEPROXY_API_KEY
```

## Модель отвечает, но tools не работают

- Нативные провайдеры используют prompt-shim для tools; сломанный JSON
  возвращается как `malformed_tool_call`, а не как текст ответа. Arena —
  исключение: при непустом `tools` она не выбирается; демо-провайдер вычищает
  tools из payload. Попробуйте `coding`/`qwen-coder`/`deepseek-chat`.
- DeepSeek DSML теперь разбирается в `tool_calls`. Если всё же приходит
  `malformed_tool_call`, значит модель вернула сломанную разметку — запрос стоит
  повторить.
- В OpenCode у модели должно быть `"tools": true`.

## `OpenAI Chat stream ended without finish_reason`

Upstream-прокси не отправил финальный chunk с `finish_reason`. Обновите upstream
(все три проекта обычно отправляют его).

Как временная мера в `opencode.jsonc` у конкретной модели:

```jsonc
"compatibility": {
  "requireFinishReason": false
}
```

Это заставит OpenCode принять поток без финального маркера. Используйте только
если уверены, что обрыв не приводит к потере ответа.

## Долгий первый ответ / обрыв

- DeepSeek «думает» долго. В примере `headerTimeout`/`chunkTimeout` увеличены.
- Проверьте `timeout_seconds` провайдера в `providers.json`; шлюз не будет ждать
  дольше.
- Если upstream отдаёт SSE keep-alive, обрыв маловероятен; если нет — увеличьте
  `chunkTimeout` в OpenCode.

## Пустой ответ

Скорее всего, истекла web-сессия провайдера или он упёрся в лимит. Проверьте
`/readyz` и `freeproxy-auth status`, переавторизуйте аккаунт.
