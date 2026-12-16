# Rate limiting

Лимиты не дают одному клиенту/агенту выесть квоты веб-аккаунтов и спровоцировать `429`/WAF. Нормы провайдеров меняются и зависят от аккаунта; шлюз делает поток предсказуемым и быстро отдаёт `429`/`503` вместо шквала ошибок.

## Слои
| Слой | Где настраивается | По умолчанию | Что ограничивает |
|---|---|---:|---|
| Клиентский RPM | `FP_CLIENT_RPM` | 30 | запросы/мин на API-ключ |
| Клиентская concurrency | `FP_CLIENT_MAX_CONCURRENCY` | 2 | одновременные запросы на ключ |
| Клиентская суточная квота | `FP_CLIENT_DAILY_REQUESTS` | 1000 | запросы/UTC-сутки на ключ |
| Анонимная суточная квота | `FP_ANONYMOUS_DAILY_REQUESTS` | 1000 (демо-лаунчеры: 5) | запросы/UTC-сутки без ключа |
| Общий RPM шлюза | `FP_GLOBAL_RPM` | 60 | все клиенты вместе |
| Общая concurrency | `FP_GLOBAL_MAX_CONCURRENCY` | 8 | одновременные запросы |
| RPM провайдера | `max_rpm` в `providers.json` | 6/6/10 | запросы/мин к конкретному провайдеру |
| Суточная квота провайдера | `max_requests_per_day` | 300/300/400 | запросы/сутки к провайдеру |
| Concurrency провайдера | `max_concurrency` | 1/1/2 | одновременные запросы к провайдеру |
| Очередь | `queue_timeout_seconds` | 60/60/8 | сколько ждать слот провайдера |
| Circuit breaker | автоматически | — | временно исключает сбойный upstream |
| Размер тела | `FP_MAX_BODY_BYTES` | 8 МБ | защита от гигантских промптов |
| Размер ответа upstream | `FP_MAX_UPSTREAM_BYTES` | 16 МБ | проверяется во время стрима, без полной буферизации |
| Выход | `FP_MAX_OUTPUT_TOKENS` | 8192 | верхняя граница `max_tokens` |

Клиентский RPM и суточная квота считаются по API-ключу; в анонимном режиме — по IP без доверия `X-Forwarded-For`
(за reverse proxy все анонимные клиенты считаются одним — используйте ключи). `FP_ANONYMOUS_DAILY_REQUESTS` не меняет
`FP_CLIENT_DAILY_REQUESTS`; демо-лаунчеры принудительно выставляют `FP_ANONYMOUS_DAILY_REQUESTS=5` для своего процесса.
Демо-провайдер Pollinations (`FP_DEMO_PROVIDER=true` или демо-лаунчеры) имеет локальный предохранитель **60
запросов/мин, 1000/сутки, concurrency 1** — мягкий, чтобы клиент не получал локальный `429` вместо ответа. Квота
upstream не отменяется: бесплатный Pollinations даёт ~1 текстовый слот в 45 с, при `402`/`429` шлюз возвращает ошибку с
`Retry-After`.

## Профили `safe` / `balanced` / `max`
Профиль задаётся глобально `FP_RATE_LIMIT_PROFILE=safe|balanced|max` и переопределяется для провайдера полем `rate_limit_profile` в `config/providers.json`.

| Профиль | Клиент | Провайдер | Поведение |
|---|---|---|---|
| `safe` | RPM ≤ 6, суточная ≤ 200, anonymous ≤ 50, concurrency 1 | RPM ≤ 6, суточная ≤ 200, concurrency 1 | пауза между upstream-запросами 3–8 с + jitter 0.5–2 с; без burst; queue timeout не меньше 12 с |
| `balanced` | значения из `FP_*` | значения из `providers.json` | историческое поведение, ничего не меняется |
| `max` | лимиты выключены, concurrency 64 | RPM/суточные выключены, concurrency — configured `max_concurrency` | client 64 и global `min(256, FP_SERVER_LIMIT_CONCURRENCY)` — жёсткие потолки; upstream-квоты и `429` **не обходятся** |

`safe` поднимает эффективный `queue_timeout_seconds` до 12 с, чтобы pacer (до 10 с) не давал ложный `503 ProviderBusy`.
Health-check и discovery идут мимо pacer/RPM: `/readyz` остаётся быстрым и не тратит квоту. `max` не обходит upstream:
cooldown после `429`, `Retry-After` и circuit breaker одинаковы во всех профилях; реальный лимит остаётся у провайдера,
`max` лишь снимает ограничения шлюза и повышает риск бана. `safe` — заметно медленнее.

Пример: `FP_RATE_LIMIT_PROFILE=safe`; для провайдера:
```json
{"id": "glm", "rate_limit_profile": "safe", "max_rpm": 6, "max_requests_per_day": 300, "max_concurrency": 1}
```

Профиль виден в `/admin/status`, `/admin/providers`, `/readyz` и каждой строке access-лога (`rate_limit_profile` / `provider_rate_limit_profile`); клиентам — `X-RateLimit-Profile`. Переключение на лету через admin API временное — после рестарта действует `.env`:
```bash
curl -X POST http://127.0.0.1:8080/admin/rate-limit-profile \
  -H "X-Admin-Key: <admin-key>" \
  -H "Content-Type: application/json" \
  -d '{"profile":"safe"}'
```

Ответ содержит `profile`, effective/desired `client_limits`, `rate_limit_warning`, `restart_required`. При активных
запросах новые RPM/суточные/pacer применяются сразу, новая concurrency — **pending** до освобождения последнего слота;
`/admin/status` показывает `rate_limit_pending` и `*_desired`. Частичное применение — HTTP `202`, `status: "partial"`,
`ok: false`, список `restart_required`; HTTP `200` + `status: "applied"` — всё применилось. Постоянно —
`FP_RATE_LIMIT_PROFILE` (или `rate_limit_profile` провайдера) + перезапуск.

## Алгоритм
- RPM — **sliding window** на 60 секунд, не жёсткий bucket по минуте (всплеск в конце минуты не даёт двойной квоты); суточная квота — по UTC-дате, сброс в `00:00 UTC`.
- Проверка и списание без `await` между ними — запросы не «проскакивают» лимит из-за гонки. Сначала проверяются все
  слои; если один против, счётчики не списываются (кроме внешнего слоя в редких гонках). Клиентская concurrency — самый
  внешний слой: слот берётся до проверки RPM/суточной/global квоты, поэтому `429 client_concurrency` не расходует
  счётчики; при отказе позднего слоя слот освобождается.
- Alias может сделать несколько upstream-попыток: каждая расходует RPM/квоту **провайдера**, клиентский запрос считается
  один раз. `429` от провайдера → cooldown с учётом `Retry-After` и следующий кандидат алиаса; валидный `Retry-After`
  ограничен `MAX_RETRY_AFTER_SECONDS` (3600 с), некорректные/нефинитные/переполняющие `datetime` значения игнорируются →
  30 с. Потолок 3600 с ограничивает только breaker, не клиентский `Retry-After`; при нескольких кандидатах клиент
  получает наименьшую паузу, включая локальную (chat busy, лимитер).
- После трёх подряд сетевых/`5xx` ошибок — cooldown 15 → 30 → 60 … до 300 с; успешный запрос сбрасывает счётчик.

### Очередь
Провайдерский слот ждут до `queue_timeout_seconds` (60/60/8), общий — до `FP_GLOBAL_QUEUE_TIMEOUT_SECONDS` (10 с). Нет слота → `503 provider_busy`/`gateway_busy` с `Retry-After` (перегрузка, не квота). Не дождавшийся concurrency-слота запрос не сжигает RPM/квоту провайдера.

## Verification и слоты
Captcha/WAF/auth-ошибка в HITL — не обычный сбой: пока запрос ждёт человека, breaker **не открывается**, `metrics.record_error` не вызывается. Слоты освобождаются, чтобы ожидание не съедало concurrency:
1. Запрос получает provider slot и global semaphore; при verification-сигнале **освобождает оба слота** и ждёт `broker.wait(hold_seconds)`.
2. После `complete` слоты берутся заново с таймаутами `queue_timeout_seconds`/`FP_GLOBAL_QUEUE_TIMEOUT_SECONDS`; нет —
   `503 provider_busy`/`gateway_busy`. Исчерпанные provider RPM/суточная квота → `429 RateLimitExceeded`
   (scope `provider:*`), верификация не теряется. Повтор того же target — **новый provider request**: RPM/квота
   провайдера расходуются снова, клиентский лимит уже списан один раз.
3. `FP_VERIFICATION_MAX_ATTEMPTS` ограничивает раунды; после — сессия `failed`.
   `FP_VERIFICATION_FALLBACK_ON_TIMEOUT=true` после hold-timeout продолжает alias fallback: global semaphore перед
   upstream-попыткой следующего target берётся заново (после его conversation lease, если Sticky chat включён) и
   держится до конца ответа; provider slot предыдущего target уже освобождён, сессия открыта.

Non-parkable сигналы (`waf_ip`, GigaChat `env_config`, `wait`, `none`) HITL-сессию не создают: со следующим target это
**обычный сбой для breaker/metrics** — реальный upstream-статус в `record_failure`/`metrics.record_error`, для `429`
cooldown по `Retry-After`, затем alias. `failures` и итоговая классификация видят настоящий статус, поэтому 429 не
превращается в `503`; на последнем target — `503 verification_required` без `verification.id`. `mode=async` не ждёт:
слоты освобождаются сразу, клиент получает `503` с `verification_id`; `mode=off` — прежняя логика breaker + fallback.
Одна активная сессия на провайдера, `max_concurrency` не растёт: в `hybrid` новые запросы attach'атся как waiters и
ждут; в `async` — attach'атся, но сразу получают `503` с тем же `verification_id`. `verification_paused` — тоже
verification-сигнал: attach к активной сессии, без второго браузера и без открытия breaker. Клиентская concurrency
(`FP_CLIENT_MAX_CONCURRENCY`) на время hold **освобождается**; перед повтором слот берётся заново, иначе
`429 client_concurrency` с `Retry-After`. Лимит не превышается, завершённая верификация не теряется.

## Заголовки
Успешный ответ (`X-RateLimit-Reset` — Unix timestamp освобождения окна/квоты):
```text
X-RateLimit-Profile: balanced
X-RateLimit-Limit: 30
X-RateLimit-Remaining: 27
X-RateLimit-Reset: 1760000000
X-RateLimit-Policy: 30;w=60
X-RateLimit-Daily-Limit: 1000
X-RateLimit-Daily-Remaining: 997
X-RateLimit-Daily-Reset: 1760054400
X-RateLimit-Global-Limit: 60
X-RateLimit-Global-Remaining: 58
X-RateLimit-Global-Reset: 1760000000
```
При превышении:
```http
HTTP/1.1 429 Too Many Requests
Retry-After: 42
X-RateLimit-Scope: client_rpm
X-RateLimit-Profile: balanced
Content-Type: application/json
```

```json
{"error":{"message":"Client rate limit exceeded (30 requests/minute)","type":"rate_limit_error","code":"rate_limit_exceeded","param":null}}
```
`X-RateLimit-Scope`: `client_rpm`, `client_daily`, `client_concurrency`, `gateway_rpm`,
`provider:glm`/`provider:qwen`/`provider:deepseek`, `provider:...:daily`, `providers`
(все кандидаты алиаса упёрлись в лимиты). `503` с `Retry-After` — не квота, а недоступность/перегрузка
(`provider_busy`, `provider_unavailable`, `gateway_busy`).

## Настройка
```dotenv
FP_CLIENT_RPM=20
FP_CLIENT_DAILY_REQUESTS=800
FP_ANONYMOUS_DAILY_REQUESTS=5
FP_GLOBAL_RPM=45
FP_GLOBAL_MAX_CONCURRENCY=6
```
```json
{"max_rpm": 10, "max_requests_per_day": 400, "max_concurrency": 2, "queue_timeout_seconds": 8}
```
Начинайте консервативно; при стабильных upstream без `429` поднимайте на 20–30% за раз, наблюдая `/admin/stats` (ошибки, `provider_rate_limited`), `/admin/providers` (breaker, used RPM, active concurrency), `/readyz` и `Retry-After`.

## Почему не TPM
Точный подсчёт токенов в streaming требует доверять `usage`, который веб-прокси отдают не всегда; шлюз ограничивает запросы, concurrency и размер выхода. TPM лучше добавлять на уровне upstream'а или reverse proxy, где известен биллинг.

## Что делать при 429
1. Прочитайте `Retry-After` и `X-RateLimit-Scope`, подождите; не ретрайте сразу. Проверьте параллельные агенты/IDE; уменьшите `FP_GLOBAL_MAX_CONCURRENCY` или `max_concurrency` провайдера.
2. Для срочной задачи выберите модель другого провайдера (`glm`/`qwen-max`/`deepseek-chat`); регулярный `429` от upstream — поднимите его лимиты/аккаунты или уменьшите `max_rpm` в `providers.json`.

## Сброс
Админ-эндпоинты (нужен `FP_ADMIN_API_KEY`; без него `403`, пока не включён `FP_LOCAL_UI=1`, тогда только loopback):
```bash
curl -X POST http://127.0.0.1:8080/admin/providers/glm/reset -H "X-Admin-Key: <admin-key>"
curl -X POST http://127.0.0.1:8080/admin/limits/reset -H "X-Admin-Key: <admin-key>"
```

Сброс лимитов не отменяет cooldown upstream'а и не лечит истёкшую авторизацию.
