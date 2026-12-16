# Sticky chat

Opt-in переиспользование одного upstream-чата на диалог для native `deepseek`/`qwen`/`glm`. Хаб: [providers.md](../providers.md).

Флаг `"chat_reuse": true` (по умолчанию `false`) закрепляет чат за `(provider, conversation_key)` и переиспользует только после успешного хода. Без флага, ключа или assistant echo запрос уходит с полной историей.

## Ключ диалога
- Приоритет — `X-FreeProxy-Session` или `x-agent-session`: значение чистится до ASCII `[A-Za-z0-9._:-]`, обрезается до 128 символов и хэшируется с identity клиента.
- Заголовки `x-agent-session`, `x-freeproxy-chat-key`, `x-freeproxy-session`, `x-freeproxy-request-id`, `x-freeproxy-chat-reused` зарезервированы: в `extra_headers` запрещены (валидация отклоняет провайдера на старте).
- Без заголовка ключ — SHA-256 от identity и первого user-сообщения **без** модели/алиаса. Смена алиаса сохраняет чат только при той же upstream-модели; смена модели — новый чат.
- Первое user-сообщение короче 8 символов после `strip()` → ключ пуст: stateless, lease не берётся, `X-FreeProxy-Chat-Key` не отправляется.
- Anonymous-клиенты (`FP_ALLOW_ANONYMOUS=true`, identity по IP) Sticky chat не используют.
- Агентам рекомендуется стабильный `X-Agent-Session`.

## Assistant echo
Клиент обязан вернуть assistant-ответ прошлого хода (`content` и/или `tool_calls`). Commit сохраняет salted
`reply_hash`; plan требует совпадения сообщения сразу после покрытой истории. Без echo или при несовпадении — новый чат
с полным prompt. Это проверка целостности, не граница секретности (salt в том же store). `reasoning_content`, `refusal`
и др. в hash не входят; `None` == `""`; `arguments` `tool_calls` канонизируются; legacy-записи без `reply_hash` не
переиспользуются.

## Провайдеры
- **DeepSeek:** `chat_session_id` + `parent_message_id` + delta-prompt; перед включением probe с `reuse_ok=true` и `context_ok=true` (реальный аккаунт в CI не проверяется).
- **Qwen:** `chat_id` + `parent_id` из `response.created.response_id` + delta-prompt; upstream `t2t` может принять chat, не подмешивая историю, поэтому включать только после probe с `reuse_ok=true` и `context_ok=true`; подтверждение — `strategy=delta` (`strategy=full` значит delta-путь не проверен).
- **GLM:** `chat_id` и `id`/`current_user_message_id`/`current_user_message_parent_id` (предыдущий `id`, не `parser.message_id`). В шлюзе fail-closed: `captcha_verify_param` не выдаётся, probe возвращает `captcha_failed`; sticky-путь только у embedder'а с явным `captcha_param`.

## Жизненный цикл
- `plan` выбирает delta только при совпадении провайдера, `auth_epoch`, модели, fingerprint `tools`, покрытой истории и assistant echo; иначе полный prompt и новый чат.
- `commit` после успешного терминального кадра сохраняет `chat_id`, id продолжения, историю и `reply_hash`; streaming коммитится **до** `[DONE]`.
- Ошибка, обрыв, отмена, `stream_incomplete`
  (clean EOF без терминального кадра; non-streaming отвечает `502 stream_incomplete`), неудачное открытие
  переиспользуемого чата, ошибка `commit` (например, пустой `chat_id`) или отсутствие id продолжения помечают запись
  `dirty` (best effort), не удаляя её и upstream-чат. Следующий ход — полный prompt.
- Пустой assistant-ответ (нет `content`/`tool_calls`) сохраняется без `reply_hash` и с `dirty`; ответ только с `tool_calls` переиспользуем.
- Новый чат также при смене модели, `tools`, system/developer-prompt, расхождении истории, `dirty` и legacy без `reply_hash`. `auth_epoch` меняет только `freeproxy-auth login`, не `freeproxy-verify`.

## Хранилище и lease
Записи — в `secrets/chat_sessions.json` (или `FP_CHAT_SESSIONS_FILE`, `~` раскрывается), атомарная запись `0600`, advisory cross-process lock как у token store.

- Эффективный путь не может совпадать с token store, `.env`, реестром провайдеров или `FP_GLM_TOKENS_DB` (иначе отказ на старте); сравнение регистронезависимое (inode / casefold).
- Хранятся upstream chat/message id, метаданные и salted-хэши истории/ответа; prompt'ы и ответы не сохраняются. Salt в том же файле — хэши **не** граница секретности; fallback-ключ — хэш первого сообщения, файл считайте чувствительным (`0600`, `secrets/`).
- Файл > 8 MiB игнорируется (старт пустым); лимит записей — `FP_CHAT_SESSION_MAX_ENTRIES`, старые вытесняются, активные lease не трогаются. Без `chat_reuse` файл не создаётся; первая запись — после commit.
- Запись коалесцируется: `commit`/`mark_dirty`/`reset_provider` обновляют память и планируют одну фоновую запись; ошибка логируется, state остаётся dirty. На shutdown `flush` дожидается задачи и дописывает dirty синхронно.
- Store и salt **process-local**: ровно один worker шлюза; `uvicorn --workers > 1`, несколько процессов/контейнеров на
  одном `FP_CHAT_SESSIONS_FILE` и preload-схемы с несколькими worker'ами не поддерживаются
  (перезаписывают записи и salt, sticky-чаты теряются или ведут в чужие upstream-сессии; при старте с `chat_reuse` — предупреждение в лог).
  Пропали записи — смотрите лог.
- Eviction/replace/reset не удаляют старые upstream-чаты. `POST /admin/providers/{id}/reset` и сброс в UI удаляют локальные записи провайдера (`chat_sessions_removed`).
- Lease берётся до слотов и global semaphore на весь target, включая retry/streaming и HITL в `hybrid`; ожидание
  занятого диалога не расходует global semaphore. Занят + следующий target в алиасе → уход на него; занят последний →
  `429 chat_busy` с `Retry-After` по остатку ожидания (≤30 с). Busy не ошибка upstream и не влияет на
  health/breaker/метрики.

## Изоляция и общий store
Sticky chat — не граница изоляции тенантов: один API key — один trust domain (identity в ключе), все агенты с одним
ключом делят namespace. Для shared-key/multi-agent передавайте уникальный `X-Agent-Session` на агента и диалог; fallback
по первому сообщению — удобство, не изоляция. `chat_sessions.json` — общий LRU на процесс
(уникальные сессии могут вытеснить чужие записи); для изоляции — отдельный API key на агента или loopback/single-user.
`freeproxy-auth clear` не удаляет `chat_sessions.json`: для полного сброса остановите шлюз и удалите файл вручную.

## UI Playground
`POST /ui/api/test-chat` отправляет полную историю в `/v1/chat/completions`:

- тело `{"model": "...", "messages": [...], "conversation_id": "ui-...", "max_tokens": 256}`; `prompt` оставлен для совместимости, но принимается ровно одно из `prompt`/`messages` (иначе `422`);
- `messages`: 1–100, роли `system|user|assistant`, `content` до 32 000 символов (и до 256 000 суммарно), последняя реплика — `user`; пустой `content` только у `assistant`;
- `conversation_id`: 1–128 символов `[A-Za-z0-9._:-]`, иначе `422` без исправления; уходит как `X-FreeProxy-Session` и не попадает в upstream; без него — fallback по первому сообщению (<8 символов — stateless);
- браузер не получает клиентский API key; prompt'ы не логируются.

Native на streaming добавляет `X-FreeProxy-Chat-Reused: true|false`, только если шлюз передал `X-FreeProxy-Chat-Key`: `true` — delta в существующем чате, `false` — отправлен полный prompt. Без ключа заголовка нет; клиенту попадает только это значение от native-target.

SSE `meta` в UI содержит `chat_reused: true|false|null` (`true` — delta, `false` — полный prompt, `null` — неприменимо/нет заголовка). Индикатор `reuse` показывает именно это и относится к уже полученному ответу.

## Probe
```bash
uv run python scripts/probe_chat_reuse.py --provider all
uv run python scripts/probe_chat_reuse.py --provider deepseek --confirm --cleanup
```

Без `--confirm` скрипт ничего не отправляет. С `--confirm` тратит квоту, делает два хода («ALPHA» → «какое слово?») и
печатает JSON только с `provider`, `reuse_ok`, `context_ok`, `strategy`, `fields_required`, `error_code`, `notes`
(без промптов, токенов, cookies, chat ID и ответов; `notes` — факты вроде `create_calls=2`). `reuse_ok` проверяется по
фактическому апстриму: у DeepSeek одно `POST /api/v0/chat_session/create` и одинаковый `chat_session_id`, у Qwen тот же
непустой `chat_id` (пустой — `false`, ошибка до второго хода — `null`). `context_ok` — модель вспомнила `ALPHA`.
`strategy`: `delta` (контекст на delta-prompt), `full` (Qwen повторил полную историю в том же чате), `none`
(контекст не сохранился). GLM всегда `captcha_failed`: настройки с solver или выдачей `captcha_verify_param` нет.
`--cleanup` удаляет тестовые чаты best-effort, не маскируя результат; captcha/WAF/auth не обходятся
(`verification_required`/`captcha_failed`). Для Qwen остановите шлюз перед probe (Chrome-профиль занят).

## 429 chat_busy
Диалог занят другим запросом (lease на весь target, включая retry и streaming); busy не ошибка upstream и не влияет на
health/breaker/метрики (подробности — [Хранилище и lease](#хранилище-и-lease)). При следующем target в алиасе шлюз
пробует его, `429` — только на последнем. Дождитесь `Retry-After` (≤ 30 с), не дублируйте запросы одного conversation
key, проверьте стабильный `X-FreeProxy-Session`/`X-Agent-Session`.

## Sticky-чат не продолжается
Это не ошибка: шлюз намеренно начинает новый upstream-чат с полным prompt. Причины: несовпадение `reply_hash`
(клиент не вернул assistant-ответ или изменил `content`/`tool_calls`), первое user-сообщение < 8 символов без
`X-FreeProxy-Session`/`X-Agent-Session` (stateless), anonymous-клиент, `dirty` после
ошибки/обрыва/отмены/`stream_incomplete`, смена модели/`tools`/system/developer-prompt/`auth_epoch`
(новый `freeproxy-auth login`; `freeproxy-verify` epoch не меняет), вытеснение по `FP_CHAT_SESSION_MAX_ENTRIES`, файл
больше 8 MiB или повреждён (реестр стартует пустым, история клиента не теряется), непройденный probe Qwen/GLM
(`reuse_ok=true`, `context_ok=true`) или GLM fail-closed (`captcha_verify_param` не выдаётся). Подробнее —
[Ключ диалога](#ключ-диалога), [Assistant echo](#assistant-echo), [Жизненный цикл](#жизненный-цикл).

## 502 stream_incomplete
Clean EOF без терминального кадра в non-streaming запросе → `502 stream_incomplete`: ход не коммитится, запись `dirty`, следующий запрос идёт с полным prompt.
