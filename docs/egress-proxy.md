# Egress-прокси (opt-in пул)

FreeProxyAPI умеет направлять часть исходящего трафика через **управляемый пул
доверенных HTTP(S)-прокси**. Пул выключен по умолчанию и включается только
явным opt-in. Интерактивный вход (`freeproxy-auth`), проверка
(`freeproxy-verify`), OAuth token endpoint GigaChat, Aliyun captcha SDK и
установка CA **всегда идут напрямую**. Gateway-браузер Qwen/Arena при opt-in,
наоборот, использует прокси целиком: загрузку страницы, in-page `fetch`,
localStorage-токен и WAF/Cloudflare-челлендж, который браузер проходит во время
запроса. Playwright не умеет выбирать прокси на отдельный запрос, поэтому это
осознанный риск доверенного прокси, а не «auth всегда direct». Если все прокси
недоступны, запросы выбранного провайдера завершаются ошибкой, а не уходят
напрямую: это fail closed.

Пул не связан с `HTTP_PROXY`/`HTTPS_PROXY` из окружения. Внутренние
HTTP-клиенты по-прежнему работают с `trust_env=False`, а браузеры без
egress-прокси — с `--no-proxy-server`. Поэтому случайная переменная в shell не
может перехватить токены провайдеров.

> [!CAUTION]
> **Статус: экспериментальная функция, требует серьезной проверки.**
> Автотесты покрывают конфигурацию, fail closed, redaction и mock/local-proxy
> сценарии, но не заменяют ручной e2e с реальным доверенным прокси,
> Chrome/Chromium и реальными аккаунтами. Не включайте egress в production,
> пока не пройден чек-лист ниже.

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
  установка CA всегда идут напрямую. Это не относится к gateway-браузеру
  Qwen/Arena: при opt-in он целиком работает через пул, включая in-page
  WAF/Cloudflare-челлендж и localStorage-токен. Это осознанный риск
  доверенного прокси; если такая модель не подходит, не включайте
  `egress_proxy` для Qwen/Arena.
- **Модель угроз для Qwen/Arena.** Прокси видит адреса назначения и весь
  сетевой путь браузерной сессии, включая загрузку страницы, in-page `fetch`,
  WAF/Cloudflare-челлендж и запросы с localStorage-токеном. При корректной
  TLS-проверке HTTPS-содержимое остаётся зашифрованным (CONNECT-туннель), но
  прокси всё равно может блокировать, логировать метаданные или подменять
  ответы при ослабленном TLS. Считайте его доверенным участником сессии.
- **Учётные данные только в `FP_PROXY_URLS`.** Значение хранится как
  `SecretStr`, не печатается в логах, `freeproxy-status` и админке. В
  `/admin/*` отдаётся `safe_url` без userinfo. Не коммитьте `.env` и не
  дублируйте пароль прокси в `config/providers.json`.
- **Приватные адреса по умолчанию запрещены.** `FP_PROXY_ALLOW_PRIVATE=false`
  блокирует literal non-global адреса (loopback/private/CGNAT/link-local/
  reserved/multicast/unspecified) и DNS-ответы с приватными адресами.
  Включайте `true` только для доверенного локального sidecar (например, WARP).
- **Fail closed.** Для провайдера с `egress_proxy: true` нет direct-fallback.
  Alias fallback на другого провайдера всё ещё работает; если тот провайдер не
  opted-in, его трафик пойдёт напрямую.

## Статус и обязательная ручная проверка

Egress-прокси — экспериментальная функция. Автотесты проверяют конфигурацию,
fail closed, redaction и сценарии с mock/local-proxy, но не заменяют
end-to-end проверку с реальной инфраструктурой. Перед production пройдите
чек-лист:

- [ ] **Реальный доверенный HTTP(S)-прокси.** TLS и авторизация включены,
  `CONNECT` работает, на неверные credentials прокси отвечает `407`, а не
  пропускает запрос.
- [ ] **WARP/локальный sidecar.** Проверьте отдельно;
  `FP_PROXY_ALLOW_PRIVATE=true` допустим только для доверенного локального
  прокси.
- [ ] **Реальный Chrome/Chromium для Qwen/Arena.** Первый запуск, прохождение
  WAF/Cloudflare/Aliyun, смена IP, сохранение профиля; `freeproxy-verify`
  всегда идёт напрямую.
- [ ] **GigaChat.** OAuth token endpoint идёт direct, TLS/CA bundle валиден,
  chat идёт через прокси.
- [ ] **SSE/streaming.** Длинные ответы, обрыв клиента, таймауты, корректный
  cleanup слотов и семафоров.
- [ ] **Rate limits.** Один клиентский запрос считается один раз, provider
  attempt — по правилам проекта; proxy failover не даёт дубль upstream.
- [ ] **Fail closed.** Остановите все прокси и убедитесь, что direct-запросов
  нет; alias уходит на другого провайдера только если тот не opted-in.
- [ ] **Админка и CLI.** `/admin/status`, `/admin/providers`,
  `freeproxy-status` и `freeproxy-doctor` не показывают credentials.
- [ ] **Юридическая проверка.** ToS провайдера и правила выбранного прокси
  допускают такой трафик.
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

1. Возьмите собственный доверенный HTTP(S)-прокси (VPS, WARP, корпоративный
   egress). Проверьте его доступность вне шлюза, не записывая пароль в историю
   shell.
2. Пропишите пул в `.env` (файл должен быть с правами `0600`):

   ```dotenv
   FP_PROXY_URLS=http://proxy1.example:3128,http://proxy2.example:3128
   FP_PROXY_MODE=egress
   # Только для локального доверенного sidecar:
   # FP_PROXY_ALLOW_PRIVATE=true
   ```

   Если прокси требует авторизацию, credentials можно указать в URL:

   ```dotenv
   FP_PROXY_URLS=http://user:password@proxy1.example:3128
   ```

   Спецсимволы в логине/пароле percent-encode'ьте (`@` → `%40`, `:` → `%3A`).
   Не используйте реальные значения в документации и скриншотах.

3. В `config/providers.json` (или в вашем `FP_PROVIDERS_FILE`) добавьте флаг
   нужному провайдеру. Это фрагмент существующей записи:

   ```json
   {
     "id": "glm",
     "egress_proxy": true
   }
   ```

   Флаг добавляется в существующую запись провайдера, а не создаёт новую.
   Провайдер без флага остаётся direct.

4. Перезапустите шлюз: `Settings` и реестр провайдеров читаются при старте.

5. Проверьте:

   ```bash
   uv run freeproxy-doctor
   uv run freeproxy-status
   curl -H "X-Admin-Key: <admin-key>" http://127.0.0.1:8080/admin/providers
   ```

   Без `FP_ADMIN_API_KEY` GET-запрос к админке разрешён только с loopback.
   `freeproxy-doctor` проверяет конфигурацию, но не заменяет сетевую проверку
   доступности прокси. `freeproxy-check` отправляет реальный chat в шлюз,
   поэтому его результат уже учитывает пул.

## Режимы

| Тип трафика | `off` | `egress` | `all` |
|---|---|---|---|
| `POST /v1/chat/completions` у провайдера с `egress_proxy: true` | напрямую | через пул | через пул |
| `GET /models`, discovery и health generic HTTP-провайдера с opt-in | напрямую | напрямую | через пул |
| Qwen/Arena с opt-in: весь gateway-браузер (страница и `fetch`) | напрямую | через пул | через пул |
| Arena с opt-in: catalog HTTP | напрямую | напрямую | через пул |
| GigaChat: OAuth token endpoint | напрямую | напрямую | напрямую |
| `freeproxy-auth`, `freeproxy-verify`, captcha, login, CA | напрямую | напрямую | напрямую |

- `off` — значение по умолчанию. Пул не создаётся, даже если
  `FP_PROXY_URLS` заполнен; `egress_proxy: true` игнорируется. Синтаксис
  `FP_PROXY_URLS` при этом всё равно проверяется `Settings` при старте:
  невалидный URL завершает запуск ошибкой, даже когда пул выключен (fail-fast).
- `egress` — консервативный режим: проксируется только chat/completions
  (у Qwen/Arena — весь браузер, потому что Playwright не умеет выбирать прокси
  на отдельный запрос).
- `all` — дополнительно проксируются служебные HTTP-запросы generic
  провайдеров: models, health, discovery и catalog Arena.

Админские endpoints шлюза (`/admin/*`) локальные: пул к ним не применяется.
`freeproxy-check` — клиент шлюза; его тестовый chat подчиняется обычной
маршрутизации и может пройти через пул.

## Матрица провайдеров

| Провайдер | Что проксируется | Что всегда напрямую |
|---|---|---|
| GLM / Z.AI (`native: glm`) | chat-completion HTTP и связанные вызовы completion | token store, Aliyun captcha, login, verification |
| DeepSeek (`native: deepseek`) | создание сессии, PoW-challenge, completion/SSE и cleanup | token store, login, verification |
| GigaChat (`native: giga`) | `chat/completions` | OAuth token endpoint, CA bundle/download; HITL-сессий для GigaChat нет |
| Generic HTTP / Pollinations | chat; в `all` — ещё models/health/discovery | в `egress` — models/health/discovery |
| Qwen (`native: qwen`) | весь Playwright-контекст: страница, WAF/Cloudflare-челлендж, localStorage-токен, `/api/v2/*`, SSE | `freeproxy-auth`, `freeproxy-verify`, token store |
| Arena (`native: arena`) | весь Playwright-контекст: страница, Cloudflare/reCAPTCHA-челлендж, SSE; в `all` — ещё catalog HTTP | в `egress` — catalog HTTP; `freeproxy-auth`, `freeproxy-verify` |

У native-провайдеров health/models часто считаются локально по token store и
не делают сетевой запрос. Поэтому `all` для GLM/DeepSeek/GigaChat почти не
меняет картину: их chat-транспорт и так проксируется в обоих режимах.

Важно для Qwen/Arena: проксируется **весь браузер**, включая загрузку
страницы, запросы внутри `page.evaluate` и Cloudflare-челленджи. Прокси не
умеет переключаться на другой endpoint посреди запроса: выбор происходит при
запуске браузера, следующий запуск может взять другой здоровый прокси.

## Переменные окружения

| Переменная | По умолчанию | Ограничения и смысл |
|---|---:|---|
| `FP_PROXY_URLS` | пусто | HTTP(S)-прокси через запятую или перевод строки; credentials в URL допустимы; пустые и дублирующиеся записи отбрасываются |
| `FP_PROXY_MODE` | `off` | `off`, `egress` или `all`; значение кроме `off` требует хотя бы одного URL |
| `FP_PROXY_ALLOW_PRIVATE` | `false` | разрешить loopback/private/link-local/reserved/multicast/unspecified и `localhost`; только для доверенного локального sidecar |
| `FP_PROXY_HEALTH_URL` | `https://1.1.1.1/cdn-cgi/trace` | абсолютный HTTP(S)-URL без credentials, query и fragment; через него проверяется каждый прокси |
| `FP_PROXY_HEALTH_INTERVAL_SECONDS` | `60` | период активных probe; `> 0`, `<= 3600` |
| `FP_PROXY_HEALTH_TIMEOUT_SECONDS` | `5` | таймаут одного probe; `> 0`, `<= 60` |
| `FP_PROXY_FAILURE_THRESHOLD` | `2` | сколько ошибок подряд до cooldown; `1..10` |
| `FP_PROXY_COOLDOWN_SECONDS` | `60` | длительность cooldown; `> 0`, `<= 3600` |
| `FP_PROXY_MAX_ATTEMPTS` | `2` | сколько endpoint'ов пробовать на один запрос; `1..5` |

Каждый URL должен быть абсолютным `http://` или `https://` без path (пустой
path и `/` допустимы), query и fragment. Порт по умолчанию — `80` для HTTP и
`443` для HTTPS. IPv6 записывается в скобках: `http://[2001:db8::1]:8080`.
Схема `socks5` не поддерживается.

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
- **Любой `407` через пул — это ошибка прокси (proxy auth).** Для HTTP-target
  пул закрывает ответ, помечает endpoint через `mark_failure("HTTP 407")` и,
  если тело запроса replayable, пробует следующий прокси; для HTTPS-target
  `407` на `CONNECT` приходит как `httpx.ProxyError`. Если origin сам вернул
  `407` внутри уже установленного HTTPS-туннеля, пул всё равно считает это
  proxy failure: отличить origin-`407` от proxy-auth нельзя надёжно, а fail
  closed безопаснее, чем принять сомнительный ответ. Это осознанное решение.
  Если запрос нельзя безопасно повторить, он завершается ошибкой без
  direct-fallback.
- `failures` растут до `FP_PROXY_FAILURE_THRESHOLD`, после чего endpoint
  помечается unhealthy и уходит в cooldown на
  `FP_PROXY_COOLDOWN_SECONDS`. Успешные заголовки обновляют latency и снимают
  cooldown, но **не сбрасывают** `failures`/`last_error`: иначе серия ответов
  `200` с оборванным телом никогда не достигла бы порога. Счётчик обнуляют
  только полностью прочитанное тело ответа и успешный active health probe.
- После cooldown endpoint снова доступен для пробной попытки. Если она
  успешна — здоровье восстанавливается; если нет — снова cooldown.
- Выбор **sticky per provider**: провайдер по возможности ходит через тот же
  endpoint. Если endpoint начал сбоить, выбирается следующий здоровый; в
  пределах одного запроса уже опробованные endpoint'ы исключаются.
- `FP_PROXY_MAX_ATTEMPTS` ограничивает число попыток на запрос. Повтор возможен
  только для replayable тела (обычный JSON chat); потоковое тело не
  переотправляется.
- Если здоровых прокси нет, транспорт выбрасывает `EgressProxyUnavailable`.
  Для Qwen/Arena native-провайдер возвращает `proxy_unavailable`, а клиент в
  зависимости от alias обычно получает `503 provider_unavailable`. Прямого
  соединения не происходит.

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
- `safe_url` — `scheme://host:port` без username/password.
- `healthy` — `true`/`false`/`null` (последний — probe ещё не завершался).
- `failures`, `cooldown_remaining`, `last_error` — состояние и последняя
  безопасная причина сбоя без URL, traceback и credentials.

`freeproxy-status` печатает секцию `Egress proxy` с mode, количеством
валидных URL, списком opted-in провайдеров и ошибкой конфигурации. Сами URL и
credentials не выводятся. `freeproxy-doctor` проверяет:

- пустой `FP_PROXY_URLS` при `FP_PROXY_MODE != off`;
- невалидный URL и неподдерживаемую схему (Settings проверяет синтаксис и при
  `off`);
- private/loopback без `FP_PROXY_ALLOW_PRIVATE` — только при активном пуле
  (`FP_PROXY_MODE != off`);
- `FP_PROXY_MODE != off` без ни одного enabled-провайдера с opt-in;
- `egress_proxy: true` при `FP_PROXY_MODE=off`;
- `giga` + `egress_proxy: true` при `GIGA_VERIFY_SSL=false` — только при
  активном пуле.

Типовые ошибки и их разбор — в
[troubleshooting.md](troubleshooting.md#egress-прокси).

## Ограничения

- Только HTTP/HTTPS-прокси. SOCKS5, PAC и цепочки прокси не поддерживаются.
- Playwright проксирует весь browser context; отдельный прокси на запрос
  невозможен. Внутри одного браузерного запроса failover нет.
- Смена IP может сама по себе вызвать WAF/Cloudflare, особенно у Qwen/Arena.
  HITL-проверка идёт напрямую, поэтому возможен конфликт IP-сессии.
- В режиме `egress` chat идёт через прокси, а models/health/discovery —
  напрямую. У generic HTTP-провайдеров upstream может видеть два разных IP; для
  IP-привязанных сессий это иногда мешает.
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

Прокси-оператор может вести собственные логи. Шлюз не логирует URL и
credentials прокси, но это не отменяет рисков на стороне самого прокси.

## Связанные документы

- [README](../README.md) — быстрый старт и обзор.
- [architecture.md](architecture.md) — место `egress.py` в потоке запроса.
- [troubleshooting.md](troubleshooting.md) — ошибки egress и команды проверки.
- [verification.md](verification.md) — HITL и прямое подключение браузера.
- [providers.md](providers.md) — нативные провайдеры и их транспорт.
- [api.md](api.md) — поля `egress_proxy` в админке.
- [.env.example](../.env.example) — шаблон переменных `FP_PROXY_*`.
