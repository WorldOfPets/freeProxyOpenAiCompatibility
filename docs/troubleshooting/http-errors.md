# HTTP-ошибки

Коды шлюза и действия. Формат ошибок и полный список кодов — [api.md](../api.md#ошибки).

## 401 / 403

### `401 invalid_api_key`

- Ключ в `Authorization: Bearer ...` не совпадает с `FP_API_KEYS`.
- Пробелы/кавычки в ключе. PowerShell: `curl.exe -H "Authorization: Bearer $env:FP_KEY" ...`.
- OpenCode: `FREEPROXY_API_KEY` не задан в окружении процесса — перезапустите OpenCode после установки.

### `401` на `/v1/models`, но ключ верный

На порту старый шлюз из другого чекаута или процесс, запущенный до изменения `.env`. Проверьте, кто слушает порт:

```bash
lsof -i :8080        # macOS/Linux
```

Остановите его и запустите шлюз из текущего каталога:

```bash
uv run freeproxy
```

Если `.env` отличается от старого процесса, `GET /v1/models` вернёт `401`. Убедитесь, что `.env` пересоздан (например, `freeproxy-up`) и не остался старым placeholder. `uv run freeproxy-doctor` покажет ERROR (exit `1`) про placeholder и подсказку про чужой/старый шлюз. Windows: `Get-NetTCPConnection -LocalPort 8080`.

### `FP_API_KEYS contains a public placeholder`

В `.env` осталось публичное значение (`replace-with-...`, `changeme`, `your-...`, `sk-your-...` и т.п.). `Settings` и шлюз возвращают `FP_API_KEYS contains a public placeholder` без значения ключа. Doctor — блокирующая ошибка (exit `1`) даже при `FP_ALLOW_ANONYMOUS=true`: шлюз не стартует. Список префиксов — [api.md](../api.md#авторизация).

`freeproxy-up --force-env` чинит `.env` с backup; `freeproxy-init` делает это при первичной настройке, в recovery только показывает issue. Замените ключи или пересоздайте `.env`:

```bash
uv run freeproxy-up --force-env
```

Сохраняется backup старого `.env`, генерируются новые клиентский и admin ключи; placeholder заменяется. Уже заданный admin key очищается отдельным `--local-ui` (тоже с backup).

Если placeholder экспортирован в процесс (`export FP_API_KEYS=...`), удалите/замените переменную: `--force-env` правит только `.env`. Он также ставит `FP_ALLOW_ANONYMOUS=false`; для анонимного loopback оставьте `FP_API_KEYS` пустым, `FP_ALLOW_ANONYMOUS=true` — заглушка вместо пустого значения не подходит.

### `403 admin_forbidden`

`FP_ADMIN_API_KEY` задан, а `X-Admin-Key` неверный. Либо ключ не задан: `/admin/*` закрыт, пока не включён `FP_LOCAL_UI=1`; с ним — только loopback. Для локальной проверки используйте `http://127.0.0.1:8080`, не имя машины/внешний IP.

## 404

### `404 model_not_found`

Модель известна провайдеру (статический список или список аккаунта), но её нет у аккаунта: Qwen web отвечает `Not_Found`/`Model not found` на чат/completion. Сообщение содержит имя модели; ответ — `X-FreeProxy-Upstream-Status: 404`. Для Qwen имя вне обоих списков тоже даёт `404 model_not_found` — подмены на `DEFAULT_MODEL` нет.

Это не лимит и не WAF: повторные попытки с тем же именем модели не помогут. Выберите модель из `GET /v1/models` (после первого чата — список аккаунта) или другого провайдера через `X-FreeProxy-Provider`.

## 429

Смотрите `Retry-After` и `X-RateLimit-Scope`:

```bash
curl -i -H "Authorization: Bearer <key>" \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"test"}]}' \
  http://127.0.0.1:8080/v1/chat/completions
```

| Scope | Что делать |
|---|---|
| `client_rpm` | подождать или поднять `FP_CLIENT_RPM` |
| `client_daily` | сброс в 00:00 UTC; `FP_CLIENT_DAILY_REQUESTS` (с ключом) или `FP_ANONYMOUS_DAILY_REQUESTS` (аноним) |
| `gateway_rpm` | конкурирующие клиенты: `FP_GLOBAL_RPM` или меньше параллелизма |
| `provider:*` | upstream-квота/`max_rpm`; подождать, другая модель или меньше `max_rpm` |
| `providers` | все кандидаты алиаса в лимитах — выберите модель другого провайдера |

## 503 / 502

### `verification_required`

Шлюз распознал captcha/WAF/истёкшую авторизацию и (в `hybrid`/`async`) создал сессию ручной проверки. Это не сбой шлюза: клиент не может исправить это ключом прокси.

```json
{
  "error": {
    "type": "verification_required",
    "code": "captcha_required",
    "provider": "qwen",
    "hint": "Run `uv run freeproxy-verify --provider qwen` and complete the challenge manually in the opened browser profile.",
    "verification": {
      "id": "ver_abc123",
      "reason": "captcha",
      "action": "browser_captcha",
      "status": "pending",
      "command": "uv run freeproxy-verify --session ver_abc123"
    }
  }
}
```

Для GLM сессия не создаётся: captcha/auth с `verification.action=none`, `id`/`command` = `null` — после удаления legacy solver login не делает native GLM chat-capable. Используйте DeepSeek/Qwen/другого провайдера.

```bash
uv run freeproxy-verify --list
uv run freeproxy-verify --provider qwen
# или: uv run freeproxy-verify --session ver_abc123
```

CLI откроет профиль только после подтверждения; `--dry-run`/`--no-open` браузер не открывают. Сессия живёт `FP_VERIFICATION_TTL_SECONDS`; после перезапуска шлюза теряется.

`verification.action=env_config` — исправьте `.env` и перезапустите шлюз. `waf_ip`/`wait` — ждите или смените сеть, браузер не поможет. GigaChat всегда `env_config` и сессий не создаёт. Матрица: [verification.md](../verification.md). `FP_VERIFICATION_MODE=off` возвращает legacy: вместо `verification_required` — `provider_unavailable`/fallback.

### `provider_unavailable`

Upstream не отвечает, в cooldown или health не `ok`.

```bash
curl http://127.0.0.1:8080/readyz
uv run freeproxy-auth status
```

- **GLM:** авто-решение captcha не поддерживается. С токеном native отвечает `503 captcha_failed` с `verification_action=none`, через gateway — `503 captcha_required` (`captcha`/`none`): HITL не создаёт `captcha_verify_param`. Без токена native — `provider_not_configured` (`auth`/`none`). HITL-сессии для GLM не создаются; `mode=off` → `provider_unavailable`/fallback. Non-parkable сигнал с следующим target уходит в alias fallback, ошибка может быть не видна. Используйте DeepSeek/Qwen/другого провайдера.
- **Qwen:** `upstream_auth_error` — токен/сессия истекли; `uv run freeproxy-auth login qwen`. Если браузер не стартует — Chrome или `uv run playwright install chromium`.
- **DeepSeek:** `provider_not_configured` — нет токена в `secrets/tokens.json`; `uv run freeproxy-auth login deepseek`.

### `provider_busy` / `gateway_busy`

Слишком много одновременных запросов. Уменьшите параллелизм или поднимите `max_concurrency`/`FP_GLOBAL_MAX_CONCURRENCY` (upstream может ответить `429`).

### `502 upstream_error`

Upstream вернул `200`, но не JSON (или сломанный JSON) — часто HTML captcha/WAF или страница логина.

- **Qwen:** тело с `_____tmd_____/punish` — Aliyun WAF Access Verification; теперь приходит как `503 upstream_waf_blocked` с `verification_reason=waf` (раньше `502 upstream_error`). Запустите `uv run freeproxy-verify --provider qwen` или сервис с `FP_QWEN_HEADLESS=false`, пройдите слайдер и повторите. Первый round-trip (токен, создание чата, заголовки completion POST) ограничен 90 с, challenge не ждёт полный `timeout_ms`. Стрим без событий дольше `timeout_ms` → `503 upstream_unavailable` (`Qwen stream stalled`). Очистка (снятие handle, удаление чата) — до 5 с на шаг, не блокирует завершение/disconnect.

`502 stream_incomplete` (clean EOF без терминального кадра в non-streaming) — [Sticky chat](../providers/sticky-chat.md#502-stream_incomplete). Ошибки egress (`proxy_unavailable`, `egress_destination_denied`) — [egress.md](egress.md).

### Upstream вернул 401/403

В HITL (`hybrid`/`async`) шлюз возвращает `503 verification_required` с `reason=auth` и `freeproxy-verify`; в `off` — `503 provider_unavailable`.

- **GLM:** `ZAI_TOKEN` из `secrets/tokens.json`; auth-ошибка с `verification_action=none`, HITL-сессия не создаётся. После удаления legacy solver вход не делает native GLM chat-capable — используйте DeepSeek/Qwen/другого.
- **DeepSeek:** веб-токен истёк — `uv run freeproxy-auth login deepseek`.
- **Qwen:** токен короткоживущий — повторите `uv run freeproxy-auth login qwen`. Истечение сессии (`unauthorized`/`Token has expired`) → `401 upstream_auth_error`.
- **Arena:** `401`/`403` — истекли cookies или Cloudflare/reCAPTCHA. `uv run freeproxy-verify --provider arena`; для запросов `FP_ARENA_HEADLESS=false` и пройдите challenge вручную. `404 model_not_found` (модели нет в каталоге) до первого байта фолбэкается на следующий target, поэтому `arena-ai` уходит в Qwen/DeepSeek.
- **GigaChat:** `401/403` — `verification_action=env_config`, `hint` обновить `GIGA_*`; сессия не создаётся, перезапустите шлюз после правки `.env`.

### Arena

- Экспериментальный, по умолчанию выключен; включается только через gitignored `config/providers.local.json` + `FP_PROVIDERS_FILE`. Пока выключена, `arena-ai` начинается с Qwen.
- `freeproxy-doctor` предупреждает про Arena при `FP_ARENA_HEADLESS=true`: headless-Chrome часто получает Cloudflare challenge.
- `/health` и `/readyz` проверяют только наличие cookies `arena-auth-prod-v1.*`, не валидность; просроченные дают `401` на запросе.
- Тишина в SSE > 90 с → `503 upstream_unavailable`; пустой/HTML-ответ `200` приходит SSE-событием `error`, а не успешным пустым ответом.
