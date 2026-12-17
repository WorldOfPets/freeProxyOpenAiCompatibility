# Sticky chat

Настройка и ограничения opt-in переиспользования одного upstream-чата на
диалог. Хаб: [providers.md](../providers.md).

Sticky chat — opt-in: `"chat_reuse": true` у native-провайдера `deepseek`,
`qwen` или `glm`. По умолчанию `false`. Один upstream-чат закрепляется за парой
`(provider, conversation_key)` и переиспользуется только после успешного хода;
без флага, без ключа или без assistant echo переиспользования нет: запрос
уходит с полной историей в `messages`.

## Ключ диалога

Conversation key вычисляется перед запросом к провайдеру:

- явный `X-FreeProxy-Session` или `x-agent-session` приоритетен. Значение
  очищается до ASCII `[A-Za-z0-9._:-]`, обрезается до 128 символов и хэшируется
  вместе с identity клиента, поэтому одинаковый заголовок у двух клиентов не
  смешивает их диалоги. Заголовки `x-agent-session`, `x-freeproxy-chat-key`,
  `x-freeproxy-session`, `x-freeproxy-request-id` и
  `x-freeproxy-chat-reused` зарезервированы: задать их через `extra_headers`
  провайдера нельзя — шлюз выставляет их сам. Если они раньше были в
  `extra_headers`, удалите их: валидация конфига теперь отклоняет такого
  провайдера на старте;
- без заголовка ключ — SHA-256 от identity клиента и первого user-сообщения,
  **без** запрошенной модели/алиаса. Смена алиаса сохраняет чат, только если
  новый алиас ведёт к той же upstream-модели; смена модели (`model`, в том числе
  другой алиас с другой моделью) — новый чат с полным prompt;
- если первое user-сообщение короче 8 символов после `strip()`, ключ пуст:
  запрос остаётся stateless, lease не берётся, `X-FreeProxy-Chat-Key` не
  отправляется. Короткие «hi»/«ok» не являются стабильным якорем;
- anonymous-клиенты (`FP_ALLOW_ANONYMOUS=true`, без API key, identity по IP)
  sticky chat не используют: за NAT/proxy один IP может обслуживать разных
  людей, и общий upstream-чат смешал бы их контекст.

Для агентов рекомендуется передавать стабильный `X-Agent-Session` на весь
диалог: fallback по первому сообщению зависит от того, что клиент каждый раз
присылает ту же историю.

## Assistant echo

Клиент обязан вернуть в следующем запросе assistant-ответ предыдущего хода
(`role: "assistant"`, `content` и/или `tool_calls`). При commit шлюз сохраняет
salted `reply_hash`; при plan он требует, чтобы сообщение сразу после уже
покрытой истории совпадало с этим hash. Это проверка целостности диалога, а не
граница секретности: salt лежит в том же store, а hash не скрывает prompt или
ответ. Без echo (клиент прислал только новое user-сообщение) или при
несовпадении шлюз начинает новый чат и отправляет полный prompt. Это защищает
от смешивания диалогов, у которых совпал первый якорь.

`reasoning_content`, `refusal` и прочие волатильные поля в hash не входят;
`None` content эквивалентен `""`; аргументы `tool_calls` канонизируются, поэтому
порядок ключей JSON не важен. Записи старого формата без `reply_hash` не
переиспользуются.

## Провайдеры

- **DeepSeek.** Первый ход создаёт `chat_session_id`, продолжение отправляет
  `chat_session_id` + `parent_message_id` (id ответа upstream) и delta-prompt.
  Перед включением обязательно прогнать probe и получить `reuse_ok=true` и
  `context_ok=true`; реальный аккаунт в CI не проверяется.
- **Qwen.** Продолжение использует `chat_id` + `parent_id` из
  `response.created.response_id` и delta-prompt. Включать только после probe с
  `reuse_ok=true` и `context_ok=true`: upstream `t2t` может принять chat, не
  подмешивая историю в контекст модели. Production отправляет delta, поэтому
  подтверждением считается `strategy=delta`; `strategy=full` означает, что
  контекст держится только при полной истории, и delta-путь не проверен.
- **GLM.** Продолжение использует `chat_id` и браузерные поля `id`,
  `current_user_message_id`, `current_user_message_parent_id` (предыдущий `id`,
  не `parser.message_id`). В gateway GLM остаётся fail-closed:
  `captcha_verify_param` не выдаётся и captcha не обходится, поэтому штатный
  probe возвращает `captcha_failed`; sticky-путь доступен только embedder'у с
  явным `captcha_param`.

## Жизненный цикл

- `plan` перед запросом выбирает delta только при совпадении провайдера,
  `auth_epoch`, модели, fingerprint `tools`, покрытой истории и assistant echo.
  Иначе отправляется полный prompt и создаётся новый upstream-чат.
- После успешного терминального кадра native-провайдер делает `commit`:
  сохраняет `chat_id`, id продолжения, покрытую историю и `reply_hash`.
  Streaming-ход коммитится **до** `[DONE]`, чтобы закрытие ответа не отменило
  commit.
- Ошибка, обрыв, отмена, `stream_incomplete` (clean EOF без терминального
  кадра; для non-streaming native-провайдер отвечает `502 stream_incomplete`
  вместо OpenAI JSON), неудачное открытие переиспользуемого чата, ошибка
  `commit` (например, пустой `chat_id`) или отсутствие id продолжения помечают
  запись `dirty` (best effort). Следующий ход идёт с полным prompt; сама
  запись и upstream-чат при этом не удаляются.
- Пустой assistant-ответ (нет ни `content`, ни `tool_calls`, например
  reasoning-only или оборванный ход) сохраняется без `reply_hash` и с
  `dirty`: пустой echo не может продолжить диалог. Ответ только с
  `tool_calls` остаётся переиспользуемым.
- Новый чат также требуется после смены модели, `tools` или
  system/developer-prompt, при расхождении истории, непустом `dirty` и для
  legacy-записи без `reply_hash`. `auth_epoch` меняет только реальный
  `freeproxy-auth login`; ручной `freeproxy-verify` epoch не меняет.

## Хранилище и lease

Записи лежат в `secrets/chat_sessions.json` (или `FP_CHAT_SESSIONS_FILE`, где
`~` раскрывается в домашний каталог) и пишутся атомарно с правами `0600` через
тот же механизм advisory cross-process lock, что и token store. Проверяется эффективный путь хранилища —
явный `FP_CHAT_SESSIONS_FILE` или выведенный `chat_sessions.json` рядом с token
store: он не может совпадать с token store, `.env`, реестром провайдеров или
`FP_GLM_TOKENS_DB`, иначе шлюз отказывает на старте, чтобы не перезаписать
credentials. Сравнение регистронезависимое (для существующих файлов — по inode,
для отсутствующих — casefold), поэтому на case-sensitive FS пути, отличающиеся
только регистром, тоже отклоняются. В файле хранятся
upstream chat/message id, метаданные записи и salted-хэши истории и ответа;
prompt'ы и тексты ответов не сохраняются. Salt лежит в том же файле, поэтому
salted-хэши **не являются границей секретности**: они не скрывают prompt, а
только позволяют сверить историю. Fallback conversation key — тоже хэш первого
user-сообщения, поэтому файл хранилища считайте чувствительным и защищайте
правами `0600` (и каталогом `secrets/`). Файл больше 8 MiB при чтении
игнорируется (стартует пустым), число записей ограничено
`FP_CHAT_SESSION_MAX_ENTRIES`, самые старые вытесняются, активные lease не
трогаются. Без `chat_reuse` файл не создаётся; первая запись появляется только
после успешного commit.

Запись коалесцируется: `commit`, `mark_dirty` и `reset_provider` обновляют
память и планируют одну фоновую запись, не ожидая диск и чужой cross-process
lock. Несколько изменений подряд сворачиваются в один атомарный write. Ошибка
фоновой записи логируется и оставляет состояние dirty; provider-путь её не
видит. На shutdown `flush` дожидается фоновой задачи, при необходимости
дописывает dirty state синхронно, а ошибка записи попадает в лог завершения.

Store и его salt **process-local**: запускайте ровно один worker шлюза. Не
используйте `uvicorn --workers > 1`, несколько процессов/контейнеров на одном
`FP_CHAT_SESSIONS_FILE`: они перезаписывают записи и salt друг друга, и такая
конфигурация не поддерживается. При старте с включённым `chat_reuse` шлюз
пишет об этом предупреждение в лог.

Замена записи, eviction и reset **не удаляют** старые upstream-чаты — чистите
их вручную или средствами провайдера. `POST /admin/providers/{id}/reset` и
сброс провайдера в UI удаляют локальные записи этого провайдера (`reset`
содержит `chat_sessions`, ответ — `chat_sessions_removed`).

Шлюз берёт lease диалога до провайдерского слота и global semaphore и
держит его на весь target: включая retry и streaming (до disconnect); в
`hybrid`-режиме — также на время HITL-ожидания. Ожидание занятого диалога не
расходует global semaphore. Если диалог занят и в алиасе есть следующий
target, запрос уходит на него; если занят последний — клиент получает
`429 chat_busy` с `Retry-After`, посчитанным от остатка ожидания (не больше 30
секунд). Busy не считается ошибкой upstream и не влияет на
health/breaker/метрики провайдера.

## Изоляция и общий store

Sticky chat не является границей изоляции тенантов:

- один API key — один trust domain: conversation key включает identity клиента
  (хэш ключа), поэтому все агенты с одним ключом делят namespace диалогов;
- для shared-key/multi-agent развёртываний передавайте уникальный
  `X-Agent-Session` на агента и диалог. Fallback по первому сообщению — это
  удобство, не изоляция: он не различает агентов с одинаковым началом истории;
- `chat_sessions.json` — общий LRU на процесс: множество уникальных сессий
  одного клиента может вытеснить записи других. При eviction/replace/reset
  старые upstream-чаты не удаляются;
- для изоляции используйте отдельный API key на агента или loopback/
  single-user сценарий;
- `freeproxy-auth clear` удаляет credentials, но не `chat_sessions.json`. Для
  полного сброса остановите шлюз и удалите файл вручную (`secrets/`, `0600`,
  либо `FP_CHAT_SESSIONS_FILE`).

## Чат в UI (бывший Playground)

`POST /ui/api/test-chat` отправляет полную историю диалога в обычный
`/v1/chat/completions`, поэтому sticky chat работает и в разделе «Чат»
(маршрут `/ui/playground`):

- тело: `{"model": "...", "messages": [...], "conversation_id": "ui-...",
  "max_tokens": 256}`; `prompt` остаётся для обратной совместимости, но
  принимается ровно одно из `prompt`/`messages` (иначе `422`);
- `messages`: 1–100 сообщений, роли только `system|user|assistant`, `content`
  до 32 000 символов на сообщение и до 256 000 суммарно, последняя реплика —
  `user`. Пустой `content` допустим только у `assistant` (вызов инструмента
  без текста);
- `conversation_id` — 1–128 символов из `[A-Za-z0-9._:-]`, иначе `422` без
  «тихого» исправления. Значение уходит во внутренний запрос как
  `X-FreeProxy-Session`; шлюз хэширует его вместе с identity клиента, поэтому
  одинаковый id у двух клиентов не смешивает их диалоги, а в upstream заголовок
  не попадает. Без `conversation_id` работает обычный fallback по первому
  user-сообщению (короче 8 символов — stateless);
- браузер не получает клиентский API key: внутренний `POST` выполняет сервер,
  ключ остаётся на шлюзе. Prompt'ы и сообщения не логируются.

Native-провайдер на streaming-ответе добавляет `X-FreeProxy-Chat-Reused:
true|false`, но только если шлюз передал внутренний `X-FreeProxy-Chat-Key`:
`true` — ход продолжил существующий upstream-чат (delta), `false` — sticky
запрошен, но отправлен полный prompt (нет записи, assistant echo не совпал,
запись `dirty` и т.п.). Без ключа заголовка нет: sticky не запрашивался.
Шлюз пробрасывает только это значение и только от native-target; произвольные
native-заголовки и `X-FreeProxy-Chat-Key` клиенту не попадают.

SSE-событие `meta` в UI содержит `chat_reused: true|false|null`:

- `true` — upstream-чат переиспользован, модели отправлен только новый ход;
- `false` — sticky был запрошен, но ушёл полный prompt (новый чат);
- `null` — неизвестно или не применимо: провайдер не native, sticky выключен
  или не запрашивался/anonymous, заголовок отсутствует.

Индикатор `reuse` в разделе «Чат» показывает именно это значение. Флаг относится
к уже полученному ответу, а не к следующему ходу: после ошибки, отмены или
`stream_incomplete` следующий ход может снова вернуть `false`.

## Probe

```bash
uv run python scripts/probe_chat_reuse.py --provider all
uv run python scripts/probe_chat_reuse.py --provider deepseek --confirm --cleanup
```

Скрипт без `--confirm` ничего не отправляет. С `--confirm` он тратит реальную
квоту upstream, делает два хода («ALPHA» → «какое слово?») и печатает JSON
только с `provider`, `reuse_ok`, `context_ok`, `strategy`, `fields_required`,
`error_code`, `notes`; промпты, токены, cookies, chat ID и ответы не выводятся,
а `notes` содержит только факты (например, `create_calls=2`). `reuse_ok`
означает, что провайдер действительно продолжил тот же чат, и проверяется по
фактическому апстриму, а не по аргументам probe: у DeepSeek за оба хода должно
быть ровно одно `POST /api/v0/chat_session/create` и одинаковый
`chat_session_id` в телах completion; у Qwen второй ход должен вернуть тот
же непустой `chat_id`. Пустой `chat_id` даёт `reuse_ok=false`, ошибка до второго
хода — `null`. `context_ok` означает, что модель вспомнила `ALPHA` на втором
ходе, то есть история действительно попала в контекст.

`strategy` показывает, какой вариант продолжения проверялся: `delta` (у
DeepSeek — единственный; у Qwen — контекст сохранился на delta-prompt), `full`
(Qwen повторил полную историю в том же чате), `none` — контекст не сохранился.
GLM probe всегда возвращает `captcha_failed`: gateway не выдаёт
`captcha_verify_param`, поэтому первый completion падает fail-closed ещё до
upstream-запроса.
`--cleanup` удаляет тестовые чаты best-effort, не маскируя результат probe.
Captcha/WAF/auth не обходятся: при таком сигнале probe возвращает
`verification_required` или `captcha_failed`. Для Qwen остановите шлюз перед
probe: persistent Chrome-профиль может быть занят запущенным gateway. GLM не
решает captcha и в gateway отвечает `captcha_failed`; настройки, включающей
solver или выдачу `captcha_verify_param`, нет.
