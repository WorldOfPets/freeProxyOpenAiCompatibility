# Roo Code

Roo Code — GUI-расширение VS Code; проверено вручную в UI 2026-11-28. Файлового
конфига нет: `freeproxy-setup --agent roo` только печатает значения и не трогает
storage Roo. Общие требования и модели — в [гайде](../agents.md).

## Настройка Roo Code

Запустите `uv run freeproxy-setup --agent roo` и перенесите значения в
VS Code: Roo Code → **Settings** → **Providers**:

1. **Provider**: `OpenAI Compatible`.
2. **Base URL**: `http://127.0.0.1:8080/v1` (Roo сам дописывает `/chat/completions`).
3. **API Key**: клиентский ключ из `FP_API_KEYS` (хранится самим Roo).
4. **Model ID**: `coding` (или другой алиас из общей таблицы).

## Проверка Roo Code

В чате выберите модель и отправьте `Reply with exactly: roo-ok`.
Ожидаемый ответ: `roo-ok`. Проверка ручная, в среде проверки не выполнялась.
