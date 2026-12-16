# Human-in-the-loop верификация

FreeProxyAPI не обходит captcha/WAF и не подменяет вход. При требовании действия человека шлюз **ставит запрос на паузу**, создаёт in-memory сессию и возвращает структурированную ошибку с командой для оператора. Браузер открывает только `freeproxy-verify` после явного подтверждения; пароль, слайдер, Cloudflare/reCAPTCHA проходит человек.

Автоматическое решение captcha не поддерживается, включая GLM: `captcha_verify_param` не выдаётся, native GLM отвечает fail-closed. HITL — компромисс между молчаливым fallback (скрывает причину) и автобходом captcha (не поддерживается).

## Режимы

| `FP_VERIFICATION_MODE` | Поведение |
|---|---|
| `hybrid` (по умолчанию) | запрос ждёт до `FP_VERIFICATION_HOLD_SECONDS`; успел человек — тот же target повторяется; иначе `503` с `verification_id`, сессия живёт до TTL |
| `async` | сразу `503` с `verification_id`, соединение не удерживается; оператор завершает позже |
| `off` | старое поведение: breaker, `record_failure`, alias fallback; сессии не создаются |

Сессия хранится **в памяти процесса**: перезапуск теряет незавершённые сессии, следующий запрос снова получит `503`.

## Конфигурация

```dotenv
FP_VERIFICATION_MODE=hybrid
FP_VERIFICATION_HOLD_SECONDS=90
FP_VERIFICATION_MAX_PARKED_PER_CLIENT=2
FP_VERIFICATION_TTL_SECONDS=600
FP_VERIFICATION_MAX_ATTEMPTS=3
FP_VERIFICATION_RETRY_AFTER_SECONDS=5
FP_VERIFICATION_FALLBACK_ON_TIMEOUT=false
```

| Переменная | По умолчанию | Ограничения | Смысл |
|---|---:|---|---|
| `FP_VERIFICATION_MODE` | `hybrid` | `off`, `async`, `hybrid` | режим ожидания |
| `FP_VERIFICATION_HOLD_SECONDS` | `90` | `> 0`, `<= 600`, `< TTL` | сколько держать HTTP-запрос |
| `FP_VERIFICATION_MAX_PARKED_PER_CLIENT` | `2` | `1..32` | ожидающих запросов на ключ |
| `FP_VERIFICATION_TTL_SECONDS` | `600` | `30..3600` | срок жизни сессии |
| `FP_VERIFICATION_MAX_ATTEMPTS` | `3` | `1..10` | раундов «проверка → повтор» |
| `FP_VERIFICATION_RETRY_AFTER_SECONDS` | `5` | `1..120` | `Retry-After` в `503` |
| `FP_VERIFICATION_FALLBACK_ON_TIMEOUT` | `false` | bool | после hold-timeout продолжить alias fallback, сессия остаётся открытой |

В `config/providers.json` флаг `"verification": true` включён для `glm`, `qwen`, `deepseek`, `arena` и выключен для `giga`, `yandex`, `pollinations`. У GigaChat и Yandex нет браузерного профиля: GigaChat отвечает actionable-ошибкой `env_config` без сессии, Yandex вводит API-ключ вручную.

## Поток

```text
POST /v1/chat/completions
  ├─ upstream: captcha_failed / upstream_waf_blocked / upstream_auth_error / 401 / 403 / Cloudflare
  ├─ native JSON: error.verification_reason / verification_action
  ├─ detector: captcha | waf | auth | waf_ip
  ├─ parkable: breaker НЕ открывается, metrics.record_error НЕ вызывается
  ├─ non-parkable + next target: реальный статус → breaker/metrics → alias fallback
  ├─ broker (single-flight на провайдера): async → 503 сразу;
  │  hybrid → provider slot и global semaphore освобождены, wait(hold), проверка disconnect
  ├─ freeproxy-verify --session ver_...: prepare → подтверждение → Chrome + ручной вход + TokenStore → complete
  ├─ complete → waiters просыпаются → слоты берутся заново
  ├─ тот же target повторяется один раз за attempt
  └─ успех → JSON/SSE; иначе снова 503 или новая попытка
```

- **Single-flight.** Повторный запрос другого клиента attach'ится к активной сессии: в `hybrid` ждёт как waiter, в `async` сразу получает `503` с тем же `verification_id`. `verification_paused` профиля Qwen/Arena — тоже verification-сигнал (attach, breaker не открывается). Поздний `verification_paused` после `completed`/`failed`/`cancelled`/`expired` возвращает терминальную сессию как есть (без нового раунда и `attempts`), клиент получает `503` с текущим статусом. `expired` терминальна до TTL; после TTL broker может создать новую сессию.
- **Проверка после `complete`.** Для `captcha`/`waf` объективной проверки нет — истина в следующем upstream-запросе. Только для `reason=auth` шлюз проверяет наличие и срок токена в auth store (без сети).
- **Лимит попыток.** `FP_VERIFICATION_MAX_ATTEMPTS` исчерпан → сессия `failed`, новые запросы получают `503` до TTL.
- **Fallback после таймаута.** `FP_VERIFICATION_FALLBACK_ON_TIMEOUT=true` продолжает alias fallback после hold-timeout; сессия остаётся `pending`, клиент получает ответ другого провайдера. Следующий target заново берёт global semaphore (после conversation lease sticky chat); provider slot предыдущего уже освобождён.
- **Non-parkable** (`waf_ip`, `env_config`, `wait`, `none`) не создают сессию. При следующем target шлюз пишет реальный статус в `runtime.record_failure` и `metrics.record_error` (для `429` — cooldown по `Retry-After`), добавляет в `failures`/`retry_afters` и продолжает alias. Так же после `complete`: non-parkable уходит на следующий target; на последнем target — `503 verification_required` без `verification.id`. Причина может быть не видна клиенту.
- **Повтор после `complete`** может получить `429 RateLimitExceeded` (RPM/квота) или `503 provider_busy`/`gateway_busy`; верификация остаётся завершённой.
- **Клиентская concurrency** на время hold освобождается; перед повтором слот берётся заново, занят — `429 client_concurrency` с `Retry-After`.
- **Parked-лимит.** Каждый удерживаемый запрос держит тело в памяти; при достижении `FP_VERIFICATION_MAX_PARKED_PER_CLIENT` новый запрос сразу получает `503 provider_busy` с `Retry-After` без создания сессии (сообщение ссылается на настройку).

## CLI `freeproxy-verify`

```bash
uv run freeproxy-verify --list
uv run freeproxy-verify --provider qwen
uv run freeproxy-verify --session ver_abc123
uv run freeproxy-verify --session ver_abc123 --dry-run
uv run freeproxy-verify --session ver_abc123 --no-open
uv run freeproxy-verify --list --json
```

| Флаг | Действие |
|---|---|
| `--list` | активные сессии (с `--json` — все, включая завершённые) |
| `--session <id>` | обработать одну сессию |
| `--provider <id>` | самую свежую активную сессию провайдера |
| `--dry-run` | показать план, ничего не менять и не открывать браузер |
| `--no-open` | не открывать браузер; подтвердить/отменить ручное действие |
| `--yes` | без подтверждения в терминале (человек в браузере всё равно нужен) |
| `--json` | машиночитаемый вывод; для интерактивной сессии требует `--yes`; ошибки — `{"ok": false, "error": ...}` |
| `--base-url` | `http(s)://host[:port]` без credentials/пути/query/fragment; по умолчанию `FP_HOST`/`FP_PORT` или `http://127.0.0.1:8080` |
| `--admin-key` | admin-ключ; иначе `FP_ADMIN_API_KEY` из env/`.env` |
| `--timeout` | HTTP-таймаут CLI; конечное число `> 0` |

Сценарий: клиент получает `503 captcha_required` и `verification.id` → оператор запускает `freeproxy-verify --session ver_...` (или `--provider qwen`) → CLI вызывает `prepare`, показывает провайдера, причину, профиль и инструкцию → после `y` открывается **обычный Chrome** с профилем `secrets/browser/<provider>`, человек входит/проходит проверку → Enter, CLI забирает токен/cookies в `secrets/tokens.json` (не печатает) и вызывает `complete` → ожидающий запрос повторяется.

`--no-open` — для Docker/remote: проверка на машине с браузером, копирование `secrets/tokens.json`, затем завершение сессии. `--dry-run` и `--no-open` Playwright не запускают.

После `prepare` при Ctrl+C, EOF, ошибке браузера или отказе CLI вызывает `cancel` (сессия не остаётся `awaiting_human`, профиль Qwen/Arena возобновляется). Прерывание HTTP-запроса `prepare` — тоже best-effort `cancel`. Неудачный `complete` отменяет сессию и просит новый запрос (кроме случая, когда `complete` уже успешно вернулся).

Коды выхода: `0` успех/отмена, `1` ошибка или терминальная сессия, `2` неверные аргументы.

## Ошибка для клиента

```http
HTTP/1.1 503 Service Unavailable
Retry-After: 5
X-FreeProxy-Verification: ver_abc123
X-FreeProxy-Verification-Reason: captcha
Content-Type: application/json
```

```json
{
  "error": {
    "message": "Provider 'qwen' requires manual verification: captcha challenge",
    "type": "verification_required", "code": "captcha_required",
    "param": null, "provider": "qwen",
    "hint": "Run `uv run freeproxy-verify --provider qwen` and complete the challenge manually in the opened browser profile.",
    "verification": {
      "id": "ver_abc123", "reason": "captcha", "action": "browser_captcha",
      "status": "pending", "expires_at": "2026-12-04T19:10:00Z",
      "command": "uv run freeproxy-verify --session ver_abc123",
      "instruction": "Откройте профиль Qwen Chat ..."
    }
  }
}
```

| `code` | `reason` | Что делать |
|---|---|---|
| `captcha_required` | `captcha` | пройти captcha в профиле |
| `waf_challenge` | `waf` | пройти WAF/Cloudflare в браузере |
| `waf_challenge` | `waf_ip` | подождать/сменить сеть; браузер не поможет |
| `auth_required` | `auth` | войти заново (или обновить `GIGA_*`) |

Для `waf_ip` и GigaChat `env_config` `verification.command` = `null`, `id` может быть `null` (сессия не создаётся). Пути профилей в клиентский ответ **не попадают**.

## Матрица провайдеров

| Провайдер | Сигнал | Reason / action | Что делает человек |
|---|---|---|---|
| GLM | native captcha (`captcha_failed`) | `captcha` / `none` | автобход не поддерживается (`captcha_verify_param` не выдаётся), сессии нет; нужен DeepSeek/Qwen/другой |
| GLM | нет токена (`provider_not_configured`) | `auth` / `none` | login не делает native GLM chat-capable; сессии нет, нужен другой провайдер |
| GLM | `upstream_auth_error` | `auth` / `none` | login не помогает; сессии нет, нужен другой провайдер |
| GLM | WAF/Cloudflare (`upstream_waf_blocked`, `Just a moment`) | `waf` / `none` | сессии нет; нужен DeepSeek/Qwen/другой |
| GLM | 405 / «blocked as it may cause potential» | `waf_ip` / `wait` | ждать/сменить IP; браузер не помогает |
| Qwen | `_____tmd_____` / `punish` / WAF | `waf` / `browser_captcha` | проверка в профиле Qwen |
| Qwen | 401/403 / `Token has expired` | `auth` / `browser_login` | войти заново |
| DeepSeek | 401/403 / нет токена | `auth` / `browser_login` | войти заново; PoW-ошибки не считаются капчей |
| Arena | 403 / Cloudflare / reCAPTCHA | `waf` / `browser_captcha` | Cloudflare/reCAPTCHA в видимом Chrome |
| Arena | 401 / нет cookies | `auth` / `browser_login` | войти заново |
| GigaChat | 401/403 / нет `GIGA_*` | `auth` / `env_config` | обновить `GIGA_*` и перезапустить шлюз; **сессии нет** |

С настроенным GLM-токеном native GLM отвечает `503 captcha_failed` с `verification_action=none`, gateway — `503 captcha_required`. Без токена native — `provider_not_configured` (`auth`/`none`); в `mode=off` gateway отдаёт обычный `provider_unavailable`/fallback. HITL-сессии для GLM не создаются (ни captcha, ни auth, ни WAF): login и профиль не делают провайдера chat-capable. Для других провайдеров сессии создаются для parkable-сигналов (WAF/401); при следующем target non-parkable (`none`, `env_config`, `wait`, `waf_ip`) уходит в fallback, и ошибка может быть не видна.

`create_glm_app(...)` без `transport` создаёт fail-closed HTTP-транспорт: `/health` → `503` с `chat_available=false`. `GlmHttpTransport` без `captcha_param` тоже неготов. Embedders могут передать свой `transport` или `GlmHttpTransport` с явным `captcha_param`; gateway его никогда не задаёт.

## Admin API

Все endpoints защищены `require_admin`: при `FP_ADMIN_API_KEY` нужен `X-Admin-Key` (или Bearer); без ключа — `403`, пока не включён `FP_LOCAL_UI=1` (только loopback, для POST нужен `X-FreeProxy-Admin: true`).

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/admin/verifications?status=&provider=&limit=` | список сессий без секретов |
| `GET` | `/admin/verifications/{id}` | детали и инструкция |
| `POST` | `/admin/verifications/{id}/prepare` | `awaiting_human`, освободить профиль Qwen/Arena, вернуть пути (admin-only) |
| `POST` | `/admin/verifications/{id}/complete` | завершить, разбудить waiters, resume профиля |
| `POST` | `/admin/verifications/{id}/cancel` | отменить, разбудить waiters, resume профиля |

`prepare` транзакционен: проверка сессии → освобождение профиля → `awaiting_human` с audit `verification.opened`. Ошибка release оставляет `pending`; ошибка после release возобновляет профиль. Ответ содержит абсолютные `store_path` и `profile_dir` (только admin); CLI перепроверяет пути по разрешённым корням.

`/admin/status` содержит `verifications` (`pending`, `awaiting_human`, `active`, `oldest_pending_seconds`, `mode`). `/admin/stats` — счётчики verification.

## Audit

Пишется в structured log через logger `freeproxy.audit` (INFO, переживает `FP_LOG_LEVEL=WARNING`); отдельного файла/SQLite нет.

События: `verification.requested`, `verification.waiter_added`, `verification.opened`, `verification.completed`, `verification.failed`, `verification.expired`, `verification.cancelled`, `verification.hold_timeout`, `verification.detached`, `verification.retried`, `verification.fallback`.

Поля: `event`, `verification_id`, `provider`, `reason`, `action`, `status`, `request_id`, `model`, `route`, `duration_ms`, `actor`, `attempt`. Токены, cookies, промпты, тела ошибок и пути профилей не логируются.

```json
{"ts":"2026-12-04T19:00:00.000Z","level":"info","logger":"freeproxy.audit","message":"verification.requested","event":"verification.requested","verification_id":"ver_abc123","provider":"qwen","reason":"captcha","action":"browser_captcha","status":"pending","request_id":"5f0c...","model":"qwen3.7-max","route":"qwen/qwen3.7-max","attempt":1}
```

## Метрики

`GET /admin/stats`:

- `verification_requests` — запросы, реально допущенные в верификацию (после ранних отказов и parked-лимита);
- `verification_sessions` — созданные сессии;
- `verification_completed` / `verification_failed` / `verification_expired`;
- `verification_hold_timeouts` — истёкшие hold;
- `verification_wait_ms_total` — суммарное ожидание waiters;
- `verification_required_errors` — клиентские `503 verification_required`;
- `verification_by_reason` — разбивка `captcha`/`waf`/`auth`/`waf_ip`.

## Безопасность и ToS

- Шлюз **не решает** captcha, не обходит Cloudflare и не подменяет авторизацию (включая GLM). `prepare` освобождает профиль, `complete` подтверждает ручное завершение (для `auth` проверяется store); для captcha/WAF истина — следующий upstream-запрос ([Поток](#поток)).
- **Egress-прокси и HITL.** `freeproxy-auth` и `freeproxy-verify` — отдельные CLI-процессы и не используют пул. При запуске браузера CLI передаёт `--no-proxy-server`; `freeproxy-auth login <provider> --cdp-url` подключается к внешнему Chrome (можно с `--proxy-server`), у `freeproxy-verify` такого флага нет. `egress_browser` относится только к gateway-браузеру Qwen/Arena. При `egress_browser: true` chat идёт через пул, а login/verification по умолчанию с прямого IP — возможен конфликт IP-сессии и повторный WAF/Cloudflare. Если прямой IP работает, уберите egress у провайдера (или `FP_PROXY_MODE=off`) и перезапустите шлюз. Для входа через прокси автоматики нет: запустите Chrome с `--proxy-server` и используйте `--cdp-url` у `freeproxy-auth`. Подробно: [egress-proxy.md](egress-proxy.md#authverification-что-покрывает-egress).
- `prepare`/`complete`/`cancel` — admin-only; путь профиля только в admin-ответе, не в клиентской ошибке. CLI принимает `store_path`/`profile_dir` из admin-ответа только если они строго внутри `secrets/`/`FP_AUTH_STORE_PATH`/`FP_AUTH_BROWSER_DIR`; иначе берёт `AuthPaths`. На Windows POSIX `0700` не применяется (наследуется ACL).
- Путь к Chrome из admin-ответа **не** берётся: CLI использует `FP_AUTH_CHROME_PATH`/`CHROME_PATH`. `browser_channel` — только `chrome`/`chromium`, `timeout_seconds` — целое `30..3600`; остальное игнорируется.
- Профиль Qwen/Arena блокируется на время верификации: активный запрос должен завершиться, иначе `prepare` → `503 provider_unavailable` с просьбой повторить позже.
- `--yes` отключает только терминальное подтверждение; без человека в браузере сессия не завершится.
- Клиентский `Authorization`/`X-API-Key` в native-Apps не пересылается; внутренний `X-FreeProxy-Request-ID` содержит только request id.
- Для GigaChat браузерного профиля нет: HITL-сессия не создаётся; исправьте `GIGA_*` и перезапустите шлюз.

## Явно закрытые пункты

1. **Автобход captcha** — не реализуется (включая GLM: `captcha_verify_param` не выдаётся, настроек нет); нарушает ToS и смысл HITL.
2. **Сторонние captcha-провайдеры** (2Captcha, CapSolver, ...) — не добавляются (передача данных третьей стороне, платные обходы, ToS).
3. **Обход IP-level WAF GLM** — невозможен через профиль: `waf_ip`/`wait` без сессии; меняйте сеть/IP или ждите.
4. **Headless-решение captcha** — не поддерживается: для Cloudflare/слайдера нужен видимый Chrome; headless-профиль — только если проверка уже пройдена.
5. **Браузерный вход GigaChat** — невозможен (официальный OAuth, нет веб-профиля): только `env_config`.
6. **Сохранение сессий на диск** — не делается (только память); перезапуск теряет сессии.

## Ограничения

- **Docker/remote.** В контейнере нет видимого Chrome: проверка на хосте + перенос `secrets/tokens.json`, либо `--no-open` и `complete` вручную.
- **Профиль занят.** `prepare` ждёт до 10 с освобождения `_request_lock`, затем `_start_lock`. Второй Chrome не открывается (`_ensure_started` и `open_completion` перепроверяют паузу). Долгий стрим или медленный запуск — повторите `prepare` позже.
- **Mid-stream.** Проверка только до первого байта ответа; после начала SSE challenge даёт terminal error event без fallback.
- **Клиентские таймауты.** `hybrid` держит до `FP_VERIFICATION_HOLD_SECONDS`; более короткий таймаут клиента оборвёт запрос — увеличьте таймаут или используйте `async`.
- **Один процесс.** Сессии и single-flight в памяти; несколько uvicorn-воркеров увидят разные сессии и могут открыть два профиля.
- **Reverse proxy.** Задайте `FP_ADMIN_API_KEY` (`FP_LOCAL_UI` на прокси небезопасен) и не режьте `X-FreeProxy-Verification*`.
- **Перезапуск.** Незавершённые сессии теряются; клиент повторит запрос и получит новую.
- **GigaChat.** Ошибки `GIGA_*` не создают сессию; после правки `.env` нужен перезапуск шлюза.

## Ручная проверка

Без реального аккаунта нельзя проверить только браузерный шаг. Юнит-тесты покрывают детектор, broker, admin, gateway hold/async/off, CLI с monkeypatched `capture_provider`, profile controller и audit.

Ручной smoke на машине с Chrome:

```bash
# 1. Запустите шлюз и спровоцируйте captcha/WAF (например, исчерпайте сессию Qwen).
uv run freeproxy
# 2. Посмотрите сессии.
uv run freeproxy-verify --list
# 3. Пройдите проверку вручную.
uv run freeproxy-verify --provider qwen
# 4. Проверьте повтор запроса.
curl -H "Authorization: Bearer <client-key>" -H "Content-Type: application/json" \
  -d '{"model":"glm/glm-4.7","messages":[{"role":"user","content":"ping"}]}' \
  http://127.0.0.1:8080/v1/chat/completions
# 5. Audit/метрики.
curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/stats
```

Для `async`: `FP_VERIFICATION_MODE=async` — запрос сразу вернёт `503`; `freeproxy-verify --session ...` завершит сессию, клиент повторит сам.

Для legacy-поведения: `FP_VERIFICATION_MODE=off` — `provider_unavailable`/fallback без `verification_id`.
