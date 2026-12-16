# Roo Code

Roo Code — GUI-расширение VS Code; проверено вручную в UI (подтверждено
пользователем) 2026-11-28. Файлового конфига CLI не пишет:
`freeproxy-setup --agent roo` только печатает значения и никогда не трогает
storage Roo. Общие требования, ключ, модели и ошибки — в
[гайде](../agents.md).

## Настройка Roo Code

Запустите `uv run freeproxy-setup --agent roo` и перенесите значения в
VS Code: Roo Code → **Settings** → **Providers**:

1. **Provider**: `OpenAI Compatible`.
2. **Base URL**: `http://127.0.0.1:8080/v1`.
3. **API Key**: клиентский ключ из `FP_API_KEYS` (хранится самим Roo).
4. **Model ID**: `coding` (или другой алиас из общей таблицы).

Base URL должен заканчиваться на `/v1`; Roo сам дописывает
`/chat/completions`.

## Проверка Roo Code

В чате Roo Code выберите модель и отправьте:

```text
Reply with exactly: roo-ok
```

Ожидаемый ответ: `roo-ok`. Это **ручная проверка**, в среде проверки она не
выполнялась.
