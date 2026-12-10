# Egress-прокси (opt-in пул)

FreeProxyAPI умеет направлять часть исходящего трафика через **управляемый пул
доверенных HTTP(S)- и SOCKS5-прокси**. SOCKS5 поддерживается только для
HTTP-транспортов. Browser-egress интеграция шлюза (Playwright) в phase 2
использует только HTTP(S): Playwright умеет SOCKSv5, но SOCKS5 для browser
сознательно не реализован (trusted-proxy/cookies policy). Пул выключен по
умолчанию и включается только явным opt-in. У провайдера два независимых
флага:

- `"egress_proxy": true` — HTTP-транспорт: chat/completions, а в режиме `all`
  ещё models/health/discovery и catalog HTTP Arena;
- `"egress_browser": true` — только Playwright-контекст native Qwen/Arena:
  загрузка страницы, in-page `fetch`, localStorage-токен и
  WAF/Cloudflare-челлендж, который браузер проходит во время запроса.

`egress_browser` требует `egress_proxy` и допускается только для
`native: qwen` или `native: arena`; остальные комбинации — ошибка конфигурации.
Если `egress_proxy=true`, а `egress_browser=false`, браузер Qwen/Arena идёт
напрямую с `--no-proxy-server`, а HTTP control/catalog может идти через пул.
Так cookies и localStorage не пересекают прокси, пока оператор явно этого не
разрешил.

Третий, необязательный параметр — `egress_allow_hosts`: allowlist назначений
для HTTP-трафика через пул. Он ограничивает, **куда** провайдер может ходить
через прокси, и включён по умолчанию в режим default deny, если список
непустой. Подробности — в разделе
[«Allowlist назначений»](#allowlist-назначений).

Четвёртый — `egress_region`: выбор endpoints по операторской метке из
`FP_PROXY_REGIONS` (не GeoIP). Подробности — в разделе
[«Регионы»](#регионы).

Интерактивный вход (`freeproxy-auth`), проверка (`freeproxy-verify`), OAuth
token endpoint GigaChat, Aliyun captcha SDK и установка CA **не используют
управляемый пул**. Когда auth/verification CLI сами запускают браузер, они
передают `--no-proxy-server`; `freeproxy-auth login <provider> --cdp-url` —
исключение: он подключается к уже запущенному внешнему Chrome. Gateway-браузер
Qwen/Arena использует прокси только при `egress_browser=true`: Playwright не
умеет выбирать прокси на отдельный запрос, поэтому это осознанный риск
доверенного прокси.
Если все прокси недоступны, запросы выбранного провайдера завершаются ошибкой,
а не уходят напрямую: это fail closed.

Пул не связан с `HTTP_PROXY`/`HTTPS_PROXY` из окружения. Внутренние
HTTP-клиенты по-прежнему работают с `trust_env=False`, а браузеры без
browser-opt-in — с `--no-proxy-server`. Поэтому случайная переменная в shell не
может перехватить токены провайдеров.

> [!CAUTION]
> **Статус: экспериментальная функция, требует серьезной проверки.**
> Автотесты покрывают конфигурацию, fail closed, redaction и mock/local-proxy
> сценарии, но не заменяют ручной e2e с реальным доверенным прокси,
> Chrome/Chromium и реальными аккаунтами. Не включайте egress в production,
> пока не пройден чек-лист ниже.

> [!NOTE]
> **Миграция с phase 1.** В phase 1 флаг `egress_proxy: true` включал и
> HTTP-трафик, и браузер Qwen/Arena. Теперь browser egress вынесен в
> `egress_browser`. Если вы использовали egress для Qwen/Arena, добавьте
> `"egress_browser": true` к их записям; иначе браузер начнёт ходить напрямую,
> а HTTP control/catalog останется в выбранном режиме пула.

## Auth/verification: что покрывает egress

> [!IMPORTANT]
> `freeproxy-auth` и `freeproxy-verify` — отдельные CLI-процессы и не
> используют управляемый пул. Когда CLI сам запускает Chrome/Playwright, он
> передаёт `--no-proxy-server`. Флаг `--cdp-url` у `freeproxy-auth login` —
> ручное подключение к внешнему Chrome; `egress_browser` управляет только
> gateway-браузером Qwen/Arena.

**Если прямой IP работает**, отключите egress у провайдера (или
`FP_PROXY_MODE=off`) — auth и chat будут direct.

**Если login нужен через прокси**, автоматического режима нет: запустите
Chrome с прокси и CDP, затем подключитесь:

```bash
chrome --proxy-server=http://proxy.example:3128 --remote-debugging-port=9222
uv run freeproxy-auth login <provider> --cdp-url http://127.0.0.1:9222
```

У `freeproxy-verify` флага `--cdp-url` нет. Подробнее:
[auth.md](auth.md#уже-запущенный-chrome).

**Если включён `egress_browser=true`, а login direct**, возможен IP-mismatch:
сессия/cookies привязаны к прямому IP, а chat выходит с IP прокси, что
провоцирует WAF/Cloudflare. Для GLM/DeepSeek с `egress_proxy=true` login тоже
direct (если не используется ручной `--cdp-url`), поэтому IP-mismatch возможен
и у них.

## Зачем и когда использовать

Egress-прокси нужен, когда upstream важно видеть другой исходящий IP:

- прямой IP заблокирован на уровне сети/WAF, а аккаунт и токены рабочие;
- нужно стабильное присутствие с конкретного VPS или корпоративного egress;
- несколько провайдеров должны выходить через разные доверенные прокси;
- нужен контролируемый egress без «магии» глобальных переменных окружения.

Пул **не** предназначен для обхода captcha, WAF-проверок, лимитов или ToS
провайдеров. Он также не делает трафик анонимным: upstream видит IP прокси и
может связывать его с аккаунтом.

## Безопасность и предупреждения

> [!WARNING]
> Прокси должен быть доверенным. Через него проходит chat-трафик, который
> содержит провайдерские токены и cookies в заголовках. Не используйте
> публичные, бесплатные или чужие прокси.

- **Что видит прокси.** Прокси видит адрес назначения (`host:port`), время и
  объём запросов и может их блокировать. При корректной проверке TLS
  содержимое HTTPS остаётся зашифрованным, но chat-запросы GLM, DeepSeek,
  GigaChat и браузерные запросы Qwen/Arena сами содержат провайдерские
  токены/cookies/access token в заголовках. Поэтому прокси — доверенный
  элемент пути, а не «слепой туннель без секретов».
- **Browser egress и cookies/localStorage.** При `egress_browser=true`
  доверенный прокси видит весь сетевой путь браузерной сессии Qwen/Arena:
  загрузку страницы, in-page `fetch`, WAF/Cloudflare-челлендж, запросы с
  cookies и localStorage-токеном. При корректной TLS-проверке HTTPS-содержимое
  остаётся зашифрованным (CONNECT-туннель), но прокси всё равно может
  блокировать, логировать метаданные или подменять ответы при ослабленном TLS.
  При `egress_browser=false` браузер стартует с `--no-proxy-server` и cookies
  через прокси не отправляет; HTTP control/catalog при этом всё ещё может идти
  через пул.
- **TLS-проверка обязательна.** Не отключайте её. Для GigaChat egress-прокси
  запрещён при `GIGA_VERIFY_SSL=false`: шлюз не стартует, а
  `freeproxy-doctor` показывает ERROR. Иначе прокси мог бы стать MITM и
  увидеть OAuth-токен.
- **Только HTTPS для секретов.** Generic HTTP-провайдер с `egress_proxy: true`
  обязан иметь `https://` в `base_url`, `models_url` и `health_check_url`:
  иначе API-ключ ушёл бы через HTTP-прокси открытым текстом. Для `giga` при
  opt-in `GIGA_BASE_URL` тоже должен быть `https://` (OAuth token endpoint в
  любом случае идёт напрямую). Шлюз отказывается стартовать при нарушении.
- **«Auth не через прокси» — это про CLI, OAuth и captcha.** `freeproxy-auth`,
  `freeproxy-verify`, Aliyun captcha SDK, OAuth token endpoint GigaChat и
  установка CA не используют управляемый пул. Когда auth/verification CLI
  сами запускают браузер, они передают `--no-proxy-server`;
  `freeproxy-auth login <provider> --cdp-url` подключается к внешнему Chrome и
  является ручным исключением. Gateway-браузер Qwen/Arena идёт через пул
  только при `egress_browser=true`, включая in-page WAF/Cloudflare-челлендж и
  localStorage-токен. Это осознанный риск доверенного прокси; если такая
  модель не подходит, оставьте `egress_browser=false` (браузер будет direct)
  или не включайте `egress_proxy` для Qwen/Arena.
- **Один пул для HTTP и browser.** `egress_proxy` и `egress_browser`
  используют один и тот же `ProxyPool` и `FP_PROXY_URLS`: отдельного
  browser-пула нет. HTTP-транспорт может выбрать HTTP(S) или SOCKS5, а
  browser — только HTTP(S); sticky scope у них раздельный. Поэтому в
  mixed-пуле catalog/chat HTTP и браузер могут выйти через разные endpoints и
  IP. Точки расширения — `ProxyPool.select(browser_only=...)` и
  `_browser_proxy_provider`.
- **Учётные данные только в `FP_PROXY_URLS`.** Значение хранится как
  `SecretStr`, не печатается в логах, `freeproxy-status` и админке. В
  `/admin/*` отдаётся `safe_url` без userinfo. Не коммитьте `.env` и не
  дублируйте пароль прокси в `config/providers.json`.
- **Приватные адреса по умолчанию запрещены.** `FP_PROXY_ALLOW_PRIVATE=false`
  блокирует literal non-global адреса (loopback/private/CGNAT/link-local/
  reserved/multicast/unspecified) и DNS-ответы с приватными адресами.
  Включайте `true` только для доверенного локального sidecar (например, WARP).
- **Fail closed.** Для провайдера с `egress_proxy: true` нет direct-fallback.
  Если `egress_browser: true`, браузер Qwen/Arena тоже не стартует без
  здорового прокси и возвращает `proxy_unavailable`. Alias fallback на другого
  провайдера всё ещё работает; если тот провайдер не opted-in, его трафик
  пойдёт напрямую.

## Статус и обязательная ручная проверка

Egress-прокси — экспериментальная функция. Автотесты проверяют конфигурацию,
fail closed, redaction и сценарии с mock/local-proxy, но не заменяют
end-to-end проверку с реальной инфраструктурой. Перед production пройдите
чек-лист:

- [ ] **Реальный доверенный HTTP(S)- или SOCKS5-прокси.** TLS/авторизация
  включены, `CONNECT`/SOCKS5 handshake работают, на неверные credentials
  прокси отвечает ошибкой, а не пропускает запрос. Для SOCKS5 отдельно
  проверьте handshake, auth и CONNECT к реальному upstream.
- [ ] **WARP/локальный sidecar.** Проверьте отдельно;
  `FP_PROXY_ALLOW_PRIVATE=true` допустим только для доверенного локального
  прокси.
- [ ] **Реальный Chrome/Chromium для Qwen/Arena.** Первый запуск, прохождение
  WAF/Cloudflare/Aliyun, смена IP, сохранение профиля; `freeproxy-verify`
  всегда идёт напрямую.
- [ ] **Browser egress включён осознанно.** Для Qwen/Arena задан
  `"egress_browser": true`; cookies/localStorage допустимы через доверенный
  прокси, и вы понимаете, что прокси видит всю браузерную сессию.
- [ ] **ToS проверены.** Провайдер и прокси-оператор разрешают такой трафик;
  публичные/бесплатные списки не используются.
- [ ] **GigaChat.** OAuth token endpoint идёт direct, TLS/CA bundle валиден,
  chat идёт через прокси.
- [ ] **SSE/streaming.** Длинные ответы, обрыв клиента, таймауты, корректный
  cleanup слотов и семафоров.
- [ ] **Rate limits.** Один клиентский запрос считается один раз, provider
  attempt — по правилам проекта; proxy failover не даёт дубль upstream.
- [ ] **Fail closed.** Остановите все прокси и убедитесь, что direct-запросов
  нет; alias уходит на другого провайдера только если тот не opted-in.
- [ ] **Allowlist назначений.** Если задан `egress_allow_hosts`, проверьте
  реальный upstream host каждого запроса (chat, models, health, refresh,
  catalog): запрос на непокрытый хост обязан вернуть `403
  egress_destination_denied`, не уходить напрямую и не штрафовать прокси.
  Убедитесь, что `freeproxy-doctor` не показывает ERROR/WARNING по allowlist.
- [ ] **SOCKS5 e2e.** Если используются `socks5`/`socks5h`, проверьте
  handshake, auth (если нужна), CONNECT к реальному upstream и SSE через
  SOCKS5-прокси. Отдельно убедитесь, что `egress_browser=true` с socks-only
  пулом не стартует (нужен HTTP(S) endpoint), а mixed pool отдаёт browser
  HTTP(S)-endpoint.
- [ ] **HTTPS upstream через SOCKS + TLS verify.** Автотесты покрывают
  HTTP-over-SOCKS и auth/407/failover, но не поднимают локальный HTTPS
  upstream с CA. Вручную проверьте `https://` upstream через SOCKS5 с обычной
  проверкой TLS и с `FP_GIGA_CA_BUNDLE`/кастомным CA, где применимо: неверный
  CA должен отвергаться, `verify` не должен отключаться ради SOCKS.
- [ ] **Админка и CLI.** `/admin/status`, `/admin/providers`,
  `freeproxy-status` и `freeproxy-doctor` не показывают credentials.
- [ ] **Никаких публичных/бесплатных прокси.** Реальные токены и cookies
  допустимы только через собственный доверенный прокси.

Минимальный ручной smoke-сценарий (подставьте свои значения и не коммитьте
секреты):

```bash
uv run freeproxy-doctor
uv run freeproxy-status
curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/providers
# затем реальный chat через opted-in провайдера и streaming
```

Если хотя бы один пункт не проверен, функция считается экспериментальной и
не должна использоваться в production.

## Быстрый старт

1. Возьмите собственный доверенный HTTP(S)- или SOCKS5-прокси (VPS, WARP,
   корпоративный egress). SOCKS5 подходит только для HTTP-транспортов; для
   `egress_browser=true` нужен HTTP(S). Проверьте доступность вне шлюза, не
   записывая пароль в историю shell.
2. Пропишите пул в `.env` (файл должен быть с правами `0600`):

   ```dotenv
   FP_PROXY_URLS=http://proxy1.example:3128,http://proxy2.example:3128
   FP_PROXY_MODE=egress
   # Необязательно: операторские регионы для выбора endpoint'а провайдером.
   FP_PROXY_REGIONS={"http://proxy1.example:3128": "eu", "http://proxy2.example:3128": "us"}
   # Только для локального доверенного sidecar:
   # FP_PROXY_ALLOW_PRIVATE=true
   ```

   Если прокси требует авторизацию, credentials можно указать в URL:

   ```dotenv
   FP_PROXY_URLS=http://user:password@proxy1.example:3128
   ```

   Спецсимволы в логине/пароле percent-encode'ьте (`@` → `%40`, `:` → `%3A`).
   Не используйте реальные значения в документации и скриншотах.

   SOCKS5 для HTTP-транспортов (порт по умолчанию 1080):

   ```dotenv
   FP_PROXY_URLS=socks5://user:password@socks.example:1080,http://proxy.example:3128
   ```

3. В `config/providers.json` (или в вашем `FP_PROVIDERS_FILE`) добавьте флаги
   нужному провайдеру. Это фрагменты существующих записей:

   ```json
   {
     "id": "glm",
     "egress_proxy": true,
     "egress_allow_hosts": ["glm.example.com"]
   }
   ```

   `egress_allow_hosts` необязателен: без него разрешены все назначения. С
   непустым списком включается default deny — через прокси можно ходить только
   на перечисленные хосты. Пустой список `[]` — ошибка конфигурации.
   Механика и примеры: [«Allowlist назначений»](#allowlist-назначений).

   Необязательный `"egress_region": "eu"` ограничивает провайдера прокси с
   этой меткой из `FP_PROXY_REGIONS`; без здорового endpoint'а в регионе
   запрос fail closed, кросс-регионального fallback нет. См.
   [«Регионы»](#регионы).

   Для Qwen/Arena, у которых chat идёт через браузер, нужен второй флаг:

   ```json
   {
     "id": "qwen",
     "egress_proxy": true,
     "egress_browser": true
   }
   ```

   - `egress_proxy` включает HTTP-транспорт (chat/completions, а в `all` —
     models/health/discovery и catalog HTTP Arena).
   - `egress_browser` включает только Playwright-контекст native Qwen/Arena и
     требует `egress_proxy: true`. Без него браузер идёт напрямую
     (`--no-proxy-server`), даже если HTTP control/catalog использует пул.
   - `egress_browser` разрешён только для `native: qwen` и `native: arena`.
     Остальные комбинации шлюз отвергает при старте.
   - `egress_browser=true` требует HTTP(S) endpoint в пуле (и в регионе
     провайдера). Browser-egress шлюза в phase 2 сознательно поддерживает
     только HTTP(S): Playwright умеет SOCKSv5, но browser SOCKS5 не
     реализован. Socks-only пул — ошибка старта.

   Флаги добавляются в существующую запись провайдера, а не создают новую.
   Провайдер без флагов остаётся direct.

4. Перезапустите шлюз: `Settings` и реестр провайдеров читаются при старте.

5. Проверьте:

   ```bash
   uv run freeproxy-doctor
   uv run freeproxy-status
   curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/providers
   ```

   Без `FP_ADMIN_API_KEY` админка отвечает `403`, пока не включён
   `FP_LOCAL_UI=1`; с ним GET-запрос разрешён только с loopback.
   `freeproxy-doctor` проверяет конфигурацию, но не заменяет сетевую проверку
   доступности прокси. `freeproxy-check` отправляет реальный chat в шлюз,
   поэтому его результат уже учитывает пул.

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

- `freeproxy-auth`/`freeproxy-verify` не используют управляемый пул: свой
  браузер CLI запускает с `--no-proxy-server`, а
  `freeproxy-auth login <provider> --cdp-url` подключается к внешнему Chrome;
  у `freeproxy-verify` такого флага нет.
- `off` — значение по умолчанию. Пул не создаётся, даже если
  `FP_PROXY_URLS` заполнен; `egress_proxy`, `egress_browser` и
  `egress_region` провайдеров не проверяются и не применяются. Синтаксис
  `FP_PROXY_URLS` и `FP_PROXY_REGIONS` при этом всё равно проверяется
  `Settings` при старте: невалидный URL, неизвестный регион-ключ или
  невалидный тег завершают запуск ошибкой, даже когда пул выключен
  (fail-fast). Stale/invalid значение нужно убрать, а не рассчитывать на
  `off`.
- `egress` — консервативный режим: проксируется только chat/completions
  (у Qwen/Arena — весь браузер при `egress_browser=true`, потому что Playwright
  не умеет выбирать прокси на отдельный запрос).
- `all` — дополнительно проксируются служебные HTTP-запросы generic
  провайдеров: models, health, discovery и catalog Arena.

Админские endpoints шлюза (`/admin/*`) локальные: пул к ним не применяется.
`freeproxy-check` — клиент шлюза; его тестовый chat подчиняется обычной
маршрутизации и может пройти через пул.

## Allowlist назначений

`egress_allow_hosts` ограничивает, какие хосты провайдер может посещать через
egress-прокси. Это защита от того, что скомпрометированный или изменённый
upstream URL уведёт трафик (и токены) на чужой хост через доверенный прокси.
Allowlist задаётся в записи провайдера в `config/providers.json`:

```json
{
  "id": "glm",
  "egress_proxy": true,
  "egress_allow_hosts": ["chat.example.com", "*.example.com"]
}
```

### Семантика

| Значение | Поведение |
|---|---|
| поле отсутствует или `null` | разрешены все хосты (обратная совместимость) |
| непустой список | **default deny**: через egress-прокси разрешены только перечисленные хосты |
| `[]` | ошибка конфигурации: неоднозначно; для «разрешить всё» используйте `null`/отсутствие поля |

- `egress_allow_hosts` без `"egress_proxy": true` — ошибка конфигурации.
- `egress_allow_hosts` вместе с `"egress_browser": true` — ошибка
  конфигурации. Gateway не видит browser-трафик Qwen/Arena и не может
  проверить назначение каждого запроса. Для browser egress оставьте
  `"egress_browser": false` или задайте ACL/allowlist на самом прокси.
- **Qwen: allowlist не поддерживается.** Chat Qwen выполняется только в
  браузере, отдельного HTTP chat-транспорта через пул нет, поэтому
  `egress_allow_hosts` ничего не ограничивал бы. Комбинация
  `native: qwen` + `egress_allow_hosts` — ошибка конфигурации; уберите
  allowlist или задайте destination ACL на самом прокси.
- **Arena: allowlist частичный.** При `"egress_browser": false` он валиден,
  но применяется **только к catalog HTTP** и только в `FP_PROXY_MODE=all`.
  В `egress` режиме catalog и браузер идут напрямую, поэтому allowlist —
  no-op; `freeproxy-doctor` предупреждает об этом. Browser chat Arena всегда
  идёт напрямую и allowlist не покрывает; для browser egress нужен ACL
  прокси.

### Формат записи

- **Точный DNS host**, например `chat.example.com`. Регистр не важен,
  завершающая точка нормализуется (`Chat.Example.COM.` → `chat.example.com`).
- **Wildcard только ведущий**: `*.example.com` матчит поддомены
  (`a.example.com`, `b.a.example.com`), но **не** apex `example.com`.
  `*` в середине, `*.` без домена и `foo.*.example.com` запрещены.
- **Точный IPv4/IPv6 literal.** IPv6 можно писать в скобках
  (`[2001:db8::1]`) или без; каноническая форма — без скобок и сжатая
  (`2001:db8::1`). IPv4 — `192.0.2.10`.
- **IDNA**: Unicode-домены (`пример.рф`, `münchen.de`) нормализуются в
  punycode (`xn--e1afmkfd.xn--p1ai`, `xn--mnchen-3ya.de`). Используется
  IDNA2008/UTS46.
- **Порт игнорируется** — его нельзя указать: `chat.example.com:443` и
  `[2001:db8::1]:443` отвергаются при старте. Прокси и так видит `host:port`
  из URL; allowlist оперирует только хостом.
- Запрещены: пустые строки, whitespace/control chars, scheme
  (`https://`), path, query, fragment, userinfo (`user:pass@host`), порт и
  `*` где-либо, кроме ведущего `*.`.

Ошибки валидации называют только номер записи и причину; исходное значение
не эхоится, потому что ошибочная запись может содержать userinfo.

### Поведение при запрете

Проверка выполняется в `ProxyPoolTransport` **до** выбора прокси:

- прокси не выбирается, запрос не отправляется, direct-fallback запрещён;
- `mark_failure`/`mark_success` не вызываются: это политика, а не здоровье
  прокси, поэтому cooldown/health пула не меняются;
- breaker и метрики ошибок провайдера не штрафуются;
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

  В сообщении только нормализованный хост; полный URL, userinfo и токены не
  попадают ни в ответ, ни в логи.

- Native-провайдеры (DeepSeek/GLM/GigaChat/Arena) маппят
  `EgressDestinationDenied` в `403` с тем же кодом
  `egress_destination_denied`, а не в `upstream_unavailable`. Gateway
  распознаёт этот 403 как policy deny и не открывает HITL-сессию.
- Alias fallback сохраняет обычную семантику: policy deny привязан к
  конкретному target. Если следующий target и его allowlist разрешают
  запрос, fallback работает. Если все targets закончились policy deny —
  итоговый ответ `403 egress_destination_denied`. Если были и другие ошибки
  (сеть, 5xx, rate limit) — остаётся `503 provider_unavailable`.
- Policy deny не считается upstream attempt: для generic HTTP pre-check
  выполняется до захвата provider slot, поэтому RPM/daily-квота провайдера не
  расходуется. Native-провайдеры узнают о запрете внутри своего HTTP-клиента
  уже после захвата slot; при этом breaker и метрики ошибок всё равно не
  штрафуются.

### Примеры

Generic HTTP-провайдер с chat, models и health на одном хосте:

```json
{
  "id": "glm",
  "base_url": "https://glm.example.com/v1",
  "egress_proxy": true,
  "egress_allow_hosts": ["glm.example.com"]
}
```

Если `models_url`/`health_check_url` указывают на другой хост (это возможно
только для `health_url`, который обязан делить origin с `base_url`, поэтому на
практике хост один), добавьте и его. В режиме `all` models/health/discovery
тоже идут через пул и подчиняются allowlist; в режиме `egress` они идут
напрямую.

Native-провайдер:

```json
{
  "id": "deepseek",
  "native": "deepseek",
  "egress_proxy": true,
  "egress_allow_hosts": ["chat.deepseek.com", "*.deepseek.com"]
}
```

> [!WARNING]
> Указывайте **все** реальные хосты, которые посещает HTTP-путь провайдера:
> chat, refresh/служебные endpoint'ы, model list/catalog. Для native
> провайдеров gateway не может проверить это автоматически: `freeproxy-doctor`
> выдаёт WARNING и просит свериться с реальным трафиком. Ошибка в allowlist
> приводит к fail closed, а не к direct-fallback.

Arena catalog HTTP с allowlist (только `FP_PROXY_MODE=all`):

```json
{
  "id": "arena",
  "native": "arena",
  "egress_proxy": true,
  "egress_browser": false,
  "egress_allow_hosts": ["arena.ai"]
}
```

`egress_browser` здесь обязан быть `false`. В режиме `egress` эта запись
валидна, но allowlist не ограничивает ничего: catalog и браузер идут напрямую.
Для Qwen `egress_allow_hosts` вообще запрещён: chat полностью browser-only.
Если нужен browser egress, уберите `egress_allow_hosts` и настройте allowlist
на самом прокси: gateway увидит только `CONNECT host:port`, но не сможет
применить политику к браузерным запросам.

## Регионы

`egress_region` ограничивает провайдера конкретной группой прокси. Регион —
**операторская метка, а не GeoIP**: шлюз не определяет страну или провайдера
прокси и не проверяет, где он физически находится. Смысл метки задаёт
оператор: `eu`, `us`, `college`, `warp`, `home` и т.п.

### Настройка

1. Пометьте прокси в `FP_PROXY_REGIONS` — JSON-объект `safe_url` → тег:

   ```dotenv
   FP_PROXY_REGIONS={"http://proxy1.example:3128": "eu", "http://proxy2.example:3128": "us"}
   ```

   - ключ — `safe_url` без credentials, path, query и fragment;
     default-порты нормализуются: `http://proxy.example` и
     `http://proxy.example:80` — один и тот же ключ;
   - значение — lowercase-тег `^[a-z0-9][a-z0-9_-]{0,31}$`; пробелы вокруг
     срезаются, регистр приводится к нижнему;
   - ключ должен соответствовать одному из `FP_PROXY_URLS`. Неизвестный
     ключ, credentials в ключе, конфликтующие дубликаты и невалидный тег —
     ошибка старта;
   - если два endpoint'а имеют одинаковый `safe_url` (разные credentials),
     регион применяется к обоим;
   - пустой `FP_PROXY_REGIONS=` означает «регионов нет», а не ошибку.

2. Укажите регион у провайдера в `config/providers.json`:

   ```json
   {
     "id": "glm",
     "egress_proxy": true,
     "egress_region": "eu"
   }
   ```

   `egress_region` требует `egress_proxy: true`. Его можно совмещать с
   `egress_allow_hosts` (применяются оба фильтра) и с `egress_browser: true`
   (регион применяется и к Playwright-контексту Qwen/Arena).

   Ограничения по native-провайдерам:

   - **Qwen:** `egress_region` требует `egress_browser: true`. Без browser
     egress регион нечему применять (chat полностью browser-only), поэтому
     такая комбинация — ошибка конфигурации. Включите `egress_browser` или
     уберите `egress_region`.
   - **Arena:** `egress_region` валиден и без browser egress, но тогда
     действует только на catalog HTTP и только в `FP_PROXY_MODE=all`. В
     `egress` режиме catalog и браузер direct, то есть регион — no-op.
     Doctor предупреждает об обоих случаях; при `egress_browser: true`
     предупреждения нет, потому что регион применяется к browser.

### Семантика выбора

- Провайдер **без** `egress_region` может использовать любой endpoint, в том
  числе помеченный регионом.
- Провайдер **с** `egress_region` использует только endpoints с точно этим
  регионом. Endpoints без региона и endpoints других регионов ему не подходят.
- Если в регионе нет здорового прокси, запрос завершается fail closed:
  `EgressProxyUnavailable` (у клиента обычно `503 provider_unavailable`).
  Кросс-регионального fallback и direct-fallback нет.
- Sticky selection привязан к `(provider_id, region, browser_only)`. HTTP и
  browser используют один `ProxyPool`, но отдельный sticky scope: browser
  выбирает только HTTP(S), HTTP-транспорт может закрепиться за SOCKS5. В
  mixed-пуле они могут использовать разные endpoints/IP.
- Health-check не region-aware: проверяются все endpoints пула с общим
  `FP_PROXY_HEALTH_URL` и периодом. Наличие региона не исключает endpoint из
  проверок и не создаёт отдельный health URL.
- При старте шлюз проверяет, что у каждого **enabled**-провайдера с
  `egress_proxy=true` и `egress_region` есть хотя бы один endpoint с этим
  тегом; иначе — `ConfigurationError` (без credentials). Disabled-провайдер
  не роутится и не блокирует запуск. При `FP_PROXY_MODE=off` регион
  провайдера не проверяется и не применяется, но синтаксис/ключи
  `FP_PROXY_REGIONS` всё равно валидируются, как и `FP_PROXY_URLS`.

### Примеры

Generic HTTP-провайдер с регионом и allowlist:

```json
{
  "id": "glm",
  "base_url": "https://glm.example.com/v1",
  "egress_proxy": true,
  "egress_region": "eu",
  "egress_allow_hosts": ["glm.example.com"]
}
```

Qwen/Arena browser egress с регионом:

```json
{
  "id": "qwen",
  "native": "qwen",
  "egress_proxy": true,
  "egress_browser": true,
  "egress_region": "college"
}
```

Для Qwen `egress_allow_hosts` по-прежнему запрещён (chat browser-only). У
Arena allowlist в `all` покрывает только catalog HTTP; browser chat direct,
поэтому для browser нужен ACL на прокси.

Если несколько провайдеров должны выходить через разные регионы, пометьте
прокси и задайте каждому провайдеру свой `egress_region`. Один endpoint может
иметь только один регион.

## Матрица провайдеров

| Провайдер | HTTP-трафик (`egress_proxy: true`) | Browser (`egress_browser: true`) | Всегда напрямую |
|---|---|---|---|
| GLM / Z.AI (`native: glm`) | chat-completion HTTP и связанные вызовы completion | не применимо | token store, Aliyun captcha, login, verification |
| DeepSeek (`native: deepseek`) | создание сессии, PoW-challenge, completion/SSE и cleanup | не применимо | token store, login, verification |
| GigaChat (`native: giga`) | `chat/completions` | не применимо | OAuth token endpoint, CA bundle/download; HITL-сессий для GigaChat нет |
| Generic HTTP / Pollinations | chat; в `all` — ещё models/health/discovery | не применимо | в `egress` — models/health/discovery |
| Qwen (`native: qwen`) | служебный HTTP (models/health считаются локально) | весь Playwright-контекст: страница, WAF/Cloudflare-челлендж, localStorage-токен, `/api/v2/*`, SSE | `freeproxy-auth`, `freeproxy-verify`, token store |
| Arena (`native: arena`) | catalog HTTP в `all` | весь Playwright-контекст: страница, Cloudflare/reCAPTCHA-челлендж, SSE | `freeproxy-auth`, `freeproxy-verify` |

При `egress_browser=true` в пуле (и в регионе провайдера, если он задан) должен
быть хотя бы один HTTP(S) endpoint: socks-only пул для browser — ошибка старта
и ERROR в doctor. HTTP-транспорт при этом может использовать SOCKS5; в
mixed-пуле browser и HTTP могут получить разные endpoints/IP.

Выбор конкретного endpoint'а внутри разрешённого режима дополнительно
фильтруется по `egress_region`: region-bound провайдер видит только прокси с
этой меткой. Health-check при этом остаётся общим для всех endpoints.

У native-провайдеров health/models часто считаются локально по token store и
не делают сетевой запрос. Поэтому `all` для GLM/DeepSeek/GigaChat почти не
меняет картину: их chat-транспорт и так проксируется в обоих режимах.

Для Qwen/Arena важно разделение флагов:

- **Qwen.** Chat выполняет Playwright-страница, отдельного HTTP chat-транспорта
  нет. Поэтому `egress_proxy=true` без `egress_browser=true` не направляет chat
  Qwen через пул: браузер остаётся прямым. `egress_allow_hosts` для Qwen
  запрещён: ему нечего ограничивать, а browser-трафик gateway не видит.
- **Arena.** `egress_proxy=true` в режиме `all` проксирует catalog HTTP, но при
  `egress_browser=false` сама браузерная сессия идёт напрямую. Upstream может
  видеть разные IP у catalog и chat (split IP). `egress_allow_hosts` для Arena
  действует только на catalog HTTP в `all`; в `egress` он не ограничивает
  ничего, а browser chat всегда direct — для browser нужен ACL прокси.
- При `egress_browser=true` проксируется **весь браузер**, включая загрузку
  страницы, запросы внутри `page.evaluate` и Cloudflare-челленджи. Прокси не
  умеет переключаться на другой endpoint посреди запроса: выбор происходит при
  запуске браузера, следующий запуск может взять другой здоровый прокси.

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
| `FP_PROXY_MAX_ATTEMPTS` | `2` | сколько endpoint'ов пробовать на один запрос; `1..5` |

Переменных окружения для browser egress и destination allowlist нет:
`egress_browser` и `egress_allow_hosts` задаются только в
`config/providers.json`. Регионы задаются в `FP_PROXY_REGIONS` (endpoint ->
метка) и `egress_region` (провайдер). Пул для HTTP и browser один и тот же —
`FP_PROXY_URLS`, `FP_PROXY_REGIONS` и режим `FP_PROXY_MODE` общие.

Каждый URL должен быть абсолютным `http://`, `https://`, `socks5://` или
`socks5h://` без path (пустой path и `/` допустимы), query и fragment. Порты по
умолчанию: `80` для HTTP, `443` для HTTPS, `1080` для обоих SOCKS5-вариантов.
IPv6 записывается в скобках: `http://[2001:db8::1]:8080`.

SOCKS5:

- используется только для HTTP-транспортов: chat/models/health/catalog,
  health-check, failover, region/allowlist;
- auth в URL поддерживается:
  `socks5://user:password@proxy.example:1080` (спецсимволы percent-encode'ьте);
- `socks5` и `socks5h` принимаются для совместимости URL-схем. В текущей
  реализации httpx/httpcore (`Socks5Connection`) **оба варианта передают
  доменное имя SOCKS5-прокси**, то есть DNS разрешается на стороне прокси.
  Не рассчитывайте, что `socks5` сделает локальный DNS;
- **Browser SOCKS5 в phase 2 сознательно не реализован.** Playwright умеет
  SOCKSv5, но browser-egress интеграция шлюза поддерживает только HTTP(S)
  (trusted-proxy/cookies policy). `egress_browser=true` требует хотя бы один
  HTTP(S) endpoint в регионе провайдера; socks-only пул для browser — ошибка
  старта (и doctor ERROR), а не runtime-сюрприз. HTTP и browser могут получить
  разные endpoints/IP в mixed-пуле.

## Health-check, sticky и fail closed

- При старте пул проверяет приватные адреса (если `FP_PROXY_ALLOW_PRIVATE=false`),
  затем параллельно делает первый probe всех endpoint'ов. Если проверка
  приватного адреса не прошла, шлюз не стартует.
- Активный probe — `GET FP_PROXY_HEALTH_URL` через конкретный прокси с
  `FP_PROXY_HEALTH_TIMEOUT_SECONDS`; успех — статус `2xx`/`3xx`. Остальные
  ответы и сетевые ошибки считаются неудачей. Probe повторяется каждые
  `FP_PROXY_HEALTH_INTERVAL_SECONDS`.
- Пассивные ошибки реальных запросов тоже учитываются: connect/proxy error,
  пассивный timeout/read/write, `RemoteProtocolError`, `407` от HTTP-прокси и
  запуск браузера, завершившийся Chromium-ошибкой прокси/туннеля
  (`ERR_PROXY_CONNECTION_FAILED`, `ERR_TUNNEL_CONNECTION_FAILED` и т.п.).
  Локальная ошибка Chrome/профиля/WAF и direct-режим прокси не штрафуют, а
  стрим-застой в direct-режиме не закрывает здоровый браузер. Ошибка чтения
  или закрытия тела уже полученного ответа (обрыв/таймаут после заголовков, в
  том числе в SSE) помечает endpoint unhealthy; запрос при этом не повторяется.
- **`407` от HTTP(S)-прокси — proxy auth failure.** Для HTTP-target пул
  закрывает ответ, помечает endpoint через `mark_failure("HTTP 407")` и, если
  тело запроса replayable, пробует следующий прокси; не-replayable запрос
  завершается fail closed без direct-fallback. Для HTTPS-target `407` на
  `CONNECT` приходит как `httpx.ProxyError` и также считается proxy failure.
  Если origin сам вернул `407` внутри уже установленного HTTPS-туннеля, пул
  всё равно считает это proxy failure: отличить origin-`407` от proxy-auth
  нельзя надёжно, а fail closed безопаснее, чем принять сомнительный ответ.
  Это осознанное решение.
- **`407` через SOCKS5-туннель — ответ upstream, а не proxy auth.** После
  успешного SOCKS5 CONNECT `407` приходит от origin; пул возвращает его
  клиенту, **не** закрывает ответ, не вызывает `mark_failure` и не делает
  failover. Ошибка SOCKS5 handshake/auth проявляется как `httpx.ProxyError` /
  connection error и обрабатывается существующим failover/fail-closed путём,
  а не этой веткой. Регрессионные тесты:
  `test_socks_upstream_407_is_not_treated_as_proxy_auth`,
  `test_socks_upstream_407_is_returned_without_penalty` и
  `test_http_proxy_407_is_still_a_proxy_failure`.
- `failures` растут до `FP_PROXY_FAILURE_THRESHOLD`, после чего endpoint
  помечается unhealthy и уходит в cooldown на
  `FP_PROXY_COOLDOWN_SECONDS`. Успешные заголовки обновляют latency и снимают
  cooldown, но **не сбрасывают** `failures`/`last_error`: иначе серия ответов
  `200` с оборванным телом никогда не достигла бы порога. Счётчик обнуляют
  только полностью прочитанное тело ответа и успешный active health probe.
- После cooldown endpoint снова доступен для пробной попытки. Если она
  успешна — здоровье восстанавливается; если нет — снова cooldown.
- Выбор **sticky per `(provider_id, region, browser_only)`**: провайдер по
  возможности ходит через тот же endpoint. Если endpoint начал сбоить,
  выбирается следующий здоровый; в пределах одного запроса уже опробованные
  endpoint'ы исключаются.
- `FP_PROXY_MAX_ATTEMPTS` ограничивает число попыток на запрос. Повтор возможен
  только для replayable тела (обычный JSON chat); потоковое тело не
  переотправляется.
- Если здоровых прокси нет, транспорт выбрасывает `EgressProxyUnavailable`.
  Для Qwen/Arena с `egress_browser: true` native-провайдер возвращает
  `proxy_unavailable`, а клиент в зависимости от alias обычно получает
  `503 provider_unavailable`. Прямого соединения не происходит.

## Рекомендуемая инфраструктура

- **Свой VPS.** Squid, 3proxy или аналогичный forward proxy с обязательной
  аутентификацией и firewall/allowlist по IP шлюза. Для `https://`-прокси
  используйте валидный сертификат. Не открывайте открытый forward proxy в
  интернет.
- **Cloudflare WARP в режиме локального proxy.** WARP слушает на loopback,
  поэтому нужен `FP_PROXY_ALLOW_PRIVATE=true`. Это удобный способ сменить
  egress IP, но WARP — внешний доверенный узел; оцените политику и приватность.
- **Oracle Cloud Free Tier / небольшой VPS.** Подходит для собственного
  egress со стабильным IP; настройте auth, логирование без секретов и лимиты.
- **VPN/прокси учебного заведения или компании.** Только если это разрешено
  политикой организации. Не используйте чужую инфраструктуру без согласия.

Почему не публичные бесплатные списки (ProxyScrape и т.п.):

- оператор прокси видит метаданные и может блокировать запросы или отвечать
  своей страницей (а при отключённой проверке TLS — подменять трафик);
- доступность и IP меняются без предупреждения, health-check будет постоянно
  «мигать»;
- в URL часто нет авторизации, а чужие credentials использовать нельзя;
- публичные прокси часто уже в блоклистах upstream и провоцируют WAF;
- это риск для аккаунтов и нарушение ToS провайдеров.

Автоматический импорт таких списков в шлюз не встроен: только ручной ввод
доверенных прокси.

## Диагностика

Сначала:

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

- `enabled` — создан ли активный пул; при `off` или пустом списке `false`.
- `mode` — `off`, `egress` или `all`.
- `safe_url` — `scheme://host:port` без username/password; `scheme` — один из
  `http`, `https`, `socks5`, `socks5h`.
- `region` — операторская метка endpoint'а или `null`.
- `healthy` — `true`/`false`/`null` (последний — probe ещё не завершался).
- `failures`, `cooldown_remaining`, `last_error` — состояние и последняя
  безопасная причина сбоя без URL, traceback и credentials.

В локальной консоли `/ui/providers` эта же сводка доступна в **read-only
карточке «Egress-прокси»**: режим, счётчики healthy/cooldown/unchecked,
`safe_url`/схема/регион/health/latency/failures/`last_error` каждого endpoint
и opted-in провайдеры с HTTP/browser-политикой, регионом и allowlist. Карточка
ничего не редактирует; настройка остаётся в `.env` и `config/providers.json`,
credentials и URL с userinfo не выводятся.

В элементах массива `providers` у `GET /admin/providers` и `GET /admin/status`
есть булевы `egress_proxy` и `egress_browser`: первый показывает HTTP-opt-in,
второй — browser-opt-in Qwen/Arena. Там же `egress_allow_hosts` — нормализованный
список хостов или `null` (allowlist не задан, разрешены все назначения), и
`egress_region` — операторская метка региона или `null`.

`freeproxy-status` печатает секцию `Egress proxy` с mode, количеством
валидных URL, списком opted-in провайдеров, их политикой
(`provider_policies`: `id`, `allow_hosts`, `region`, `browser`, `auth`), картой
`regions` (`safe_url -> region`) и ошибкой конфигурации. URL прокси с
credentials/userinfo не выводятся; `safe_url` (`scheme://host:port`) без
credentials может печататься в region-секции для диагностики. Хосты allowlist
и region-метки — не секрет.
`freeproxy-doctor` проверяет:

- пустой `FP_PROXY_URLS` при `FP_PROXY_MODE != off`;
- невалидный URL и неподдерживаемую схему (Settings проверяет синтаксис и при
  `off`);
- private/loopback без `FP_PROXY_ALLOW_PRIVATE` — literal-адреса и DNS-ответы
  для hostname endpoints (как при старте пула). DNS-ошибка — WARNING:
  startup сам пометит endpoint failed. С `--no-network` DNS-проверка
  пропускается;
- `FP_PROXY_MODE != off` без ни одного enabled-провайдера с opt-in;
- `egress_proxy: true` при `FP_PROXY_MODE=off`;
- enabled generic-провайдер с `egress_proxy=true` и не-HTTPS
  `base_url`/models/health — ERROR (как на startup); disabled-провайдеры не
  блокируют запуск и не дают ERROR;
- Qwen/Arena с `egress_proxy: true`, но `egress_browser: false` при активном
  пуле — WARNING: browser traffic stays direct, chat Qwen не использует egress,
  Arena проксирует только catalog HTTP в `all`; подсказка добавить
  `"egress_browser": true`;
- enabled native Qwen/Arena с `egress_browser=true` или GLM/DeepSeek с
  `egress_proxy=true` при активном пуле — WARNING: auth/verification остаются
  прямыми, login IP может отличаться от проксируемого chat; hint предлагает
  убрать egress или использовать ручной
  `freeproxy-auth login <provider> --cdp-url`;
- enabled `giga` + `egress_proxy: true` при `GIGA_VERIFY_SSL=false` — только
  при активном пуле; disabled giga не даёт ERROR;
- generic-провайдер с `egress_allow_hosts`: покрывает ли список `base_url`
  (ERROR) и, в режиме `all`, `models_url`/`health_check_url` (ERROR; в
  `egress` — WARNING, потому что control-запросы идут напрямую). Hint
  предлагает добавить хост или поставить `null`;
- native-провайдер с `egress_allow_hosts` — WARNING: gateway не может
  проверить реальные upstream-хосты; перечисляйте их вручную и держите
  browser egress на ACL прокси;
- Arena с `egress_allow_hosts` — отдельный WARNING: в `egress` режиме allowlist
  не действует (catalog и браузер direct), в `all` покрывает только catalog
  HTTP; browser chat всегда direct. Qwen с `egress_allow_hosts` — ошибка
  конфигурации, шлюз не стартует;
- `FP_PROXY_REGIONS` — ERROR при invalid JSON/не объекте, неизвестном
  `safe_url`, credentials в ключе, конфликтующих дубликатах и невалидном теге;
- enabled-провайдер с `egress_region` при `FP_PROXY_MODE != off` и отсутствии
  endpoint с этим тегом — ERROR (шлюз не стартует). Disabled-провайдер со
  stale-регионом не даёт ERROR. При `FP_PROXY_MODE=off` регион провайдера не
  проверяется, остаётся warning про игнорируемый egress; при этом сам
  `FP_PROXY_REGIONS` всё равно валидируется на старте;
- enabled-провайдер с `egress_browser=true` при `FP_PROXY_MODE != off`, но без
  HTTP(S) endpoint (в регионе, если он задан) — ERROR: Playwright не
  поддерживает SOCKS5. Если browser egress выключен, socks endpoints — не
  ошибка. При `FP_PROXY_MODE=off` проверка не блокирует запуск.

Типовые ошибки и их разбор — в
[troubleshooting/egress.md](troubleshooting/egress.md).

## Ограничения

- HTTP(S) и SOCKS5 (`socks5`/`socks5h`) поддерживаются для HTTP-транспортов.
  PAC и цепочки прокси не поддерживаются. Browser SOCKS5 в phase 2 сознательно
  не реализован: Playwright умеет SOCKSv5, но browser-egress шлюза использует
  только HTTP(S).
- Mixed pool может дать HTTP и browser разные endpoints/IP: browser выбирает
  только HTTP(S), HTTP-транспорт может закрепиться за SOCKS5. Sticky для
  browser и HTTP раздельный (`browser_only`), поэтому при mixed-пуле split IP
  ожидаем и не является ошибкой.
- В текущем httpx/httpcore и `socks5`, и `socks5h` передают доменное имя
  SOCKS5-прокси (DNS на стороне прокси). Локальный DNS для `socks5` не
  выполняется; не полагайтесь на различие схем.
- `egress_region` — операторская метка, не GeoIP. Шлюз не проверяет страну,
  провайдера или физическое расположение прокси; неверная метка приведёт к
  fail closed, а не к автоматическому выбору «правильного» региона.
- Один endpoint имеет не более одного региона; провайдер выбирает ровно один
  регион. Кросс-регионального fallback нет, endpoints без региона недоступны
  region-bound провайдеру. HTTP и browser используют одну регион-метку, но
  sticky scope включает `browser_only`, поэтому в mixed-пуле endpoint может
  отличаться.
- Playwright проксирует весь browser context; отдельный прокси на запрос
  невозможен. Внутри одного браузерного запроса failover нет. Без
  `egress_browser: true` браузер Qwen/Arena всегда стартует с
  `--no-proxy-server`, независимо от `egress_proxy`.
- Смена IP может сама по себе вызвать WAF/Cloudflare, особенно у Qwen/Arena.
  HITL-проверка идёт напрямую, поэтому возможен конфликт IP-сессии.
- В режиме `egress` chat идёт через прокси, а models/health/discovery —
  напрямую. У generic HTTP-провайдеров upstream может видеть два разных IP; для
  IP-привязанных сессий это иногда мешает.
- У Qwen/Arena `egress_proxy: true` без `egress_browser: true` даёт split IP:
  HTTP control/catalog может идти через пул, а браузер — напрямую. Для Arena
  это особенно заметно в `all`, где catalog HTTP проксируется, а chat — нет.
- Отдельного browser-пула нет: HTTP и browser используют один `ProxyPool` и
  один `FP_PROXY_URLS`. Browser может выбрать только HTTP(S) endpoint
  (`select(browser_only=True)`), HTTP-транспорт — HTTP(S) или SOCKS5; sticky
  scope у них раздельный (region + browser_only). В mixed-пуле возможны разные
  endpoints/IP.
- `egress_allow_hosts` проверяет только хост из URL: без порта, path, query и
  scheme. Он не резолвит DNS и не сверяет peer IP, поэтому DNS rebinding и
  подмена ответа прокси/резолвера остаются вне модели угроз. Это фильтр
  назначений, а не сетевая изоляция.
- Allowlist не применяется к browser-трафику Qwen/Arena: при
  `egress_browser: true` его нельзя задать, а при `egress_browser: false`
  браузер идёт напрямую. Для Qwen он вообще запрещён (chat browser-only). Для
  Arena в `all` он покрывает только catalog HTTP, в `egress` — ничего. Для
  browser egress нужен ACL на прокси.
- Проверка приватных DNS-ответов выполняется при старте пула; последующая
  смена DNS (в том числе DNS rebinding) не перепроверяется, peer IP после
  подключения не сверяется. Используйте доверенные прокси и DNS.
- Half-open после cooldown допускает одну пробную попытку на провайдера, но
  несколько провайдеров могут одновременно попасть на один endpoint. Счётчик
  `failures` общий, поэтому возможны гонки между параллельными запросами.
- Автотесты используют mock и plain-HTTP локальный прокси. Реальный HTTPS
  `CONNECT`-туннель, прокси с auth и поведение настоящего Chrome проверяются
  только вручную по чек-листу выше.
- Состояние пула (health, cooldown, sticky) хранится в памяти процесса и
  сбрасывается при перезапуске.
- `FP_PROXY_URLS` с credentials — секрет. Он не должен попадать в логи,
  скриншоты, issue и Git.
- Пул не является анонимайзером и не скрывает аккаунт от провайдера.

## Юридические аспекты и ToS

Ответственность за использование egress-прокси лежит на операторе. Многие
провайдеры запрещают автоматизированный доступ, использование VPN/прокси,
датацентровых IP или обход региональных ограничений; это может привести к
блокировке аккаунта. Не используйте прокси, чтобы обходить лимиты, captcha,
WAF или решения о блокировке. Не направляйте через пул чужие аккаунты без
согласия. Соблюдайте локальные законы, договоры с провайдерами и политику
организации, чью инфраструктуру вы используете.

Browser egress усиливает риск: через прокси проходит не отдельный chat-запрос,
а вся сессия Qwen/Arena, включая cookies, localStorage-токен и прохождение
WAF/Cloudflare. Включайте `egress_browser` только если провайдер и
прокси-оператор явно допускают такой трафик.

### Решение phase 2

- **Только доверенные прокси.** Собственный VPS, корпоративный egress или
  локальный sidecar. Публичные, бесплатные и чужие прокси-списки запрещены.
- **Не обходить защиту и лимиты.** Прокси не должен использоваться для обхода
  captcha, WAF, rate limit, региональных ограничений или решения провайдера о
  блокировке. Шлюз не автоматизирует этот обход и не подключает сторонние
  captcha-сервисы.
- **Проверять ToS до включения.** Оператор проверяет условия Qwen/Arena и
  правила прокси, включая допустимость передачи cookies, localStorage-токенов
  и браузерной сессии, а также требования к IP и датацентровому трафику.
- **Ответственность оператора.** Блокировка аккаунта, нарушение ToS и любой
  трафик через прокси — зона ответственности того, кто включил флаги. Этот
  раздел — документация, а не runtime-предупреждение: шлюз не проверяет ToS
  автоматически.

Прокси-оператор может вести собственные логи. Шлюз не логирует URL и
credentials прокси, но это не отменяет рисков на стороне самого прокси.

## Связанные документы

- [README](../README.md) — быстрый старт и обзор.
- [architecture.md](architecture.md) — место `egress.py` в потоке запроса.
- [troubleshooting.md](troubleshooting.md) — ошибки egress и команды проверки.
- [verification.md](verification.md) — HITL и прямое подключение браузера.
- [providers.md](providers.md) — нативные провайдеры и их транспорт.
- [api.md](api.md) — поля `egress_proxy`/`egress_browser` в админке.
- [.env.example](../.env.example) — шаблон переменных `FP_PROXY_*`.
