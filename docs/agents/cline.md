# Cline

Cline — GUI-расширение VS Code; проверено вручную в UI (подтверждено
пользователем) 2026-11-28. Файлового конфига CLI не пишет:
`freeproxy-setup --agent cline` только печатает значения и никогда не трогает
storage Cline. Общие требования, ключ, модели и ошибки — в
[гайде](../agents.md).

## Настройка Cline

Запустите `uv run freeproxy-setup --agent cline` и перенесите значения в
VS Code: Cline → **Settings** → **API Configuration**:

1. **API Provider**: `OpenAI Compatible`.
2. **Base URL**: `http://127.0.0.1:8080/v1`.
3. **API Key**: клиентский ключ из `FP_API_KEYS` (хранится настройками Cline).
4. **Model ID**: `coding` (или другой алиас из общей таблицы).

Base URL должен заканчиваться на `/v1`; Cline сам дописывает
`/chat/completions`.

## Проверка Cline

В чате Cline выберите модель и отправьте:

```text
Reply with exactly: cline-ok
```

Ожидаемый ответ: `cline-ok`. Это **ручная проверка**, в среде проверки она не
выполнялась.
