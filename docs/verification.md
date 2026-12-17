# Human-in-the-loop верификация

FreeProxyAPI не обходит captcha, WAF и не подменяет вход в
аккаунт. Когда upstream требует действия человека, шлюз может **поставить
запрос на паузу**, создать in-memory сессию верификации и вернуть
структурированную ошибку с командой для оператора. Браузер открывает только
отдельный CLI, и только после явного подтверждения. Пароль, слайдер,
Cloudflare/reCAPTCHA и вход в аккаунт проходит человек.

Автоматическое решение captcha не поддерживается, включая GLM: шлюз не выдаёт
`captcha_verify_param`, а native GLM отвечает fail-closed. HITL не является
заменой captcha-решению.

Это компромисс между «молча упасть в fallback и скрыть причину» и
«автоматически решать captcha» (не поддерживается).

## Режимы

| `FP_VERIFICATION_MODE` | Поведение |
|---|---|
| `hybrid` (по умолчанию) | Запрос ждёт до `FP_VERIFICATION_HOLD_SECONDS`. Если человек успел завершить сессию — тот же target повторяется. Иначе клиент получает `503` с `verification_id`, а сессия живёт до TTL. |
| `async` | Шлюз сразу возвращает `503` с `verification_id`, не удерживая соединение. Оператор завершает сессию позже. |
| `off` | Полностью старое поведение: breaker, `record_failure`, alias fallback. Сессии не создаются. |

Сессия хранится **в памяти процесса**. Перезапуск шлюза теряет незавершённые
сессии; клиент получит `503` заново при следующем запросе.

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
| `FP_VERIFICATION_HOLD_SECONDS` | `90` | `> 0`, `<= 600`, строго меньше TTL | сколько держать HTTP-запрос |
| `FP_VERIFICATION_MAX_PARKED_PER_CLIENT` | `2` | `1..32` | сколько ожидающих запросов один ключ может держать одновременно |
| `FP_VERIFICATION_TTL_SECONDS` | `600` | `30..3600` | срок жизни сессии |
| `FP_VERIFICATION_MAX_ATTEMPTS` | `3` | `1..10` | сколько раундов «проверка → повтор» допускается |
| `FP_VERIFICATION_RETRY_AFTER_SECONDS` | `5` | `1..120` | заголовок `Retry-After` в `503` |
| `FP_VERIFICATION_FALLBACK_ON_TIMEOUT` | `false` | bool | после hold-timeout продолжить alias fallback, оставив сессию открытой |

В `config/providers.json` у провайдера есть флаг `"verification": true`.
Он включён для `glm`, `qwen`, `deepseek`, `arena` и выключен для `giga`,
`yandex` и `pollinations`. GigaChat обрабатывается отдельно: у него нет браузерного
профиля, поэтому возвращается actionable-ошибка `env_config` без сессии. Yandex
тоже без browser-профиля: его API-ключ вводится вручную, HITL-сессия не нужна.

## Поток

```text
POST /v1/chat/completions
  │
  ├─ upstream отвечает captcha_failed / upstream_waf_blocked /
  │  upstream_auth_error / 401 / 403 / Cloudflare-маркер
  ├─ native JSON: error.verification_reason / verification_action
  ├─ detector: captcha | waf | auth | waf_ip
  ├─ parkable-сигнал: breaker НЕ открывается, metrics.record_error НЕ вызывается
  ├─ non-parkable (включая provider_not_configured) + next target:
  │    реальный статус → breaker/metrics → alias fallback
  ├─ broker: одна активная сессия на провайдера (single-flight)
  │    ├─ async  → 503 verification_required сразу
  │    └─ hybrid → provider slot и global semaphore освобождены
  │                 wait(hold_seconds), проверка disconnect
  │
  ├─ freeproxy-verify --session ver_...
  │    ├─ POST /admin/verifications/{id}/prepare
  │    ├─ подтверждение «открыть профиль?»
  │    ├─ capture_provider: Chrome + ручной вход/капча + TokenStore
  │    └─ POST .../complete
  │
  ├─ complete → waiters просыпаются → слоты берутся заново
  ├─ тот же target повторяется один раз за attempt
  └─ успех → обычный JSON/SSE; иначе снова 503 или новая попытка
```

- Повторный запрос от другого клиента attach'ится к той же сессии провайдера,
  а не открывает второй браузер. В `hybrid` он ждёт как waiter, в `async`
  сразу получает `503` с тем же `verification_id`. Если профиль Qwen/Arena уже
  на паузе (`verification_paused`), это также verification-сигнал: запрос
  attach'ится к активной сессии и не открывает breaker. Поздний
  `verification_paused` после `completed`/`failed`/`cancelled`/`expired`
  возвращает терминальную сессию как есть: новый раунд и `attempts` не
  начинаются, клиент получает `503` с текущим статусом сессии, а не зацикливает
  retry. `expired` остаётся terminal до истечения TTL; после TTL broker может
  создать новую сессию — это ожидаемо.
- После `complete` шлюз не доверяет CLI слепо только для `reason=auth`:
  проверяется наличие и срок токена в auth store (без сетевых запросов к
  upstream). Для `captcha`/`waf` объективной проверки нет — `complete`
  подтверждает, что оператор прошёл проверку вручную; повторный upstream-запрос
  остаётся источником истины.
- `FP_VERIFICATION_MAX_ATTEMPTS` ограничивает цикл. Исчерпание даёт сессию
  `failed`, и новые запросы получают `503` до истечения TTL.
- `FP_VERIFICATION_FALLBACK_ON_TIMEOUT=true` позволяет продолжить alias
  fallback после hold-timeout. Сессия остаётся `pending`, но клиент уже получил
  ответ от другого провайдера. Для следующего target global semaphore берётся
  заново (после его conversation lease при sticky chat); provider slot
  предыдущего target уже освобождён.
- Non-parkable сигналы (`provider_not_configured`, `waf_ip`, `env_config`,
  `wait`, `none`) не создают HITL-сессию. `provider_not_configured` (нет
  токена/кредов в хранилище, даже если native помечает его как
  `auth`/`browser_login`) не удерживает запрос на `FP_VERIFICATION_HOLD_SECONDS`
  (90 c по умолчанию): без ожидания идёт fallback к следующему кандидату alias
  или, на последнем target, возвращается `503 verification_required` без
  `verification.id` (`status=failed`). Если в alias есть следующий target, шлюз
  записывает реальный
  upstream-статус в `runtime.record_failure` и `metrics.record_error` (для `429`
  — с cooldown по `Retry-After`), добавляет его в `failures`/`retry_afters` и
  продолжает alias. Это же действует для повторной попытки после `complete`:
  если она вернула non-parkable сигнал, срабатывает следующий target, а не
  `503`. Только на последнем target возвращается `503 verification_required` без
  `verification.id`. Так 401/403/captcha/WAF с non-parkable action (`waf_ip`,
  `env_config`, `wait`, `none`) и следующим target могут уйти в fallback, и
  конкретная причина не будет видна клиенту.
- `browser_unavailable` (Qwen не смог запустить локальный браузер/Playwright) —
  не verification-сигнал: возвращается `503 browser_unavailable` с подсказкой
  `uv run playwright install chromium` (или установить Google Chrome), HITL-сессия
  не создаётся и запрос не паркуется.
- После `complete` повтор может получить `429 RateLimitExceeded` (provider
  RPM/суточная квота) или `503 provider_busy`/`gateway_busy`. Верификация при
  этом остаётся завершённой; клиент может повторить запрос.
- Клиентская concurrency на время hold освобождается, чтобы один ожидающий
  запрос не блокировал остальные запросы того же ключа. Перед повтором слот
  берётся заново; если он занят — `429 client_concurrency` с `Retry-After`.
  Лимит не превышается, завершённая верификация не теряется.
- `FP_VERIFICATION_MAX_PARKED_PER_CLIENT` ограничивает число одновременно
  удерживаемых запросов одного ключа: каждый такой запрос держит тело в
  памяти, поэтому при достижении лимита новый запрос сразу получает
  `503 provider_busy` с `Retry-After`, не создавая сессию. Сообщение ошибки
  говорит, что у клиента слишком много parked verification requests, и
  ссылается на эту настройку.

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
| `--list` | показать активные сессии (с `--json` — все, включая завершённые) |
| `--session <id>` | обработать одну сессию |
| `--provider <id>` | выбрать самую свежую активную сессию провайдера |
| `--dry-run` | показать план, ничего не менять и не открывать браузер |
| `--no-open` | не открывать браузер; подтвердить/отменить уже выполненное вручную действие |
| `--yes` | не спрашивать подтверждение в терминале (человек всё равно нужен в браузере) |
| `--json` | машиночитаемый вывод; для интерактивной сессии требует `--yes`; ошибки тоже печатаются как `{"ok": false, "error": ...}` |
| `--base-url` | абсолютный `http(s)://host[:port]` без credentials, пути, query и fragment; по умолчанию `FP_HOST`/`FP_PORT` или `http://127.0.0.1:8080` |
| `--admin-key` | admin-ключ; иначе `FP_ADMIN_API_KEY` из окружения/`.env` |
| `--timeout` | HTTP-таймаут CLI; конечное число больше нуля |

Обычный сценарий:

1. Клиент получает `503 captcha_required` и `verification.id`.
2. Оператор запускает `uv run freeproxy-verify --session ver_...` (или
   `--provider qwen`).
3. CLI вызывает `prepare`, показывает провайдера, причину, профиль и
   инструкцию.
4. После ответа `y` открывается **обычный Chrome** с persistent-профилем
   `secrets/browser/<provider>`. Человек входит/проходит проверку вручную.
5. CLI ждёт подтверждения Enter, забирает токен/cookies в
   `secrets/tokens.json` (значения не печатаются) и вызывает `complete`.
6. Ожидающий запрос повторяется; при успехе клиент получает обычный ответ.

`--no-open` нужен для Docker/remote: оператор проходит проверку на машине с
браузером, копирует `secrets/tokens.json`, затем
завершает сессию. `--dry-run` и `--no-open` не запускают Playwright.

Если после `prepare` CLI получил Ctrl+C, EOF, ошибку браузера или отказ
пользователя, он вызывает `cancel`: сессия не остаётся `awaiting_human`, а
Qwen/Arena профиль возобновляется. Прерывание самого HTTP-запроса `prepare`
также приводит к best-effort `cancel`, потому что сервер мог уже освободить
профиль и перевести сессию в `awaiting_human`. Если `complete` не удался, CLI
также отменяет сессию и просит начать новый запрос. Это не относится к случаю,
когда `complete` уже успешно вернулся.

Коды выхода: `0` — успех/отмена, `1` — ошибка или терминальная сессия, `2` —
неверные аргументы.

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
    "type": "verification_required",
    "code": "captcha_required",
    "param": null,
    "provider": "qwen",
    "hint": "Run `uv run freeproxy-verify --provider qwen` and complete the challenge manually in the opened browser profile.",
    "verification": {
      "id": "ver_abc123",
      "reason": "captcha",
      "action": "browser_captcha",
      "status": "pending",
      "expires_at": "2026-12-04T19:10:00Z",
      "command": "uv run freeproxy-verify --session ver_abc123",
      "instruction": "Откройте профиль Qwen Chat ..."
    }
  }
}
```

Коды:

| `code` | `reason` | Что делать |
|---|---|---|
| `captcha_required` | `captcha` | пройти captcha в профиле |
| `waf_challenge` | `waf` | пройти WAF/Cloudflare в браузере |
| `waf_challenge` | `waf_ip` | подождать/сменить сеть; браузер не поможет |
| `auth_required` | `auth` | войти заново (или обновить `GIGA_*`) |

Для `waf_ip`, `provider_not_configured` и GigaChat `env_config` поля
`verification.command` равно `null`, а `id` может быть `null`: сессия не
создаётся. Профиль-пути в клиентский ответ **не попадают**.

## Матрица провайдеров

| Провайдер | Сигнал | Reason / action | Что делает человек |
|---|---|---|---|
| GLM | native captcha (`captcha_failed`) | `captcha` / `none` | автоматическое решение не поддерживается: браузер не выдаёт `captcha_verify_param`, сессия не создаётся; используйте DeepSeek/Qwen/другого провайдера |
| GLM | нет токена (`provider_not_configured`) | `auth` / `none` | non-parkable: без ожидания 90 c и без HITL-сессии; вход не делает native GLM chat-capable после удаления legacy solver, нужен DeepSeek/Qwen/другой провайдер |
| GLM | истёкшая/невалидная сессия (`upstream_auth_error`) | `auth` / `none` | login сам по себе не помогает: сессия не создаётся, нужен DeepSeek/Qwen/другой провайдер |
| GLM | WAF/Cloudflare (`upstream_waf_blocked`, `Just a moment`) | `waf` / `none` | браузер не выдаёт `captcha_verify_param`, сессия не создаётся; нужен DeepSeek/Qwen/другой провайдер |
| GLM | 405 / «blocked as it may cause potential» | `waf_ip` / `wait` | ждёт/меняет IP; браузер не помогает |
| Qwen | нет токена (`provider_not_configured`) | `auth` / `browser_login` | non-parkable: сессия не создаётся, запрос сразу идёт в fallback или получает `503`; выполните `login qwen` |
| Qwen | `browser_unavailable` | — | не verification-сигнал: `503 browser_unavailable` с подсказкой `uv run playwright install chromium`; сессия не создаётся |
| Qwen | `_____tmd_____` / `punish` / WAF | `waf` / `browser_captcha` | проходит проверку в профиле Qwen |
| Qwen | 401/403 / `Token has expired` | `auth` / `browser_login` | входит заново |
| DeepSeek | нет токена (`provider_not_configured`) | `auth` / `browser_login` | non-parkable: сессия не создаётся, запрос сразу идёт в fallback или получает `503`; выполните `login deepseek` |
| DeepSeek | 401/403 / истёкшая сессия | `auth` / `browser_login` | входит заново; PoW-ошибки капчей не считаются |
| Arena | нет cookies (`provider_not_configured`) | `auth` / `browser_login` | non-parkable: сессия не создаётся, запрос сразу идёт в fallback или получает `503`; выполните `login arena` |
| Arena | 401/403 / Cloudflare / reCAPTCHA | `waf` / `browser_captcha` | проходит Cloudflare/reCAPTCHA в видимом Chrome; истёкшую сессию обновляет `login arena` |
| GigaChat | 401/403 / нет `GIGA_*` | `auth` / `env_config` | обновляет `GIGA_*` и перезапускает шлюз; **сессия не создаётся** |

Автоматическое решение GLM captcha не поддерживается, и HITL не может выдать
`captcha_verify_param`. При настроенном GLM-токене native GLM сразу возвращает
`503 captcha_failed` с `verification_action=none`, а через gateway приходит
`503 captcha_required`. Без GLM-токена native отвечает
`provider_not_configured` с `auth` / `none` (non-parkable: без ожидания 90 c и
без HITL-сессии); в `mode=off` gateway отдаёт обычный
`provider_unavailable`/fallback. HITL-сессии для GLM не создаются ни для
captcha, ни для auth, ни для WAF: login и браузерный профиль сами по себе не
делают провайдера chat-capable. Для
других провайдеров сессии создаются для parkable-сигналов (WAF/401), а
`provider_not_configured` и `browser_unavailable` — non-parkable. Если у
alias есть следующий target, non-parkable сигнал (`provider_not_configured`,
`none`, `env_config`, `wait`, `waf_ip`) уходит в fallback, и ошибка GLM может
быть не видна клиенту.

`create_glm_app(...)` без `transport` создаёт fail-closed HTTP-транспорт:
`/health` возвращает `503` с `chat_available=false`. Явно переданный
`GlmHttpTransport` без `captcha_param` тоже считается неготовым. Embedders могут
передать собственный `transport` или `GlmHttpTransport` с явным `captcha_param`;
gateway его никогда не задаёт.

## Admin API

Все endpoints защищены `require_admin`; при заданном `FP_ADMIN_API_KEY`
нужен `X-Admin-Key` (или Bearer). Без ключа они отвечают `403`, пока не
включён `FP_LOCAL_UI=1`; в этом режиме доступен только loopback и для POST
нужен `X-FreeProxy-Admin: true`.

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/admin/verifications?status=&provider=&limit=` | список сессий без секретов |
| `GET` | `/admin/verifications/{id}` | детали и инструкция |
| `POST` | `/admin/verifications/{id}/prepare` | `awaiting_human`, освободить профиль Qwen/Arena, вернуть пути профиля (admin-only) |
| `POST` | `/admin/verifications/{id}/complete` | завершить, разбудить waiters, resume профиля |
| `POST` | `/admin/verifications/{id}/cancel` | отменить, разбудить waiters, resume профиля |

`prepare` транзакционен: сначала проверяется сессия, затем освобождается профиль,
и только после успешного release сессия переходит в `awaiting_human` с audit
`verification.opened`. Если release упал, сессия остаётся `pending`; если
`prepare` упал после release, профиль возобновляется. Ответ `prepare` содержит
абсолютные `store_path` и `profile_dir`, он доступен только admin, а CLI заново
проверяет оба пути по разрешённым корням.

`/admin/status` содержит `verifications` (`pending`, `awaiting_human`,
`active`, `oldest_pending_seconds`, `mode`). `/admin/stats` — счётчики
verification.

## Audit

Audit пишется в общий structured log через logger `freeproxy.audit` (INFO,
переживает `FP_LOG_LEVEL=WARNING`). Отдельного файла/SQLite нет.

События: `verification.requested`, `verification.waiter_added`,
`verification.opened`, `verification.completed`, `verification.failed`,
`verification.expired`, `verification.cancelled`,
`verification.hold_timeout`, `verification.detached`,
`verification.retried`, `verification.fallback`.

Поля: `event`, `verification_id`, `provider`, `reason`, `action`, `status`,
`request_id`, `model`, `route`, `duration_ms`, `actor`, `attempt`.
Токены, cookies, промпты, тела ошибок и пути профилей не логируются.

Пример:

```json
{"ts":"2026-12-04T19:00:00.000Z","level":"info","logger":"freeproxy.audit","message":"verification.requested","event":"verification.requested","verification_id":"ver_abc123","provider":"qwen","reason":"captcha","action":"browser_captcha","status":"pending","request_id":"5f0c...","model":"qwen3.7-max","route":"qwen/qwen3.7-max","attempt":1}
```

## Метрики

`GET /admin/stats`:

- `verification_requests` — сколько запросов реально допущено в верификацию
  (после ранних отказов и лимита parked на клиента);
- `verification_sessions` — сколько сессий создано;
- `verification_completed` / `verification_failed` / `verification_expired`;
- `verification_hold_timeouts` — сколько раз hold истёк;
- `verification_wait_ms_total` — суммарное время ожидания waiters;
- `verification_required_errors` — сколько клиентских `503 verification_required`;
- `verification_by_reason` — разбивка по `captcha`/`waf`/`auth`/`waf_ip`.

## Безопасность и ToS

- Шлюз **не решает** captcha, не обходит Cloudflare и не подменяет
  авторизацию. Автоматическое решение captcha не поддерживается, включая GLM.
  `prepare` только освобождает профиль, `complete` подтверждает ручное
  завершение (для `auth` дополнительно проверяется store); для captcha/WAF
  объективной проверки нет, истина — следующий upstream-запрос.
- **Egress-прокси и HITL.** `freeproxy-auth` и `freeproxy-verify` — отдельные
  CLI-процессы и не используют управляемый пул. Когда CLI сам запускает
  браузер, он передаёт `--no-proxy-server`;
  `freeproxy-auth login <provider> --cdp-url` — ручное подключение к внешнему
  Chrome (его можно запустить с `--proxy-server`), а у `freeproxy-verify`
  такого флага нет. `egress_browser` относится только к gateway-браузеру
  Qwen/Arena. Если у Qwen/Arena включён `egress_browser: true`, их chat идёт
  через пул, а login/verification по умолчанию — с прямого IP: возможен
  конфликт IP-сессии и повторный WAF/Cloudflare. Если прямой IP работает,
  уберите egress у провайдера (или поставьте `FP_PROXY_MODE=off`) и
  перезапустите шлюз. Если login нужен именно через прокси, автоматического
  режима нет: запустите Chrome вручную с `--proxy-server` и подключитесь через
  `freeproxy-auth login <provider> --cdp-url`; `freeproxy-verify` такого флага
  не имеет. Подробно:
  [egress-proxy.md](egress-proxy.md#authverification-что-покрывает-egress).
- `prepare`/`complete`/`cancel` — admin-only. Путь профиля возвращается только
  в admin-ответе и никогда — в клиентской ошибке. CLI принимает `store_path` и
  `profile_dir` из admin-ответа только если они строго вложены в настроенные
  `secrets/`/`FP_AUTH_STORE_PATH`/`FP_AUTH_BROWSER_DIR`; иначе пути игнорируются
  и используются безопасные значения из локального `AuthPaths`. На Windows
  POSIX-режим `0700` для каталога профиля не применяется: доступ определяется
  унаследованным ACL, а код не считает это ошибкой.
- Путь к исполняемому файлу Chrome **не** передаётся из admin-ответа: CLI всегда
  берёт его локально из `FP_AUTH_CHROME_PATH`/`CHROME_PATH`. `browser_channel`
  принимается только как `chrome`/`chromium`, `timeout_seconds` — только целое
  `30..3600`; остальные значения игнорируются.
- Профиль Qwen/Arena блокируется на время верификации: активный запрос должен
  завершиться, иначе `prepare` вернёт `503 provider_unavailable` с просьбой
  повторить позже.
- Не используйте `--yes` как замену человеку: он отключает только терминальное
  подтверждение. Без человека в браузере сессия не завершится.
- Шлюз не пересылает клиентский `Authorization`/`X-API-Key` в native-Apps;
  внутренний `X-FreeProxy-Request-ID` содержит только request id.
- Для GigaChat нет браузерного профиля: HITL-сессия не создаётся, чтобы не
  обещать невозможное действие. Исправляйте `GIGA_*` и перезапускайте шлюз.

## Явно закрытые пункты

1. **Автоматический обход captcha** — не реализуется. Шлюз никогда не решает
   captcha, включая GLM: он не выдаёт `captcha_verify_param` и не принимает для
   этого настроек. Автоматический обход captcha нарушает ToS провайдеров,
   AGENTS.md и смысл human-in-the-loop.
2. **Абстракция сторонних captcha-провайдеров** (2Captcha, CapSolver, ...) —
   не добавляется: это передача учётных данных/задач третьей стороне, платные
   обходы и нарушение ToS. Нет ни интерфейса, ни заглушки.
3. **Обход IP-level WAF GLM** — невозможен через профиль. Возвращается
   `waf_ip`/`wait` без сессии; меняйте сеть/IP или ждите.
4. **Headless-решение captcha** — не поддерживается. Для Cloudflare/слайдера
   нужен видимый Chrome; headless-профиль можно использовать только если
   проверка уже пройдена.
5. **Браузерный вход GigaChat** — невозможен: официальный OAuth, нет
   веб-профиля. Только `env_config`.
6. **Сохранение сессий на диск** — не делается: в памяти, чтобы не хранить
   состояние и не создавать секретов. Перезапуск теряет сессии.

## Ограничения

- **Docker/remote.** В контейнере нет видимого Chrome. Проходите проверку на
  хосте и переносите `secrets/tokens.json` в
  контейнер; либо используйте `--no-open` и `complete` вручную.
- **Профиль занят.** `prepare` ждёт до 10 секунд освобождения `_request_lock`,
  а затем и `_start_lock` (если браузер ещё запускается). Второй Chrome не
  открывается: `_ensure_started` повторно проверяет `_verification_paused`
  после получения `_start_lock`, а `open_completion` — после `_request_lock`.
  Долгий стрим или медленный запуск могут не успеть — повторите `prepare`
  после их завершения.
- **Mid-stream.** Проверка работает только до первого байта ответа. Если
  upstream уже начал SSE и затем прислал challenge, fallback невозможен:
  клиент получает terminal error event.
- **Клиентские таймауты.** `hybrid` держит запрос до
  `FP_VERIFICATION_HOLD_SECONDS`; клиент с более коротким таймаутом отвалится
  раньше. Увеличьте таймаут клиента или используйте `async`.
- **Один процесс.** Сессии и single-flight живут в памяти. Несколько
  uvicorn-воркеров увидят разные сессии и смогут открыть два профиля.
- **Reverse proxy.** Убедитесь, что `FP_ADMIN_API_KEY` задан и
  `FP_LOCAL_UI=false` (keyless-режим `FP_LOCAL_UI` на прокси небезопасен, а
  `freeproxy-up` по умолчанию очищает admin key и включает keyless loopback UI
  — на общем/проксируемом хосте запускайте `uv run freeproxy` напрямую), а
  прокси не режет `X-FreeProxy-Verification*`.
- **Перезапуск.** Незавершённые сессии теряются; клиент повторит запрос и
  получит новую сессию.
- **GigaChat.** Ошибки `GIGA_*` не создают HITL-сессию; после исправления
  `.env` нужен перезапуск шлюза.

## Ручная проверка

Без реального аккаунта нельзя проверить только сам браузерный шаг. Юнит-тесты
покрывают детектор, broker, admin, gateway hold/async/off, CLI с
monkeypatched `capture_provider`, profile controller и audit.

Ручной smoke на машине с Chrome:

```bash
# 1. Запустите шлюз и спровоцируйте captcha/WAF (например, исчерпайте сессию Qwen).
uv run freeproxy

# 2. Посмотрите сессии.
uv run freeproxy-verify --list

# 3. Пройдите проверку вручную.
uv run freeproxy-verify --provider qwen

# 4. Проверьте, что запрос повторился успешно.
curl -H "Authorization: Bearer <client-key>" \
  -H "Content-Type: application/json" \
  -d '{"model":"glm/glm-4.7","messages":[{"role":"user","content":"ping"}]}' \
  http://127.0.0.1:8080/v1/chat/completions

# 5. Audit/метрики.
curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/stats
```

Для `async`:

```dotenv
FP_VERIFICATION_MODE=async
```

Запрос сразу вернёт `503`; `freeproxy-verify --session ...` завершит сессию, а
клиент повторит запрос сам.

Для проверки legacy-поведения:

```dotenv
FP_VERIFICATION_MODE=off
```

Тогда шлюз ведёт себя как раньше: `provider_unavailable`/fallback, без
`verification_id`.
