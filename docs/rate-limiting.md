# Rate limiting

Лимиты не дают одному клиенту или агенту выесть динамические квоты веб-аккаунтов и спровоцировать `429`/WAF у upstream'ов. Официальные нормы провайдеров гарантировать нельзя: они меняются и зависят от аккаунта. Шлюз делает поток предсказуемым и быстро отдаёт `429`/`503` вместо шквала ошибок.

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

Клиентский RPM и суточная квота считаются по API-ключу. В анонимном режиме идентификатор — IP-адрес (без доверия `X-Forwarded-For`): за reverse proxy анонимные клиенты будут считаться одним клиентом, поэтому используйте ключи. Анонимная квота задаётся отдельно через `FP_ANONYMOUS_DAILY_REQUESTS` и не меняет `FP_CLIENT_DAILY_REQUESTS` для клиентов с ключом. Демо-лаунчеры принудительно выставляют `FP_ANONYMOUS_DAILY_REQUESTS=5` для своего процесса; обычный запуск остаётся с обычным значением по умолчанию.

Демо-провайдер Pollinations (включается только `FP_DEMO_PROVIDER=true` или через демо-лаунчеры) имеет локальный предохранитель **60 запросов/мин, 1000 запросов/сутки, concurrency 1**. Он специально мягкий: жёсткий лимит 1 запрос/мин заставлял клиента (`OpenCode`) получать локальный `429` и тратить время на повторы вместо самого ответа. Предохранитель не отменяет квоту upstream: бесплатный Pollinations даёт примерно один текстовый слот в 45 секунд, а при `402`/`429` от сервиса шлюз всё равно вернёт ошибку с `Retry-After`.

## Профили `safe` / `balanced` / `max`

Один набор лимитов не подходит всем: `safe` нужен, чтобы реже провоцировать бан веб-аккаунта, а `max` — для максимальной пропускной способности. Профиль задаётся глобально через `FP_RATE_LIMIT_PROFILE=safe|balanced|max` и может быть переопределён для конкретного провайдера полем `rate_limit_profile` в `config/providers.json`.

| Профиль | Клиент | Провайдер | Поведение |
|---|---|---|---|
| `safe` | RPM ≤ 6, суточная ≤ 200, anonymous ≤ 50, concurrency 1 | RPM ≤ 6, суточная ≤ 200, concurrency 1 | пауза между upstream-запросами 3–8 с + jitter 0.5–2 с; без burst; queue timeout не меньше 12 с |
| `balanced` | значения из `FP_*` | значения из `providers.json` | историческое поведение, ничего не меняется |
| `max` | лимиты выключены, concurrency 64 | RPM/суточные выключены, concurrency — configured `max_concurrency` | client 64 и global `min(256, FP_SERVER_LIMIT_CONCURRENCY)` — жёсткие потолки; upstream-квоты и `429` **не обходятся** |

`safe` также увеличивает эффективный `queue_timeout_seconds` провайдера до 12 с, чтобы pacer (до 10 с) не приводил к ложному `503 ProviderBusy`. Health-check и discovery-запросы намеренно идут мимо pacer/RPM: `/readyz` должен оставаться быстрым и не расходовать пользовательскую квоту.

`max` не «притворяется», что обходит upstream: cooldown после `429`, `Retry-After` и circuit breaker работают одинаково во всех профилях. Реальный лимит аккаунта остаётся у провайдера; `max` лишь убирает искусственные ограничения шлюза и повышает риск бана. Для `safe` ожидайте заметно более медленные ответы — это цена снижения риска.

```dotenv
# .env
FP_RATE_LIMIT_PROFILE=safe
```

```json
// config/providers.json: только этот провайдер идёт в safe,
// остальные наследуют глобальный профиль
{
  "id": "glm",
  "rate_limit_profile": "safe",
  "max_rpm": 6,
  "max_requests_per_day": 300,
  "max_concurrency": 1
}
```

Профиль виден в `/admin/status`, `/admin/providers`, `/readyz` и в каждой строке access-лога (`rate_limit_profile` / `provider_rate_limit_profile`). `X-RateLimit-Profile` возвращается клиентам.

Профиль можно переключить на лету (например, из будущего UI) через admin API; изменение временное — после рестарта снова действует `.env`:

```bash
curl -X POST http://127.0.0.1:8080/admin/rate-limit-profile \
  -H "X-Admin-Key: <admin-key>" \
  -H "Content-Type: application/json" \
  -d '{"profile":"safe"}'
```

Ответ содержит `profile`, effective/desired `client_limits`, `rate_limit_warning` и `restart_required`. Если в момент переключения есть активные запросы, новые RPM/суточные/pacer применяются сразу, а новая concurrency становится **pending** и применяется при освобождении последнего слота; `/admin/status` показывает `rate_limit_pending` и `*_desired`. При частичном применении ответ имеет HTTP `202`, `status: "partial"`, `ok: false` и список `restart_required`; HTTP `200` и `status: "applied"` означают, что всё применилось. Для постоянного переключения задайте `FP_RATE_LIMIT_PROFILE` (или `rate_limit_profile` провайдера) и перезапустите шлюз.

## Алгоритм

- RPM — **sliding window** на 60 секунд, а не жёсткий bucket по календарной минуте. Поэтому всплеск в конце минуты не даёт двойной квоты.
- Суточная квота — по UTC-дате; сброс в `00:00 UTC`.
- Проверка и списание происходят без `await` между ними, поэтому запросы не могут «проскочить» лимит из-за гонки.
- Сначала проверяются все слои; если хотя бы один против, ни один счётчик не списывается (кроме уже списанного более внешнего слоя в редких гонках).
- Клиентская concurrency — самый внешний слой: слот берётся до проверки и списания RPM/суточной/global квоты, поэтому `429 client_concurrency` не расходует счётчики; при отказе более позднего слоя слот освобождается.
- Запрос к alias может сделать несколько upstream-попыток. Каждая попытка расходует RPM/квоту **провайдера**, но клиентский запрос считается один раз.
- Если провайдер ответил `429`, шлюз открывает cooldown (уважает `Retry-After`) и пробует следующего кандидата алиаса. Валидный upstream `Retry-After` задаёт длительность cooldown, но не больше `MAX_RETRY_AFTER_SECONDS` (3600 с): один заголовок не может выключить провайдера на годы. Некорректные, нефинитные и переполняющие `datetime` значения игнорируются, и тогда действует обычный cooldown 30 с.
- Потолок 3600 с ограничивает только breaker, но не клиентский `Retry-After`. При нескольких кандидатах клиент получает наименьшую из собранных пауз, в том числе локальную (chat busy, лимитер), а не только upstream-заголовок.
- После трёх подряд сетевых/`5xx` ошибок провайдер уходит в cooldown (15 → 30 → 60 … до 300 секунд). Успешный запрос сбрасывает счётчик.

### Очередь

Провайдерский слот ждут до `queue_timeout_seconds` (по умолчанию 60/60/8), общий слот — до `FP_GLOBAL_QUEUE_TIMEOUT_SECONDS` (10 с). Если слот не освободился, клиент получает `503 provider_busy` или `gateway_busy` с `Retry-After`; это перегрузка, а не квота. Запрос, не дождавшийся concurrency-слота, не сжигает RPM/квоту провайдера.

## Verification и слоты

Captcha/WAF/auth-ошибка, которая уходит в HITL, — не обычный сбой: пока запрос ждёт человека, breaker **не открывается**, а `metrics.record_error` не вызывается. Слоты освобождаются, чтобы ожидание человека не съедало concurrency:

1. Запрос получает provider slot и global semaphore как обычно.
2. При verification-сигнале он **освобождает оба слота** и ждёт `broker.wait(hold_seconds)`.
3. После `complete` слоты берутся заново с таймаутами `queue_timeout_seconds`/`FP_GLOBAL_QUEUE_TIMEOUT_SECONDS`; если не дождались — клиент получает `503 provider_busy`/`gateway_busy`. Если provider RPM/суточная квота уже исчерпаны, повтор даёт `429 RateLimitExceeded` (scope `provider:*`) — верификация при этом не теряется.
4. Повтор того же target — это **новый provider request**: RPM/квота провайдера расходуются снова. Клиентский лимит уже списан один раз и не сжигается повторно.
5. `FP_VERIFICATION_MAX_ATTEMPTS` ограничивает число раундов; после исчерпания сессия становится `failed`.
6. `FP_VERIFICATION_FALLBACK_ON_TIMEOUT=true` позволяет после hold-timeout продолжить alias fallback. Перед upstream-попыткой следующего target global semaphore берётся заново (после его conversation lease, если sticky chat включён) и удерживается до конца его ответа, а provider slot предыдущего target уже освобождён; сессия остаётся открытой.

Non-parkable сигналы (`waf_ip`, GigaChat `env_config`, `wait`, `none`) HITL-сессию не создают. Если у alias есть следующий target, это **обычный сбой для breaker/metrics**: шлюз записывает реальный upstream-статус в `record_failure`/`metrics.record_error`, для `429` открывает cooldown по `Retry-After` и продолжает alias. `failures` и итоговая классификация тоже видят настоящий статус, поэтому 429 не превращается в `503`. Только на последнем target возвращается `503 verification_required` без `verification.id`.

В `mode=async` шлюз не ждёт: слоты освобождаются сразу, клиент получает `503` с `verification_id`. В `mode=off` действует прежняя логика breaker + fallback.

Сессия верификации не увеличивает `max_concurrency`: один провайдер может иметь одну активную сессию. В `hybrid` новые запросы attach'атся к ней как waiters и тоже ждут; в `async` они attach'атся, но сразу получают `503` с тем же `verification_id`. Если браузерный профиль уже на паузе (`verification_paused`), это тоже verification-сигнал: запрос attach'ится к активной сессии, не открывает второй браузер и не открывает breaker.

Клиентская concurrency (`FP_CLIENT_MAX_CONCURRENCY`) на время hold **освобождается**, чтобы один ожидающий запрос не блокировал остальные запросы того же ключа. Перед повтором слот берётся заново; если его занял другой запрос, клиент получает `429 client_concurrency` с `Retry-After` и может повторить. Лимит при этом не превышается, а завершённая верификация не теряется.

## Заголовки

Успешный ответ:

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

`X-RateLimit-Reset` — Unix timestamp, когда окно/квота освободится.

При превышении:

```http
HTTP/1.1 429 Too Many Requests
Retry-After: 42
X-RateLimit-Scope: client_rpm
X-RateLimit-Profile: balanced
Content-Type: application/json
```

```json
{
  "error": {
    "message": "Client rate limit exceeded (30 requests/minute)",
    "type": "rate_limit_error",
    "code": "rate_limit_exceeded",
    "param": null
  }
}
```

Возможные `X-RateLimit-Scope`:

- `client_rpm`
- `client_daily`
- `client_concurrency`
- `gateway_rpm`
- `provider:glm`, `provider:qwen`, `provider:deepseek`
- `provider:...:daily`
- `providers` — все кандидаты алиаса упёрлись в лимиты

`503` с `Retry-After` означает не квоту, а недоступность/перегрузку: `provider_busy`, `provider_unavailable`, `gateway_busy`.

## Настройка

`.env`:

```dotenv
FP_CLIENT_RPM=20
FP_CLIENT_DAILY_REQUESTS=800
FP_ANONYMOUS_DAILY_REQUESTS=5
FP_GLOBAL_RPM=45
FP_GLOBAL_MAX_CONCURRENCY=6
```

`config/providers.json`:

```json
{
  "max_rpm": 10,
  "max_requests_per_day": 400,
  "max_concurrency": 2,
  "queue_timeout_seconds": 8
}
```

Начните консервативно. Если upstream'ы стабильны и не отдают `429`, можно поднимать на 20–30% за раз и наблюдать:

- `/admin/stats` — ошибки и `provider_rate_limited`;
- `/admin/providers` — breaker, used RPM, active concurrency;
- `/readyz` — доступность;
- `Retry-After` в ответах.

## Почему не TPM

Точный подсчёт токенов в streaming-ответе требует доверять `usage` upstream'а, а веб-прокси отдают его не всегда. Поэтому шлюз ограничивает запросы, concurrency и размер выхода. Если нужен TPM, его лучше добавить на уровне конкретного upstream'а или reverse proxy, где известен биллинг.

## Что делать при 429

1. Прочитайте `Retry-After` и `X-RateLimit-Scope`.
2. Подождите указанное время; не ретрайте сразу.
3. Проверьте, не запущены ли параллельно другие агенты/IDE.
4. Уменьшите `FP_GLOBAL_MAX_CONCURRENCY` или `max_concurrency` провайдера.
5. Для срочной задачи выберите модель другого провайдера (`glm`/`qwen-max`/`deepseek-chat`) вместо алиаса.
6. Если upstream регулярно отдаёт `429`, поднимите его лимиты/аккаунты или уменьшите `max_rpm` в `providers.json`.

## Сброс

Админ-эндпоинты (нужен `FP_ADMIN_API_KEY`; без него — `403`, пока не включён `FP_LOCAL_UI=1`, а тогда только loopback):

```bash
curl -X POST http://127.0.0.1:8080/admin/providers/glm/reset \
  -H "X-Admin-Key: <admin-key>"

curl -X POST http://127.0.0.1:8080/admin/limits/reset \
  -H "X-Admin-Key: <admin-key>"
```

Сброс лимитов не отменяет cooldown upstream'а и не лечит истёкшую авторизацию.
