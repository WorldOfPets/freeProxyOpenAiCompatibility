# GigaChat

Настройка, `.env` и проверка — в [gigachat.md](../gigachat.md).

## Ошибка проверки сертификата

`unable to get local issuer certificate` / `self-signed certificate in
certificate chain` — нет российского корневого УЦ.

- Быстро: `uv run freeproxy-ca install`, `uv run freeproxy-ca check --json`,
  `export GIGA_CA_BUNDLE="$PWD/secrets/certs/giga-ca-bundle.pem"` (или
  пропишите в `.env`).
- Вручную: Root CA + Sub CA с <https://gu-st.ru> в один PEM (root первым),
  `GIGA_CA_BUNDLE=/path/to/russian-trusted-ca-bundle.pem`.
- Перезапустите шлюз; `freeproxy-doctor` тоже проверяет `GIGA_CA_BUNDLE`.
  Обновился сертификат на `gu-st.ru` — `install --force` (старые файлы рядом
  с суффиксом `.bak-YYYYmmdd-HHMMSS`).
- `GIGA_VERIFY_SSL=false` снимает ошибку, но отключает TLS-проверку; только
  локально.

## `GIGA_CA_BUNDLE` не найден или невалиден

Путь отсутствует, файл не читается или не грузится как PEM (пустой/повреждён).
Шлюз не падает и не отключает TLS молча:

- native `/health` и `native giga` в `uv run python scripts/check_upstreams.py`
  → `FAIL`/`503` с detail про `GIGA_CA_BUNDLE`;
- native chat → `503 provider_not_configured`;
- через gateway (если следующего кандидата в алиасе нет) → `503
  verification_required` (`code=auth_required`,
  `verification_action=env_config`); `verification.instruction` просит
  проверить `GIGA_AUTH_KEY`/`GIGA_CLIENT_ID`+`GIGA_CLIENT_SECRET` и
  `GIGA_CA_BUNDLE`; OAuth-запрос не отправляется.

Что сделать: исправьте путь, пересоберите bundle
(`uv run freeproxy-ca install --force`) или соберите PEM из Root CA и Sub CA.
Явный opt-out только локально — `GIGA_VERIFY_SSL=false` (предупреждение в
лог; CA bundle игнорируется).

## `401` после обновления токена

Адаптер уже обновил OAuth-токен → отклонены креденшелы или scope. Проверьте:

- `GIGA_AUTH_KEY` (или пару `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET`);
- `GIGA_SCOPE` (`GIGACHAT_API_PERS`, `GIGACHAT_API_B2B`, `GIGACHAT_API_CORP`).

Перевыпустите authorization key в консоли и перезапустите шлюз. Подробнее:
[gigachat.md](../gigachat.md#3-env).

## `429` от GigaChat

Квота аккаунта, не клиентский лимит шлюза: смотрите `Retry-After` (шлюз его
пробрасывает), уменьшите `max_rpm`/параллелизм в `config/providers.json`.
Клиент получает `429 upstream_rate_limited`. Физлицам доступен один поток:
[gigachat.md](../gigachat.md#6-потоки-и-лимиты).

## `provider_not_configured`

Не задан ни `GIGA_AUTH_KEY`, ни пара `GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET`.

- native chat и native health → `503`;
- через gateway → `503 verification_required` (`code=auth_required`);
- `uv run python scripts/check_upstreams.py` — `native giga` с detail.

## `2xx` с ошибкой вместо ответа

GigaChat иногда отвечает `200`, но телом ошибки.

- Без `stream`: inline-ошибка без `choices` → OpenAI-ошибка; `40003`/`401`/`403`
  → `upstream_auth_error` (`verification_reason=auth`,
  `verification_action=env_config`); `429` → `upstream_rate_limited`; остальное
  → `502 upstream_error`; пустое тело, `204`, не-JSON, HTML → `502
  upstream_error` (HTML не выводится).
- Со `stream: true`: не-`text/event-stream` или `204` → JSON-ошибка до старта
  потока; SSE без кадров `data:` → data-кадр с `error` (`upstream_error`) и
  `data: [DONE]`; upstream-ответ закрывается.

Полный разбор — [gigachat.md](../gigachat.md#ответы-2xx-и-ошибки-стриминга).
