# GLM / Z.AI

`src/freeproxy/native/glm.py`:

- читает `ZAI_TOKEN` из `secrets/tokens.json` и `user_id` из JWT;
- подписывает запрос HMAC-SHA256 с salt key;
- по умолчанию **не** получает `captcha_verify_param`: автоматический solver
  выключен, и запрос завершается `503 captcha_failed` (см. ниже). Только при
  явном `FP_GLM_CAPTCHA_SOLVER=1` legacy solver:
  - берёт токен из `tokens.sqlite`, если задан `FP_GLM_TOKENS_DB` (значение из
    `.env` применяется к работающему gateway и имеет приоритет) или файл найден
    в `../GLM-Free-API/tokens.sqlite` / `secrets/glm-tokens.sqlite`;
  - иначе генерирует device-token и проходит Aliyun `InitCaptchaV3` →
    `VerifyCaptchaV3` через портированные скрипты в
    `src/freeproxy/native/glm_captcha/`;
- вызывает `POST https://chat.z.ai/api/v2/chat/completions`;
- разбирает edit-based SSE (`content`, `delta_content`, `edit_content`,
  `<details>` → reasoning);
- без `chat_reuse` удаляет одноразовый chat после ответа; при активном
  sticky-turn успешный commit оставляет его для продолжения диалога
  ([sticky-chat.md](sticky-chat.md)).

## Captcha и risk-отказ

Автоматический solver **выключен по умолчанию**. `AGENTS.md` запрещает обходить
captcha без человека, а рабочего HITL-пути, который выдаёт
`captcha_verify_param`, нет. При настроенном GLM-токене и
`FP_VERIFICATION_MODE != off` без флага GLM отвечает `503` с
`error.code=captcha_failed`, `verification_reason=captcha` и
`verification_action=env_config`: включить legacy solver можно только явным
операторским исключением `FP_GLM_CAPTCHA_SOLVER=1`. Через gateway та же ошибка
выглядит как `503 captcha_required` с `error.verification.action=env_config`.
Без GLM-токена native отвечает `provider_not_configured`
(`auth`/`browser_login`), а в `mode=off` gateway отдаёт обычный
`provider_unavailable`/fallback. Non-parkable сигнал с следующим target может
уйти в alias fallback, и ошибка GLM будет не видна клиенту.
Режим `FP_VERIFICATION_MODE` управляет HITL отдельно и solver не включает.

Включение solver может нарушать условия upstream и привести к ограничению
аккаунта. Используйте только собственный Aliyun-аккаунт, не берите и не
передавайте чужие credentials. `tokens.sqlite` содержит живые токены аккаунта:
храните его вне репозитория, ограничьте доступ и ротируйте токены после любого
подозрения на утечку.

При включённом legacy solver для обоих путей (пул токенов и встроенный
генератор) нужны креденшелы Aliyun captcha SDK. Они читаются только из
окружения и никогда не хранятся в репозитории:

```dotenv
FP_GLM_CAPTCHA_SOLVER=1
FP_ALIYUN_CAPTCHA_ACCESS_KEY=...
FP_ALIYUN_CAPTCHA_SECRET_KEY=...
```

Без них GLM отвечает `503` с `error.verification_reason=captcha` и
`verification_action=env_config`: исправьте `.env` и перезапустите шлюз.
`FP_VERIFICATION_MODE=off` оставляет legacy-поведение без HITL-сессий.

Встроенный генератор воспроизводит reverse-engineered pipeline, но Aliyun может
ответить `F001` (risk policy) на синтетическую/чужую device-сессию. Это не
ошибка подписи. Синтетический fixture из `replay_template.py` — только
best-effort fallback: его device-bound поля синтетические, поэтому Aliyun
вправе отклонить их. Production-развёртывание должно иметь непустой пул
`tokens.sqlite`; отсутствие пула не считается гарантированно рабочим путём.
При `F001`/risk шлюз может предложить ручной проход через
`freeproxy-verify` (action `browser_captcha`) или ожидание. Надёжный путь —
один раз собрать пул device-токенов на том же аккаунте/IP:

```bash
# legacy-коллектор GLM-Free-API
cd ../GLM-Free-API
go run ./cmd/token-collector
```

Затем укажите путь к базе:

```dotenv
FP_GLM_TOKENS_DB=D:/proxies/GLM-Free-API/tokens.sqlite
```

Go-код в runtime не используется: Python читает таблицу `tokens` и удаляет
израсходованную строку.

`tokens.sqlite`, а также JSON для
`freeproxy.native.glm_captcha.device_token_gen --mint` содержат секреты.
Храните их вне репозитория, не коммитьте и не прикладывайте к issue/PR.
Синтетический fixture в репозитории не заменяет локальный operator-owned
capture при проверке реального Aliyun-прохождения.

## Модели

`glm-5.3-flash`, `glm-5.3`, `glm-5.2`, `GLM-5.1`, `GLM-5-Turbo`,
`GLM-5v-Turbo`, `glm-4.7`. Неизвестное имя передаётся upstream как есть.
