# Cline

Статус: проверено вручную в UI (подтверждено пользователем) 2026-11-28. Cline —
GUI-расширение VS Code; `freeproxy-setup` только печатает значения и никогда не
пишет в его storage. Общие требования, ключ, модели и ошибки — в
[гайде](../agents.md).

## Настройка Cline

`uv run freeproxy-setup --agent cline` печатает значения. В VS Code откройте
Cline → **Settings** → **API Configuration**:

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
