# GigaChat

Полная инструкция по доступу, CA, `.env` и проверке: [gigachat.md](../gigachat.md).

## Ошибка проверки сертификата

`unable to get local issuer certificate` или `self-signed certificate in
certificate chain` — в системе нет российского доверенного корневого УЦ.
Скачайте Russian Trusted Root CA и Sub CA, объедините их в один PEM (root
первым) и укажите путь:

```dotenv
GIGA_CA_BUNDLE=/path/to/russian-trusted-ca-bundle.pem
```

Быстрый путь через UX-команды:

```bash
uv run freeproxy-ca install
uv run freeproxy-ca check --json
export GIGA_CA_BUNDLE="$PWD/secrets/certs/giga-ca-bundle.pem"
```

Затем перезапустите шлюз. `freeproxy-doctor` тоже проверяет, что
`GIGA_CA_BUNDLE` существует и загружается. Если сертификат на `gu-st.ru`
снова обновился, повторите `install --force` (старые файлы останутся рядом с
суффиксом `.bak-YYYYmmdd-HHMMSS`).

`GIGA_VERIFY_SSL=false` убирает ошибку, но отключает
проверку TLS — не используйте это вне локальной отладки.

## `GIGA_CA_BUNDLE` не найден или невалиден

Если путь в `GIGA_CA_BUNDLE` отсутствует, файл не читается или читается, но не
загружается как PEM bundle (пустой или повреждённый), шлюз не падает и не
отключает TLS молча. GigaChat-провайдер остаётся unhealthy:

- native `/health` (и строка `native giga` в
  `uv run python scripts/check_upstreams.py`) → `FAIL`/`503` с detail про
  `GIGA_CA_BUNDLE`;
- native chat → `503 provider_not_configured`;
- через gateway ошибка non-parkable: запрос не ждёт 90 секунд и не создаёт
  HITL-сессию; при следующем кандидате alias он сразу уходит в fallback, а без
  него клиент получает `503 verification_required` (`code=auth_required`,
  `verification_action=env_config`, `id=null`); `verification.instruction`
  подсказывает проверить `GIGA_AUTH_KEY`/`GIGA_CLIENT_ID`+`GIGA_CLIENT_SECRET`
  и `GIGA_CA_BUNDLE`;
- OAuth-запрос не отправляется.

Исправьте путь, пересоберите bundle (`uv run freeproxy-ca install --force`)
или соберите PEM из Russian Trusted Root CA и Sub CA. Если нужен явный opt-out
(только локально), задайте `GIGA_VERIFY_SSL=false` — адаптер предупредит в
логе, что проверка TLS отключена; CA bundle в этом режиме игнорируется.

## `401` после обновления токена

Адаптер уже обновил OAuth-токен, значит отклонены сами креденшелы или scope.
Проверьте `GIGA_AUTH_KEY` (или пару `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET`) и
`GIGA_SCOPE` (`GIGACHAT_API_PERS`, `GIGACHAT_API_B2B`, `GIGACHAT_API_CORP`).
При необходимости перевыпустите authorization key в консоли GigaChat и
перезапустите шлюз. Подробнее: [gigachat.md](../gigachat.md#3-env).

## `429` от GigaChat

Это квота аккаунта, а не клиентский лимит шлюза. Смотрите `Retry-After` в
ответе (шлюз пробрасывает его) и уменьшите `max_rpm`/параллелизм в
`config/providers.json`; для клиента ошибка приходит как `429
upstream_rate_limited`. Физлицам доступен один поток —
[gigachat.md](../gigachat.md#6-потоки-и-лимиты).

## `provider_not_configured`

Не задан ни `GIGA_AUTH_KEY`, ни пара `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET`.
Native chat отвечает `503`, native health — `503`. Ошибка non-parkable: запрос
не ждёт 90 секунд и не создаёт HITL-сессию; через gateway это fallback к
следующему кандидату alias или `503 verification_required`
(`code=auth_required`) без `verification.id`.
`uv run python scripts/check_upstreams.py` показывает строку `native giga` с
detail об отсутствующих креденшелах.

## `2xx` с ошибкой вместо ответа

GigaChat иногда отвечает `200`, но телом ошибки.

- Без `stream`: inline-ошибка без пригодных `choices` возвращается как
  OpenAI-ошибка, а не пустой успех. `40003`/`401`/`403` →
  `upstream_auth_error` (`verification_reason=auth`,
  `verification_action=env_config`), `429` → `upstream_rate_limited`,
  остальное → `502 upstream_error`. Пустое тело, `204`, не-JSON и HTML —
  `502 upstream_error`; HTML-разметка не выводится.
- Со `stream: true`: ответ не с `text/event-stream` или `204` даёт обычную
  JSON-ошибку до начала потока; SSE без кадров `data:` — data-кадр с `error`
  (`upstream_error`) и `data: [DONE]`. Upstream-ответ закрывается.

Полный разбор — [gigachat.md](../gigachat.md#ответы-2xx-и-ошибки-стриминга).
