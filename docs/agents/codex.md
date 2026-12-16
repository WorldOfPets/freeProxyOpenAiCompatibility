# Codex CLI

Codex CLI подключается нативно через `POST /v1/responses`. Проверено на 0.80.0 (2026-11-28, один `exec`-промпт):
`codex-ok`. 0.81+ получают `wire_api = "responses"`, ≤ 0.80.x — `wire_api = "chat"`
([версии](../agents.md#codex-cli-и-версии)). Общие требования, ключ, модели и ошибки — в [гайде](../agents.md).

## Настройка Codex CLI

CLI пишет `~/.codex/config.toml`. Существующий файл сливается только по таблицам `freeproxy`; с `--force` обе таблицы
переписываются целиком (комментарии и пустые строки внутри теряются, backup сохраняет исходник). `env_key` — имя
переменной, не значение; профиль `freeproxy` не меняет глобальные `model`/`model_provider`, для ≤ 0.80.x —
`wire_api = "chat"`.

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

## Проверка Codex CLI

```bash
codex exec --skip-git-repo-check "Reply with exactly: codex-ok"
npx -y @openai/codex@0.80.0 exec --skip-git-repo-check "Reply with exactly: codex-ok"
```

Ожидаемый вывод содержит `codex-ok`; первая команда — текущая версия, вторая — закреплённая 0.80.0.
