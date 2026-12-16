# Egress-прокси

Функция экспериментальная; перед production — чек-лист в [egress-proxy.md](../egress-proxy.md#статус-и-обязательная-ручная-проверка). Пул `FP_PROXY_*` — opt-in, по умолчанию выключен.

Проверка конфигурации:

```bash
uv run freeproxy-doctor
uv run freeproxy-status
curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/providers
```

Без `FP_ADMIN_API_KEY` админка отвечает `403`, пока не включён `FP_LOCAL_UI=1`; с ним GET разрешён только с loopback. Матрица трафика и безопасность: [egress-proxy.md](../egress-proxy.md).

## `proxy_unavailable` / все прокси unhealthy

Qwen/Arena с `egress_browser=true` возвращают внутренний `proxy_unavailable`, если пул не выбрал здоровый endpoint; на уровне alias обычно `503 provider_unavailable`.

В `/admin/providers` смотрите `egress_proxy.endpoints`: `healthy`, `failures`, `cooldown_remaining`, `last_error`. Проверьте:

- `FP_PROXY_MODE` не `off`, URL заданы;
- `FP_PROXY_HEALTH_URL` доступен **через прокси** (провайдер может блокировать `1.1.1.1`);
- прокси отвечает с этой машины и принимает credentials;
- `last_error` (`timeout`, `connect error`, `proxy error`, `HTTP 407`, ...);
- `cooldown_remaining`: подождите или исправьте причину и перезапустите шлюз.

Direct-fallback для opted-in провайдера нет. Временно вернуть прямое соединение: `FP_PROXY_MODE=off` (или убрать `egress_proxy`/`egress_browser` у провайдера) и перезапуск.

## `egress_destination_denied` / allowlist не пускает upstream

При `egress_proxy=true` и непустом `egress_allow_hosts` действует default deny: разрешены только перечисленные хосты. `403` с `"type": "permission_error"`, `"code": "egress_destination_denied"` — gateway заблокировал назначение **до** выбора прокси; direct fallback и штраф прокси не выполняются. В сообщении — нормализованный хост.

Что сделать:

- добавить хост в `egress_allow_hosts` провайдера в `config/providers.json`;
- поддомены: `*.example.com`; apex `example.com` wildcard не покрывает;
- либо `"egress_allow_hosts": null` / убрать поле — разрешить всё;
- `[]` — ошибка конфигурации;
- `uv run freeproxy-doctor`: для generic сверяет `base_url`/models/health с allowlist;
- для native doctor даёт WARNING: реальные хосты скрыты внутри native-приложения;
- `egress_allow_hosts` несовместим с `egress_browser: true`: для Qwen/Arena настройте destination ACL на прокси и уберите allowlist;
- `native: qwen`: allowlist запрещён (chat только в браузере, HTTP chat через пул не идёт); шлюз не стартует — используйте ACL прокси;
- `native: arena`: allowlist действует только на catalog HTTP в `FP_PROXY_MODE=all`; в `egress` не ограничивает ничего, browser chat всегда direct — нужен ACL прокси; doctor предупреждает об обеих ситуациях.

Alias из нескольких targets: запрет одного может смениться успехом следующего. `403 egress_destination_denied` — все targets запрещены или недоступны; смешанные ошибки → `503 provider_unavailable`. Пул здоров: смотрите `egress_proxy.endpoints` и `egress_allow_hosts` в `/admin/providers`, а не `last_error`.

## `egress_region` / нет прокси в регионе

Провайдер с `egress_region` использует только endpoints с **точно этим** тегом в `FP_PROXY_REGIONS`. Endpoints без региона и других регионов не подходят. Кросс-регионального и direct fallback нет; нет здорового прокси — обычно `503 provider_unavailable`.

Проверьте:

- ключ в `FP_PROXY_REGIONS` — `safe_url` без credentials/path/query/fragment (`http://proxy.example:3128`); default-порты нормализуются;
- тег провайдера и тег в `FP_PROXY_REGIONS` совпадают после lowercase/strip; `eu` ≠ `us`, `EU ` и `europe` не матчатся;
- endpoints региона есть в `FP_PROXY_URLS`; unknown key — ошибка старта;
- `requires egress region` при старте — добавьте тег хотя бы одному прокси или уберите `egress_region`;
- `freeproxy-doctor` — ERROR для unknown key, invalid tag и отсутствующего региона; `freeproxy-status` печатает карту `regions` и регион в `provider_policies`;
- регион — операторская метка, не GeoIP: шлюз не проверяет страну прокси; ошибка метки даёт fail closed.

При `FP_PROXY_MODE=off` `egress_region` не проверяется и не применяется (общий warning про игнорируемый egress). `FP_PROXY_REGIONS` всё равно валидируется на старте, как и `FP_PROXY_URLS`: stale/неизвестный ключ или невалидный тег уберите.

## Egress включён, но Qwen/Arena login/verification идут напрямую

Это **by design**: `freeproxy-auth` и `freeproxy-verify` — отдельные CLI и не используют пул. Их Chrome/Playwright запускается с `--no-proxy-server`. `--cdp-url` у `freeproxy-auth login` — ручное подключение к внешнему Chrome. `egress_browser` управляет только gateway-браузером Qwen/Arena.

Проверка:

- `uv run freeproxy-status --json`: в `egress_proxy.provider_policies[]` у opted-in провайдера `"auth": "direct"`;
- `/ui/providers`: карточка «Детали egress», строка `Auth` = `direct` + hint про auth/verification;
- `uv run freeproxy-doctor`: WARNING «auth and verification stay direct» при активном пуле;
- `/admin/providers`: `egress_proxy`/`egress_browser` показывают конфигурацию шлюза (поля `auth` нет).

Что делать:

- если прямой IP работает — уберите `egress_proxy`/`egress_browser` у Qwen/Arena (или `FP_PROXY_MODE=off`) и перезапустите;
- если login нужен через прокси — автоматического auth egress нет: запустите Chrome с `--proxy-server` и `freeproxy-auth login <provider> --cdp-url`; у `freeproxy-verify` такого флага нет;
- после смены IP появился WAF/Cloudflare — см. раздел про WAF ниже.

## Qwen/Arena egress не работает

- `"egress_proxy": true` без `"egress_browser": true` не проксирует браузер: он стартует с `--no-proxy-server`, chat Qwen и browser-сессия Arena идут с прямого IP; у Arena через пул идёт только catalog HTTP в режиме `all` (возможен split IP).
- `"egress_browser": true` требует `"egress_proxy": true` и только для `native: qwen`/`native: arena`; иначе ошибка конфигурации на старте.
- `freeproxy-doctor` даёт WARNING для Qwen/Arena с `egress_proxy=true`, `egress_browser=false` при активном пуле.
- **Qwen + `egress_region`:** нужен `egress_browser=true`, иначе шлюз не стартует: Qwen chat полностью browser-only.
- **Arena + `egress_region` без browser egress:** в `egress` регион не действует (catalog и браузер direct), в `all` — только catalog HTTP; chat direct. Doctor — WARNING с hint про `egress_browser=true` или ACL прокси. С browser egress регион применяется к браузеру.
- `/admin/providers` возвращает `egress_proxy`, `egress_browser`, `egress_region` по каждому провайдеру.

## SOCKS5: browser не стартует / auth / DNS

- `socks5://`/`socks5h://` — только для HTTP-транспортов.
- При `egress_browser=true` в пуле и регионе провайдера нужен хотя бы один `http://`/`https://` endpoint.
- Socks-only пул → `ConfigurationError` на старте и ERROR в doctor; это ожидаемое поведение, а не баг.
- Mixed pool допустим: HTTP-транспорт через SOCKS5, browser через HTTP(S); отдельный sticky scope, разные endpoints/IP — норма.
- Auth в URL: `socks5://user:password@proxy.example:1080`. Неверные credentials → connection/proxy error и failover/fail closed; проверьте `last_error` в `/admin/providers` и doctor.
- Пароль не должен попадать в логи; спецсимволы — percent-encoding.
- `socks5` и `socks5h` в httpx/httpcore передают домен SOCKS5-прокси: DNS разрешается на стороне прокси для обоих вариантов. Локальный DNS не обещается.
- `407` через SOCKS5 — ответ **upstream** внутри туннеля, не ошибка auth SOCKS5-прокси; шлюз возвращает его и не штрафует endpoint.
- SOCKS-auth failure приходит как connection/proxy error, а не как `407`.
- Browser SOCKS5 в phase 2 сознательно не реализован: Playwright умеет SOCKSv5, но browser-egress использует только HTTP(S) (trusted-proxy/cookies policy).
- Не включайте `egress_browser=true` с socks-only пулом; HTTP-транспорты SOCKS5 поддерживают.

## `FP_PROXY_MODE=... requires at least one proxy URL`

`FP_PROXY_MODE=egress`/`all` без `FP_PROXY_URLS`: `Settings` падает на старте, doctor — ERROR. Задайте хотя бы один URL (через запятую или перевод строки) или верните `FP_PROXY_MODE=off`.

## `private or local address rejected`

При `FP_PROXY_ALLOW_PRIVATE=false` запрещены:

- literal non-global адреса (loopback/private/CGNAT/link-local/reserved/multicast/unspecified);
- `localhost`;
- DNS-ответы с приватными адресами.

При старте пула шлюз не запустится. Doctor пишет:

- `FP_PROXY_URLS contains a private or local proxy address` — для literal адресов;
- `resolves to a private or local address` — после DNS-проверки hostname endpoints (как при startup).

Если DNS не разрешается, doctor даёт WARNING: startup сам пометит endpoint failed. С `--no-network` DNS-проверка пропускается. При `FP_PROXY_MODE=off` проверка не блокирует запуск: пул не создаётся.

Для локального WARP/сайдкара это ожидаемо: включайте `FP_PROXY_ALLOW_PRIVATE=true` только если прокси действительно доверенный и локальный. Для публичного VPS оставьте `false`.

## `407 Proxy Authentication Required`

- **HTTP(S)-прокси** отклонил логин/пароль: проверьте credentials в `FP_PROXY_URLS`, percent-encoding (`@` → `%40`, `:` → `%3A`), срок действия аккаунта и IP-allowlist шлюза.
- Пул помечает endpoint через `mark_failure("HTTP 407")` и, если тело replayable, пробует следующий прокси; не-replayable — fail closed без direct fallback.
- Для HTTPS-target `407` на `CONNECT` приходит как `httpx.ProxyError` и тоже помечает endpoint unhealthy.
- Origin-`407` внутри HTTPS-туннеля пул тоже считает proxy failure: их не различить после `CONNECT`, а fail closed безопаснее.
- **SOCKS5 handshake/auth failure** — не HTTP `407`, а `httpx.ProxyError`/connection error; общий failover/fail-closed, origin `407` не создаётся.
- **`407` через SOCKS5-туннель** — ответ **upstream**; шлюз возвращает его клиенту, не штрафует endpoint и не делает failover. Не меняйте `FP_PROXY_ALLOW_PRIVATE` и не считайте это ошибкой auth SOCKS5.

Пассивные read/write/timeout (кроме connect) и `RemoteProtocolError` учитываются, но запрос не повторяется: upstream мог его получить. Ошибка чтения/закрытия тела полученного ответа (обрыв/таймаут после заголовков, включая SSE) тоже помечает endpoint unhealthy, без повтора.

## `invalid FP_PROXY_URLS`

Entry — абсолютный `http://`, `https://`, `socks5://` или `socks5h://` URL:

- без path (пустой и `/` допустимы), query и fragment;
- порт `1..65535`;
- credentials без управляющих символов.

Default-порты: `80`/`443`/`1080`/`1080`. Сообщение называет только номер entry и причину, без URL и пароля. Проверьте запятые/переводы строк и схему (`socks4` не поддерживается; для browser egress нужен http(s)).

## Qwen/Arena: WAF после смены IP

Новый IP может быть уже помечен Cloudflare/Aliyun WAF: chat отвечает challenge/`403`/`503 upstream_waf_blocked`. HITL `freeproxy-verify` открывает браузер **напрямую**, поэтому:

- проверка может пройти с прямого IP, а gateway-браузер через прокси снова получит challenge;
- cookies/сессия могут быть привязаны к IP — возможен конфликт IP-сессии.

При проблемах временно уберите `egress_browser` (или оба egress-флага) у Qwen/Arena, перезапустите шлюз и пройдите проверку. Не повторяйте запросы в цикле — это продлевает WAF-блокировку.

## Почему нельзя использовать публичные прокси

Бесплатные списки (ProxyScrape и аналоги) не интегрированы:

- операторы видят метаданные трафика и логируют соединения;
- могут блокировать запросы и менять IP;
- адреса часто уже в блоклистах upstream;
- для chat с токенами и cookies это недопустимый риск.

Используйте только собственные или явно доверенные прокси с авторизацией.
