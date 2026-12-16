# Sticky chat: ошибки и изоляция

## `429 chat_busy`

`chat_reuse` включён, и диалог уже занят другим запросом (lease на весь target,
включая retry и streaming). Busy не ошибка upstream и не влияет на
health/breaker/метрики; при следующем target в алиасе шлюз пробует его, `429` —
только на последнем. Дождитесь `Retry-After` (≤ 30 с), не дублируйте запросы
одного conversation key, проверьте стабильный `X-FreeProxy-Session`/`X-Agent-Session`.

## Sticky-чат не продолжается

Это не ошибка: шлюз намеренно начинает новый upstream-чат с полным prompt.
Документация — [providers/sticky-chat.md](../providers/sticky-chat.md).

- клиент не вернул assistant-ответ/изменил `content`/`tool_calls` (`reply_hash`)
  или первое user-сообщение < 8 символов без `X-FreeProxy-Session`/`X-Agent-Session`
  (stateless);
- anonymous-клиент (`FP_ALLOW_ANONYMOUS=true`, без API key) — sticky chat
  отключён (защита NAT/proxy);
- прошлый ход завершился ошибкой, обрывом, отменой или `stream_incomplete` —
  запись `dirty`; следующий ход одноразово идёт с полным prompt;
- сменились модель, `tools`, system/developer-prompt или `auth_epoch` (новый
  `freeproxy-auth login`; `freeproxy-verify` epoch не меняет);
- запись вытеснена по `FP_CHAT_SESSION_MAX_ENTRIES`, файл больше 8 MiB или
  повреждён — реестр стартует пустым, история клиента не теряется;
- Qwen/GLM: не пройден probe (`reuse_ok=true`, `context_ok=true`) или GLM
  fail-closed (`captcha_verify_param` не выдаётся).

## Sticky chat и shared API key

Sticky chat — не граница изоляции: один API key — один trust domain (агенты
делят namespace диалогов). Для multi-agent/shared-key передавайте уникальный
`X-Agent-Session` на агента и диалог; fallback по первому сообщению — не
изоляция. `chat_sessions.json` — общий LRU на процесс: сессии одного клиента
вытесняют чужие; старые upstream-чаты при eviction/replace/reset не удаляются;
изоляция — отдельный API key или loopback. `freeproxy-auth clear` удаляет
credentials, но не store; файл в `secrets/` (`0600`) удаляется вручную при
остановленном шлюзе.

## Несколько workers

Store и salt — process-local: запускайте **один** worker шлюза. Не используйте
`uvicorn --workers > 1`, несколько процессов/контейнеров на одном
`FP_CHAT_SESSIONS_FILE` или preload-схемы с несколькими worker'ами: они
перезаписывают записи и salt, sticky-чаты теряются или ведут в чужие upstream-
сессии. При старте с `chat_reuse` шлюз пишет предупреждение в лог. Запись
коалесцируется в фоновой задаче (`commit`/`mark_dirty`/`reset` не ждут диск); на
shutdown шлюз делает `flush`, при ошибке она остаётся в логе, а состояние —
`dirty` до следующего flush/остановки. Пропали записи — смотрите лог.

## `502 stream_incomplete`

Clean EOF без терминального кадра в non-streaming запросе → `502 stream_incomplete`:
ход не коммитится, запись `dirty`, следующий запрос идёт с полным prompt.
