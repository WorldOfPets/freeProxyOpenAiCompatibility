# GLM / Z.AI

Нативный провайдер `src/freeproxy/native/glm.py` ходит в `chat.z.ai` напрямую, но в gateway остаётся fail-closed из-за captcha; для реальной работы выбирайте DeepSeek, Qwen или другого провайдера.

Адаптер:

- читает `ZAI_TOKEN` из `secrets/tokens.json` и `user_id` из JWT; подписывает запрос HMAC-SHA256 с salt key;
- не получает `captcha_verify_param` — автоматическое решение captcha не поддерживается;
- вызывает `POST https://chat.z.ai/api/v2/chat/completions` и разбирает edit-based SSE (`content`, `delta_content`, `edit_content`, `<details>` → reasoning);
- без `chat_reuse` удаляет одноразовый chat после ответа; при активном sticky-turn успешный commit оставляет его ([sticky-chat.md](sticky-chat.md)).

## Captcha и fail-closed

Автоматическое решение captcha не поддерживается; HITL не выдаёт `captcha_verify_param`.

- С токеном native отвечает `503` `error.code=captcha_failed` (`verification_reason=captcha`, `verification_action=none`), через gateway — `503 captcha_required` (`error.verification.action=none`).
- Без токена native — `provider_not_configured` (`auth`/`none`), в `mode=off` gateway — обычный `provider_unavailable`/fallback.
- WAF (`verification_reason=waf`) тоже non-parkable (`none`).
- Non-parkable сигнал с следующим target уходит в alias fallback; ошибка GLM может не дойти до клиента.

GLM остаётся в реестре, `/readyz` показывает его неготовым. Низкоуровневый `GlmHttpTransport` сохраняет HTTP/signature/SSE-путь для embedders и тестов: явный `captcha_param` передаётся только программно, gateway его не задаёт. `/health` `healthy=true` означает только наличие токена и chat-capable transport, не гарантию успешного запроса.

## Модели

`glm-5.3-flash`, `glm-5.3`, `glm-5.2`, `GLM-5.1`, `GLM-5-Turbo`, `GLM-5v-Turbo`, `glm-4.7`. Неизвестное имя передаётся upstream как есть.
