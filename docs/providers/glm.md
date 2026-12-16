# GLM / Z.AI

Нативный провайдер `src/freeproxy/native/glm.py` ходит в `chat.z.ai` напрямую, но в gateway остаётся fail-closed из-за captcha. Для реальной работы выбирайте DeepSeek, Qwen или другого провайдера.

Что делает адаптер:

- читает `ZAI_TOKEN` из `secrets/tokens.json` и `user_id` из JWT;
- подписывает запрос HMAC-SHA256 с salt key;
- не получает `captcha_verify_param`: автоматическое решение captcha не поддерживается, поэтому при настроенном токене запрос завершается `503 captcha_failed` (см. ниже);
- вызывает `POST https://chat.z.ai/api/v2/chat/completions`;
- разбирает edit-based SSE (`content`, `delta_content`, `edit_content`, `<details>` → reasoning);
- без `chat_reuse` удаляет одноразовый chat после ответа; при активном sticky-turn успешный commit оставляет его для продолжения диалога ([sticky-chat.md](sticky-chat.md)).

## Captcha и fail-closed

Автоматическое решение captcha не поддерживается. `AGENTS.md` запрещает обходить captcha, а HITL не выдаёт `captcha_verify_param`.

Что видит клиент:

- при настроенном GLM-токене native отвечает `503` с `error.code=captcha_failed`, `verification_reason=captcha` и `verification_action=none`;
- через gateway та же ошибка выглядит как `503 captcha_required` с `error.verification.action=none`;
- без GLM-токена native отвечает `provider_not_configured` (`auth`/`none`), а в `mode=off` gateway отдаёт обычный `provider_unavailable`/fallback;
- WAF-проверка GLM (`verification_reason=waf`) тоже non-parkable (`none`): браузерный профиль не выдаёт `captcha_verify_param`.

Non-parkable сигнал с следующим target уходит в alias fallback, и ошибка GLM может быть не видна клиенту.

GLM остаётся в реестре, но `/readyz` честно показывает его неготовым, пока у провайдера нет chat-capable транспорта. Низкоуровневый `GlmHttpTransport` сохраняет HTTP/signature/SSE-путь для embedders и тестов: явный `captcha_param` передаётся только программно, gateway его никогда не задаёт.

`/health` со `healthy=true` означает только, что токен присутствует и передан chat-capable transport (custom transport или `GlmHttpTransport` с явным `captcha_param`). Это не гарантия, что upstream-запрос завершится успешно.

## Модели

`glm-5.3-flash`, `glm-5.3`, `glm-5.2`, `GLM-5.1`, `GLM-5-Turbo`, `GLM-5v-Turbo`, `glm-4.7`. Неизвестное имя передаётся upstream как есть.
