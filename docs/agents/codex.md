# Codex CLI

Codex CLI подключается к FreeProxyAPI нативно: шлюз поддерживает OpenAI
Responses API (`POST /v1/responses`). Проверено на Codex CLI 0.80.0 (2026-11-28,
один `exec`-промпт: `codex-ok`). Версии 0.81+ получают
`wire_api = "responses"`, старые (≤ 0.80.x) — `wire_api = "chat"`. Общие
требования, ключ, модели и ошибки — в [гайде](../agents.md).

## Настройка Codex CLI

CLI пишет `~/.codex/config.toml`. Если файл уже есть, он сливает только
таблицы `freeproxy`, остальной файл сохраняется. С `--force` обе таблицы
переписываются целиком: комментарии и пустые строки внутри них теряются, а
backup сохраняет исходный файл. Точный современный вариант:

```toml
model = "coding"
model_provider = "freeproxy"

[model_providers.freeproxy]
name = "FreeProxyAPI"
base_url = "http://127.0.0.1:8080/v1"
env_key = "FREEPROXY_API_KEY"
wire_api = "responses"

[profiles.freeproxy]
model = "coding"
model_provider = "freeproxy"
```

`env_key` — имя переменной, не значение. Профиль `freeproxy` полезен, когда не
хочется менять глобальные `model`/`model_provider`; выбирайте его опцией
профиля вашей версии. Для ≤ 0.80.x используйте `wire_api = "chat"`.

## Проверка Codex CLI

```bash
codex exec --skip-git-repo-check "Reply with exactly: codex-ok"
```

Ожидаемый вывод содержит `codex-ok`. Для закреплённой старой версии:

```bash
npx -y @openai/codex@0.80.0 exec --skip-git-repo-check \
  "Reply with exactly: codex-ok"
```
