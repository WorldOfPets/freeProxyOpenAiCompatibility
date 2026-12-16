# Qwen Chat

`src/freeproxy/native/qwen.py` держит один Playwright-page на процесс и ходит в `chat.qwen.ai` из реальной страницы: WAF (Baxia) не пропускает обычный HTTP и Node-streaming. Нужны Chrome/Chromium и `freeproxy-auth login qwen`.

- страница загружается с cookies и `localStorage.token` из auth-store;
- `POST /api/v2/chats/new` и `POST /api/v2/chat/completions?chat_id=...` идут через `page.evaluate` с `baxia_headers`;
- SSE читается внутри страницы и стримится в Python; запросы сериализуются (`max_concurrency: 1`).

Токен короткоживущий; провайдер читает актуальный `localStorage.token` перед запросом. При истёкшей сессии — `401`, повторите:

```bash
uv run freeproxy-auth login qwen
```

Access Verification внутри сервиса: запустите с `FP_QWEN_HEADLESS=false`, пройдите проверку вручную или используйте профиль после `freeproxy-auth`. WAF-challenge (`_____tmd_____`, `punish`, Cloudflare-подобные ответы) даёт `upstream_waf_blocked` и может создать HITL-сессию (`reason=waf`, `action=browser_captcha`); освободить профиль и пройти проверку: `uv run freeproxy-verify --provider qwen`.

## Модели

- До запуска браузерной страницы `/v1/models` отдаёт статический список: `qwen3.8-max`, `qwen3.7-max`, `qwen3.7-plus`.
- После первого чата модели аккаунта читаются из `GET /api/v2/models` и кэшируются на `FP_MODEL_DISCOVERY_TTL_SECONDS` (по умолчанию 300); листинг браузер не запускает. Неудачное обновление сохраняет предыдущий список и повторяется через ~30 секунд.
- После успешного discovery `/v1/models` показывает только модели аккаунта; статический список остаётся fallback'ом.
- Явно запрошенная неизвестная модель уходит upstream как есть и проверяется после старта браузера; нет в списке аккаунта — `404 model_not_found` с именем модели (без подмены на `DEFAULT_MODEL`). Если discovery недоступен, запрос всё равно уходит upstream.
- На холодном старте account-only модель сохраняется, алиасы разрешаются как обычно, пустое/отсутствующее имя даёт `DEFAULT_MODEL`.

Без `chat_reuse` чат удаляется при штатном завершении, ошибке, таймауте и обрыве клиента; при активном sticky-turn успешный ход коммитится, новый чат без commit удаляется, переиспользованный чат транспорт не удаляет ([sticky-chat.md](sticky-chat.md)). Удаление bounded:

- create-chat не удался — удалять нечего;
- ответ create-chat потерян по first-response таймауту — `chat_id` неизвестен;
- DELETE non-2xx/сеть — чат может остаться.

Оба проблемных случая best-effort: логируются, исходную ошибку не подменяют.

Phase-scoped `status=finished` (`thinking_summary` и др.) не завершает весь стрим — провайдер ждёт answer. Inline-ошибки в 200-кадре (`Unauthorized`, `Not_Found`, WAF, rate limit) маппятся в `401`/`404`/`503`/`429`; пустой SSE без content/reasoning/finish — `502 Qwen empty upstream response`. Если upstream молчит после summary-finish, действует обычный idle timeout (до `timeout_seconds` провайдера).
