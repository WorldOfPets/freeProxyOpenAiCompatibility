# HTTP-ошибки

## 401 / 403

### `401 invalid_api_key`

- Ключ в `Authorization: Bearer ...` не совпадает ни с одним из `FP_API_KEYS`.
- В ключе пробелы/кавычки. В PowerShell кавычки вокруг значения не нужны:
  `curl.exe -H "Authorization: Bearer $env:FP_KEY" ...`.
- OpenCode: `FREEPROXY_API_KEY` не задан в окружении процесса OpenCode.
  Перезапустите OpenCode после установки переменной.

### `401` на `/v1/models`, но ключ верный

На порту может отвечать старый шлюз из другого чекаута (или процесс,
запущенный до изменения `.env`). Проверьте, кто слушает порт:

```bash
lsof -i :8080        # macOS/Linux
```

Остановите этот процесс и запустите шлюз из текущего каталога:

```bash
uv run freeproxy
```

Если `.env` в текущем каталоге отличается от того, с которым запущен старый
процесс, `GET /v1/models` вернёт `401`. Убедитесь, что `.env` создан заново
(например, `freeproxy-up`) и не остался старым файлом с placeholder из прежней
документации; `uv run freeproxy-doctor` покажет ERROR (exit 1) про placeholder и
подскажет про чужой/старый шлюз на порту. На Windows порт ищется через
`Get-NetTCPConnection -LocalPort 8080`.

### `FP_API_KEYS contains a public placeholder`

В старом `.env` осталось публичное значение (`replace-with-...`, `changeme`,
`your-...`, `sk-your-...` и т.п.) или оно было вставлено из прежней
документации/примера. `Settings` и шлюз не принимают такие ключи и при загрузке
возвращают `FP_API_KEYS contains a public placeholder` без значения ключа.
`freeproxy-doctor` считает это блокирующей ошибкой (exit 1), в том числе при
`FP_ALLOW_ANONYMOUS=true`, потому что шлюз не стартует. Полный список
запрещённых префиксов — в [api.md](../api.md#авторизация).
`freeproxy-up --force-env` чинит `.env` с backup; `freeproxy-init` делает это
при первичной настройке, а в recovery-режиме только показывает issue.
Замените ключи или пересоздайте `.env`:

```bash
uv run freeproxy-up --force-env
```

Команда сохранит backup старого `.env` и сгенерирует новый клиентский ключ.
Публичная заглушка тоже заменяется новым значением. `FP_ADMIN_API_KEY` по
умолчанию очищается (с backup), а `FP_LOCAL_UI=1` записывается для keyless
loopback UI; после запуска UI открывается в браузере автоматически (если не
открылся — откройте `http://127.0.0.1:8080/ui` вручную). Если
placeholder экспортирован в process environment (`export FP_API_KEYS=...`),
сначала удалите или замените переменную: `--force-env` правит только `.env`.
`--force-env` также выставляет `FP_ALLOW_ANONYMOUS=false`; для анонимного
loopback-режима исправьте `.env` вручную. Для анонимного loopback-режима
оставьте `FP_API_KEYS` пустым и задайте `FP_ALLOW_ANONYMOUS=true`; заглушка
вместо пустого значения не подходит. Если нужен admin-key-protected UI,
задайте `FP_ADMIN_API_KEY` и `FP_LOCAL_UI=false` вручную и запускайте
`uv run freeproxy` напрямую: `freeproxy-up` на loopback по умолчанию снова
очистит admin key.

### `403 admin_forbidden`

`FP_ADMIN_API_KEY` задан, а `X-Admin-Key` неверный. Либо ключ не задан: тогда
`/admin/*` закрыт полностью, пока не включён `FP_LOCAL_UI=1`, а с ним запрос
разрешён только с loopback. `freeproxy-up` по умолчанию сам оставляет `.env`
без admin key и записывает `FP_LOCAL_UI=1`; для admin-key UI задайте
`FP_ADMIN_API_KEY` и `FP_LOCAL_UI=false` вручную и запускайте `uv run freeproxy`
напрямую. Для локальной проверки используйте
`http://127.0.0.1:8080`, а не имя машины/внешний IP.

## 404

### `404 model_not_found`

Модель известна провайдеру (статический список или ранее обнаруженный список
аккаунта), но её нет у аккаунта: Qwen web отвечает `Not_Found` /
`Model not found` на создание чата или completion. Сообщение содержит имя
модели, а в ответе есть `X-FreeProxy-Upstream-Status: 404`.
Для Qwen явно запрошенное имя, которого нет ни в статическом списке, ни в
списке аккаунта, тоже даёт `404 model_not_found` — тихой подмены на
`DEFAULT_MODEL` больше нет.

Выберите модель из `GET /v1/models` (после первого чата там список именно
вашего аккаунта) или запросите другого провайдера через `X-FreeProxy-Provider`.
Это не лимит и не WAF: повторные попытки с тем же именем модели не помогут.

## 429

Смотрите `Retry-After` и `X-RateLimit-Scope`.

```bash
curl -i -H "Authorization: Bearer <key>" \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"test"}]}' \
  http://127.0.0.1:8080/v1/chat/completions
```

- `client_rpm` — подождите или поднимите `FP_CLIENT_RPM`.
- `client_daily` — сброс в 00:00 UTC; поднимите `FP_CLIENT_DAILY_REQUESTS`
  для клиентов с ключом или `FP_ANONYMOUS_DAILY_REQUESTS` для анонимного демо.
- `gateway_rpm` — конкурирующие клиенты; поднимите `FP_GLOBAL_RPM` или
  уменьшите параллелизм.
- `provider:*` — upstream-квота/`max_rpm`; подождите, выберите другую модель
  или уменьшите `max_rpm`, чтобы не злить upstream.
- `providers` — все кандидаты алиаса упёрлись в лимиты. Выберите конкретную
  модель другого провайдера.

## 503 / 502

### `verification_required`

Шлюз распознал captcha/WAF/истёкшую авторизацию и (в режиме `hybrid` или
`async`) создал сессию ручной проверки. Это не сбой шлюза: клиент не может
исправить это ключом прокси.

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

Для GLM такая сессия не создаётся: captcha и auth приходят с
`verification.action=none`, `verification.id`/`command` равны `null`, потому что
после удаления legacy solver login не делает native GLM chat-capable. Для GLM
сразу используйте DeepSeek/Qwen/другого провайдера.

Что делать:

```bash
uv run freeproxy-verify --list
uv run freeproxy-verify --provider qwen
# или: uv run freeproxy-verify --session ver_abc123
```

CLI откроет профиль только после подтверждения. `--dry-run`/`--no-open`
браузер не открывают. Сессия живёт `FP_VERIFICATION_TTL_SECONDS`; после
перезапуска шлюза она теряется. Если `verification.action=env_config` —
исправьте `.env` и перезапустите шлюз; если `waf_ip`/`wait` — ждите или
смените сеть, браузер не поможет. GigaChat всегда `env_config` и не создаёт
сессию. `provider_not_configured` (нет токена/кредов) — non-parkable: запрос
не ждёт 90 секунд и не создаёт HITL-сессию, а сразу уходит в fallback или
получает `503` без `verification.id`. Qwen `browser_unavailable` — тоже не
verification-сигнал: `503 browser_unavailable` с подсказкой `uv run playwright
install chromium`. Полная матрица: [verification.md](../verification.md).

`FP_VERIFICATION_MODE=off` возвращает legacy-поведение: вместо
`verification_required` клиент увидит `provider_unavailable`/fallback.

### `provider_unavailable`

Upstream не отвечает, в cooldown или health не `ok`.

```bash
curl http://127.0.0.1:8080/readyz
uv run freeproxy-auth status
```

- GLM: автоматическое решение captcha не поддерживается. При настроенном
  GLM-токене native-приложение отвечает `503 captcha_failed` с
  `verification_action=none`, а через gateway приходит `503 captcha_required`
  (`captcha`/`none`): HITL не создаёт `captcha_verify_param`. Без GLM-токена
  native отвечает `provider_not_configured` (`auth`/`none`) — non-parkable без
  ожидания 90 c; HITL-сессии для GLM
  не создаются, а `mode=off` даёт обычный `provider_unavailable`/fallback.
  Non-parkable сигнал с
  следующим target уходит в alias fallback, и ошибка может быть не видна
  клиенту. Для работы используйте DeepSeek/Qwen/другого провайдера.
- Qwen: `upstream_auth_error` — токен/сессия истекли; `uv run freeproxy-auth login qwen`.
  Если браузер не стартует, native отвечает `503 browser_unavailable` с
  подсказкой `uv run playwright install chromium` (или установите Chrome).
  Это не HITL-сигнал, сессия не создаётся. Для входа через bundled Chromium
  можно явно задать `--browser playwright` (глобально до `login`) или
  `FP_AUTH_BROWSER_CHANNEL=playwright`; automation-браузер может не пройти
  Access Verification/капчу, поэтому обычный Chrome обычно надёжнее.
  `provider_not_configured` — нет
  токена; non-parkable: запрос не ждёт 90 c и сразу идёт в fallback/`503`.
- DeepSeek: `provider_not_configured` — нет токена в `secrets/tokens.json`;
  выполните `uv run freeproxy-auth login deepseek`. Ошибка non-parkable: без
  HITL-сессии и 90-секундного ожидания, сразу fallback к следующему кандидату
  alias или `503` на последнем target.

### `provider_busy` / `gateway_busy`

Слишком много одновременных запросов. Уменьшите параллелизм агентов или
поднимите `max_concurrency`/`FP_GLOBAL_MAX_CONCURRENCY` (осторожно: upstream
может ответить `429`).

### `502 upstream_error`

Upstream вернул `200`, но не JSON (или сломанный JSON). Смотрите лог
провайдера: часто это HTML captcha/WAF или страница логина.

- Qwen: тело с `_____tmd_____/punish` — это Aliyun WAF Access Verification.
  Теперь оно приходит как `503 upstream_waf_blocked` с
  `verification_reason=waf` (раньше было `502 upstream_error`). Запустите
  `uv run freeproxy-verify --provider qwen` или сервис с
  `FP_QWEN_HEADLESS=false`, пройдите слайдер вручную и повторите запрос.
  Первый round-trip (токен, создание чата и заголовки completion POST)
  ограничен 90 секундами, поэтому challenge не ждёт полный `timeout_ms`.
  Стрим без событий дольше `timeout_ms` падает с `503 upstream_unavailable`
  (`Qwen stream stalled`), а не висит бесконечно. Очистка (снятие handle,
  удаление чата) ограничена 5 секундами на шаг и не блокирует завершение
  запроса или disconnect.

### Upstream вернул 401/403

В HITL-режиме (`hybrid`/`async`) шлюз возвращает `503 verification_required` с
`reason=auth` и предлагает `freeproxy-verify`; в `off` — прежний `503` с
`provider_unavailable`, потому что клиент не может исправить авторизацию
прокси. Проверьте:

- GLM: `ZAI_TOKEN` читается из `secrets/tokens.json`; auth-ошибка приходит с
  `verification_action=none`, HITL-сессия не создаётся. После удаления legacy
  solver вход сам по себе не делает native GLM chat-capable — используйте
  DeepSeek/Qwen/другого провайдера.
- DeepSeek: веб-токен истёк — `uv run freeproxy-auth login deepseek`.
- Qwen: токен короткоживущий — повторите `uv run freeproxy-auth login qwen`.
  Провайдер различает истечение сессии (`unauthorized` / `Token has expired`)
  и отдаёт `401 upstream_auth_error`.
- Arena: `401`/`403` — истекли cookies или сработал Cloudflare/reCAPTCHA.
  `uv run freeproxy-verify --provider arena`, для запросов держите
  `FP_ARENA_HEADLESS=false` и пройдите challenge вручную. `404 model_not_found`
  (модели нет в каталоге) до первого байта фолбэкается на следующий target,
  поэтому `arena-ai` уходит в Qwen/DeepSeek.
- GigaChat: `401/403` — `verification_action=env_config`, `hint` просит
  обновить `GIGA_*`; сессия не создаётся, перезапустите шлюз после правки
  `.env`.

### Arena

- Провайдер экспериментальный и по умолчанию выключен; включается только через
  gitignored `config/providers.local.json` + `FP_PROVIDERS_FILE`. Пока Arena
  выключена, `arena-ai` начинается с Qwen.
- `freeproxy-doctor` предупреждает, если Arena включена при
  `FP_ARENA_HEADLESS=true`: headless-Chrome часто получает Cloudflare challenge.
- `/health` и `/readyz` для Arena проверяют только наличие cookies
  `arena-auth-prod-v1.*`, а не их валидность; просроченные cookies дают `401`
  уже на запросе.
- Тишина в SSE дольше 90 секунд обрывает стрим с
  `503 upstream_unavailable`; пустой/HTML-ответ `200` приходит как SSE-событие
  `error`, а не как успешный пустой ответ.

## Профиль браузера уже используется (`login qwen`)

Если `uv run freeproxy-auth login qwen` сообщает, что профиль браузера занят
(раньше Playwright отдавал сырой `Failed to create a ProcessSingleton` или
`SingletonLock: File exists`), профиль `secrets/browser/qwen` уже держит другой
процесс — обычно запущенный gateway, который использовал Qwen-браузер, или
открытое окно Chrome/Chromium с тем же профилем. Теперь CLI показывает
понятную ошибку с PID процесса-держателя и подсказкой вместо сырого текста.

Что делать:

1. Закройте лишнее окно Chrome/Chromium или остановите gateway:

   ```bash
   uv run freeproxy-down
   ```

2. Повторите вход:

   ```bash
   uv run freeproxy-auth login qwen
   ```

3. Снова запустите gateway:

   ```bash
   uv run freeproxy-up
   ```

Для HITL-сессии отдельная остановка не нужна:
`uv run freeproxy-verify --provider qwen` сам освобождает и возвращает профиль
Qwen. Если процесс, державший профиль, уже завершился (остался устаревший
lock-файл `SingletonLock`), CLI очищает его автоматически; удалять профиль или
lock вручную не нужно.
