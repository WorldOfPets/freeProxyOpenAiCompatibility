# Rate limiting

Лимиты защищают квоты веб-аккаунтов от одного клиента/агента и `429`/WAF; нормы
провайдеров зависят от аккаунта, шлюз быстро отдаёт `429`/`503`.

## Слои
| Слой | Где | Дефолт | Ограничивает |
|---|---:|---|
| Клиентский RPM | `FP_CLIENT_RPM` | 30 | запросы/мин/ключ |
| Клиентская concurrency | `FP_CLIENT_MAX_CONCURRENCY` | 2 | одновременные/ключ |
| Клиентская суточная | `FP_CLIENT_DAILY_REQUESTS` | 1000 | запросы/UTC-сутки/ключ |
| Анонимная суточная | `FP_ANONYMOUS_DAILY_REQUESTS` | 1000 (демо-лаунчеры: 5) | запросы/UTC-сутки без ключа |
| Общий RPM шлюза | `FP_GLOBAL_RPM` | 60 | все клиенты |
| Общая concurrency | `FP_GLOBAL_MAX_CONCURRENCY` | 8 | одновременные |
| RPM провайдера | `max_rpm` (`providers.json`) | 6/6/10 | запросы/мин к провайдеру |
| Суточная провайдера | `max_requests_per_day` | 300/300/400 | запросы/сутки к провайдеру |
| Concurrency провайдера | `max_concurrency` | 1/1/2 | одновременные к провайдеру |
| Очередь | `queue_timeout_seconds` | 60/60/8 | ожидание слота провайдера |
| Circuit breaker | автоматически | — | временно исключает сбойный upstream |
| Размер тела | `FP_MAX_BODY_BYTES` | 8 МБ | защита от гигантских промптов |
| Размер ответа upstream | `FP_MAX_UPSTREAM_BYTES` | 16 МБ | проверка в стриме без буферизации |
| Выход | `FP_MAX_OUTPUT_TOKENS` | 8192 | верхняя граница `max_tokens` |

Клиентский RPM/суточная — по API-ключу; анонимный — по IP без доверия
`X-Forwarded-For` (за reverse proxy все анонимные — один; нужны ключи).
`FP_ANONYMOUS_DAILY_REQUESTS` не меняет `FP_CLIENT_DAILY_REQUESTS`; демо-лаунчеры
форсируют `FP_ANONYMOUS_DAILY_REQUESTS=5` процессу. Демо-провайдер Pollinations
(`FP_DEMO_PROVIDER=true`/демо-лаунчеры) — мягкий предохранитель **60 запросов/мин,
1000/сутки, concurrency 1** (без локального `429`); upstream-квота не отменяется
(бесплатный Pollinations — ~1 текстовый слот/45с; `402`/`429` → ошибка с `Retry-After`).

## Профили `safe` / `balanced` / `max`
Глобально — `FP_RATE_LIMIT_PROFILE=safe|balanced|max`; у провайдера —
`rate_limit_profile` в `config/providers.json`.

| Профиль | Клиент | Провайдер | Поведение |
|---|---|---|---|
| `safe` | RPM≤6/суточная≤200/anonymous≤50/concurrency 1 | RPM≤6/суточная≤200/concurrency 1 | пауза 3–8с+jitter 0.5–2с между upstream; без burst; queue timeout≥12с |
| `balanced` | `FP_*` | `providers.json` | историческое, без изменений |
| `max` | лимиты выкл., concurrency 64 | RPM/суточные выкл., concurrency = configured `max_concurrency` | client 64 и global `min(256, FP_SERVER_LIMIT_CONCURRENCY)` — жёсткие потолки; upstream-квоты/`429` **не обходятся** |

`safe`: эффективный `queue_timeout_seconds` → 12с (pacer до 10с не даёт ложный
`503 ProviderBusy`). Health-check/discovery — мимо pacer/RPM: `/readyz` быстрый, квоту
не тратит. `max` upstream не обходит: cooldown после `429`/`Retry-After`/circuit breaker
одинаковы во всех профилях; реальный лимит у провайдера; `max` снимает лимиты шлюза и
повышает риск бана. `safe` медленнее.

```json
{"id":"glm","rate_limit_profile":"safe","max_rpm":6,"max_requests_per_day":300,"max_concurrency":1}
```

Профиль — в `/admin/status`/`/admin/providers`/`/readyz`/строках access-лога
(`rate_limit_profile`/`provider_rate_limit_profile`); клиентам — `X-RateLimit-Profile`.
Переключение на лету (admin API) временное — после рестарта действует `.env`:
```bash
curl -X POST http://127.0.0.1:8080/admin/rate-limit-profile \
  -H "X-Admin-Key: <admin-key>" \
  -H "Content-Type: application/json" \
  -d '{"profile":"safe"}'
```

Ответ:
`profile`/effective/desired `client_limits`/`rate_limit_warning`/`restart_required`. При
активных запросах новые RPM/суточные/pacer — сразу; concurrency — **pending** до
освобождения последнего слота; `/admin/status` — `rate_limit_pending`/`*_desired`.
Частично — HTTP `202`/`status: "partial"`/`ok: false`/`restart_required`; всё — HTTP
`200`/`status: "applied"`. Постоянно —
`FP_RATE_LIMIT_PROFILE`/`rate_limit_profile` провайдера + перезапуск.

## Алгоритм
- RPM — **sliding window** 60с (не bucket по минуте: всплеск в конце не даёт двойной
  квоты); суточная — UTC-дата, сброс `00:00 UTC`.
- Проверка/списание без `await` между ними — гонки не проскакивают лимит. Сначала все
  слои; отказ → счётчики не списываются (кроме редких гонок внешнего слоя).
  Клиентская concurrency — внешний слой: слот до проверки RPM/суточной/global, поэтому
  `429 client_concurrency` не тратит счётчики; поздний отказ освобождает слот.
- Alias: каждая upstream-попытка расходует RPM/квоту **провайдера**, клиентский
  запрос — один раз. `429` провайдера → cooldown с `Retry-After` и следующий кандидат
  алиаса; валидный `Retry-After` ограничен `MAX_RETRY_AFTER_SECONDS` (3600с),
  некорректные/нефинитные/переполняющие `datetime` игнорируются → 30с. Потолок 3600с —
  только breaker, не клиентский `Retry-After`; несколько кандидатов — клиенту
  наименьшая пауза, включая локальную (chat busy, лимитер).
- Три подряд сетевых/`5xx` → cooldown 15→30→60… до 300с; успех сбрасывает счётчик.

### Очередь
Провайдерский слот ждут до `queue_timeout_seconds` (60/60/8), общий — до
`FP_GLOBAL_QUEUE_TIMEOUT_SECONDS` (10с). Нет слота → `503 provider_busy`/`gateway_busy`
с `Retry-After` (перегрузка, не квота). Без concurrency-слота RPM/квота провайдера не
расходуются.

## Verification и слоты
Captcha/WAF/auth-ошибка в HITL — не сбой: breaker **не открывается**,
`metrics.record_error` не вызывается; слоты свободны, ожидание не ест concurrency:
1. provider slot+global semaphore; verification-сигнал → **освободить оба**, ждать
   `broker.wait(hold_seconds)`.
2. `complete` → слоты заново (`queue_timeout_seconds`/`FP_GLOBAL_QUEUE_TIMEOUT_SECONDS`);
   нет — `503 provider_busy`/`gateway_busy`. Provider RPM/суточная исчерпаны →
   `429 RateLimitExceeded` (`provider:*`), верификация не теряется. Повтор target —
   **новый provider request**: RPM/квота провайдера снова, клиентский лимит — один раз.
3. `FP_VERIFICATION_MAX_ATTEMPTS` — лимит раундов, затем сессия `failed`.
   `FP_VERIFICATION_FALLBACK_ON_TIMEOUT=true`: hold-timeout → alias fallback; global
   semaphore перед upstream-попыткой следующего target — заново (после его conversation
   lease при Sticky chat) и до конца ответа; provider slot предыдущего target свободен,
   сессия открыта.

Non-parkable (`provider_not_configured`, `waf_ip`, GigaChat `env_config`, `wait`, `none`) HITL не создают и не удерживают
запрос на `FP_VERIFICATION_HOLD_SECONDS`: `provider_not_configured` (нет токена/кредов) сразу даёт fallback или `503` без
сессии. `browser_unavailable` (Qwen) тоже не паркуется. Следующий target — **обычный сбой breaker/metrics** (настоящий upstream-статус в
`record_failure`/`metrics.record_error`; `429` → cooldown по `Retry-After`, затем
alias). `failures`/классификация видят настоящий статус (429 не → `503`); последний
target — `503 verification_required` без `verification.id`. `mode=async` не ждёт: слоты
сразу свободны, клиент — `503` с `verification_id`; `mode=off` — breaker+fallback. Одна
активная сессия/провайдер, `max_concurrency` не растёт: `hybrid` — новые attach как
waiters и ждут; `async` — attach, сразу `503` с тем же `verification_id`.
`verification_paused` — тоже verification-сигнал: attach к активной сессии, без второго
браузера/breaker. Клиентская concurrency (`FP_CLIENT_MAX_CONCURRENCY`) на hold
**освобождается**; перед повтором — заново, иначе `429 client_concurrency` с
`Retry-After`. Лимит не превышается, верификация не теряется.

## Заголовки
`X-RateLimit-Reset` — Unix timestamp освобождения окна/квоты. Успешный ответ:
```text
X-RateLimit-Profile:balanced
X-RateLimit-Limit:30
X-RateLimit-Remaining:27
X-RateLimit-Reset:1760000000
X-RateLimit-Policy:30;w=60
X-RateLimit-Daily-Limit:1000
X-RateLimit-Daily-Remaining:997
X-RateLimit-Daily-Reset:1760054400
X-RateLimit-Global-Limit:60
X-RateLimit-Global-Remaining:58
X-RateLimit-Global-Reset:1760000000
```
При превышении:
```http
HTTP/1.1 429 Too Many Requests
Retry-After:42
X-RateLimit-Scope:client_rpm
X-RateLimit-Profile:balanced
Content-Type:application/json
```

```json
{"error":{"message":"Client rate limit exceeded (30 requests/minute)","type":"rate_limit_error","code":"rate_limit_exceeded","param":null}}
```
`X-RateLimit-Scope`:
`client_rpm`/`client_daily`/`client_concurrency`/`gateway_rpm`/`provider:glm`/`provider:qwen`/`provider:deepseek`/`provider:...:daily`/`providers`
(все кандидаты алиаса у лимита). `503` с `Retry-After` — не квота, а
недоступность/перегрузка (`provider_busy`/`provider_unavailable`/`gateway_busy`).

## Настройка
```dotenv
FP_CLIENT_RPM=20
FP_CLIENT_DAILY_REQUESTS=800
FP_ANONYMOUS_DAILY_REQUESTS=5
FP_GLOBAL_RPM=45
FP_GLOBAL_MAX_CONCURRENCY=6
```
```json
{"max_rpm":10,"max_requests_per_day":400,"max_concurrency":2,"queue_timeout_seconds":8}
```
Консервативный старт; стабильные upstream без `429` → +20–30% за раз, наблюдая
`/admin/stats` (ошибки/`provider_rate_limited`), `/admin/providers`
(breaker/used RPM/active concurrency), `/readyz`/`Retry-After`.

## Почему не TPM
Точный подсчёт токенов в streaming требует доверия к `usage`, который веб-прокси
отдают не всегда; шлюз ограничивает запросы/concurrency/размер выхода. TPM — на
upstream'е/reverse proxy, где известен биллинг.

## Что делать при 429
1. `Retry-After`/`X-RateLimit-Scope` → подождать; не ретраить сразу. Проверить
   параллельные агенты/IDE; уменьшить `FP_GLOBAL_MAX_CONCURRENCY`/`max_concurrency`
   провайдера.
2. Срочно — модель другого провайдера (`glm`/`qwen-max`/`deepseek-chat`); регулярный
   `429` upstream — поднять лимиты/аккаунты или уменьшить `max_rpm` в `providers.json`.

## Сброс
Админ-эндпоинты (`FP_ADMIN_API_KEY`; без него `403`, пока не `FP_LOCAL_UI=1` — тогда
только loopback):
```bash
curl -X POST http://127.0.0.1:8080/admin/providers/glm/reset -H "X-Admin-Key: <admin-key>"
curl -X POST http://127.0.0.1:8080/admin/limits/reset -H "X-Admin-Key: <admin-key>"
```

Сброс лимитов не отменяет cooldown upstream'а и не лечит истёкшую авторизацию.
