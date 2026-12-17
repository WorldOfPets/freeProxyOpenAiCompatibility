# Qwen Chat

`src/freeproxy/native/qwen.py` держит один Playwright-page на процесс:

- страница `https://chat.qwen.ai/` загружается с cookies и `localStorage.token`
  из auth-store;
- `POST /api/v2/chats/new` и `POST /api/v2/chat/completions?chat_id=...`
  выполняются через `page.evaluate` — Qwen WAF (Baxia) не пропускает обычный
  HTTP и Node-streaming;
- `baxia_headers` из auth-store добавляются к запросу;
- SSE читается внутри страницы и передаётся в Python через exposed function,
  поэтому ответ стримится в реальном времени;
- запросы сериализуются; в конфиге `max_concurrency: 1`.

Токен Qwen короткоживущий. Провайдер читает актуальный `localStorage.token`
перед запросом; если сессия истекла — `401`, повторите
`uv run freeproxy-auth login qwen`.

Профиль `secrets/browser/qwen` общий с gateway: если gateway уже запущен и
использовал Qwen-браузер (или открыто другое окно с профилем), повторный
`login qwen` получит понятную ошибку о занятом профиле с PID. Остановите
gateway (`uv run freeproxy-down`), повторите вход и запустите
`uv run freeproxy-up`; для HITL используйте
`uv run freeproxy-verify --provider qwen`. Устаревший lock CLI очищает сам.
Подробнее: [auth.md](../auth.md#занятый-профиль-qwen).

Если Playwright/Chromium/Chrome не запускается (не установлен браузер или
сломан профиль), запрос получает `503 browser_unavailable` с подсказкой
`uv run playwright install chromium` (можно также установить Google Chrome или
задать `FP_AUTH_BROWSER_CHANNEL`/`FP_AUTH_CHROME_PATH`). Это не
verification-сигнал: HITL-сессия не создаётся, сырой текст ошибки браузера и
пути профиля в ответ не попадают. `provider_not_configured` (нет токена) тоже
non-parkable: без 90-секундного ожидания и HITL-сессии.

Для входа можно явно выбрать bundled Chromium через Playwright:
`uv run freeproxy-auth --browser playwright login qwen` или
`FP_AUTH_BROWSER_CHANNEL=playwright` (в env допускается алиас `bundled`; нужен
`uv run playwright install chromium`, системный Chrome пропускается). Учтите: automation-браузер Playwright может не
пройти Access Verification/капчу Qwen; обычный Chrome без automation-флагов
(режим по умолчанию) обычно надёжнее для ручной проверки. `--browser chromium`
лишь предпочитает системный Chromium и не форсирует Playwright.

Если Qwen показывает Access Verification внутри сервиса, запустите его с
`FP_QWEN_HEADLESS=false`, пройдите проверку в открывшемся окне и повторите
запрос; либо используйте профиль, авторизованный `freeproxy-auth`. WAF-challenge
(`_____tmd_____`, `punish`, Cloudflare-подобные ответы) теперь классифицируется
как `upstream_waf_blocked` и может создать HITL-сессию
(`reason=waf`, `action=browser_captcha`): `uv run freeproxy-verify --provider qwen`
освободит профиль Qwen и даст пройти проверку вручную.

## Модели

Пока браузерная страница Qwen не запущена, `/v1/models` отдаёт статический
список ниже. После первого чата (страница «прогрета») провайдер читает список
моделей аккаунта из `GET /api/v2/models` и кэширует его на
`FP_MODEL_DISCOVERY_TTL_SECONDS` секунд (по умолчанию 300).
Неудачное обновление сохраняет предыдущий список и повторяется примерно через
30 секунд; если дискавери не удался ни разу, используется статический список.
Сам листинг браузер не запускает — `/v1/models` никогда не стартует Playwright.
Шлюз подхватывает обновлённый список фоновым discovery
(`FP_MODEL_DISCOVERY_TTL_SECONDS`), после чего `/v1/models` показывает только
модели аккаунта; статический список остаётся fallback'ом до успешного
discovery.

Явно запрошенная модель, которой нет ни в статическом списке, ни в списке
аккаунта, передаётся upstream как есть и проверяется уже после старта браузера.
Если её нет в списке моделей аккаунта, возвращается `404 model_not_found` с
именем модели в сообщении — без молчаливой подмены на `DEFAULT_MODEL`. Если
discovery недоступен, запрос всё равно уходит upstream (best effort), и
окончательное решение принимает Qwen.

На холодном старте, пока список аккаунта ещё не получен, явно запрошенная
account-only модель сохраняется и не заменяется дефолтной; алиасы при этом
разрешаются как обычно, а пустое/отсутствующее имя даёт `DEFAULT_MODEL`.

Источник истины — список моделей аккаунта из discovery; он же наполняет
`/v1/models` после первого успешного обновления. Статический fallback (только
до discovery, для холодного старта): `qwen3.8-max`, `qwen3.7-max`,
`qwen3.7-plus`.

Без `chat_reuse` созданный на сервере чат удаляется при штатном завершении,
ошибке, таймауте и обрыве соединения клиентом. При активном sticky-turn
успешный ход коммитится и чат сохраняется; новый чат, не дошедший до commit,
удаляется как обычно, а переиспользованный чат транспорт не удаляет
([sticky-chat.md](sticky-chat.md)). Удаление ограничено по времени (bounded
cleanup), чтобы зависшая страница не блокировала освобождение слота; если
создать чат не удалось, удалять нечего. Если ответ create-chat потерян по
first-response таймауту, `chat_id` неизвестен и удаление невозможно; если
DELETE вернул non-2xx/сетевую ошибку, чат может остаться. Оба случая —
best-effort: они логируются, но не подменяют исходную ошибку запроса.

Qwen присылает phase-scoped `status=finished` для `thinking_summary` и других
не-answer фаз; провайдер не завершает на них весь стрим и продолжает ждать
answer. Inline-ошибки в 200-кадре (`Unauthorized`, `Not_Found`, WAF, rate limit)
маппятся в 401/404/503/429, а пустой SSE без content/reasoning/finish даёт
`502 Qwen empty upstream response`. Если после summary-finish upstream держит
соединение открытым и молчит, действует обычный idle timeout (до
`timeout_seconds` провайдера); это ограничение upstream, а не отдельный
десятиминутный дедлайн.
