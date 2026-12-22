# Sticky chat

Переиспользование одного upstream-чата на диалог (native `deepseek`/`qwen`/`glm`). Хаб: [providers.md](../providers.md).

`"chat_reuse": true` (в поставляемых `config/providers*.json` включено у native `deepseek`; у `qwen`/`glm` и в опции по умолчанию — `false`): чат за `(provider, conversation_key)`, переиспользование после успешного хода. Без флага/ключа/assistant echo полная история.

## Ключ диалога
- `X-FreeProxy-Session`/`x-agent-session` (приоритет): ASCII `[A-Za-z0-9._:-]`, ≤128 символов, хэш с identity.
- `X-FreeProxy-Stateless: 1|true` (case-insensitive): принудительно stateless на запрос — без ключа, lease, `X-FreeProxy-Chat-Key` и reuse; клиентский заголовок, upstream не пересылается.
- В `extra_headers` запрещены (отказ валидации на старте): `x-agent-session`, `x-freeproxy-chat-key`, `x-freeproxy-session`, `x-freeproxy-stateless`, `x-freeproxy-request-id`, `x-freeproxy-chat-reused`.
- Без заголовка: SHA-256(identity, первое user-сообщение) **без** модели/алиаса; смена алиаса сохраняет чат только при той же upstream-модели, смена модели даёт новый.
- Первое user-сообщение <8 символов после `strip()`: ключ пуст, stateless, без lease/`X-FreeProxy-Chat-Key`.
- Anonymous (`FP_ALLOW_ANONYMOUS=true`, identity по IP) Sticky chat используют только с явным `X-FreeProxy-Session`/`X-Agent-Session`; fallback по первому сообщению для anonymous выключен.
- Агентам стабильный `X-Agent-Session`; плагин OpenCode от `freeproxy-opencode` сам ставит его primary-запросу и `X-FreeProxy-Stateless: 1` auxiliary.

## Assistant echo
Нужен assistant-ответ прошлого хода (`content`/`tool_calls`); commit пишет salted `reply_hash`, plan сверяет
сообщение сразу после покрытой истории. Нет echo/несовпадение: новый чат с полным prompt. Целостность, не
секретность (salt в том же store). Вне hash: `reasoning_content`, `refusal` и др.; `None` == `""`;
`arguments` `tool_calls` канонизируются; legacy без `reply_hash` не переиспользуются.

## Провайдеры
- **DeepSeek:** `chat_session_id` + `parent_message_id` + delta-prompt; после probe `reuse_ok=true`, `context_ok=true` (реальный аккаунт в CI не проверяется).
- **Qwen:** `chat_id` + `parent_id` из `response.created.response_id` + delta-prompt; `t2t` может принять чат
  без истории, поэтому только после probe `reuse_ok=true`, `context_ok=true`; подтверждение `strategy=delta`
  (`full` значит delta-путь не проверен).
- **GLM:** `chat_id` + `id`/`current_user_message_id`/`current_user_message_parent_id` (предыдущий `id`, не
  `parser.message_id`); fail-closed: `captcha_verify_param` не выдаётся, probe даёт `captcha_failed`;
  sticky-путь только у embedder'а с явным `captcha_param`.

## Жизненный цикл
- `plan` выбирает delta при совпадении провайдера, `auth_epoch`, модели, fingerprint `tools`, покрытой истории, assistant echo; иначе полный prompt и новый чат.
- `commit` после успешного терминального кадра сохраняет `chat_id`, id продолжения, историю, `reply_hash`; streaming коммитится **до** `[DONE]`.
- `dirty` (best effort; запись/upstream-чат живы; дальше полный prompt): ошибка, обрыв, отмена,
  `stream_incomplete` (clean EOF без терминального кадра; non-streaming `502 stream_incomplete`), сбой
  открытия чата, ошибка `commit` (например, пустой `chat_id`), нет id продолжения.
- Пустой assistant-ответ (нет `content`/`tool_calls`): без `reply_hash`, `dirty`; ответ только с `tool_calls`
  переиспользуем.
- Новый чат также: смена модели, `tools`, system/developer-prompt, расхождение истории, `dirty`, legacy без
  `reply_hash`. `auth_epoch` меняет только `freeproxy-auth login` (не `freeproxy-verify`).

## Хранилище и lease
`secrets/chat_sessions.json` (или `FP_CHAT_SESSIONS_FILE`, `~` раскрывается): атомарная запись `0600`, advisory cross-process lock как у token store.

- Путь ≠ token store (`FP_AUTH_STORE_PATH`), `.env`, `FP_PROVIDERS_FILE`, `config/providers.json`, `config/providers.local.json`
  (отказ на старте); без учёта регистра (inode/casefold).
- Хранятся upstream chat/message id, метаданные, salted-хэши истории/ответа (не prompt'ы/ответы). Salt в том же файле: хэши **не** граница секретности; fallback-ключ = хэш первого сообщения; файл чувствителен (`0600`, `secrets/`).
- Файл >8 MiB игнорируется (старт пустым); лимит `FP_CHAT_SESSION_MAX_ENTRIES`, старые вытесняются, активные lease живы. Без `chat_reuse` файла нет; первая запись после commit.
- Коалесцирование: `commit`/`mark_dirty`/`reset_provider` обновляют память, планируют одну фоновую запись; ошибка логируется, state dirty. Shutdown `flush` ждёт задачу, dirty дописывает синхронно.
- Store/salt **process-local**: один worker; `uvicorn --workers > 1`, несколько процессов/контейнеров на одном
  `FP_CHAT_SESSIONS_FILE`, preload с несколькими worker'ами не поддерживаются (перезапись записей/salt;
  sticky-чаты теряются или ведут в чужие upstream-сессии; старт с `chat_reuse` пишет предупреждение в лог).
  Пропали записи — см. лог.
- Eviction/replace/reset upstream-чаты не удаляют. `POST /admin/providers/{id}/reset` и сброс в UI удаляют
  локальные записи провайдера (`chat_sessions_removed`).
- Lease до слотов/global semaphore на весь target (retry/streaming, HITL в `hybrid`); ожидание занятого
  диалога global semaphore не расходует. Занят + следующий target в алиасе: уход; занят последний:
  `429 chat_busy`, `Retry-After` по остатку (≤30 с). Busy не ошибка upstream; health/breaker/метрики не
  затрагивает.

## Изоляция и общий store
Не граница изоляции тенантов: один API key = один trust domain (identity в ключе), агенты на ключе делят
namespace. Shared-key/multi-agent: уникальный `X-Agent-Session` на агента и диалог; fallback по первому
сообщению не изоляция. `chat_sessions.json` общий LRU на процесс (уникальные сессии вытесняют чужие); для
изоляции отдельный API key на агента или loopback/single-user. `freeproxy-auth clear` `chat_sessions.json` не
удаляет: остановите шлюз, удалите файл вручную.

## Чат в UI (бывший Playground)
`POST /ui/api/test-chat` шлёт полную историю в `/v1/chat/completions`; раздел «Чат» (маршрут `/ui/playground`) поддерживает Sticky chat:

- тело `{"model": "...", "messages": [...], "conversation_id": "ui-...", "max_tokens": 256}`; `prompt` для совместимости; ровно одно из `prompt`/`messages` (иначе `422`);
- `messages`: 1–100, роли `system|user|assistant`, `content` ≤32 000 (суммарно ≤256 000), последняя `user`; пустой `content` только у `assistant`;
- `conversation_id`: 1–128 символов `[A-Za-z0-9._:-]`, иначе `422` (без исправления); уходит как `X-FreeProxy-Session`, в upstream не попадает; без него fallback по первому сообщению (<8 символов stateless);
- браузер без клиентского API key; prompt'ы не логируются.

Native streaming добавляет `X-FreeProxy-Chat-Reused: true|false` только при `X-FreeProxy-Chat-Key`: `true` delta, `false` полный prompt. Без ключа заголовка нет; клиенту только это значение native-target.

SSE `meta` UI: `chat_reused: true|false|null` (`true` delta, `false` полный prompt, `null` нет/неприменимо); UI его не
рендерит, а показывает статическую подсказку по `chat_reuse` из `/ui/api/models` до отправки.

## Probe
```bash
uv run python scripts/probe_chat_reuse.py --provider all
uv run python scripts/probe_chat_reuse.py --provider deepseek --confirm --cleanup
```

Без `--confirm` ничего не отправляется. С `--confirm`: трата квоты, два хода («ALPHA» → «какое слово?»),
JSON только `provider`, `reuse_ok`, `context_ok`, `strategy`, `fields_required`, `error_code`, `notes` (без
промптов/токенов/cookies/chat ID/ответов; `notes` — факты вроде `create_calls=2`). `reuse_ok` по апстриму:
DeepSeek один `POST /api/v0/chat_session/create`, тот же `chat_session_id`; Qwen тот же непустой `chat_id`
(пустой `false`, ошибка до второго хода `null`). `context_ok`: модель вспомнила `ALPHA`. `strategy`: `delta`
(контекст на delta-prompt), `full` (Qwen повторил историю в том же чате), `none` (контекст не сохранился).
GLM всегда `captcha_failed`: solver/`captcha_verify_param` не поддерживаются. `--cleanup` удаляет тестовые
чаты best-effort без маскировки результата; captcha/WAF/auth не обходятся (`verification_required`/
`captcha_failed`). Qwen: перед probe остановите шлюз (Chrome-профиль занят).

## 429 chat_busy
Диалог занят другим запросом (lease на весь target, retry/streaming); busy не ошибка upstream,
health/breaker/метрики не затрагивает. Следующий target в алиасе пробуется, `429` только на последнем. Ждите
`Retry-After` (≤30 с), не дублируйте запрос, проверьте `X-FreeProxy-Session`/`X-Agent-Session`. См.
[Хранилище и lease](#хранилище-и-lease).

## Sticky-чат не продолжается
Не ошибка: шлюз намеренно начинает новый upstream-чат с полным prompt. Причины: <8 символов без
session-заголовка, `X-FreeProxy-Stateless`, нет/несовпадение `reply_hash`, anonymous без явного
session-заголовка, `dirty`/`stream_incomplete`, смена
модели/`tools`/prompt/`auth_epoch` (`freeproxy-auth login`), вытеснение, файл >8 MiB/повреждён (реестр пуст,
история цела), непройденный probe/GLM fail-closed. См. [Ключ диалога](#ключ-диалога),
[Assistant echo](#assistant-echo), [Жизненный цикл](#жизненный-цикл).

## 502 stream_incomplete
Clean EOF без терминального кадра в non-streaming запросе → `502 stream_incomplete`: ход не коммитится, запись `dirty`, следующий запрос с полным prompt.
