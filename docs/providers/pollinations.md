# Pollinations Classic (демо-провайдер)

Опциональный провайдер **без авторизации** для проверки установки: 60 запросов/мин, 1000/сутки, 1 одновременный запрос. В реестре `"enabled": false`.

> [!WARNING]
> Публичный best-effort сервис без SLA: промпты уходят третьей стороне и могут логироваться/кэшироваться. **Не передавайте секреты, пароли, ключи и персональные данные**; не используйте как основной провайдер. ToS/privacy: https://pollinations.ai/terms и https://pollinations.ai/privacy.

Включение — явный opt-in в `.env`:

```dotenv
FP_DEMO_PROVIDER=true
```

Демо-лаунчеры для своего процесса: ставят `FP_ANONYMOUS_DAILY_REQUESTS=5`, очищают `FP_API_KEYS` и CORS, включают `FP_DEMO_ONLY=1` (реальные GLM/Qwen/DeepSeek/GigaChat отключены), требуют `FP_DEMO_PROVIDER` из `1`/`true`/`yes`/`on`/`t`/`y`, не переопределяют `FP_PORT` и `FP_PROVIDERS_FILE`. Без настройки анонимная квота — `1000`; `FP_DEMO_ONLY=1` оставляет только демо-провайдера.

После перезапуска модель доступна как `pollinations/openai-fast`:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <клиентский ключ>" \
  -H "Content-Type: application/json" \
  -d '{"model":"pollinations/openai-fast","messages":[{"role":"user","content":"ping"}]}'
```

Заголовок — **клиентский ключ шлюза** (`FP_API_KEYS`), на upstream не пересылается; upstream-секретов нет (`api_key` пуст, `auth_mode: none`, `auth_required: false`). Upstream: `POST https://text.pollinations.ai/openai`, каталог — `GET https://text.pollinations.ai/models`; модель по умолчанию — `openai-fast`. `tools` и принудительный `max_tokens` отключены; `pollinations/openai-fast` доступна напрямую и **не входит** в alias `auto`. Перед отправкой шлюз убирает `tools` и обрезает длинные системные промпты/историю (лимит публичного API 16 000 символов, иначе `413`).

Ошибки: `402`/`429` приходят клиенту с `Retry-After` и OpenAI-совместимым телом; `401` upstream не утекает заголовками клиента и даёт недоступность с fallback. `freeproxy-doctor` предупреждает о демо, `/admin/status` содержит `"demo": true`.

Исследование кандидатов (DuckDuckGo AI Chat, AI Horde и др.): [demo-research.md](../research/demo-research.md).
