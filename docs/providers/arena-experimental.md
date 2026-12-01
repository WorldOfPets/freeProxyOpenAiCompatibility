# Arena.ai — экспериментальный провайдер

> **Статус:** экспериментальный, только для этого форка.
> В upstream-проекте решение по issue #14 остаётся `not planned`.
>
> **Важно:** Arena.ai запрещает автоматизированный доступ в своих Terms of
> Use. Этот провайдер использует реальную браузерную сессию и внутренний
> evaluation API, поэтому может нарушать ToS и привести к блокировке аккаунта.
> Используйте только на свой риск и не включайте в публичный сервис.

## Что это

`native/arena.py` повторяет подход нативного Qwen:

- Playwright держит постоянный браузерный профиль `secrets/browser/arena`;
- запросы выполняются через `page.evaluate(fetch(...))` внутри `arena.ai`;
- cookies сессии `arena-auth-prod-v1.0`/`.1` сохраняются в
  `secrets/tokens.json`;
- ответ читается из `POST /nextjs-api/stream/create-evaluation` и
  разбирается как поток Vercel AI SDK (`a0:`, `ag:`, `ad:`);
- список моделей берётся из `GET /nextjs-api/model-catalog`.

Провайдер **выключен по умолчанию** в `config/providers.json`
(`"enabled": false`).

## Настройка

1. Установите Chrome или Chromium:

   ```bash
   uv run playwright install chromium
   ```

2. Войдите в Arena в обычном окне:

   ```bash
   FP_ARENA_HEADLESS=false uv run freeproxy-auth login arena
   ```

   Войдите в аккаунт, вручную пройдите Cloudflare/reCAPTCHA, отправьте тестовое
   сообщение и нажмите Enter в терминале. CLI сохранит cookies
   `arena-auth-prod-v1.*`.

3. Включите провайдер в `config/providers.json`:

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
       "model": "arena/gemini-4-argon-high",
       "messages": [{"role": "user", "content": "Привет!"}],
       "stream": true
     }'
   ```

Если Cloudflare снова просит проверку, запустите шлюз с
`FP_ARENA_HEADLESS=false` и пройдите её в открывшемся окне.

## Ограничения

- **ToS и аккаунт.** Автоматизированный доступ запрещён условиями Arena;
  возможна блокировка аккаунта.
- **Нет нативных tools.** `tools` и `tool_choice` не поддерживаются; модель
  получает только текстовое описание инструментов и не обязана отвечать
  JSON-вызовом.
- **Нет `max_tokens`/`reasoning_effort`.** Эти параметры не передаются в Arena.
- **История.** Провайдер собирает один prompt из сообщений и создаёт новый
  диалог на каждый запрос; история не переиспользуется между запросами.
- **Лимиты.** Создание новых диалогов в Arena лимитируется агрессивно;
  `Retry-After` может достигать десятков минут. В конфиге стоит
  `max_rpm: 2`, `max_concurrency: 1`.
- **Хрупкость.** Внутренний API, cookies и Cloudflare могут меняться без
  предупреждения.
- **Модели.** Публичные имена и UUID берутся из каталога; если каталог
  недоступен, используется статический список из `native/arena.py`.

## Ошибки

- `401`/`403` — сессия Arena истекла или сработала Cloudflare/reCAPTCHA.
  Повторите `FP_ARENA_HEADLESS=false uv run freeproxy-auth login arena`.
- `429` — лимит Arena; подождите `Retry-After`.
- `503 provider_not_configured` — в `secrets/tokens.json` нет cookies Arena.
- Пустой ответ или «Arena stream failed» — вероятно, изменился формат потока;
  проверьте `docs/providers/arena-research.md` и исходники мостов.

## Отключение и очистка

```bash
# В config/providers.json: "enabled": false
uv run freeproxy-auth clear --provider arena --yes
```

Команда удалит cookies Arena из `secrets/tokens.json`, профиль
`secrets/browser/arena` и каталог экспорта.
