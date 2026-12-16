# Arena.ai — экспериментальный провайдер

> **Статус:** экспериментальный, opt-in, только для этого форка. В upstream issue #14 — `not planned`.
> **Риск:** высокий — Arena.ai запрещает автоматизацию в ToS; реальная браузерная сессия и внутренний evaluation API могут нарушать ToS и привести к блокировке аккаунта. Только локально, на свой риск, не в публичном сервисе. Risk register: [arena-research.md#оценка-риска-для-аккаунтов](../research/arena-research.md#оценка-риска-для-аккаунтов).

## Что это

`native/arena.py` повторяет подход Qwen: Playwright держит профиль `secrets/browser/arena`; запросы идут через `page.evaluate(fetch(...))` внутри `arena.ai`; cookies `arena-auth-prod-v1.0`/`.1` хранятся в `secrets/tokens.json`; ответ читается из `POST /nextjs-api/stream/create-evaluation` как Vercel AI SDK (`a0:`, `ag:`, `ad:`); каталог — `GET /nextjs-api/model-catalog`. В `config/providers.json` и `config/providers.docker.json` провайдер **выключен** (`"enabled": false`). Default-модель — `arena/gemini-3.8-flash-high`; в конфиге и статическом fallback 25 моделей.

## Локальный opt-in

Arena не включается в общих конфигах. Локально: `cp config/providers.json config/providers.local.json`, поставьте `"enabled": true` у `arena` (остальные не меняйте). В `.env`:

```bash
FP_PROVIDERS_FILE=config/providers.local.json
FP_ARENA_HEADLESS=false
```

`config/providers.local.json` в `.gitignore` — не коммитьте. `FP_ARENA_HEADLESS=false` открывает видимое окно Chrome для ручного прохода Cloudflare/reCAPTCHA при `login arena` и запросах; в headless Cloudflare может блокировать запросы, `freeproxy-doctor` предупредит.

## Настройка

1. Chrome/Chromium, вход и запуск:
   ```bash
   uv run playwright install chromium
   uv run freeproxy-auth login arena
   uv run freeproxy
   uv run freeproxy-models --provider arena
   ```
2. При `login arena` войдите, вручную пройдите Cloudflare/reCAPTCHA, отправьте тестовое сообщение и нажмите Enter — cookies `arena-auth-prod-v1.*` сохранятся. Окно видимое; не передавайте `--headless`.
3. В `config/providers.local.json` (`FP_PROVIDERS_FILE`) должно быть `{"id": "arena", "native": "arena", "enabled": true}`. Если Cloudflare снова просит проверку — шлюз с `FP_ARENA_HEADLESS=false`, пройдите в окне.

Alias `arena-ai` — fallback `arena/gemini-3.8-flash-high` → `qwen/qwen3.7-max` → `deepseek/deepseek-chat`: при сбое Arena до первого байта запрос уходит на Qwen, затем DeepSeek (пока Arena выключена — сразу на Qwen). В OpenCode: `freeproxy/arena-ai` или `"model": "arena-ai"`.

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer <ваш-ключ>" \
  -H "Content-Type: application/json" \
  -d '{"model":"arena/gemini-3.8-flash-high","messages":[{"role":"user","content":"Привет!"}],"stream":true}'
```

## Проверка

Arena должна быть включена в активном конфиге (`FP_PROVIDERS_FILE`), иначе checker покажет `SKIP arena: disabled`.

```bash
uv run freeproxy-auth status
uv run python scripts/check_upstreams.py --config config/providers.local.json
```

`freeproxy-auth status` показывает `arena: ok, session cookies=True`; checker проверяет cookies (`arena-auth-prod-v1` или чанки `.0`, `.1`, ...) и печатает `OK arena: native (session cookies configured)`. Валидность сессии не проверяется (`validity not checked`); JWT нет, `expires_at` = `None`, stale cookies не показываются как `expired`.

## Ограничения

- **ToS/аккаунт:** автоматизация запрещена, возможна блокировка; риск высокий ([оценка](../research/arena-research.md#оценка-риска-для-аккаунтов)).
- **Headless/Cloudflare:** в `.env.example` `FP_ARENA_HEADLESS=false`, без переменной используется `true`. В headless Cloudflare может отдавать `Just a moment...`, `grecaptcha` — `undefined`; автобохода captcha нет. `freeproxy-doctor` предупреждает при включённой Arena в headless.
- **Нет нативных tools:** `supports_tools: false`; с непустым `tools` Arena исключается из target'ов, прямой запрос `arena/...` вернёт `503 provider_unavailable` (описание инструментов не отправляется). Pollinations, наоборот, tools получает и вычищает.
- **Нет `max_tokens`/`reasoning_effort` и истории:** параметры не передаются; один prompt из сообщений, новый диалог на каждый запрос.
- **Idle timeout:** 90 секунд без SSE-событий → `503 upstream_unavailable` (не `timeout_seconds`). Пустой/HTML `200` → SSE-событие `error`.
- **Health:** `/health` и `/readyz` проверяют только наличие cookies `arena-auth-prod-v1.*`, не валидность; просроченные cookies видны только на запросе (`401`/`403`).
- **Лимиты и хрупкость:** новые диалоги лимитируются агрессивно, `Retry-After` — до десятков минут; в конфиге `max_rpm: 2`, `max_concurrency: 1`; внутренний API, cookies и Cloudflare могут меняться.
- **Модели:** имена и UUID из каталога. Если каталог недоступен, `/v1/models` отдаёт статический список, но запрос с публичным именем — `503 upstream_unavailable`; UUID можно передать напрямую. Нет имени в каталоге — `404 model_not_found`, alias до первого байта фолбэкается.

## Ошибки

- `401`/`403` — сессия истекла или Cloudflare/reCAPTCHA: повторите `freeproxy-auth login arena`, при работе шлюза используйте `FP_ARENA_HEADLESS=false`.
- `429` — лимит Arena; ждите `Retry-After`.
- `404 model_not_found` — публичной модели нет в каталоге; alias уходит на следующий target.
- `503 provider_not_configured` — нет cookies Arena в `secrets/tokens.json`.
- `503 upstream_unavailable` — каталог недоступен для публичного имени или стрим молчал 90 секунд.
- Пустой/HTML `200` — SSE `error`; «Arena stream failed» — вероятно, изменился формат потока; смотрите [arena-research.md](../research/arena-research.md).

## Отключение и очистка

```bash
# В config/providers.local.json: "enabled": false (или удалите файл)
uv run freeproxy-auth clear --provider arena --yes
```

Удаляет cookies Arena из `secrets/tokens.json`, профиль `secrets/browser/arena` и каталог экспорта.
