# Roo Code

Статус: проверено вручную в UI (подтверждено пользователем) 2026-11-28. Roo
Code — GUI-расширение VS Code; настройка выполняется через его настройки, а не
через `freeproxy-setup`.

## Предварительные требования

- VS Code с установленным расширением Roo Code.
- FreeProxyAPI запущен на `http://127.0.0.1:8080`.
- Авторизован хотя бы один нативный провайдер: `uv run freeproxy-auth status`.
- У вас есть клиентский ключ из `FP_API_KEYS`.

## 1. Настройка

Напечатайте точные значения:

```bash
uv run freeproxy-setup --agent roo
```

CLI никогда не пишет в хранилище Roo. В VS Code:

1. Откройте Roo Code → **Settings** → **Providers**.
2. **Provider**: `OpenAI Compatible`.
3. **Base URL**: `http://127.0.0.1:8080/v1`.
4. **API Key**: клиентский ключ из `FP_API_KEYS` (хранится самим Roo).
5. **Model ID**: `coding` (или `auto`, `fast`, `reasoning`, `vision`).

Base URL должен заканчиваться на `/v1`; Roo сам дописывает
`/chat/completions`.

## 2. Установка ключа API

Возьмите ключ из своего окружения и вставьте значение в поле API Key в Roo:

```bash
export FREEPROXY_API_KEY="<client key>"
```

Roo хранит секреты провайдеров в secret storage VS Code, а не в общем файле
конфигурации. Не коммитьте ключ, не кладите его в настройки проекта и не
показывайте на скриншоте.

## 3. Проверка

В чате Roo Code выберите настроенную модель и отправьте:

```text
Reply with exactly: roo-ok
```

Ожидаемый ответ: `roo-ok`. Это **ручная проверка**, она не выполнялась в среде
проверки.

## Модели

Используйте эти Model ID напрямую:

- `auto` — GLM Flash → Qwen Max → DeepSeek Chat → Arena.
- `fast` — GLM Flash → Qwen Plus → DeepSeek Chat → Arena.
- `coding` — Qwen 3.7 Plus → GLM 4.7 → DeepSeek Chat → Arena.
- `reasoning` — DeepSeek Reasoner → GLM 5.3 → Qwen Max.
- `vision` — Qwen 3.8 Max → GLM-5v.
- `arena-ai` — Arena Gemini 3.8 Flash → Qwen Max → DeepSeek Chat.
  Arena experimental (ToS/аккаунт risk), `tools: false`.

Arena в цепочках `auto`/`fast`/`coding` — local opt-in. Пока она выключена,
эти alias'ы идут в GLM/Qwen/DeepSeek, а `arena-ai` начинается с Qwen.

Namespaced ID, например `glm/glm-4.7` и `deepseek/deepseek-chat`, тоже
работают и обходят alias-fallback. Актуальный список — в `/v1/models`.

## Ограничения

- Агентное использование инструментов в Roo не проверялось вживую. Шлюз
  пересылает `tool_calls`, но нативные провайдеры используют prompt shim,
  кроме Arena: с непустым `tools` она не выбирается, а демо-провайдер вычищает tools.
- Нативные провайдеры понижают изображения до `[image]`.
- Roo хранит секреты в secret storage VS Code; экспорт/импорт или синхронизация
  профиля могут перенести их на другую машину.
- Названия пунктов GUI различаются между релизами Roo; значения выше остаются
  прежними.

## Устранение неполадок

- **401 `invalid_api_key`** — поле ключа пустое или содержит токен upstream-
  провайдера вместо клиентского ключа из `FP_API_KEYS`.
- **404 `model_not_found`** — Model ID указан с ошибкой или в Base URL нет
  `/v1` (либо он уже включает `/chat/completions`).
- **429 `rate_limit_exceeded`** — смотрите `Retry-After` и `X-RateLimit-*`.
  Цикл инструментов Roo может отправлять много запросов. Снизьте concurrency
  или подождите.
- **503 `provider_unavailable`** — все кандидаты alias'а недоступны или в
  cooldown. Проверьте `/readyz` и лог шлюза.
- **Streaming останавливается** — шлюз отправляет терминальное событие
  `stream_interrupted`; повторите или выберите прямую модель.
