# Egress-прокси (opt-in пул)

FreeProxyAPI направляет трафик выбранных провайдеров через **управляемый пул доверенных HTTP(S)- и SOCKS5-прокси**. По умолчанию выключен (`FP_PROXY_MODE=off`), включается явным opt-in. SOCKS5 — только для HTTP-транспортов; browser egress Playwright в phase 2 только HTTP(S).

## TL;DR

- **Когда:** прямой IP режется WAF при рабочих токенах; нужен стабильный egress с VPS/корпоративного прокси; провайдерам — разные прокси; нужен явный egress без `HTTP_PROXY`/`HTTPS_PROXY`. **Как:** `FP_PROXY_URLS` и `FP_PROXY_MODE=egress|all` в `.env`, `"egress_proxy": true` в `config/providers.json`, перезапуск — см. [«Быстрый старт»](#быстрый-старт).
- **Флаги провайдера:**
  - `egress_proxy: true` — HTTP-транспорт: chat/completions; в `all` ещё
    models/health/discovery и catalog HTTP Arena.
  - `egress_browser: true` — только Playwright `native: qwen`/`arena` (страница,
    fetch, localStorage, WAF/Cloudflare); требует `egress_proxy: true` и
    HTTP(S)-endpoint в пуле, иначе ошибка конфигурации. Без флага браузер идёт с
    `--no-proxy-server`.
  - `egress_allow_hosts` — allowlist HTTP-назначений: список = default deny,
    `null`/нет поля = всё, `[]` = ошибка; несовместим с `egress_browser: true`,
    запрещён для Qwen ([детали](#allowlist-назначений)).
  - `egress_region` — метка из `FP_PROXY_REGIONS` (не GeoIP; [детали](#регионы)).
- **Fail closed:** без здоровых прокси opted-in провайдер отвечает ошибкой, не уходит напрямую; alias fallback работает (не opted-in target — direct).
- **Auth/verification вне пула:** `freeproxy-auth`, `freeproxy-verify`, OAuth endpoint GigaChat, установка CA; CLI-браузер — `--no-proxy-server`, `freeproxy-auth login --cdp-url` — ручное исключение. См. [«Auth/verification: что покрывает egress»](#authverification-что-покрывает-egress).
- **Окружение:** пул не связан с `HTTP_PROXY`/`HTTPS_PROXY`; HTTP-клиенты — `trust_env=False`, браузеры без browser-opt-in — `--no-proxy-server`.

> [!CAUTION]
> **Статус: экспериментальная функция.** Автотесты покрывают конфигурацию, fail closed, redaction и mock/local-proxy, но не заменяют ручной e2e с доверенным прокси, Chrome/Chromium и реальными аккаунтами. Не включайте в production до чек-листа ниже.

> [!NOTE]
> **Миграция с phase 1.** `egress_proxy: true` больше не включает браузер Qwen/Arena; добавьте `"egress_browser": true`, иначе браузер пойдёт напрямую, а HTTP control/catalog останется в режиме пула.

## Auth/verification: что покрывает egress

`freeproxy-auth`, `freeproxy-verify`, OAuth endpoint GigaChat и установка CA — не часть пула. CLI при запуске Chrome/Playwright передаёт `--no-proxy-server`; `egress_browser` управляет только gateway-браузером Qwen/Arena.

- **Прямой IP работает** — отключите egress (или `FP_PROXY_MODE=off`): auth и chat direct.
- **Login через прокси** — автоматического режима нет; запустите Chrome с прокси и CDP:

  ```bash
  chrome --proxy-server=http://proxy.example:3128 --remote-debugging-port=9222
  uv run freeproxy-auth login <provider> --cdp-url http://127.0.0.1:9222
  ```

  У `freeproxy-verify` флага `--cdp-url` нет. См. [auth.md](auth.md#уже-запущенный-chrome).
- **`egress_browser=true`, login direct** — IP-mismatch: cookies привязаны к прямому IP, chat с IP прокси → WAF/Cloudflare. Так же у GLM/DeepSeek с `egress_proxy=true` без ручного `--cdp-url`.

## Зачем и когда использовать

Пул нужен, когда upstream важно видеть другой исходящий IP: прямой IP заблокирован WAF при рабочих токенах; нужно присутствие с VPS/корпоративного egress; провайдерам — разные прокси; нужен явный egress без глобальных env. Пул **не** обходит captcha, WAF, лимиты и ToS и не анонимизирует: upstream видит IP прокси и может связать его с аккаунтом.

## Безопасность и предупреждения

> [!WARNING]
> Прокси должен быть доверенным: через него проходят токены и cookies в заголовках. Не используйте публичные, бесплатные или чужие прокси.

- **Прокси видит** назначение (`host:port`), время и объём запросов, может
  блокировать. HTTPS зашифрован при проверке TLS, но chat-запросы
  GLM/DeepSeek/GigaChat и браузер Qwen/Arena содержат токены/cookies в
  заголовках.
- **Browser egress.** При `egress_browser=true` прокси видит всю сессию
  Qwen/Arena (cookies, localStorage, WAF/Cloudflare); возможны блокировка,
  логирование метаданных или подмена при ослабленном TLS. При
  `egress_browser=false` браузер стартует с `--no-proxy-server`.
- **TLS-проверка обязательна.** GigaChat с `egress_proxy` запрещён при
  `GIGA_VERIFY_SSL=false`: шлюз не стартует, doctor ERROR (прокси мог бы стать
  MITM для OAuth-токена).
- **Только HTTPS для секретов.** Generic HTTP с `egress_proxy: true` обязан
  иметь `https://` в `base_url`, `models_url`, `health_check_url`; `giga` — в
  `GIGA_BASE_URL` (OAuth endpoint всегда direct). Иначе шлюз не стартует.
- **Credentials только в `FP_PROXY_URLS`.** `SecretStr`, не печатаются в логах,
  `freeproxy-status` и админке; в `/admin/*` — `safe_url` без userinfo. Не
  коммитьте `.env`, не дублируйте пароль в `config/providers.json`.
- **Приватные адреса запрещены по умолчанию.** `FP_PROXY_ALLOW_PRIVATE=false`
  блокирует literal non-global адреса
  (loopback/private/CGNAT/link-local/reserved/multicast/unspecified) и
  DNS-ответы с ними; `true` — только для доверенного локального sidecar (WARP).
- **Fail closed.** Нет direct-fallback; браузер Qwen/Arena с
  `egress_browser: true` без здорового прокси возвращает `proxy_unavailable`;
  alias fallback работает (не opted-in target direct).
- **Один пул для HTTP и browser:** общий `ProxyPool`, `FP_PROXY_URLS`; HTTP
  выбирает HTTP(S)/SOCKS5, browser — только HTTP(S); sticky scope раздельный →
  в mixed-пуле возможны разные endpoints/IP.

## Статус и обязательная ручная проверка

Перед production пройдите чек-лист; непроверенный пункт оставляет функцию экспериментальной. Автотесты не заменяют e2e с реальной инфраструктурой.

- [ ] **Доверенный HTTP(S)/SOCKS5-прокси:** TLS/auth, `CONNECT`/SOCKS5 handshake;
  неверные credentials отвергаются.
- [ ] **WARP/локальный sidecar:** `FP_PROXY_ALLOW_PRIVATE=true` только для
  доверенного локального прокси.
- [ ] **Chrome/Chromium для Qwen/Arena:** первый запуск, WAF/Cloudflare/Aliyun,
  смена IP, профиль; `freeproxy-verify` всегда direct.
- [ ] **Browser egress осознанно:** `"egress_browser": true`; cookies/localStorage
  допустимы через прокси.
- [ ] **ToS проверены:** провайдер и прокси-оператор разрешают трафик; публичные
  списки не используются.
- [ ] **GigaChat:** OAuth direct, TLS/CA bundle валиден, chat через прокси.
- [ ] **SSE и rate limits:** длинные ответы, обрыв, таймауты, cleanup; один
  клиентский запрос — один раз, failover без дубля upstream.
- [ ] **Fail closed:** прокси остановлены — direct-запросов нет; alias уходит на
  другого провайдера только если тот не opted-in.
- [ ] **Allowlist:** реальный upstream host (chat, models, health, refresh,
  catalog) непокрытый → `403 egress_destination_denied`, без direct и штрафа
  прокси; doctor без ERROR/WARNING.
- [ ] **SOCKS5 e2e:** handshake, auth, CONNECT, SSE для `socks5`/`socks5h`;
  `egress_browser=true` с socks-only пулом не стартует; mixed pool отдаёт
  browser HTTP(S)-endpoint.
- [ ] **HTTPS через SOCKS + TLS verify:** `https://` с TLS и
  `FP_GIGA_CA_BUNDLE`/кастомным CA; неверный CA отвергается, `verify` не
  отключается ради SOCKS.
- [ ] **Админка и CLI без credentials:** `/admin/status`, `/admin/providers`,
  `freeproxy-status`, `freeproxy-doctor`.
- [ ] **Никаких публичных/бесплатных прокси:** токены и cookies — только через
  собственный доверенный прокси.

## Быстрый старт

1. Возьмите собственный доверенный HTTP(S)- или SOCKS5-прокси (VPS, WARP, корпоративный egress); для `egress_browser=true` нужен HTTP(S).
2. Пропишите пул в `.env` (права `0600`):

   ```dotenv
   FP_PROXY_URLS=http://proxy1.example:3128,http://proxy2.example:3128
   FP_PROXY_MODE=egress
   FP_PROXY_REGIONS={"http://proxy1.example:3128": "eu", "http://proxy2.example:3128": "us"}
   # Только для локального доверенного sidecar:
   # FP_PROXY_ALLOW_PRIVATE=true
   ```

   Auth в URL: `http://user:password@proxy1.example:3128` (`@` → `%40`, `:` → `%3A`). SOCKS5: `socks5://user:password@socks.example:1080,http://proxy.example:3128`.

3. В `config/providers.json` (или `FP_PROVIDERS_FILE`) добавьте флаги в существующие записи:

   ```json
   {
     "id": "glm",
     "egress_proxy": true,
     "egress_allow_hosts": ["glm.example.com"]
   }
   ```

   `egress_allow_hosts` необязателен (без него разрешено всё; `[]` — ошибка); см. [«Allowlist назначений»](#allowlist-назначений). `"egress_region": "eu"` ограничивает прокси с этой меткой; без здорового endpoint'а в регионе — fail closed; см. [«Регионы»](#регионы).

   Для Qwen/Arena с browser chat задайте `"egress_proxy": true, "egress_browser": true`. `egress_browser` требует `egress_proxy: true`, только `native: qwen`/`arena` и HTTP(S)-endpoint в пуле и регионе (socks-only — ошибка старта); без него браузер direct (`--no-proxy-server`). Провайдер без флагов остаётся direct.

4. Перезапустите шлюз: `Settings` и реестр читаются при старте.
5. Проверьте:

   ```bash
   uv run freeproxy-doctor
   uv run freeproxy-status
   curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/providers
   ```

   Без `FP_ADMIN_API_KEY` админка отвечает `403`, пока не включён `FP_LOCAL_UI=1` (GET только с loopback). `freeproxy-doctor` не проверяет сетевую доступность прокси. `freeproxy-check` шлёт реальный chat в шлюз и учитывает пул.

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
| GigaChat: OAuth token endpoint | напрямую | напрямую | напрямую |
| `freeproxy-auth`, `freeproxy-verify`, captcha, login, CA | вне пула | вне пула | вне пула |

- `off` — по умолчанию: пул не создаётся даже при заполненном `FP_PROXY_URLS`; флаги провайдеров не проверяются. Но `Settings` при старте валидирует `FP_PROXY_URLS` и `FP_PROXY_REGIONS`: невалидный URL/ключ/тег роняет запуск даже при `off` (fail-fast).
- `egress` — только chat/completions (у Qwen/Arena — весь браузер при `egress_browser=true`: Playwright не выбирает прокси на запрос).
- `all` — плюс models/health/discovery generic-провайдеров и catalog Arena.
- `freeproxy-auth`/`freeproxy-verify` мимо пула; CLI-браузер — `--no-proxy-server`; `--cdp-url` есть только у `freeproxy-auth login`.

`/admin/*` локальные, пул к ним не применяется. `freeproxy-check` — клиент шлюза, его chat подчиняется обычной маршрутизации.

## Allowlist назначений

`egress_allow_hosts` ограничивает хосты, доступные провайдеру через прокси: скомпрометированный upstream URL не уведёт трафик и токены на чужой хост.

### Семантика

| Значение | Поведение |
|---|---|
| поле отсутствует или `null` | разрешены все хосты (обратная совместимость) |
| непустой список | **default deny**: через пул разрешены только перечисленные хосты |
| `[]` | ошибка конфигурации; «разрешить всё» — `null` или отсутствие поля |

- Без `egress_proxy: true` — ошибка конфигурации.
- С `egress_browser: true` — ошибка конфигурации (gateway не видит browser-трафик); для browser egress — `egress_browser: false` или ACL прокси.
- **Qwen: запрещён** (chat только в браузере; `native: qwen` + `egress_allow_hosts` — ошибка конфигурации).
- **Arena: частичный.** При `egress_browser: false` — только catalog HTTP и только в `FP_PROXY_MODE=all`; в `egress` — no-op (doctor предупреждает). Browser chat всегда direct; для него нужен ACL прокси.

### Формат записи

- **DNS host** (`chat.example.com`): регистр не важен, завершающая точка нормализуется (`Chat.Example.COM.` → `chat.example.com`).
- **Wildcard только ведущий:** `*.example.com` матчит поддомены, но не apex `example.com`; `*` в середине, `*.` без домена, `foo.*.example.com` запрещены.
- **IPv4/IPv6 literal:** IPv6 в скобках или без, канонически без скобок и сжато (`2001:db8::1`); IPv4 — `192.0.2.10`.
- **IDNA:** Unicode-домены (`пример.рф`, `münchen.de`) → punycode (`xn--e1afmkfd.xn--p1ai`, `xn--mnchen-3ya.de`), IDNA2008/UTS46.
- **Порт не указывается** и игнорируется: `chat.example.com:443`, `[2001:db8::1]:443` отвергаются при старте.
- Запрещены: пустые строки, whitespace/control chars, scheme (`https://`), path, query, fragment, userinfo (`user:pass@host`), порт, `*` кроме ведущего `*.`. Ошибки называют номер записи и причину, значение не эхоится.

### Поведение при запрете

Проверка в `ProxyPoolTransport` **до** выбора прокси:

- прокси не выбирается, запрос не отправляется, direct-fallback запрещён; `mark_failure`/`mark_success` не вызываются — cooldown/health пула, breaker и метрики ошибок провайдера не меняются;
- клиент получает OpenAI-совместимую ошибку:

  ```json
  {
    "error": {
      "message": "Egress destination 'denied.example' is not allowed by the provider allowlist",
      "type": "permission_error",
      "code": "egress_destination_denied",
      "param": null,
      "hint": "Add the destination host to the provider's egress_allow_hosts in config/providers.json, or set egress_allow_hosts to null to allow every host."
    }
  }
  ```

  В сообщении только нормализованный хост; URL, userinfo и токены не попадают в ответ и логи.
- Native (DeepSeek/GLM/GigaChat/Arena) маппят `EgressDestinationDenied` в `403 egress_destination_denied`, а не `upstream_unavailable`; gateway не открывает HITL-сессию. Alias fallback: разрешающий следующий target работает; все targets policy deny → `403 egress_destination_denied`; смешанные ошибки (сеть, 5xx, rate limit) → `503 provider_unavailable`.
- Policy deny не считается upstream attempt: generic pre-check до захвата provider slot (квота не расходуется); native — после, но breaker/метрики не штрафуются.

### Примеры

Generic HTTP: `{"id": "glm", "base_url": "https://glm.example.com/v1", "egress_proxy": true, "egress_allow_hosts": ["glm.example.com"]}`. `health_url` обязан делить origin с `base_url`; если `models_url`/`health_check_url` на другом хосте — добавьте его. В `all` они идут через пул под allowlist; в `egress` — напрямую.

Native (DeepSeek): `"egress_proxy": true, "egress_allow_hosts": ["chat.deepseek.com", "*.deepseek.com"]`. Указывайте **все** реальные хосты HTTP-пути (chat, refresh/служебные endpoint'ы, model list/catalog): gateway не проверяет это автоматически (`freeproxy-doctor` — WARNING), ошибка даёт fail closed.

Arena catalog HTTP (только `all`, `egress_browser: false`): `egress_allow_hosts: ["arena.ai"]`; в `egress` — no-op. Для browser egress уберите allowlist и настройте ACL на прокси (gateway видит только `CONNECT host:port`).

## Регионы

`egress_region` ограничивает провайдера группой прокси. Регион — **операторская метка, не GeoIP**: шлюз не определяет страну/провайдера прокси; смысл задаёт оператор (`eu`, `us`, `college`, `warp`, `home`).

### Настройка

1. Пометьте прокси в `FP_PROXY_REGIONS` (JSON `safe_url` → тег):

   ```dotenv
   FP_PROXY_REGIONS={"http://proxy1.example:3128": "eu", "http://proxy2.example:3128": "us"}
   ```

   - ключ — `safe_url` без credentials/path/query/fragment; default-порты нормализуются (`http://proxy.example` = `http://proxy.example:80`);
   - значение — lowercase-тег `^[a-z0-9][a-z0-9_-]{0,31}$`, пробелы срезаются;
   - ключ должен быть в `FP_PROXY_URLS`; неизвестный ключ, credentials в ключе, конфликтующие дубликаты, невалидный тег — ошибка старта;
   - одинаковый `safe_url` с разными credentials — регион у обоих;
   - `FP_PROXY_REGIONS=` — «регионов нет», не ошибка.

2. Укажите регион у провайдера (`egress_proxy: true, "egress_region": "eu"`). Требует `egress_proxy: true`; совмещается с `egress_allow_hosts` и `egress_browser: true`. **Qwen:** `egress_region` требует `egress_browser: true` (иначе ошибка). **Arena:** без browser egress регион действует только на catalog HTTP в `all`; в `egress` — no-op (doctor предупреждает; с `egress_browser: true` предупреждения нет).

### Семантика выбора

- Без `egress_region` — любой endpoint; с регионом — только endpoints с точно этим тегом (без региона и другие регионы не подходят).
- Нет здорового прокси в регионе — fail closed: `EgressProxyUnavailable` (у клиента обычно `503 provider_unavailable`); кросс-регионального и direct-fallback нет.
- Sticky per `(provider_id, region, browser_only)`; HTTP и browser — один `ProxyPool`, но раздельный sticky scope. Health-check не region-aware: все endpoints проверяются с общим `FP_PROXY_HEALTH_URL` и периодом.
- При старте каждый **enabled**-провайдер с `egress_proxy` и `egress_region` должен иметь endpoint с этим тегом, иначе `ConfigurationError` (без credentials). Disabled не блокирует запуск; при `FP_PROXY_MODE=off` регион провайдера не проверяется, но `FP_PROXY_REGIONS` валидируется.

### Примеры

```json
{
  "id": "glm",
  "base_url": "https://glm.example.com/v1",
  "egress_proxy": true,
  "egress_region": "eu",
  "egress_allow_hosts": ["glm.example.com"]
}
```

Qwen/Arena browser egress: `"egress_proxy": true, "egress_browser": true, "egress_region": "college"`. Для Qwen `egress_allow_hosts` запрещён; для Arena в `all` allowlist покрывает только catalog HTTP. Один endpoint — один регион; провайдеры могут использовать разные регионы.

## Матрица провайдеров

| Провайдер | HTTP-трафик (`egress_proxy: true`) | Browser (`egress_browser: true`) | Всегда напрямую |
|---|---|---|---|
| GLM / Z.AI (`native: glm`) | completion HTTP только для embedder-транспорта с явным `captcha_param`; default gateway GLM completion не делает | не применимо | token store, login, verification |
| DeepSeek (`native: deepseek`) | создание сессии, PoW-challenge, completion/SSE и cleanup | не применимо | token store, login, verification |
| GigaChat (`native: giga`) | `chat/completions` | не применимо | OAuth token endpoint, CA bundle/download; HITL-сессий нет |
| Generic HTTP / Pollinations | chat; в `all` — ещё models/health/discovery | не применимо | в `egress` — models/health/discovery |
| Qwen (`native: qwen`) | служебный HTTP (models/health считаются локально) | весь Playwright-контекст: страница, WAF/Cloudflare, localStorage-токен, `/api/v2/*`, SSE | `freeproxy-auth`, `freeproxy-verify`, token store |
| Arena (`native: arena`) | catalog HTTP в `all` | весь Playwright-контекст: страница, Cloudflare/reCAPTCHA, SSE | `freeproxy-auth`, `freeproxy-verify` |

При `egress_browser=true` нужен хотя бы один HTTP(S)-endpoint в пуле и регионе: socks-only — ошибка старта и doctor ERROR. HTTP-транспорт может использовать SOCKS5; mixed-пул может дать browser и HTTP разные endpoints/IP. У native health/models часто считаются локально, поэтому `all` для GLM/DeepSeek/GigaChat почти ничего не меняет.

- **Qwen:** chat выполняет Playwright, HTTP chat-транспорта нет; `egress_proxy=true` без `egress_browser=true` chat не проксирует; allowlist запрещён.
- **Arena:** в `all` проксируется catalog HTTP, при `egress_browser=false` браузер direct (split IP); allowlist — только catalog HTTP в `all`.
- При `egress_browser=true` проксируется весь браузер, включая `page.evaluate` и челленджи; смена endpoint'а на лету невозможна — выбор при запуске.

## Переменные окружения

| Переменная | По умолчанию | Ограничения и смысл |
|---|---:|---|
| `FP_PROXY_URLS` | пусто | HTTP(S) или SOCKS5 (`socks5`/`socks5h`) прокси через запятую или перевод строки; credentials в URL допустимы; пустые и дублирующиеся записи отбрасываются |
| `FP_PROXY_REGIONS` | пусто | JSON-объект `safe_url -> регион` (без credentials); пустое значение допустимо; неизвестный ключ или невалидный тег — ошибка старта |
| `FP_PROXY_MODE` | `off` | `off`, `egress` или `all`; значение кроме `off` требует хотя бы одного URL |
| `FP_PROXY_ALLOW_PRIVATE` | `false` | разрешить loopback/private/link-local/reserved/multicast/unspecified и `localhost`; только для доверенного локального sidecar |
| `FP_PROXY_HEALTH_URL` | `https://1.1.1.1/cdn-cgi/trace` | абсолютный HTTP(S)-URL без credentials, query и fragment; через него проверяется каждый прокси |
| `FP_PROXY_HEALTH_INTERVAL_SECONDS` | `60` | период активных probe; `> 0`, `<= 3600` |
| `FP_PROXY_HEALTH_TIMEOUT_SECONDS` | `5` | таймаут одного probe; `> 0`, `<= 60` |
| `FP_PROXY_FAILURE_THRESHOLD` | `2` | сколько ошибок подряд до cooldown; `1..10` |
| `FP_PROXY_COOLDOWN_SECONDS` | `60` | длительность cooldown; `> 0`, `<= 3600` |
| `FP_PROXY_MAX_ATTEMPTS` | `2` | сколько endpoint'ов пробовать на запрос; `1..5` |

Переменных для browser egress и allowlist нет: `egress_browser`, `egress_allow_hosts` — только в `config/providers.json`. Регионы — `FP_PROXY_REGIONS` и `egress_region`. Пул один: `FP_PROXY_URLS`, `FP_PROXY_REGIONS`, `FP_PROXY_MODE` общие для HTTP и browser.

URL — абсолютный `http://`, `https://`, `socks5://` или `socks5h://` без path (пустой и `/` допустимы), query и fragment. Порты по умолчанию: `80` (HTTP), `443` (HTTPS), `1080` (SOCKS5). IPv6 в скобках: `http://[2001:db8::1]:8080`.

**SOCKS5:** только HTTP-транспорты (chat/models/health/catalog, health-check, failover, region/allowlist); auth в URL (`socks5://user:password@proxy.example:1080`, спецсимволы percent-encode'ьте). В httpx/httpcore (`Socks5Connection`) `socks5` и `socks5h` **оба передают доменное имя SOCKS5-прокси**: DNS на стороне прокси, не локально. Browser SOCKS5 сознательно не реализован (trusted-proxy/cookies policy): `egress_browser=true` требует HTTP(S)-endpoint в регионе; socks-only пул — ошибка старта и doctor ERROR.

## Health-check, sticky и fail closed

- При старте пул проверяет приватные адреса (если
  `FP_PROXY_ALLOW_PRIVATE=false`) и параллельно делает первый probe всех
  endpoints; провал проверки приватного адреса — шлюз не стартует.
- Active probe — `GET FP_PROXY_HEALTH_URL` через прокси с таймаутом
  `FP_PROXY_HEALTH_TIMEOUT_SECONDS`; успех — `2xx`/`3xx`, повтор каждые
  `FP_PROXY_HEALTH_INTERVAL_SECONDS`.
- Пассивные ошибки: connect/proxy error, timeout/read/write,
  `RemoteProtocolError`, `407` HTTP-прокси, Chromium-ошибка прокси/туннеля
  (`ERR_PROXY_CONNECTION_FAILED`, `ERR_TUNNEL_CONNECTION_FAILED`). Ошибка
  Chrome/профиля/WAF и direct-режим не штрафуют; стрим-застой в direct-режиме
  не закрывает здоровый браузер. Ошибка чтения/закрытия тела после заголовков
  (включая SSE) помечает endpoint unhealthy; запрос не повторяется.
- **`407` HTTP(S)-прокси — proxy auth failure.** Для HTTP-target пул закрывает
  ответ, делает `mark_failure("HTTP 407")` и, если тело replayable, пробует
  следующий; не-replayable — fail closed. Для HTTPS-target `407` на `CONNECT` —
  `httpx.ProxyError`, тоже proxy failure. Origin-`407` внутри HTTPS-туннеля тоже
  считается proxy failure (не различить надёжно, fail closed безопаснее).
- **`407` через SOCKS5 — ответ upstream.** После CONNECT `407` приходит от
  origin: пул возвращает его клиенту, не закрывает ответ, не вызывает
  `mark_failure` и не делает failover. Ошибка SOCKS5 handshake/auth —
  `httpx.ProxyError`/connection error и обычный failover/fail-closed.
- `failures` растут до `FP_PROXY_FAILURE_THRESHOLD` → endpoint unhealthy и
  cooldown на `FP_PROXY_COOLDOWN_SECONDS`. Успешные заголовки обновляют latency
  и снимают cooldown, но **не сбрасывают** `failures`/`last_error` (иначе серия
  `200` с оборванным телом не достигла бы порога); обнуляют только полностью
  прочитанное тело и успешный active probe. После cooldown — одна пробная
  попытка.
- Sticky per `(provider_id, region, browser_only)`; при сбое — следующий
  здоровый, опробованные в запросе endpoints исключаются.
  `FP_PROXY_MAX_ATTEMPTS` ограничивает попытки; повтор только для replayable
  тела (обычный JSON chat), потоковое не переотправляется.
- Нет здоровых прокси — `EgressProxyUnavailable`. Qwen/Arena с
  `egress_browser: true` возвращают `proxy_unavailable`, клиент обычно получает
  `503 provider_unavailable`. Direct-соединения нет.

## Рекомендуемая инфраструктура

- **Свой VPS:** Squid/3proxy/аналог с auth и firewall/allowlist по IP шлюза; для `https://` — валидный сертификат. Не открывайте forward proxy в интернет.
- **Cloudflare WARP локально:** loopback, нужен `FP_PROXY_ALLOW_PRIVATE=true`; WARP — внешний доверенный узел, оцените политику и приватность.
- **Небольшой VPS:** стабильный IP, auth, логирование без секретов, лимиты. **VPN/прокси организации:** только если разрешено политикой.

Публичные бесплатные списки (ProxyScrape и т.п.) недопустимы: оператор видит метаданные, может блокировать/подменять трафик; нестабильные IP, нет авторизации, часто в блоклистах, провоцируют WAF, риск для аккаунтов и нарушение ToS. Автоимпорта списков нет.

## Диагностика

```bash
uv run freeproxy-doctor
uv run freeproxy-status
curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/providers
```

`GET /admin/status` и `GET /admin/providers` содержат объект `egress_proxy`:

```json
{
  "enabled": true,
  "mode": "egress",
  "endpoints": [
    {
      "index": 0,
      "safe_url": "http://proxy.example:8080",
      "scheme": "http",
      "region": "eu",
      "healthy": true,
      "latency_ms": 42.5,
      "failures": 0,
      "cooldown_remaining": 0.0,
      "last_error": null
    }
  ]
}
```

- `enabled` — создан ли активный пул (`false` при `off` или пустом списке); `mode` — `off`/`egress`/`all`.
- `safe_url` — `scheme://host:port` без userinfo; `scheme` — `http`, `https`, `socks5`, `socks5h`; `region` — метка или `null`; `healthy` — `true`/`false`/`null` (probe не завершался).
- `failures`, `cooldown_remaining`, `last_error` — состояние и последняя безопасная причина сбоя без URL, traceback и credentials.

В `/ui/providers` — read-only карточка «Egress-прокси»: режим, счётчики healthy/cooldown/unchecked, поля endpoints, opted-in провайдеры с HTTP/browser-политикой, регионом и allowlist. В `providers` у `/admin/providers` и `/admin/status` есть булевы `egress_proxy`/`egress_browser`, `egress_allow_hosts` (список или `null`) и `egress_region` (метка или `null`).

`freeproxy-status` печатает секцию `Egress proxy`: mode, число валидных URL, `provider_policies` (`id`, `allow_hosts`, `region`, `browser`, `auth`), карту `regions` (`safe_url -> region`) и ошибку конфигурации. URL с credentials не выводятся; `safe_url` без credentials может печататься в region-секции. Хосты allowlist и регионы — не секрет.

`freeproxy-doctor` проверяет:

- пустой `FP_PROXY_URLS` при `FP_PROXY_MODE != off`; невалидный URL/схему (Settings проверяет и при `off`); `egress_proxy: true` при `off`; `FP_PROXY_MODE != off` без opted-in enabled-провайдера;
- private/loopback без `FP_PROXY_ALLOW_PRIVATE` — literal и DNS-ответы (DNS-ошибка — WARNING, startup пометит endpoint failed; `--no-network` пропускает DNS);
- enabled generic с `egress_proxy=true` и не-HTTPS `base_url`/models/health — ERROR; enabled `giga` + `egress_proxy` при `GIGA_VERIFY_SSL=false` — ERROR (disabled-провайдеры запуск не блокируют);
- WARNING: Qwen/Arena с `egress_proxy` без `egress_browser` (browser direct; Arena — только catalog HTTP в `all`); Qwen/Arena с `egress_browser=true` или GLM/DeepSeek с `egress_proxy` (auth/verification direct, возможен IP-mismatch);
- allowlist: generic `base_url` (ERROR), в `all` `models_url`/`health_check_url` (ERROR, в `egress` — WARNING); native — WARNING; Arena — WARNING (в `egress` no-op, в `all` только catalog); Qwen — ошибка конфигурации;
- `FP_PROXY_REGIONS` — ERROR при invalid JSON/не объекте, неизвестном ключе, credentials в ключе, дубликатах, невалидном теге;
- enabled с `egress_region` при `FP_PROXY_MODE != off` без endpoint с тегом — ERROR; enabled с `egress_browser=true` при `FP_PROXY_MODE != off` без HTTP(S) endpoint (в регионе) — ERROR. Disabled не даёт ERROR; при `off` регион не проверяется, но `FP_PROXY_REGIONS` валидируется.

Типовые ошибки и разбор — в [troubleshooting/egress.md](troubleshooting/egress.md).

## Ограничения

- HTTP(S)/SOCKS5 — только HTTP-транспорты; PAC и цепочки прокси не
  поддерживаются; browser SOCKS5 не реализован.
- Mixed pool может дать HTTP и browser разные endpoints/IP (sticky раздельный,
  `browser_only`). В `egress` chat через прокси, а models/health/discovery
  direct; Qwen/Arena с `egress_proxy` без `egress_browser` — split IP; у Arena
  в `all` catalog через прокси, chat direct.
- `socks5` и `socks5h` в httpx/httpcore ведут себя одинаково: DNS на стороне
  прокси — см. [«Переменные окружения»](#переменные-окружения).
- `egress_region` — метка, не GeoIP; один endpoint — один регион;
  кросс-регионального fallback нет; endpoints без региона region-bound
  провайдеру недоступны. См. [«Регионы»](#регионы).
- Playwright проксирует весь browser context; отдельный прокси на запрос и
  failover внутри браузерного запроса невозможны. Без `egress_browser: true`
  браузер всегда с `--no-proxy-server`.
- Смена IP сама может вызвать WAF/Cloudflare; HITL-проверка direct → возможен
  конфликт IP-сессии.
- `egress_allow_hosts` проверяет только хост из URL (без порта/path/query/scheme),
  не резолвит DNS и не сверяет peer IP: DNS rebinding и подмена
  прокси/резолвера вне модели угроз. Это фильтр назначений, не сетевая
  изоляция; browser-трафик не покрывает (нужен ACL прокси). См.
  [«Allowlist назначений»](#allowlist-назначений).
- Приватные DNS-ответы проверяются при старте; последующая смена DNS и peer IP
  после подключения не перепроверяются. Используйте доверенные прокси и DNS.
- Half-open после cooldown — одна пробная попытка на провайдера; несколько
  провайдеров могут одновременно попасть на endpoint, счётчик `failures` общий
  (возможны гонки).
- Автотесты — mock и plain-HTTP локальный прокси; реальный HTTPS `CONNECT`,
  прокси с auth и настоящий Chrome проверяются вручную по чек-листу.
- Состояние пула (health, cooldown, sticky) — в памяти процесса, сбрасывается
  при перезапуске.
- `FP_PROXY_URLS` с credentials — секрет: не в логи, скриншоты, issue и Git. Пул
  не анонимайзер и не скрывает аккаунт от провайдера.

## Юридические аспекты и ToS

Ответственность — на операторе. Многие провайдеры запрещают автоматизированный доступ, VPN/прокси, датацентровые IP или обход региональных ограничений; это грозит блокировкой аккаунта. Не используйте прокси для обхода лимитов, captcha, WAF или блокировок, не направляйте чужие аккаунты и чужую инфраструктуру. Соблюдайте законы, договоры и политику организации.

Browser egress усиливает риск: через прокси проходит вся сессия Qwen/Arena (cookies, localStorage, WAF/Cloudflare). Включайте, только если провайдер и прокси-оператор явно допускают такой трафик.

### Решение phase 2

- **Только доверенные прокси:** свой VPS, корпоративный egress или локальный sidecar; публичные/бесплатные/чужие списки запрещены.
- **Не обходить защиту и лимиты:** не для captcha, WAF, rate limit, региональных ограничений или блокировки; шлюз не автоматизирует обход и не подключает сторонние captcha-сервисы.
- **Проверять ToS до включения:** условия Qwen/Arena и правила прокси, включая cookies, localStorage, браузерную сессию, требования к IP.
- **Ответственность оператора:** блокировка аккаунта, нарушение ToS и трафик через прокси — на включившем флаги; шлюз не проверяет ToS автоматически и не логирует URL/credentials прокси (прокси-оператор может вести свои логи).

## Связанные документы

- [README](../README.md) — быстрый старт и обзор.
- [architecture.md](architecture.md) — место `egress.py` в потоке запроса.
- [troubleshooting.md](troubleshooting.md) — ошибки egress и команды проверки.
- [verification.md](verification.md) — HITL и прямое подключение браузера.
- [providers.md](providers.md) — нативные провайдеры и их транспорт.
- [api.md](api.md) — поля `egress_proxy`/`egress_browser` в админке.
- [.env.example](../.env.example) — шаблон переменных `FP_PROXY_*`.
