# Egress-прокси

Функция экспериментальная. Перед production пройдите чек-лист в
[egress-proxy.md](../egress-proxy.md#статус-и-обязательная-ручная-проверка).

Пул `FP_PROXY_*` — явный opt-in и по умолчанию выключен. Сначала проверьте
конфигурацию и состояние:

```bash
uv run freeproxy-doctor
uv run freeproxy-status
curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/providers
```

Без `FP_ADMIN_API_KEY` админка отвечает `403`, если не включён `FP_LOCAL_UI=1`;
с ним GET-запрос разрешён только с loopback. Полная матрица трафика,
безопасность и рекомендуемая инфраструктура: [egress-proxy.md](../egress-proxy.md).

## `proxy_unavailable` / все прокси unhealthy

Qwen/Arena с `egress_browser=true` возвращают внутренний `proxy_unavailable`,
когда пул не может выбрать здоровый endpoint. На уровне alias клиент часто
видит `503 provider_unavailable` (если нет другого кандидата).

В `/admin/providers` смотрите `egress_proxy.endpoints`: `healthy`, `failures`,
`cooldown_remaining`, `last_error`.

Что проверить:

- `FP_PROXY_MODE` не `off`, URL действительно заданы;
- `FP_PROXY_HEALTH_URL` доступен **через прокси** (провайдер прокси может
  блокировать `1.1.1.1`; укажите свой URL);
- прокси отвечает с этой машины и принимает credentials;
- `last_error` (`timeout`, `connect error`, `proxy error`, `HTTP 407`, ...);
- `cooldown_remaining`: подождите или исправьте причину и перезапустите шлюз.

Direct-fallback для opted-in провайдера нет. Чтобы временно вернуть прямое
соединение, поставьте `FP_PROXY_MODE=off` (или уберите `egress_proxy` и
`egress_browser` у провайдера) и перезапустите шлюз.

## `egress_destination_denied` / allowlist не пускает upstream

Провайдер с `egress_proxy=true` и непустым `egress_allow_hosts` работает в
режиме default deny: через пул разрешены только перечисленные хосты.

Ответ `403` с `"type": "permission_error"` и `"code": "egress_destination_denied"`
означает, что gateway заблокировал назначение **до** выбора прокси. Direct
fallback и штраф прокси при этом не выполняются. В сообщении указан
нормализованный хост.

Что сделать:

- добавьте этот хост в `egress_allow_hosts` нужного провайдера в
  `config/providers.json` (для поддоменов можно `*.example.com`; apex
  `example.com` wildcard не покрывает);
- либо поставьте `"egress_allow_hosts": null` или уберите поле, если все
  назначения допустимы;
- проверьте `uv run freeproxy-doctor`: для generic-провайдера он сверяет
  `base_url`/models/health с allowlist, для native выдаёт WARNING, потому что
  реальные хосты скрыты внутри native-приложения;
- помните: `[]` — ошибка конфигурации; «разрешить всё» — только `null` или
  отсутствие поля;
- `egress_allow_hosts` нельзя совмещать с `egress_browser: true`. Для
  browser-трафика Qwen/Arena настройте destination ACL на самом прокси и уберите
  allowlist из записи провайдера;
- для `native: qwen` allowlist запрещён полностью: chat выполняется только в
  браузере, HTTP chat-трафика через пул нет. Шлюз не стартует с этой
  комбинацией; используйте ACL прокси;
- для `native: arena` allowlist действует только на catalog HTTP в
  `FP_PROXY_MODE=all`. В `egress` он не ограничивает ничего (catalog и браузер
  direct), а browser chat всегда идёт напрямую — для него нужен ACL прокси.
  `freeproxy-doctor` предупреждает об обеих ситуациях.

Если alias состоит из нескольких targets, запрет одного target может
завершиться успехом следующего. Итоговый `403 egress_destination_denied`
означает, что все targets либо запрещены, либо недоступны; смешанные ошибки дают
`503 provider_unavailable`. Пул при этом здоров: в `/admin/providers` смотрите
`egress_proxy.endpoints` и `egress_allow_hosts`, а не `last_error`.

## `egress_region` / нет прокси в регионе

Провайдер с `egress_region` использует только endpoints, которым в
`FP_PROXY_REGIONS` назначен **точно этот** тег. Endpoints без региона и
endpoints других регионов не подходят. Кросс-регионального и direct fallback
нет: если в регионе нет здорового прокси, клиент обычно получает
`503 provider_unavailable`.

Что проверить:

- ключ в `FP_PROXY_REGIONS` — это `safe_url` без credentials, path, query и
  fragment (`http://proxy.example:3128`, а не `proxy.example` и не URL с
  логином/паролем); default-порты нормализуются;
- тег провайдера и тег в `FP_PROXY_REGIONS` совпадают после lowercase/strip;
  `eu` и `us` — разные регионы, опечатка (`EU `, `europe`) не матчится;
- все endpoint'ы региона реально присутствуют в `FP_PROXY_URLS`; unknown key —
  ошибка старта, а не молчаливое игнорирование;
- если шлюз не стартует с `requires egress region`, добавьте тег хотя бы одному
  прокси или уберите `egress_region` у провайдера;
- `freeproxy-doctor` показывает ERROR для unknown key, invalid tag и
  отсутствующего у пула региона; `freeproxy-status` печатает карту `regions` и
  регион в `provider_policies`;
- регион — операторская метка, не GeoIP: шлюз не проверяет фактическую страну
  прокси. Ошибочная метка приведёт к fail closed, а не к «умному» выбору.

При `FP_PROXY_MODE=off` `egress_region` провайдера не проверяется и не
применяется: это не ошибка, действует общий warning про игнорируемый egress. Сам
`FP_PROXY_REGIONS` при этом всё равно валидируется на старте, как и
`FP_PROXY_URLS`: stale/неизвестный ключ или невалидный тег нужно убрать, даже
если пул выключен.

## Egress включён, но Qwen/Arena login/verification идут напрямую

Это **by design**, а не поломка: `freeproxy-auth` и `freeproxy-verify` —
отдельные CLI-процессы и не используют управляемый пул. Когда CLI сам запускает
Chrome/Playwright, он передаёт `--no-proxy-server`. Флаг `--cdp-url` у
`freeproxy-auth login` — ручное подключение к внешнему Chrome. `egress_browser`
управляет только gateway-браузером Qwen/Arena, поэтому пул не покрывает вход и
ручную проверку.

Как проверить фактическое состояние:

- `uv run freeproxy-status --json`: в `egress_proxy.provider_policies[]` у
  каждого opted-in провайдера есть `"auth": "direct"`;
- `/ui/providers`: в read-only карточке «Детали egress» строка `Auth` =
  `direct`, плюс hint про auth/verification;
- `uv run freeproxy-doctor`: WARNING «auth and verification stay direct» при
  активном пуле;
- `/admin/providers`: поля `egress_proxy`/`egress_browser` показывают
  фактическую конфигурацию запущенного шлюза (отдельного `auth`-поля там нет).

Что делать:

- если прямой IP работает — уберите `egress_proxy`/`egress_browser` у
  Qwen/Arena (или поставьте `FP_PROXY_MODE=off`) и перезапустите шлюз: auth и
  chat будут direct;
- если login нужен именно через прокси — автоматического auth egress нет:
  запустите Chrome вручную с `--proxy-server` и подключитесь через
  `freeproxy-auth login <provider> --cdp-url`; у `freeproxy-verify` такого флага
  нет;
- если после смены IP появился WAF/Cloudflare, см. следующий раздел.

## Qwen/Arena egress не работает

Проверьте `egress_browser` в записи провайдера:

- `"egress_proxy": true` без `"egress_browser": true` не проксирует браузер
  Qwen/Arena. Браузер стартует с `--no-proxy-server`, поэтому chat Qwen и
  browser-сессия Arena идут с прямого IP; у Arena через пул может идти только
  catalog HTTP в режиме `all` (возможен split IP).
- `"egress_browser": true` требует `"egress_proxy": true` и разрешён только для
  `native: qwen`/`native: arena`. Иначе шлюз не стартует с ошибкой конфигурации.
- `freeproxy-doctor` показывает WARNING для Qwen/Arena с `egress_proxy=true` и
  `egress_browser=false` при активном пуле.
- **Qwen + `egress_region`:** регион требует `egress_browser=true`, иначе шлюз
  не стартует с ошибкой конфигурации. Без browser egress регион нечему
  применять: Qwen chat полностью browser-only.
- **Arena + `egress_region` без browser egress:** в `FP_PROXY_MODE=egress` регион
  не действует (catalog и браузер direct), в `all` — только catalog HTTP; chat
  идёт напрямую. Doctor выдаёт WARNING с hint про `egress_browser=true` или ACL
  прокси. С browser egress регион применяется к браузеру, и warning не нужен.
- `/admin/providers` возвращает `egress_proxy`, `egress_browser` и
  `egress_region` у каждого провайдера — удобно проверить фактическую
  конфигурацию запущенного шлюза.

## SOCKS5: browser не стартует / auth / DNS

- `socks5://` и `socks5h://` поддерживаются только для HTTP-транспортов. Если у
  провайдера включён `egress_browser=true`, в пуле и в регионе провайдера должен
  быть хотя бы один `http://`/`https://` endpoint. Socks-only пул даёт
  `ConfigurationError` на старте и ERROR в `freeproxy-doctor`; это ожидаемое
  поведение, а не баг.
- Mixed pool допустим: HTTP-транспорт может идти через SOCKS5, browser — через
  HTTP(S). У них отдельный sticky scope, поэтому разные endpoints/IP — норма.
- Auth задаётся в URL: `socks5://user:password@proxy.example:1080`. Неверные
  credentials обычно дают connection/proxy error и failover/fail closed;
  проверьте `last_error` в `/admin/providers` и doctor. Пароль не должен
  попадать в логи — используйте percent-encoding для спецсимволов.
- `socks5` и `socks5h` в текущем httpx/httpcore передают доменное имя
  SOCKS5-прокси: DNS разрешается на стороне прокси для обоих вариантов. Если
  нужен локальный DNS, текущая реализация этого не обещает.
- `407` через SOCKS5 — это ответ **upstream** внутри уже установленного
  туннеля, а не ошибка auth SOCKS5-прокси. Шлюз возвращает его вызывающему и не
  штрафует SOCKS endpoint. Ошибка SOCKS-auth приходит как connection/proxy error,
  а не как `407`.
- Browser SOCKS5 в phase 2 сознательно не реализован: Playwright умеет SOCKSv5,
  но browser-egress интеграция шлюза использует только HTTP(S)
  (trusted-proxy/cookies policy). Не включайте `egress_browser=true` с socks-only
  пулом; HTTP-транспорты при этом SOCKS5 поддерживают.

## `FP_PROXY_MODE=... requires at least one proxy URL`

`FP_PROXY_MODE=egress` или `all` без `FP_PROXY_URLS`. На старте `Settings`
падает с этой ошибкой, а `freeproxy-doctor` показывает ERROR. Задайте хотя бы
один URL (несколько — через запятую или перевод строки) или верните
`FP_PROXY_MODE=off`.

## `private or local address rejected`

При `FP_PROXY_ALLOW_PRIVATE=false` запрещены:

- literal non-global адреса (loopback/private/CGNAT/link-local/reserved/
  multicast/unspecified);
- `localhost`;
- DNS-ответы с приватными адресами.

При старте пула шлюз не запустится. Doctor пишет:

- `FP_PROXY_URLS contains a private or local proxy address` — для literal
  адресов;
- `resolves to a private or local address` — после DNS-проверки hostname
  endpoints (как при startup).

Если DNS не разрешается, doctor даёт WARNING: startup сам пометит endpoint
failed. С `--no-network` DNS-проверка пропускается. При `FP_PROXY_MODE=off` эта
проверка не блокирует запуск: пул не создаётся.

Для локального WARP/сайдкара это ожидаемо: включайте
`FP_PROXY_ALLOW_PRIVATE=true` только если прокси действительно доверенный и
локальный. Для публичного VPS оставьте `false`.

## `407 Proxy Authentication Required`

Сначала определите, откуда пришёл `407`:

- **HTTP(S)-прокси** отклонил логин/пароль. Проверьте credentials в
  `FP_PROXY_URLS` и их percent-encoding (`@` → `%40`, `:` → `%3A`), срок
  действия учётной записи и allowlist по IP шлюза. Пул закрывает такой ответ,
  помечает endpoint через `mark_failure("HTTP 407")` и, если тело запроса
  replayable, пробует следующий прокси; не-replayable запрос завершается fail
  closed без direct-fallback. Для HTTPS-target `407` на `CONNECT` приходит как
  `httpx.ProxyError` и тоже помечает endpoint unhealthy. Если origin вернул
  `407` внутри уже установленного HTTPS-туннеля, пул тоже считает это proxy
  failure: origin-`407` и proxy-`407` нельзя надёжно различить после `CONNECT`,
  а fail closed безопаснее, чем принять сомнительный ответ.
- **SOCKS5 handshake/auth failure** — это не HTTP `407`, а
  `httpx.ProxyError`/connection error. Он обрабатывается общим
  failover/fail-closed путём и не создаёт origin-ответ `407`.
- **`407` через SOCKS5-туннель** — это ответ **upstream** внутри уже
  установленного туннеля. Шлюз возвращает его клиенту, не закрывает ответ, не
  штрафует SOCKS endpoint и не делает failover. Не меняйте
  `FP_PROXY_ALLOW_PRIVATE` и не считайте такой `407` ошибкой auth SOCKS5.

Пассивные read/write/timeout (кроме connect) и `RemoteProtocolError` также
учитываются, но сам запрос не повторяется: upstream мог его получить. Ошибка
чтения/закрытия тела уже полученного ответа (обрыв или таймаут после заголовков,
включая SSE) также помечает endpoint unhealthy, но запрос не повторяется.

## `invalid FP_PROXY_URLS`

Каждый entry должен быть абсолютным `http://`, `https://`, `socks5://` или
`socks5h://` URL:

- без path (пустой path и `/` допустимы), query и fragment;
- порт `1..65535`;
- credentials не должны содержать управляющих символов.

Default-порты: `80`/`443`/`1080`/`1080`. Сообщение называет только номер entry и
причину, без самого URL и пароля. Проверьте запятые/переводы строк и схему
(`socks4` не поддерживается; для browser egress нужен http(s)).

## Qwen/Arena: WAF после смены IP

Новый IP прокси может быть уже помечен Cloudflare/Aliyun WAF. В этом случае
chat отвечает challenge/`403`/`503 upstream_waf_blocked`.

HITL-проверка `freeproxy-verify` открывает браузер **напрямую**, поэтому:

- проверка может пройти с прямого IP, а последующий gateway-браузер через
  прокси снова получит challenge;
- cookies/сессия могут быть привязаны к IP, возможен конфликт IP-сессии.

При проблемах временно уберите `egress_browser` (или оба egress-флага) у
Qwen/Arena, перезапустите шлюз и пройдите проверку в обычном режиме. Не
повторяйте запросы в цикле: это продлевает WAF-блокировку.

## Почему нельзя использовать публичные прокси

Бесплатные списки (ProxyScrape и аналоги) не интегрированы. Их операторы видят
метаданные трафика, могут блокировать запросы, менять IP и логировать
соединения; такие адреса часто уже в блоклистах upstream. Для chat-трафика с
токенами и cookies это недопустимый риск. Используйте только собственные или
явно доверенные прокси с авторизацией.
