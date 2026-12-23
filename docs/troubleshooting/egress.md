# Egress-прокси

Экспериментально; production-чек-лист: [egress-proxy.md](../egress-proxy.md#статус-и-обязательная-ручная-проверка). Пул `FP_PROXY_*` opt-in, по умолчанию выключен.

Проверка:

```bash
uv run freeproxy-doctor
uv run freeproxy-status
curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/providers
```

Без `FP_ADMIN_API_KEY`: `403`, пока не включён `FP_LOCAL_UI=1` (GET loopback). Матрица трафика/безопасность: [egress-proxy.md](../egress-proxy.md).

## `proxy_unavailable` / все прокси unhealthy

Qwen/Arena (`egress_browser=true`): нет здорового endpoint: `proxy_unavailable`, на alias обычно `503 provider_unavailable`.

`/admin/providers`: `egress_proxy.endpoints`: `healthy`, `failures`, `cooldown_remaining`, `last_error`. Проверьте: `FP_PROXY_MODE` не
`off`, URL заданы; `FP_PROXY_HEALTH_URL` доступен **через прокси** (провайдер может блокировать `1.1.1.1`); прокси отвечает отсюда и
принимает credentials; `last_error` (`timeout`, `connect error`, `proxy error`, `HTTP 407`, ...); `cooldown_remaining`: ждать или исправить
причину/перезапустить шлюз.

Direct-fallback для opted-in нет. Прямое: `FP_PROXY_MODE=off` (или убрать `egress_proxy`/`egress_browser`), перезапуск.

## `egress_destination_denied` / allowlist не пускает upstream

`egress_proxy=true` + непустой `egress_allow_hosts`: default deny. `403` с `"type": "permission_error"`, `"code": "egress_destination_denied"`: блок **до** выбора прокси; direct fallback/штрафа прокси нет; в сообщении нормализованный хост.

**Что сделать:** добавить хост в `egress_allow_hosts` провайдера (`config/providers.json`);
поддомены `*.example.com`; apex `example.com` wildcard не покрывает;
`"egress_allow_hosts": null`/без поля: разрешить всё; `[]`: ошибка конфигурации;
`uv run freeproxy-doctor`: generic сверяет `base_url`/models/health с allowlist; native: WARNING (хосты скрыты);
`egress_allow_hosts` несовместим с `egress_browser: true`: destination ACL на прокси, allowlist убрать;
`native: qwen`: allowlist запрещён (chat только в браузере); шлюз не стартует: ACL прокси;
`native: arena`: allowlist только на catalog HTTP в `FP_PROXY_MODE=all`; в `egress` не ограничивает, browser chat всегда direct: ACL прокси; doctor предупреждает об обеих ситуациях.

Alias из targets: запрет одного сменяется успехом следующего. `403 egress_destination_denied`: все targets запрещены/недоступны; смешанные ошибки: `503 provider_unavailable`. Пул здоров: смотреть `egress_proxy.endpoints` и `egress_allow_hosts` в `/admin/providers`, не `last_error`.

## `egress_region` / нет прокси в регионе

Провайдер с `egress_region`: только endpoints с **точно этим** тегом `FP_PROXY_REGIONS`; без региона/чужие не подходят. Кросс-регионального/direct fallback нет; без здорового прокси обычно `503 provider_unavailable`.

ключ `FP_PROXY_REGIONS`: `safe_url` без credentials/path/query/fragment (`http://proxy.example:3128`); default-порты нормализуются;
тег провайдера = тег `FP_PROXY_REGIONS` после lowercase/strip; `eu` ≠ `us`, `EU `/`europe` не матчатся;
endpoints региона есть в `FP_PROXY_URLS`; unknown key: ошибка старта;
`requires egress region` на старте: тег хотя бы одному прокси или убрать `egress_region`;
`freeproxy-doctor`: ERROR для unknown key/invalid tag/отсутствующего региона; `freeproxy-status` печатает карту `regions` и регион в `provider_policies`;
регион: метка, не GeoIP; страна прокси не проверяется; ошибка метки: fail closed.

`FP_PROXY_MODE=off`: `egress_region` не действует (warning про игнорируемый egress); `FP_PROXY_REGIONS` валидируется на старте, как `FP_PROXY_URLS` (stale/неизвестный ключ/тег уберите).

## Egress включён, но Qwen/Arena login/verification идут напрямую

**By design**: `freeproxy-auth`/`freeproxy-verify`: отдельные CLI, без пула; Chrome/Playwright с `--no-proxy-server`. `--cdp-url` у `freeproxy-auth login`: ручной внешний Chrome. `egress_browser` управляет браузером шлюза Qwen/Arena.

Проверка: `uv run freeproxy-status --json`: `egress_proxy.provider_policies[]` opted-in провайдера `"auth": "direct"`; `/ui/settings` →
«Дополнительно»: read-only «Прокси для браузера» (режим, endpoints; provider auth policy hints там нет); `uv run freeproxy-doctor`: WARNING «auth and verification stay direct» при активном пуле; `/admin/providers`: `egress_proxy`/`egress_browser` (поля `auth` нет).

Действия: прямой IP: убрать `egress_proxy`/`egress_browser` у Qwen/Arena (или `FP_PROXY_MODE=off`), перезапуск; login через
прокси: авто-egress auth нет, Chrome с `--proxy-server` + `freeproxy-auth login <provider> --cdp-url` (у `freeproxy-verify` флага
нет); после смены IP WAF/Cloudflare: раздел WAF ниже.

## Qwen/Arena egress не работает

`"egress_proxy": true` без `"egress_browser": true` браузер не проксирует (`--no-proxy-server`): chat Qwen и browser-сессия Arena с прямого IP; у Arena через пул только catalog HTTP в `all` (возможен split IP).
`"egress_browser": true` требует `"egress_proxy": true` и только `native: qwen`/`native: arena`; иначе ошибка конфигурации на старте.
`freeproxy-doctor`: WARNING для Qwen/Arena с `egress_proxy=true`, `egress_browser=false` при активном пуле.
**Qwen + `egress_region`:** нужен `egress_browser=true`, иначе шлюз не стартует (chat browser-only).
**Arena + `egress_region` без browser egress:** в `egress` регион не действует (catalog/браузер direct), в `all` только catalog HTTP; chat direct. Doctor: WARNING + hint про `egress_browser=true`/ACL прокси. С browser egress регион применяется к браузеру.
`/admin/providers`: `egress_proxy`, `egress_browser`, `egress_region` по провайдерам.

## SOCKS5: browser не стартует / auth / DNS

`socks5://`/`socks5h://`: только HTTP-транспорты. При `egress_browser=true` в пуле и регионе провайдера нужен хотя бы один `http://`/`https://` endpoint.
Socks-only пул: `ConfigurationError` на старте, ERROR в doctor. Mixed pool: HTTP через SOCKS5, browser через HTTP(S); отдельный sticky scope, разные endpoints/IP: норма.
Auth в URL: `socks5://user:password@proxy.example:1080`. Неверные credentials: connection/proxy error, failover/fail closed, `last_error` в `/admin/providers` и doctor; пароль не в логах, спецсимволы: percent-encoding.
`socks5`/`socks5h` в httpx/httpcore передают домен SOCKS5-прокси: DNS на стороне прокси; локальный DNS не обещается.
`407`/auth failure через SOCKS5: см. раздел `407`.
Browser SOCKS5 в phase 2 не реализован (trusted-proxy/cookies policy); не включайте `egress_browser=true` с socks-only пулом.

## `FP_PROXY_MODE=... requires at least one proxy URL`

`FP_PROXY_MODE=egress`/`all` без `FP_PROXY_URLS`: `Settings` падает на старте, doctor: ERROR. Задайте URL (запятая/перевод строки) или `FP_PROXY_MODE=off`.

## `private or local address rejected`

`FP_PROXY_ALLOW_PRIVATE=false`: запрет literal non-global адресов (loopback/private/CGNAT/link-local/reserved/multicast/unspecified),
`localhost`, DNS-ответов с приватными адресами; при старте пула шлюз не стартует. Doctor:
`FP_PROXY_URLS contains a private or local proxy address` (literal); `resolves to a private or local address` (после DNS-проверки hostname endpoints).

DNS не разрешается: doctor WARNING, startup: endpoint failed. `--no-network` пропускает DNS-проверку. `FP_PROXY_MODE=off`: проверка не блокирует запуск (пул не создаётся). Локальный WARP/сайдкар: `FP_PROXY_ALLOW_PRIVATE=true` только для доверенного прокси; публичный VPS: `false`.

## `407 Proxy Authentication Required`

**HTTP(S)-прокси** отклонил логин/пароль: credentials в `FP_PROXY_URLS`, percent-encoding (`@`=`%40`, `:`=`%3A`), срок аккаунта, IP-allowlist шлюза.
Пул помечает endpoint unhealthy (`HTTP 407`); replayable тело: следующий прокси, не-replayable: fail closed без direct fallback.
HTTPS-target `407` на `CONNECT`: `httpx.ProxyError`, endpoint unhealthy. Origin-`407` в HTTPS-туннеле: proxy failure (после `CONNECT` не различить; fail closed безопаснее).
**SOCKS5 handshake/auth failure**: не `407`, а `httpx.ProxyError`/connection error; общий failover/fail-closed.
**`407` через SOCKS5-туннель**: ответ **upstream**; шлюз возвращает его, endpoint не штрафует, failover нет. `FP_PROXY_ALLOW_PRIVATE` не менять; это не ошибка auth SOCKS5.

Пассивные read/write/timeout (кроме connect) и `RemoteProtocolError` учитываются, но запрос не повторяется (upstream мог его получить). Ошибка чтения/закрытия тела (обрыв/таймаут после заголовков, включая SSE): endpoint unhealthy, без повтора.

## `invalid FP_PROXY_URLS`

Entry: абсолютный `http://`/`https://`/`socks5://`/`socks5h://` URL без path (пустой/`/` можно), query, fragment; порт `1..65535`;
credentials без управляющих символов. Default-порты: `80`/`443`/`1080`/`1080`. Сообщение: номер entry и причина, без URL/пароля. Проверьте
запятые/переводы строк/схему (`socks4` не поддерживается; browser egress: http(s)).

## Qwen/Arena: WAF после смены IP

Новый IP может быть помечен Cloudflare/Aliyun WAF: challenge/`403`/`503 upstream_waf_blocked`. `freeproxy-verify` открывает браузер
**напрямую**, шлюз через прокси снова получит challenge; cookies/сессия могут быть привязаны к IP (конфликт). При проблемах:
убрать `egress_browser` (или оба egress-флага) у Qwen/Arena, перезапуск, проверка. Цикл повторов продлевает
WAF-блокировку.

## Почему нельзя использовать публичные прокси

Публичные списки (ProxyScrape и аналоги) не интегрированы: операторы видят метаданные, логируют соединения, блокируют запросы, меняют IP; блоклисты upstream; риск токенов/cookies. Только свои/доверенные прокси с авторизацией.
