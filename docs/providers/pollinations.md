# Pollinations Classic (демо-провайдер)

Опциональный провайдер **без авторизации** для проверки установки: 60 запросов
в минуту, 1000 запросов в сутки на уровне провайдера и один одновременный
запрос. Демо-лаунчеры для своего процесса принудительно ставят квоту
анонимного клиента пять (`FP_ANONYMOUS_DAILY_REQUESTS=5`), очищают
`FP_API_KEYS` и CORS и включают `FP_DEMO_ONLY=1`, поэтому реальные
GLM/Qwen/DeepSeek/GigaChat в этом процессе отключены, а любое значение
`FP_DEMO_PROVIDER`, кроме `1`/`true`/`yes`/`on`/`t`/`y`, заставляет лаунчер
отказаться от запуска. Порт (`FP_PORT`) и файл реестра (`FP_PROVIDERS_FILE`)
лаунчер намеренно не переопределяет: значения из `.env` дочерний шлюз
использует как обычно. При обычном запуске без явной настройки анонимная квота
остаётся `1000`. В реестре провайдер сохранён с `"enabled": false`, поэтому обычный
запуск шлюза его не использует.

> [!WARNING]
> Это публичный best-effort сервис без SLA. Промпты уходят третьей стороне и
> могут логироваться или кэшироваться. **Не передавайте через него секреты,
> пароли, ключи и персональные данные** и не используйте как основной провайдер.
> ToS/privacy: https://pollinations.ai/terms и https://pollinations.ai/privacy.

Включение — явный opt-in в `.env`:

```dotenv
FP_DEMO_PROVIDER=true
```

`FP_DEMO_ONLY=1` оставляет включённым только демо-провайдера; демо-лаунчеры
ставят его автоматически.

После перезапуска шлюза модель доступна как `pollinations/openai-fast`:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <клиентский ключ>" \
  -H "Content-Type: application/json" \
  -d '{"model":"pollinations/openai-fast","messages":[{"role":"user","content":"ping"}]}'
```

Ключ в заголовке выше — **клиентский ключ шлюза** (`FP_API_KEYS`); на upstream
он не пересылается. Настроек upstream-секретов нет: `api_key` пуст,
`auth_mode: none`, `auth_required: false`.

Endpoint upstream: `POST https://text.pollinations.ai/openai`, каталог моделей —
`GET https://text.pollinations.ai/models`. Модель по умолчанию — `openai-fast`;
`tools` и принудительный `max_tokens` для демо отключены. Модель
`pollinations/openai-fast` доступна напрямую и **не входит** в алиас `auto`.
Перед отправкой в Pollinations шлюз убирает `tools` и обрезает длинные
системные промпты/историю демо-запроса, чтобы не получать `413` от публичного
API с лимитом 16 000 символов.

Ошибки: `402` (и `429`) приходят клиенту с сохранённым `Retry-After` и
OpenAI-совместимым телом; `401` upstream не даёт утечки заголовков клиента и
обрабатывается как недоступность провайдера с fallback. При включении демо
`freeproxy-doctor` показывает отдельное предупреждение, а статус провайдера в
`/admin/status` содержит `"demo": true`.

Исследование кандидатов (DuckDuckGo AI Chat, AI Horde и другие):
[demo-research.md](../research/demo-research.md).
