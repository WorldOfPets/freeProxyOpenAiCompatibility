# Arena.ai — экспериментальный провайдер

> **Статус:** экспериментальный, opt-in, только для форка; upstream issue #14 — `not planned`.
> **Риск:** высокий — Arena.ai запрещает автоматизацию в ToS; браузерная сессия и внутренний evaluation API
> могут нарушать ToS и привести к блокировке. Только локально, на свой риск, не в публичном сервисе. Risk
> register: [research.md#оценка-риска-для-аккаунтов](../research.md#оценка-риска-для-аккаунтов).

## Что это
`native/arena.py` как у Qwen: Playwright-профиль `secrets/browser/arena`; запросы `page.evaluate(fetch(...))`
внутри `arena.ai`; cookies `arena-auth-prod-v1.0`/`.1` в `secrets/tokens.json`; ответ
`POST /nextjs-api/stream/create-evaluation` как Vercel AI SDK (`a0:`, `ag:`, `ad:`); каталог
`GET /nextjs-api/model-catalog`. Выключен (`"enabled": false`) в `config/providers.json`/`config/providers.docker.json`.
Default `arena/gemini-3.8-flash-high`; 25 моделей в конфиге и статическом fallback.

## Локальный opt-in
`cp config/providers.json config/providers.local.json`, `"enabled": true` у `arena` (остальное не менять). `.env`:

```bash
FP_PROVIDERS_FILE=config/providers.local.json
FP_ARENA_HEADLESS=false
```

`config/providers.local.json` в `.gitignore` — не коммитьте. `FP_ARENA_HEADLESS=false` — видимое окно Chrome
для ручного Cloudflare/reCAPTCHA в `login arena` и запросах; headless блокируется Cloudflare,
`freeproxy-doctor` предупредит.

## Настройка
1. Chrome/Chromium, вход, запуск:
   ```bash
   uv run playwright install chromium
   uv run freeproxy-auth login arena
   uv run freeproxy
   uv run freeproxy-models --provider arena
   ```
2. `login arena`: войдите, вручную Cloudflare/reCAPTCHA, тестовое сообщение, Enter — cookies `arena-auth-prod-v1.*` сохранятся. Окно видимое; `--headless` не передавайте. Arena не входит в `login all` — нужна только явная команда `uv run freeproxy-auth login arena`.
3. В `config/providers.local.json` (`FP_PROVIDERS_FILE`):
   `{"id": "arena", "native": "arena", "enabled": true}`. Cloudflare снова просит проверку — шлюз с
   `FP_ARENA_HEADLESS=false`, пройдите в окне.

Alias `arena-ai`: `arena/gemini-3.8-flash-high` → `qwen/qwen3.7-max` → `deepseek/deepseek-chat`; сбой Arena
до первого байта уходит на Qwen, затем DeepSeek (Arena выключена — сразу Qwen). OpenCode:
`freeproxy/arena-ai` или `"model": "arena-ai"`.

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <ваш-ключ>" \
  -H "Content-Type: application/json" \
  -d '{"model":"arena/gemini-3.8-flash-high","messages":[{"role":"user","content":"Привет!"}],"stream":true}'
```

## Проверка
Arena включена в активном конфиге (`FP_PROVIDERS_FILE`), иначе checker: `SKIP arena: disabled`.

```bash
uv run freeproxy-auth status
uv run python scripts/check_upstreams.py --config config/providers.local.json
```

`freeproxy-auth status`: `arena: ok, session cookies=True`; checker проверяет cookies (`arena-auth-prod-v1`
или чанки `.0`, `.1`, ...): `OK arena: native (session cookies configured)`. Валидность не проверяется
(`validity not checked`); JWT нет, `expires_at` = `None`, stale не `expired`.

## Ограничения
- **ToS/аккаунт:** автоматизация запрещена, возможна блокировка; риск высокий ([оценка](../research.md#оценка-риска-для-аккаунтов)).
- **Headless/Cloudflare:** `.env.example` `FP_ARENA_HEADLESS=false`, без переменной `true`; headless: Cloudflare
  `Just a moment...`, `grecaptcha` `undefined`, автобохода нет; `freeproxy-doctor` предупреждает при Arena в
  headless.
- **Нет нативных tools:** `supports_tools: false`; с непустым `tools` Arena исключается из target'ов, прямой
  `arena/...` → `503 provider_unavailable` (tools не отправляются). Pollinations tools получает и вычищает.
- **Нет `max_tokens`/`reasoning_effort`/истории:** не передаются; один prompt из сообщений, новый диалог на
  запрос.
- **Health:** `/health`/`/readyz` проверяют только наличие cookies `arena-auth-prod-v1.*`, не валидность;
  просроченные видны на запросе (`401`/`403`).
- **Лимиты/хрупкость:** новые диалоги лимитируются агрессивно, `Retry-After` до десятков минут; `max_rpm: 2`,
  `max_concurrency: 1`; внутренний API, cookies, Cloudflare могут меняться.
- **Модели:** имена/UUID из каталога; каталог недоступен: `/v1/models` отдаёт статический список, запрос с
  публичным именем `503 upstream_unavailable`, UUID напрямую; нет имени: `404 model_not_found`, alias
  фолбэкается до первого байта.

## Ошибки
- `401`/`403`: сессия истекла или Cloudflare/reCAPTCHA — повторите `freeproxy-auth login arena`, при работе
  шлюза `FP_ARENA_HEADLESS=false`.
- `429`: лимит Arena; ждите `Retry-After`. `404 model_not_found`: модели нет в каталоге, alias уходит на
  следующий target.
- `503 provider_not_configured`: нет cookies Arena в `secrets/tokens.json`; ошибка non-parkable — запрос не ждёт 90 секунд и не
  создаёт HITL-сессию, а сразу уходит в fallback к следующему target alias или возвращает `503`; выполните `uv run freeproxy-auth login arena`.
- `503 upstream_unavailable`: каталог недоступен для публичного имени или стрим молчал 90 секунд (не `timeout_seconds`).
- Пустой/HTML `200` → SSE `error`; «Arena stream failed»: вероятно, изменился формат потока; см.
  [research.md](../research.md).

## Отключение и очистка
```bash
# config/providers.local.json: "enabled": false (или удалить файл)
uv run freeproxy-auth clear --provider arena --yes
```

Удаляет cookies Arena из `secrets/tokens.json`, профиль `secrets/browser/arena` и каталог экспорта.
