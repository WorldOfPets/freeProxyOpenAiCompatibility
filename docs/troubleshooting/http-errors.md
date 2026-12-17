# HTTP-ошибки

Коды шлюза и действия; формат и список: [api.md](../api.md#ошибки).

## 401 / 403

### `401 invalid_api_key`

- `Authorization: Bearer ...` ≠ `FP_API_KEYS`.
- Пробелы/кавычки; PowerShell: `curl.exe -H "Authorization: Bearer $env:FP_KEY" ...`.
- OpenCode: `FREEPROXY_API_KEY` нет в окружении процесса: перезапустите OpenCode.

### `401` на `/v1/models`, но ключ верный

Старый шлюз на порту (другой чекаут или до правки `.env`). Остановите и запустите из текущего каталога:

```bash
lsof -i :8080        # macOS/Linux; Windows: Get-NetTCPConnection -LocalPort 8080
uv run freeproxy
```

Другой `.env`: `/v1/models` `401`; пересоздайте `.env` (`freeproxy-up`) без placeholder. `uv run freeproxy-doctor`: ERROR (exit `1`), подсказка про чужой/старый шлюз.

### `FP_API_KEYS contains a public placeholder`

Публичное значение в `.env` (`replace-with-...`, `changeme`, `your-...`, `sk-your-...`): `Settings` и шлюз возвращают
`FP_API_KEYS contains a public placeholder` (без ключа). Doctor: блокирующая ошибка (exit `1`) даже при `FP_ALLOW_ANONYMOUS=true`: шлюз не стартует.
Префиксы: [api.md](../api.md#авторизация).

`freeproxy-up --force-env` чинит `.env` с backup; `freeproxy-init`: при первичной настройке, в recovery только показывает issue; ключи новые.
На свежем `.env`/пустом `FP_ADMIN_API_KEY` на безопасном loopback `freeproxy-up` по умолчанию очищает сгенерированный/пустой
`FP_ADMIN_API_KEY` (при изменении существующего `.env` — бэкап), пишет `FP_LOCAL_UI=1` и после запуска открывает `http://127.0.0.1:8080/ui` в
браузере (если не открылся — откройте URL вручную). Существующий реальный `FP_ADMIN_API_KEY` сохраняется (без бэкапа, keyless не
включается) до явного `freeproxy-up --keyless-ui`, который очищает ключ с бэкапом; `--force-env` с существующим реальным admin key
ротирует его и сохраняет admin-защиту (keyless не включает). На небезопасном хосте/при `FP_TRUST_PROXY_HEADERS=true`
keyless по умолчанию не включается (WARNING, admin-настройки сохраняются); для admin-key UI оставьте/задайте `FP_ADMIN_API_KEY` и
`FP_LOCAL_UI=false` и запускайте `uv run freeproxy` напрямую.

```bash
uv run freeproxy-up --force-env
```

Placeholder в окружении процесса (`export FP_API_KEYS=...`) замените вручную (`--force-env` правит только `.env`). Он ставит
`FP_ALLOW_ANONYMOUS=false`; анонимный loopback: пустой `FP_API_KEYS` + `FP_ALLOW_ANONYMOUS=true` (заглушка не подходит).

### `403 admin_forbidden`

`FP_ADMIN_API_KEY` задан, `X-Admin-Key` неверный; или ключ не задан: `/admin/*` закрыт без `FP_LOCAL_UI=1` (с ним только loopback).
`freeproxy-up` по умолчанию оставляет `.env` без admin key и пишет `FP_LOCAL_UI=1` только на свежем `.env`/пустом `FP_ADMIN_API_KEY` на
безопасном loopback; существующий реальный `FP_ADMIN_API_KEY` сохраняется (а `--force-env` ротирует его, сохраняя admin-защиту;
для keyless — `--keyless-ui`), на небезопасном хосте — WARNING без keyless. Для admin-key UI оставьте/задайте `FP_ADMIN_API_KEY` и
`FP_LOCAL_UI=false` и запускайте `uv run freeproxy` напрямую.
Проверяйте `http://127.0.0.1:8080`, не имя машины/внешний IP.

## 404

### `404 model_not_found`

Модель известна провайдеру (статический список/аккаунт), но нет у аккаунта: Qwen web `Not_Found`/`Model not found` на чат/completion. В
сообщении имя модели; ответ `X-FreeProxy-Upstream-Status: 404`. Qwen вне обоих списков тоже `404 model_not_found`, подмены на `DEFAULT_MODEL` нет.

Не лимит/WAF: повторы не помогут. Модель из `GET /v1/models` (после первого чата список аккаунта) или другой
провайдер через `X-FreeProxy-Provider`.

## 429

См. `Retry-After` и `X-RateLimit-Scope`:

```bash
curl -i -H "Authorization: Bearer <key>" \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"test"}]}' \
  http://127.0.0.1:8080/v1/chat/completions
```

|Scope|Что делать|
|---|---|
|`client_rpm`|подождать или поднять `FP_CLIENT_RPM`|
|`client_daily`|сброс в 00:00 UTC; `FP_CLIENT_DAILY_REQUESTS` (с ключом) или `FP_ANONYMOUS_DAILY_REQUESTS` (аноним)|
|`gateway_rpm`|конкурирующие клиенты: `FP_GLOBAL_RPM` или меньше параллелизма|
|`provider:*`|upstream-квота/`max_rpm`; подождать, другая модель или меньше `max_rpm`|
|`providers`|все кандидаты алиаса в лимитах: модель другого провайдера|

## 503 / 502

### `verification_required`

Шлюз распознал captcha/WAF/истёкшую авторизацию и (`hybrid`/`async`) создал сессию ручной проверки; ключом не исправить.

```json
{"error": {"type": "verification_required", "code": "captcha_required", "provider": "qwen",
  "hint": "Run `uv run freeproxy-verify --provider qwen` and complete the challenge manually in the opened browser profile.",
  "verification": {"id": "ver_abc123", "reason": "captcha", "action": "browser_captcha",
    "status": "pending", "command": "uv run freeproxy-verify --session ver_abc123"}}}
```

GLM: сессия не создаётся: captcha/auth с `verification.action=none`, `id`/`command` = `null`; удаление legacy solver не делает login native
GLM chat-capable. Используйте DeepSeek/Qwen.

```bash
uv run freeproxy-verify --list
uv run freeproxy-verify --provider qwen   # или --session ver_abc123
```

CLI откроет профиль только после подтверждения; `--dry-run`/`--no-open` браузер не открывают. Сессия живёт `FP_VERIFICATION_TTL_SECONDS`;
перезапуск шлюза её теряет.

`verification.action=env_config`: исправить `.env`, перезапустить шлюз. `waf_ip`/`wait`: ждать или сменить сеть, браузер не поможет. GigaChat
всегда `env_config`, без сессий. `provider_not_configured` (нет токена/кредов) — non-parkable: запрос не ждёт 90 секунд и не создаёт
HITL-сессию, сразу уходит в fallback или получает `503` без `verification.id`. Qwen `browser_unavailable` — не verification-сигнал: `503
browser_unavailable` с подсказкой `uv run playwright install chromium`. Матрица: [verification.md](../verification.md).
`FP_VERIFICATION_MODE=off`: legacy, вместо `verification_required` `provider_unavailable`/fallback.

### `provider_unavailable`

Upstream не отвечает, cooldown или health не `ok`: `curl http://127.0.0.1:8080/readyz`; `uv run freeproxy-auth status`.

- **GLM:** авто-решение captcha не поддерживается. С токеном native: `503 captcha_failed` (`verification_action=none`), через шлюз:
  `503 captcha_required` (`captcha`/`none`); HITL не создаёт `captcha_verify_param`. Без токена native: `provider_not_configured`
  (`auth`/`none`) — non-parkable: без ожидания 90 c и HITL-сессии. HITL-сессий нет; `mode=off`: `provider_unavailable`/fallback.
  Non-parkable сигнал со следующим target уходит в alias fallback: ошибка может быть не видна. DeepSeek/Qwen.
- **Qwen:** `upstream_auth_error`: токен/сессия истекли; `uv run freeproxy-auth login qwen`. Браузер не стартует: native отвечает `503
  browser_unavailable` с подсказкой `uv run playwright install chromium` (или Chrome); это не HITL-сигнал. Для входа через bundled
  Chromium — `--browser playwright` (глобально до `login`) или `FP_AUTH_BROWSER_CHANNEL=playwright`; automation-браузер может не пройти
  Access Verification/капчу, обычный Chrome обычно надёжнее. Неверный `FP_AUTH_BROWSER_CHANNEL` — ошибка значения (допустимы
  `chrome`/`chromium`/`playwright`/`bundled`), не `browser_unavailable`; отсутствующий/неисполняемый `FP_AUTH_CHROME_PATH` игнорируется с
  откатом на автоопределение/bundled, doctor выводит WARN `ignored, runtime falls back to auto-detected browsers`. `provider_not_configured` —
  non-parkable: без 90 c, сразу fallback/`503`.
- **DeepSeek:** `provider_not_configured`: нет токена в `secrets/tokens.json`; `uv run freeproxy-auth login deepseek`. Ошибка
  non-parkable: без HITL-сессии и 90-секундного ожидания, сразу fallback к следующему кандидату alias или `503` на последнем target.

### `provider_busy` / `gateway_busy`

Много одновременных запросов: меньше параллелизма или выше `max_concurrency`/`FP_GLOBAL_MAX_CONCURRENCY` (upstream может ответить `429`).

### `502 upstream_error`

Upstream вернул `200`, но не JSON (или сломанный): часто HTML captcha/WAF или логин.

- **Qwen:** тело с `_____tmd_____/punish`: Aliyun WAF Access Verification; теперь `503 upstream_waf_blocked` с `verification_reason=waf`
  (раньше `502 upstream_error`). `uv run freeproxy-verify --provider qwen` или сервис с `FP_QWEN_HEADLESS=false`, слайдер вручную,
  повторить. Первый round-trip (токен, создание чата, заголовки completion POST): до 90 с; challenge не ждёт полный `timeout_ms`. Стрим без
  событий дольше `timeout_ms` → `503 upstream_unavailable` (`Qwen stream stalled`). Очистка (снятие handle, удаление чата): до 5 с на шаг,
  не блокирует завершение/disconnect.

`502 stream_incomplete` (clean EOF без терминального кадра в non-streaming): [Sticky chat](../providers/sticky-chat.md#502-stream_incomplete).
Egress (`proxy_unavailable`, `egress_destination_denied`): [egress.md](egress.md).

### Upstream вернул 401/403

В HITL (`hybrid`/`async`): `503 verification_required` с `reason=auth` и `freeproxy-verify`; в `off`: `503 provider_unavailable`.

- **GLM:** `ZAI_TOKEN` из `secrets/tokens.json`; auth-ошибка с `verification_action=none`, HITL-сессии нет. Legacy solver удалён; login не
  делает native GLM chat-capable: DeepSeek/Qwen.
- **DeepSeek:** веб-токен истёк: `uv run freeproxy-auth login deepseek`.
- **Qwen:** токен короткоживущий: повторите `uv run freeproxy-auth login qwen`. Истечение сессии (`unauthorized`/`Token has expired`):
  `401 upstream_auth_error`.
- **Arena:** `401`/`403`: истекли cookies или Cloudflare/reCAPTCHA. `uv run freeproxy-verify --provider arena`; для запросов
  `FP_ARENA_HEADLESS=false` и challenge вручную. `404 model_not_found` (нет в каталоге) до первого байта фолбэкается на следующий target:
  `arena-ai` уходит в Qwen/DeepSeek.
- **GigaChat:** `401/403`: `verification_action=env_config`, `hint` обновить `GIGA_*`; сессии нет, после `.env` перезапустите шлюз.

### Arena

- Экспериментальный, по умолчанию выключен; включается через gitignored `config/providers.local.json` + `FP_PROVIDERS_FILE`.
  Выключен: `arena-ai` начинается с Qwen.
- `freeproxy-doctor` предупреждает при `FP_ARENA_HEADLESS=true`: headless-Chrome часто получает Cloudflare challenge.
- `/health` и `/readyz` проверяют наличие cookies `arena-auth-prod-v1.*`, не валидность; просроченные: `401` на запросе.
- Тишина SSE > 90 с: `503 upstream_unavailable`; пустой/HTML-ответ `200` приходит SSE-событием `error`, не успешным пустым ответом.

## Профиль браузера уже используется (`login qwen`)

Если `uv run freeproxy-auth login qwen` сообщает о занятом профиле (раньше Playwright отдавал сырой `Failed to create a ProcessSingleton`
или `SingletonLock: File exists`), профиль `secrets/browser/qwen` уже держит другой процесс — запущенный gateway/Playwright или открытое
окно Chrome/Chromium с тем же профилем. CLI различает владельца по команде (gateway или Chrome/Chromium) и показывает PID с подсказкой.

1. Для gateway/Playwright остановите gateway: `uv run freeproxy-down`; для окна Chrome/Chromium закройте это окно.
2. Повторите вход: `uv run freeproxy-auth login qwen`.
3. Если останавливали gateway — снова запустите его: `uv run freeproxy-up`.

Для HITL-сессии остановка не нужна: `uv run freeproxy-verify --provider qwen` сам освобождает и возвращает профиль. Lock с
несуществующим, zombie или переиспользованным посторонним PID либо огромным PID CLI считает устаревшим и очищает автоматически;
некорректный/нечитаемый `SingletonLock` не блокирует вход и не удаляется. Перед удалением PID перепроверяется, чтобы не снять lock
только что запущенного браузера (TOCTOU). Удалять профиль или lock вручную не нужно.
