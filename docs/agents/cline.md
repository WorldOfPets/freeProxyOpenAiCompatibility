# Cline

Cline — GUI-расширение VS Code; проверено вручную в UI 2026-11-28. Файлового
конфига нет: `freeproxy-setup --agent cline` только печатает значения и не
трогает storage Cline. Общие требования и модели — в [гайде](../agents.md).

## Настройка Cline

Запустите `uv run freeproxy-setup --agent cline` и перенесите значения в
VS Code: Cline → **Settings** → **API Configuration**:

1. **API Provider**: `OpenAI Compatible`.
2. **Base URL**: `http://127.0.0.1:8080/v1` (Cline сам дописывает `/chat/completions`).
3. **API Key**: клиентский ключ из `FP_API_KEYS` (хранится настройками Cline).
4. **Model ID**: `coding` (или другой алиас из общей таблицы).

## Проверка Cline

В чате выберите модель и отправьте `Reply with exactly: cline-ok`.
Ожидаемый ответ: `cline-ok`. Проверка ручная, в среде проверки не выполнялась.
