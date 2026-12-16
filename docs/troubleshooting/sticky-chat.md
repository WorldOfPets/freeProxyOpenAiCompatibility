# Sticky chat: ошибки и изоляция

Что делать с ошибками opt-in sticky chat и где проходят границы изоляции.
Основная документация: [providers/sticky-chat.md](../providers/sticky-chat.md).

## `429 chat_busy`

Включён `chat_reuse` у native-провайдера, и тот же диалог уже обслуживается
другим запросом. Lease удерживается на весь target, включая retry и streaming.

Busy не считается ошибкой upstream и не влияет на health/breaker/метрики. Если в
алиасе есть следующий target, шлюз пробует его и `429` не возвращает; `429`
приходит только когда занят последний target.

Что сделать:

- дождитесь `Retry-After` (не более 30 секунд);
- не запускайте два запроса одного conversation key параллельно;
- если это происходит постоянно, проверьте, что агент передаёт стабильный
  `X-FreeProxy-Session`/`X-Agent-Session` и не дублирует запросы.

## Sticky-чат не продолжается

Это не ошибка: шлюз намеренно начинает новый upstream-чат с полным prompt.
Проверьте по порядку:

- клиент не вернул assistant-ответ предыдущего хода или изменил его
  `content`/`tool_calls` — `reply_hash` не совпал;
- первое user-сообщение короче 8 символов и нет явного
  `X-FreeProxy-Session`/`X-Agent-Session` — запрос stateless;
- клиент anonymous (`FP_ALLOW_ANONYMOUS=true`, без API key) — sticky chat для
  него отключён, чтобы не смешивать контекст за NAT/proxy;
- прошлый ход завершился ошибкой, обрывом, отменой или `stream_incomplete` —
  запись помечена dirty; следующий ход одноразово идёт с полным prompt;
- сменились модель, `tools`, system/developer-prompt или `auth_epoch` (новый
  `freeproxy-auth login`; `freeproxy-verify` epoch не меняет);
- запись вытеснена по `FP_CHAT_SESSION_MAX_ENTRIES`, файл хранилища больше
  8 MiB (при чтении на старте) или повреждён — реестр стартует пустым, история
  клиента не теряется;
- для Qwen/GLM не пройден probe (`reuse_ok=true` и `context_ok=true`), либо
  GLM остаётся fail-closed: `captcha_verify_param` не выдаётся, captcha не
  решается. Реальный probe перед включением обязателен. Полные условия и
  команды — в [providers/sticky-chat.md](../providers/sticky-chat.md).

## Sticky chat и shared API key

Sticky chat — не граница изоляции:

- один API key — один trust domain, все агенты с ним делят namespace диалогов;
- для multi-agent/shared-key передавайте уникальный `X-Agent-Session` на агента
  и диалог; fallback по первому сообщению — удобство, не изоляция;
- `chat_sessions.json` — общий LRU на процесс, множество уникальных сессий
  одного клиента может вытеснить записи других; старые upstream-чаты при
  eviction/replace/reset не удаляются;
- для изоляции используйте отдельный API key на агента или loopback/single-user.

`freeproxy-auth clear` удаляет credentials, но не store; файл в `secrets/`
(`0600`) удаляется вручную при остановленном шлюзе.

## Несколько workers

Sticky-chat store и его salt — process-local. Запускайте **один** worker шлюза:

- не используйте `uvicorn --workers > 1`;
- не запускайте несколько процессов/контейнеров на одном
  `FP_CHAT_SESSIONS_FILE`
  или preload-схемы с несколькими worker-процессами.

Они перезаписывают записи и salt друг друга, поэтому sticky-чаты будут теряться
или вести в чужие upstream-сессии; такая конфигурация не поддерживается. При
старте с включённым `chat_reuse` шлюз пишет соответствующее предупреждение в лог.

Запись store коалесцируется в фоновой задаче: `commit`/`mark_dirty`/`reset` не
ждут диск. На shutdown шлюз делает `flush`; если фоновую запись не удалось
выполнить, ошибка остаётся в логе, а состояние — dirty до следующего flush или
остановки. Проверяйте лог предупреждений, если после рестарта пропали записи.

## `502 stream_incomplete`

Clean EOF без терминального кадра в non-streaming запросе не считается успешным
ответом: native-провайдер возвращает `502 stream_incomplete`, ход не коммитится,
запись помечается `dirty`. Следующий запрос идёт с полным prompt.
