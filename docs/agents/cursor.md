# Cursor

Cursor 3.32.10 **несовместим** с FreeProxyAPI (проверено 2026-11-28). Общие
требования и модели — в [гайде](../agents.md).

## Настройка Cursor

Файлового конфига нет: `freeproxy-setup --agent cursor` только печатает
значения и не может настроить ни IDE, ни CLI. В 3.32.10 нет **Override OpenAI
Base URL**. Значения для старых сборок, где такой override ещё был:

- Base URL: `http://127.0.0.1:8080/v1`
- API key: клиентский ключ из `FP_API_KEYS` (не вставляйте его в файл в этом
  репозитории)
- Model ID: алиас или namespaced ID, например `deepseek/deepseek-chat`

## Проверка Cursor

```bash
uv run freeproxy-setup --agent cursor
```

Команда печатает справку; применить значения в Cursor 3.32.10 нельзя.
