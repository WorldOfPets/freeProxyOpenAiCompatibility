# Cursor

Статус: **несовместим** с Cursor 3.32.10 (проверено 2026-11-28). Общие
требования и модели — в [гайде](../agents.md).

## Конфиг

Файлового конфига нет: `freeproxy-setup --agent cursor` только печатает
значения и не может настроить ни IDE, ни CLI. Значения для старых сборок, где
ещё был base URL override:

- Base URL: `http://127.0.0.1:8080/v1`
- API key: клиентский ключ из `FP_API_KEYS` (не вставляйте его в файл в этом
  репозитории)
- Model ID: алиас или namespaced ID, например `deepseek/deepseek-chat`

## Проверка

```bash
uv run freeproxy-setup --agent cursor
```

Команда печатает справку; применить значения в Cursor 3.32.10 нельзя.

## Лимиты и особенности

- В Cursor IDE 3.32.10 больше нет настройки **Override OpenAI Base URL**, а
  настройки моделей не принимают произвольный OpenAI-совместимый эндпоинт.
- Cursor Agent CLI (`cursor-agent`, сборка `2026.11.22`) использует
  проприетарный API Cursor и не говорит на OpenAI Chat Completions.
- Режимы vision и reasoning в этой версии недоступны внешнему
  OpenAI-совместимому шлюзу.
- Старые сборки Cursor с base URL override могут работать, но с этим шлюзом не
  проверялись.

## Ошибки

- **`POST /v1/auth/exchange_user_api_key` → 404** — `cursor-agent` вызвал свой
  проприетарный endpoint вместо Chat Completions.
- **`Warning: The provided API key is invalid.`** — CLI не принял ключ шлюза;
  он ожидает ключ Cursor.
- **Нет поля `Override OpenAI Base URL`** — в 3.32.10 настройку нельзя
  применить; используйте OpenCode, Codex, Continue, Cline или Roo.
