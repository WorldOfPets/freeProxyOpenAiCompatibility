# Egress-прокси (opt-in пул)

FreeProxyAPI направляет трафик выбранных провайдеров через **пул доверенных HTTP(S)- и SOCKS5-прокси**. По умолчанию выключен (`FP_PROXY_MODE=off`), включается opt-in; коротко — [TL;DR](#tldr). SOCKS5 — только для HTTP-транспортов; browser egress Playwright в phase 2 — только HTTP(S).

## TL;DR

- **Когда/как:** WAF режет прямой IP при рабочих токенах, или нужны egress с VPS/корпоративного прокси и разные прокси
  провайдерам, без `HTTP_PROXY`/`HTTPS_PROXY`. Задайте `FP_PROXY_URLS` и `FP_PROXY_MODE=egress|all` в `.env`,
  `"egress_proxy": true` в `config/providers.json`, перезапустите — [«Быстрый старт»](#быстрый-старт).
- **Флаги** ([providers.md](providers.md#egress-прокси-opt-in)):
  - `egress_proxy: true` — HTTP chat/completions; в `all` ещё models/health/discovery и catalog HTTP Arena.
  - `egress_browser: true` — Playwright `native: qwen`/`arena` (страница, fetch, localStorage, WAF/Cloudflare); требует `egress_proxy: true` и HTTP(S)-endpoint, иначе ошибка конфигурации; без флага браузер идёт с `--no-proxy-server`.
  - `egress_allow_hosts` — allowlist: список = default deny, `null`/нет поля = всё, `[]` = ошибка; несовместим с `egress_browser: true`, запрещён для Qwen — [детали](#allowlist-назначений).
  - `egress_region` — метка из `FP_PROXY_REGIONS` (не GeoIP) — [детали](#регионы).
- **Fail closed:** без здоровых прокси opted-in провайдер отвечает ошибкой, direct-fallback нет; alias fallback работает (не opted-in target — direct).
- **Auth/verification вне пула:** `freeproxy-auth`, `freeproxy-verify`, OAuth endpoint GigaChat, установка CA; CLI-браузер — `--no-proxy-server`, `freeproxy-auth login --cdp-url` — ручное исключение — [детали](#authverification-что-покрывает-egress).
- **Окружение:** пул не связан с `HTTP_PROXY`/`HTTPS_PROXY`; HTTP-клиенты — `trust_env=False`, браузеры без opt-in — `--no-proxy-server`. Пул **не** обходит captcha, WAF, лимиты и ToS и не анонимизирует: upstream видит IP прокси и может связать его с аккаунтом.

> [!CAUTION]
> **Статус: экспериментальная функция.** Автотесты покрывают конфигурацию, fail closed, redaction и mock/local-proxy, но не заменяют ручной e2e с доверенным прокси, Chrome/Chromium и реальными аккаунтами. Не включайте в production до чек-листа ниже.

> [!NOTE]
> **Миграция с phase 1.** `egress_proxy: true` больше не включает браузер Qwen/Arena; добавьте `"egress_browser": true`, иначе браузер пойдёт напрямую, а HTTP control/catalog останется в пуле.

## Auth/verification: что покрывает egress

`freeproxy-auth`, `freeproxy-verify`, OAuth endpoint GigaChat и установка CA — вне пула. CLI при запуске Chrome/Playwright передаёт `--no-proxy-server`; `egress_browser` управляет только браузером шлюза Qwen/Arena.

- **Прямой IP работает** — отключите egress (`FP_PROXY_MODE=off`): auth и chat direct.
- **Login через прокси** — авторежима нет; Chrome с прокси и CDP:

  ```bash
  chrome --proxy-server=http://proxy.example:3128 --remote-debugging-port=9222
  uv run freeproxy-auth login <provider> --cdp-url http://127.0.0.1:9222
  ```

  У `freeproxy-verify` флага `--cdp-url` нет. См. [auth.md](auth.md#уже-запущенный-chrome).
- **`egress_browser=true`, login direct** — IP-mismatch: cookies привязаны к прямому IP, chat с IP прокси → WAF/Cloudflare. Так же у GLM/DeepSeek с `egress_proxy=true` без ручного `--cdp-url`.

## Безопасность и предупреждения

> [!WARNING]
> Прокси должен быть доверенным: через него проходят токены и cookies в заголовках. Не используйте публичные, бесплатные или чужие прокси.

- **Прокси видит** `host:port`, время/объём запросов, может блокировать. TLS защищает HTTPS, но chat GLM/DeepSeek/GigaChat и
  браузер Qwen/Arena передают токены/cookies в заголовках; при `egress_browser=true` прокси видит всю сессию (cookies,
  localStorage, WAF/Cloudflare) — риск блокировки/логирования/подмены при ослабленном TLS; при `egress_browser=false` браузер идёт
  с `--no-proxy-server`.
- **TLS обязателен.** GigaChat с `egress_proxy` запрещён при `GIGA_VERIFY_SSL=false` (шлюз не стартует, doctor ERROR — MITM для
  OAuth-токена). Generic HTTP с `egress_proxy: true` требует `https://` в `base_url`, `models_url`, `health_check_url`; `giga` — в
  `GIGA_BASE_URL` (OAuth endpoint всегда direct); иначе шлюз не стартует.
- **Credentials только в `FP_PROXY_URLS`:** `SecretStr`, не в логах, `freeproxy-status` и админке; в `/admin/*` — `safe_url` без userinfo. Не коммитьте `.env`, не дублируйте пароль в `config/providers.json`.
- **Приватные адреса запрещены по умолчанию:** `FP_PROXY_ALLOW_PRIVATE=false` блокирует literal non-global (loopback/private/CGNAT/link-local/reserved/multicast/unspecified) и DNS-ответы с ними; `true` — только для доверенного локального sidecar (WARP).
- **Один пул:** общий `FP_PROXY_URLS`; HTTP выбирает HTTP(S)/SOCKS5, browser — только HTTP(S); sticky scope раздельный → в mixed-пуле разные endpoints/IP.
- **Инфраструктура:** свой VPS (Squid/3proxy с auth и firewall/allowlist по IP шлюза, валидный сертификат для `https://`, не в
  интернет), локальный WARP с `FP_PROXY_ALLOW_PRIVATE=true` или разрешённый политикой VPN/прокси организации. Публичные списки
  (ProxyScrape и т.п.) запрещены: оператор видит метаданные, возможны блокировка/подмена, нестабильные IP, нет auth, блоклисты,
  WAF, риск для аккаунтов и ToS; автоимпорта нет.

Общие правила — [SECURITY.md](../SECURITY.md).

## Статус и обязательная ручная проверка

Непроверенный пункт оставляет функцию экспериментальной; автотесты не заменяют e2e.

- [ ] **HTTP(S)/SOCKS5-прокси:** TLS/auth, `CONNECT`/handshake, отказ неверных credentials.
- [ ] **WARP/sidecar:** `FP_PROXY_ALLOW_PRIVATE=true` только для локального доверенного прокси.
- [ ] **Chrome/Chromium Qwen/Arena:** первый запуск, WAF/Cloudflare/Aliyun, смена IP, профиль; `freeproxy-verify` всегда direct.
- [ ] **Browser egress:** `"egress_browser": true`, cookies/localStorage допустимы через прокси.
- [ ] **ToS:** провайдер и прокси-оператор разрешают трафик; без публичных списков.
- [ ] **GigaChat:** OAuth direct, TLS/CA bundle валиден, chat через прокси.
- [ ] **SSE/rate limits:** длинные ответы, обрыв, таймауты, cleanup; один клиентский запрос — один раз, failover без дубля upstream.
- [ ] **Fail closed:** прокси остановлены — direct-запросов нет; alias только на не opted-in target.
- [ ] **Allowlist:** непокрытый upstream host (chat, models, health, refresh, catalog) → `403 egress_destination_denied`, без direct/штрафа прокси; doctor без ERROR/WARNING.
- [ ] **SOCKS5 e2e:** handshake, auth, CONNECT, SSE (`socks5`/`socks5h`); `egress_browser=true` с socks-only не стартует; mixed pool даёт browser HTTP(S).
- [ ] **HTTPS через SOCKS:** TLS и `FP_GIGA_CA_BUNDLE`/кастомный CA; неверный CA отвергается, `verify` не отключается.
- [ ] **Админка/CLI без credentials:** `/admin/status`, `/admin/providers`, `freeproxy-status`, `freeproxy-doctor`.
- [ ] **Без публичных/бесплатных прокси:** токены/cookies только через свой доверенный прокси.

## Быстрый старт

1. Возьмите доверенный HTTP(S)- или SOCKS5-прокси (VPS, WARP, корпоративный egress); для `egress_browser=true` нужен HTTP(S).
2. Пропишите `.env` (права `0600`):

   ```dotenv
   FP_PROXY_URLS=http://proxy1.example:3128,http://proxy2.example:3128
   FP_PROXY_MODE=egress
   FP_PROXY_REGIONS={"http://proxy1.example:3128": "eu", "http://proxy2.example:3128": "us"}
   # Только для локального доверенного sidecar:
   # FP_PROXY_ALLOW_PRIVATE=true
   ```

   Auth в URL: `http://user:password@proxy1.example:3128` (`@` → `%40`, `:` → `%3A`). SOCKS5: `socks5://user:password@socks.example:1080,http://proxy.example:3128`.
3. В `config/providers.json` (или `FP_PROVIDERS_FILE`) добавьте флаги:

   ```json
   {"id": "glm", "egress_proxy": true, "egress_allow_hosts": ["glm.example.com"]}
   ```

`egress_allow_hosts` необязателен (без него всё; `[]` — ошибка) — [детали](#allowlist-назначений). `"egress_region": "eu"`
ограничивает прокси меткой; без здорового endpoint'а — fail closed — [детали](#регионы). Qwen/Arena browser:
`"egress_proxy": true, "egress_browser": true` (только `native: qwen`/`arena`, HTTP(S)-endpoint в пуле и регионе; socks-only —
ошибка старта). Без флагов браузер и провайдер — direct (`--no-proxy-server`).
4. Перезапустите шлюз (`Settings` и реестр читаются при старте).
5. Проверьте:

   ```bash
   uv run freeproxy-doctor
   uv run freeproxy-status
   curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/providers
   ```

   Без `FP_ADMIN_API_KEY` админка отвечает `403`, пока не включён `FP_LOCAL_UI=1` (GET только с loopback). `freeproxy-doctor` не проверяет сетевую доступность прокси; `freeproxy-check` шлёт реальный chat в шлюз и учитывает пул.

## Режимы

| Тип трафика | `off` | `egress` | `all` |
|---|---|---|---|
| HTTP chat/completions у провайдера с `egress_proxy: true` | напрямую | через пул | через пул |
| HTTP-транспорт через SOCKS5 endpoint | напрямую | через пул | через пул |
| Qwen/Arena browser через SOCKS5 | не реализован в phase 2 | не реализован в phase 2 | не реализован в phase 2 |
| `GET /models`, discovery и health generic HTTP-провайдера с opt-in | напрямую | напрямую | через пул |
| Qwen/Arena browser при `egress_browser: true` | напрямую | через пул | через пул |
| Qwen/Arena browser при `egress_browser: false` | напрямую (`--no-proxy-server`) | напрямую (`--no-proxy-server`) | напрямую (`--no-proxy-server`) |
| Arena catalog HTTP при `egress_proxy: true` | напрямую | напрямую | через пул |
| HTTP-запрос на хост вне `egress_allow_hosts` | напрямую | fail closed (`403`) | fail closed (`403`) |
| GigaChat OAuth, `freeproxy-auth`, `freeproxy-verify`, captcha, login, CA | вне пула | вне пула | вне пула |

- `off` (по умолчанию): пул не создаётся даже с `FP_PROXY_URLS`, флаги провайдеров не проверяются; но `Settings` валидирует `FP_PROXY_URLS` и `FP_PROXY_REGIONS` — невалидный URL/ключ/тег роняет запуск даже при `off` (fail-fast).
- `egress` — только chat/completions (Qwen/Arena — весь браузер при `egress_browser=true`: Playwright не выбирает прокси на запрос); `all` — плюс models/health/discovery generic и catalog Arena.
- `/admin/*` локальные, пул не применяется. `freeproxy-check` — клиент шлюза (обычная маршрутизация); `freeproxy-auth`/`freeproxy-verify` мимо пула; CLI-браузер — `--no-proxy-server`; `--cdp-url` только у `freeproxy-auth login`.

## Allowlist назначений

`egress_allow_hosts` ограничивает хосты провайдера через прокси: скомпрометированный upstream URL не уведёт трафик и токены на чужой хост.

### Семантика

| Значение | Поведение |
|---|---|
| поле отсутствует или `null` | разрешены все хосты (обратная совместимость) |
| непустой список | **default deny**: через пул разрешены только перечисленные хосты |
| `[]` | ошибка конфигурации; «разрешить всё» — `null` или отсутствие поля |

- Без `egress_proxy: true` или с `egress_browser: true` — ошибка конфигурации (шлюз не видит browser-трафик); для browser egress — `egress_browser: false` или ACL прокси.
- **Qwen: запрещён** (`native: qwen` + `egress_allow_hosts` — ошибка конфигурации).
- **Arena: частичный:** при `egress_browser: false` только catalog HTTP в `FP_PROXY_MODE=all`; в `egress` — no-op (doctor предупреждает); browser chat direct, нужен ACL прокси.

### Формат записи

- **DNS host** (`chat.example.com`): регистр не важен, финальная точка нормализуется (`Chat.Example.COM.` → `chat.example.com`).
- **Wildcard только ведущий:** `*.example.com` — поддомены, не apex `example.com`; `*` в середине, `*.` без домена, `foo.*.example.com` запрещены.
- **IP literal:** IPv6 со скобками/без, канонически сжато без скобок (`2001:db8::1`); IPv4 — `192.0.2.10`.
- **IDNA:** Unicode → punycode (`пример.рф` → `xn--e1afmkfd.xn--p1ai`, `münchen.de` → `xn--mnchen-3ya.de`), IDNA2008/UTS46.
- **Порт** запрещён и игнорируется: `chat.example.com:443`, `[2001:db8::1]:443` отвергаются при старте.
- Запрещены пустые строки, whitespace/control, scheme (`https://`), path, query, fragment, userinfo (`user:pass@host`), порт, `*` кроме ведущего `*.`; ошибка называет номер записи и причину, значение не эхоится.

### Поведение при запрете

Проверка **до** выбора прокси: прокси не выбирается, запрос не отправляется, direct-fallback запрещён; health/cooldown пула, breaker и метрики ошибок не меняются. Ошибка OpenAI-совместимая (формат — [api.md](api.md#ошибки)):

```json
{"error": {"message": "Egress destination 'denied.example' is not allowed by the provider allowlist", "type": "permission_error", "code": "egress_destination_denied", "param": null, "hint": "Add the destination host to the provider's egress_allow_hosts in config/providers.json, or set egress_allow_hosts to null to allow every host."}}
```

В сообщении только нормализованный хост; URL, userinfo и токены не попадают в ответ и логи. Native (DeepSeek/GLM/GigaChat/Arena)
маппят `EgressDestinationDenied` в `403 egress_destination_denied`, не `upstream_unavailable`; HITL-сессия не открывается. Alias
fallback: разрешающий следующий target работает; все targets policy deny → `403 egress_destination_denied`; смешанные ошибки
(сеть, 5xx, rate limit) → `503 provider_unavailable`. Policy deny не upstream attempt: generic pre-check до provider slot (квота
не расходуется); native — после, breaker/метрики не штрафуются.

### Примеры

- Generic HTTP: `{"id": "glm", "base_url": "https://glm.example.com/v1", "egress_proxy": true, "egress_allow_hosts": ["glm.example.com"]}`. `health_url` делит origin с `base_url`; `models_url`/`health_check_url` на другом хосте добавьте (в `all` они через пул, в `egress` — напрямую).
- Native (DeepSeek): `"egress_proxy": true, "egress_allow_hosts": ["chat.deepseek.com", "*.deepseek.com"]`. Нужны **все** хосты HTTP-пути (chat, refresh/служебные, model list/catalog): автопроверки нет (`freeproxy-doctor` — WARNING), ошибка — fail closed.
- Arena catalog HTTP (только `all`, `egress_browser: false`): `egress_allow_hosts: ["arena.ai"]`; в `egress` — no-op. Для browser egress уберите allowlist и настройте ACL прокси (шлюз видит только `CONNECT host:port`).

## Регионы

`egress_region` ограничивает провайдера группой прокси. Регион — **метка оператора, не GeoIP** (`eu`, `us`, `college`, `warp`, `home`).

### Настройка

Пометьте прокси в `FP_PROXY_REGIONS` (JSON `safe_url` → тег) и укажите `egress_proxy: true, "egress_region": "eu"`; совмещается с `egress_allow_hosts` и `egress_browser: true`.

```dotenv
FP_PROXY_REGIONS={"http://proxy1.example:3128": "eu", "http://proxy2.example:3128": "us"}
```

- ключ — `safe_url` без credentials/path/query/fragment, default-порты нормализуются (`http://proxy.example` = `http://proxy.example:80`); значение — lowercase-тег `^[a-z0-9][a-z0-9_-]{0,31}$`, пробелы срезаются;
- ключ должен быть в `FP_PROXY_URLS`; неизвестный ключ, credentials, конфликтующие дубликаты, невалидный тег — ошибка старта; одинаковый `safe_url` с разными credentials — регион у обоих; `FP_PROXY_REGIONS=` — «регионов нет», не ошибка;
- **Qwen:** требует `egress_browser: true` (иначе ошибка). **Arena:** без browser egress — catalog HTTP в `all`, в `egress` — no-op (doctor предупреждает; с `egress_browser: true` нет).

### Семантика выбора

- Без `egress_region` — любой endpoint; с регионом — только endpoints с этим тегом; нет здорового — fail closed `EgressProxyUnavailable` (обычно `503 provider_unavailable`), без кросс-региона и direct.
- Sticky per `(provider_id, region, browser_only)` (HTTP/browser scope раздельный); health-check не region-aware: общий `FP_PROXY_HEALTH_URL` и период.
- При старте enabled-провайдер с `egress_proxy` и `egress_region` обязан иметь endpoint с тегом, иначе `ConfigurationError` (без credentials); disabled не блокирует; при `FP_PROXY_MODE=off` регион не проверяется, `FP_PROXY_REGIONS` валидируется.
- Один endpoint — один регион; для Qwen allowlist запрещён, для Arena в `all` — только catalog HTTP. GLM:
  `{"id": "glm", "base_url": "https://glm.example.com/v1", "egress_proxy": true, "egress_region": "eu", "egress_allow_hosts": ["glm.example.com"]}`
  ; Qwen/Arena browser: `"egress_proxy": true, "egress_browser": true, "egress_region": "college"`.

## Матрица провайдеров

| Провайдер | HTTP-трафик (`egress_proxy: true`) | Browser (`egress_browser: true`) | Всегда напрямую |
|---|---|---|---|
| GLM / Z.AI (`native: glm`) | completion HTTP только для embedder-транспорта с явным `captcha_param`; шлюз GLM completion по умолчанию не делает | не применимо | token store, login, verification |
| DeepSeek (`native: deepseek`) | создание сессии, PoW-challenge, completion/SSE и cleanup | не применимо | token store, login, verification |
| GigaChat (`native: giga`) | `chat/completions` | не применимо | OAuth token endpoint, CA bundle/download; HITL-сессий нет |
| Generic HTTP / Pollinations | chat; в `all` — ещё models/health/discovery | не применимо | в `egress` — models/health/discovery |
| Qwen (`native: qwen`) | служебный HTTP (models/health считаются локально) | весь Playwright-контекст: страница, WAF/Cloudflare, localStorage-токен, `/api/v2/*`, SSE | `freeproxy-auth`, `freeproxy-verify`, token store |
| Arena (`native: arena`) | catalog HTTP в `all` | весь Playwright-контекст: страница, Cloudflare/reCAPTCHA, SSE | `freeproxy-auth`, `freeproxy-verify` |

При `egress_browser=true` нужен ≥1 HTTP(S)-endpoint в пуле и регионе: socks-only — ошибка старта и doctor ERROR; смешанный пул
может дать разные endpoints/IP. Проксируется весь браузер (`page.evaluate`, челленджи), смена endpoint'а на лету невозможна —
выбор при запуске. У native health/models часто локальные, поэтому `all` для GLM/DeepSeek/GigaChat почти ничего не меняет.

## Переменные окружения

Все `FP_PROXY_*`, дефолты и ограничения — в [configuration.md](configuration.md#egress-прокси). Переменных для browser egress и
allowlist нет: `egress_browser`, `egress_allow_hosts` — только в `config/providers.json`; регионы — `FP_PROXY_REGIONS` и
`egress_region`. Пул один: `FP_PROXY_URLS`, `FP_PROXY_REGIONS`, `FP_PROXY_MODE` общие.

URL — абсолютный `http://`, `https://`, `socks5://` или `socks5h://` без path (пустой и `/` допустимы), query и fragment. Порты по умолчанию: `80` (HTTP), `443` (HTTPS), `1080` (SOCKS5). IPv6 в скобках: `http://[2001:db8::1]:8080`.

**SOCKS5:** только HTTP-транспорты (chat/models/health/catalog, health-check, failover, region/allowlist); auth в URL (
`socks5://user:password@proxy.example:1080`, спецсимволы percent-encode'ьте). В httpx/httpcore `socks5` и `socks5h` **оба передают
доменное имя SOCKS5-прокси**: DNS на прокси, не локально. Browser SOCKS5 не реализован (trusted-proxy/cookies policy):
`egress_browser=true` требует HTTP(S)-endpoint в регионе; socks-only пул — ошибка старта и doctor ERROR.

## Health-check, sticky и fail closed

- При старте: проверка приватных адресов (если `FP_PROXY_ALLOW_PRIVATE=false`) и параллельный первый probe; провал проверки приватного адреса — шлюз не стартует.
- Active probe: `GET FP_PROXY_HEALTH_URL` через прокси, таймаут `FP_PROXY_HEALTH_TIMEOUT_SECONDS`, успех `2xx`/`3xx`, период `FP_PROXY_HEALTH_INTERVAL_SECONDS`.
- Пассивные ошибки: connect/proxy error, timeout/read/write, `RemoteProtocolError`, `407` HTTP-прокси, Chromium-ошибки (
  `ERR_PROXY_CONNECTION_FAILED`, `ERR_TUNNEL_CONNECTION_FAILED`); ошибки Chrome/профиля/WAF и direct-режим не штрафуют. Ошибка
  чтения/закрытия тела после заголовков (включая SSE) → endpoint unhealthy, без повтора запроса.
- **`407` HTTP(S)-прокси — proxy auth failure:** HTTP-target — закрыть ответ, endpoint unhealthy (`HTTP 407`), replayable тело → следующая попытка, иначе fail closed; HTTPS-target `407` на `CONNECT` — `httpx.ProxyError`; origin-`407` в HTTPS-туннеле тоже proxy failure (fail closed безопаснее).
- **`407` через SOCKS5 — ответ upstream:** после CONNECT `407` от origin возвращается клиенту без штрафа и failover; ошибка SOCKS5 handshake/auth — `httpx.ProxyError`/connection error, обычный failover/fail-closed.
- `failures` до `FP_PROXY_FAILURE_THRESHOLD` → unhealthy + cooldown `FP_PROXY_COOLDOWN_SECONDS`; успешные заголовки обновляют
  latency и снимают cooldown, но **не сбрасывают** `failures`/`last_error`; обнуляют только полностью прочитанное тело и успешный
  active probe. После cooldown — одна пробная попытка.
- Sticky per `(provider_id, region, browser_only)`; при сбое — следующий здоровый, опробованные endpoints исключаются; `FP_PROXY_MAX_ATTEMPTS` ограничивает попытки, повтор только для replayable тела (обычный JSON chat), потоковое не переотправляется.
- Нет здоровых прокси — `EgressProxyUnavailable`; Qwen/Arena с `egress_browser: true` → `proxy_unavailable` (клиенту обычно `503 provider_unavailable`). Direct-соединения нет.

## Диагностика

```bash
uv run freeproxy-doctor
uv run freeproxy-status
curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/providers
```

`GET /admin/status` и `GET /admin/providers` содержат объект `egress_proxy`:

```json
{
  "enabled": true, "mode": "egress",
  "endpoints": [{
    "index": 0, "safe_url": "http://proxy.example:8080", "scheme": "http",
    "region": "eu", "healthy": true, "latency_ms": 42.5,
    "failures": 0, "cooldown_remaining": 0.0, "last_error": null
  }]
}
```

- `enabled` — активный пул (`false` при `off`/пустом списке); `mode` — `off`/`egress`/`all`; `safe_url` — `scheme://host:port` без
  userinfo; `scheme` — `http`/`https`/`socks5`/`socks5h`; `region` — метка/`null`; `healthy` — `true`/`false`/`null` (probe не
  завершался); `failures`, `cooldown_remaining`, `last_error` — состояние и безопасная причина без URL/traceback/credentials.
- `/ui/providers`: read-only карточка «Egress-прокси» (режим, healthy/cooldown/unchecked, endpoints, opted-in провайдеры с
  HTTP/browser-политикой, регионом, allowlist). В `providers` (`/admin/providers`, `/admin/status`): `egress_proxy`/
  `egress_browser`, `egress_allow_hosts` (список/`null`), `egress_region` (метка/`null`).
- `freeproxy-status` печатает `Egress proxy`: mode, число валидных URL, `provider_policies` (`id`, `allow_hosts`, `region`,
  `browser`, `auth`), `regions` (`safe_url -> region`), ошибку конфигурации. URL с credentials не выводятся; `safe_url` без
  credentials может печататься; хосты allowlist и регионы — не секрет.

`freeproxy-doctor` проверяет:

- пустой `FP_PROXY_URLS` при `FP_PROXY_MODE != off`; невалидный URL/схема (и при `off`); `egress_proxy: true` при `off`; `FP_PROXY_MODE != off` без opted-in enabled-провайдера;
- private/loopback без `FP_PROXY_ALLOW_PRIVATE` (literal и DNS-ответы; DNS-ошибка — WARNING, endpoint failed; `--no-network` пропускает DNS);
- enabled generic с `egress_proxy=true` и не-HTTPS `base_url`/models/health — ERROR; enabled `giga` + `egress_proxy` при `GIGA_VERIFY_SSL=false` — ERROR (disabled не блокируют);
- WARNING: Qwen/Arena с `egress_proxy` без `egress_browser` (browser direct; Arena — catalog HTTP в `all`); Qwen/Arena с `egress_browser=true` или GLM/DeepSeek с `egress_proxy` (auth/verification direct, возможен IP-mismatch);
- allowlist: generic `base_url` ERROR, `models_url`/`health_check_url` ERROR в `all` и WARNING в `egress`; native и Arena WARNING; Qwen — ошибка конфигурации;
- `FP_PROXY_REGIONS` — ERROR при invalid JSON/не объекте, неизвестном ключе, credentials в ключе, дубликатах, невалидном теге;
- enabled с `egress_region` при `FP_PROXY_MODE != off` без endpoint с тегом — ERROR; `egress_browser=true` без HTTP(S) endpoint в регионе — ERROR; disabled без ERROR; при `off` регион не проверяется, `FP_PROXY_REGIONS` валидируется.

Типовые ошибки — в [troubleshooting/egress.md](troubleshooting/egress.md).

## Ограничения

- Только HTTP-транспорты; PAC/цепочки прокси и browser SOCKS5 не поддерживаются.
- Mixed pool даёт HTTP и browser разные endpoints/IP (sticky раздельный, `browser_only`); в `egress` models/health/discovery direct; Qwen/Arena без `egress_browser` — split IP; Arena в `all` — catalog через прокси, chat direct.
- `socks5`/`socks5h` в httpx/httpcore: DNS на прокси — [«Переменные окружения»](#переменные-окружения). `egress_region` — метка, один endpoint — один регион, без кросс-регионального fallback и direct для region-bound — [«Регионы»](#регионы).
- Playwright проксирует весь browser context, без per-request прокси и failover; без `egress_browser: true` — `--no-proxy-server`. Смена IP может вызвать WAF/Cloudflare; HITL direct → конфликт IP-сессии.
- `egress_allow_hosts` проверяет только хост URL (без порта/path/query/scheme), не резолвит DNS и не сверяет peer IP: DNS rebinding и подмена прокси/резолвера вне модели угроз; это фильтр назначений, не изоляция, browser-трафик не покрывает — [«Allowlist назначений»](#allowlist-назначений).
- Приватные DNS-ответы проверяются на старте, последующая смена DNS/peer IP — нет; нужны доверенные прокси и DNS.
- Half-open после cooldown — одна пробная попытка на провайдера; общий `failures` возможен у нескольких провайдеров (гонки).
- Автотесты — mock и plain-HTTP локальный прокси; реальный HTTPS `CONNECT`, auth-прокси и Chrome — вручную по чек-листу. Состояние пула (health, cooldown, sticky) — в памяти, сбрасывается при перезапуске.
- `FP_PROXY_URLS` с credentials — секрет (не в логи, скриншоты, issue, Git); пул не анонимайзер и не скрывает аккаунт от провайдера.

## Юридические аспекты и ToS

Ответственность — на операторе. Провайдеры могут запрещать автоматизацию, VPN/прокси, датацентровые IP или обход региональных
ограничений — грозит блокировкой аккаунта. Не используйте прокси для обхода лимитов, captcha, WAF или блокировок, не направляйте
чужие аккаунты и инфраструктуру; соблюдайте законы, договоры и политику организации. Browser egress повышает риск: через прокси
проходит вся сессия Qwen/Arena (cookies, localStorage, WAF/Cloudflare). Шлюз не автоматизирует обход, не подключает сторонние
captcha-сервисы, не проверяет ToS автоматически и не логирует URL/credentials прокси (прокси-оператор может вести свои логи).

## Связанные документы

- [README](../README.md) — быстрый старт и обзор.
- [architecture.md](architecture.md) — место `egress.py` в потоке запроса.
- [troubleshooting.md](troubleshooting.md) — ошибки egress и команды проверки.
- [verification.md](verification.md) — HITL и прямое подключение браузера.
- [providers.md](providers.md) — нативные провайдеры и их транспорт.
- [api.md](api.md) — поля `egress_proxy`/`egress_browser` в админке.
- [.env.example](../.env.example) — шаблон переменных `FP_PROXY_*`.
