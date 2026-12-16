# Arena.ai — экспериментальный провайдер

> **Статус:** экспериментальный, opt-in, только для этого форка.
> В upstream-проекте решение по issue #14 остаётся `not planned`.
>
> **Риск:** остаточный риск для аккаунта — **высокий**. Arena.ai запрещает
> автоматизированный доступ в Terms of Use; провайдер использует реальную
> браузерную сессию и внутренний evaluation API, поэтому может нарушать ToS и
> привести к блокировке аккаунта. Используйте только локально, на свой риск и
> не включайте в публичный сервис. Risk register:
> [arena-research.md#оценка-риска-для-аккаунтов](../research/arena-research.md#оценка-риска-для-аккаунтов).

## Что это

`native/arena.py` повторяет подход нативного Qwen:

- Playwright держит постоянный браузерный профиль `secrets/browser/arena`;
- запросы выполняются через `page.evaluate(fetch(...))` внутри `arena.ai`;
- cookies сессии `arena-auth-prod-v1.0`/`.1` сохраняются в
  `secrets/tokens.json`;
- ответ читается из `POST /nextjs-api/stream/create-evaluation` и
  разбирается как поток Vercel AI SDK (`a0:`, `ag:`, `ad:`);
- список моделей берётся из `GET /nextjs-api/model-catalog`.

В этом репозитории провайдер **выключен по умолчанию** (`"enabled": false`)
в `config/providers.json` и `config/providers.docker.json`: репозиторий
остаётся safe-by-default. Для локального использования включите его через
gitignored `config/providers.local.json` (см. «Локальный opt-in»).
Default-модель — `arena/gemini-3.8-flash-high`, в конфиге и статическом
fallback 25 моделей.

## Локальный opt-in

Arena не включается в общих конфигах. Чтобы использовать её только на своей
машине:

```bash
cp config/providers.json config/providers.local.json
```

В `config/providers.local.json` поставьте `"enabled": true` у провайдера
`arena`; остальные провайдеры не меняйте. Затем добавьте в `.env`:

```bash
FP_PROVIDERS_FILE=config/providers.local.json
FP_ARENA_HEADLESS=false
```

`config/providers.local.json` уже в `.gitignore` и не должен попадать в
коммиты. `FP_ARENA_HEADLESS=false` открывает видимое окно Chrome: это нужно
для ручного прохода Cloudflare/reCAPTCHA при `login arena` и при запросах.
Headless можно вернуть вручную, но тогда Cloudflare может блокировать
запросы; `freeproxy-doctor` предупредит об этом.

## Настройка

1. Установите Chrome или Chromium:

   ```bash
   uv run playwright install chromium
   ```

2. Войдите в Arena в обычном окне (CLI открывает видимое окно по умолчанию;
   не передавайте `--headless`). Arena не входит в `login all` — нужна только
   явная команда:

   ```bash
   uv run freeproxy-auth login arena
   ```

   Войдите в аккаунт, вручную пройдите Cloudflare/reCAPTCHA, отправьте тестовое
   сообщение и нажмите Enter в терминале. CLI сохранит cookies
   `arena-auth-prod-v1.*`.

3. Убедитесь, что провайдер включён в вашем локальном
   `config/providers.local.json` (а `FP_PROVIDERS_FILE` указывает на него):

   ```json
   {
     "id": "arena",
     "native": "arena",
     "enabled": true
   }
   ```

4. Запустите шлюз и проверьте модели:

   ```bash
   uv run freeproxy
   uv run freeproxy-models --provider arena
   ```

5. Запрос:

   ```bash
   curl http://127.0.0.1:8080/v1/chat/completions \
     -H "Authorization: Bearer <ваш-ключ>" \
     -H "Content-Type: application/json" \
     -d '{
       "model": "arena/gemini-3.8-flash-high",
       "messages": [{"role": "user", "content": "Привет!"}],
       "stream": true
     }'
   ```

Если Cloudflare снова просит проверку, запустите шлюз с
`FP_ARENA_HEADLESS=false` и пройдите её в открывшемся окне.

Короткий alias `arena-ai` — fallback-цепочка
`arena/gemini-3.8-flash-high` → `qwen/qwen3.7-max` → `deepseek/deepseek-chat`:
при сбое Arena до первого байта ответа запрос уходит на Qwen, затем на
DeepSeek. Пока Arena выключена, alias сразу начинает с Qwen. Alias можно
выбрать в OpenCode (`freeproxy/arena-ai`) или передать напрямую:

```json
{
  "model": "arena-ai",
  "messages": [{"role": "user", "content": "Привет!"}]
}
```

## Проверка

Arena должна быть включена в активном конфиге (`FP_PROVIDERS_FILE`; локально —
`config/providers.local.json`), иначе checker покажет `SKIP arena: disabled`.

```bash
uv run freeproxy-auth status
uv run python scripts/check_upstreams.py --config config/providers.local.json
```

`freeproxy-auth status` показывает `arena: ok, session cookies=True`, а
checker проверяет cookies (точное имя `arena-auth-prod-v1` или числовые
чанки `arena-auth-prod-v1.0`, `.1`, ...) и печатает
`OK arena: native (session cookies configured)`. Валидность сессии checker не
проверяет (в detail — `validity not checked`); у Arena нет JWT, поэтому
`expires_at` остаётся `None` и stale cookies не отображаются как `expired`.

## Ограничения

- **ToS и аккаунт.** Автоматизированный доступ запрещён условиями Arena;
  возможна блокировка аккаунта. Остаточный риск — высокий, подробнее:
  [оценка риска](../research/arena-research.md#оценка-риска-для-аккаунтов).
- **Headless и Cloudflare.** В `.env.example` `FP_ARENA_HEADLESS=false`; если
  переменная не задана, настройки используют `true`. В headless-режиме
  Cloudflare может отдавать `Just a moment...`, а `grecaptcha` —
  `undefined`. Для ручного прохождения проверки запускайте шлюз с
  `FP_ARENA_HEADLESS=false`; автоматического обхода captcha нет.
  `freeproxy-doctor` предупреждает, если Arena включена при headless.
- **Нет нативных tools.** `supports_tools: false`; запросы с непустым `tools` в
  Arena не маршрутизируются (gateway исключает её из target'ов, как и при
  выключенном провайдере). Если вызвать `arena/...` напрямую с непустым
  `tools`, шлюз вернёт `503 provider_unavailable`, а не отправит описание
  инструментов в Arena. Демо-провайдер Pollinations, наоборот, tools получает
  и сам вычищает их.
- **Нет `max_tokens`/`reasoning_effort`.** Эти параметры не передаются в Arena.
- **История.** Провайдер собирает один prompt из сообщений и создаёт новый
  диалог на каждый запрос; история не переиспользуется между запросами.
- **Idle timeout.** Если события SSE не приходят 90 секунд, стрим обрывается с
  `503 upstream_unavailable` (это отдельный лимит, не `timeout_seconds`).
  Пустой или HTML-ответ `200` превращается в SSE-событие `error`.
- **Health.** `/health` и `/readyz` проверяют только наличие cookies
  `arena-auth-prod-v1.*`; валидность сессии не проверяется, поэтому
  просроченные cookies обнаруживаются только на запросе (`401`/`403`).
- **Лимиты.** Создание новых диалогов в Arena лимитируется агрессивно;
  `Retry-After` может достигать десятков минут. В конфиге стоит
  `max_rpm: 2`, `max_concurrency: 1`.
- **Хрупкость.** Внутренний API, cookies и Cloudflare могут меняться без
  предупреждения.
- **Модели.** Публичные имена и UUID берутся из каталога. Если каталог
  недоступен, `/v1/models` отдаёт статический список, но запрос с публичным
  именем модели получает `503 upstream_unavailable`; UUID можно передать
  напрямую. Если публичного имени нет в доступном каталоге — `404
  model_not_found`, и alias до первого байта фолбэкается на следующий target.

## Ошибки

- `401`/`403` — сессия Arena истекла или сработала Cloudflare/reCAPTCHA.
  Повторите `uv run freeproxy-auth login arena`, при работе шлюза используйте
  `FP_ARENA_HEADLESS=false` и пройдите проверку вручную.
- `429` — лимит Arena; подождите `Retry-After`.
- `404 model_not_found` — публичной модели нет в каталоге; alias до первого
  байта уходит на следующий target (Qwen/DeepSeek).
- `503 provider_not_configured` — в `secrets/tokens.json` нет cookies Arena.
  Ошибка non-parkable: запрос не ждёт 90 секунд и не создаёт HITL-сессию, а
  сразу уходит в fallback к следующему target alias или возвращает `503`;
  выполните `uv run freeproxy-auth login arena`.
- `503 upstream_unavailable` — каталог недоступен для публичного имени или
  стрим молчал 90 секунд.
- Пустой/HTML-ответ `200` — SSE-событие `error`; «Arena stream failed» —
  вероятно, изменился формат потока. Проверьте
  `docs/research/arena-research.md` и исходники мостов.

## Отключение и очистка

```bash
# В config/providers.local.json: "enabled": false (или удалите локальный файл)
uv run freeproxy-auth clear --provider arena --yes
```

Команда удалит cookies Arena из `secrets/tokens.json`, профиль
`secrets/browser/arena` и каталог экспорта.
