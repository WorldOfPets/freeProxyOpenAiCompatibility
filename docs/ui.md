# Локальный веб-интерфейс (`/ui`)

FreeProxyAPI содержит встроенный локальный UI для управления шлюзом без
запоминания `curl`-команд. Он не заменяет `/v1` и `/admin`: это HTML-оболочка
над теми же сервисами, с отдельной серверной сессией, CSRF-защитой и строгим
CSP. Никакие CDN, npm-сборка и Google Fonts не используются — все ассеты,
включая self-hosted IBM Plex, лежат в пакете `freeproxy`.

## Запуск

```bash
uv run freeproxy-up
# готовит keyless loopback UI: очищает FP_ADMIN_API_KEY в .env (с бэкапом),
# записывает FP_LOCAL_UI=1, запускает gateway и автоматически открывает
# http://127.0.0.1:8080/ui в браузере; если браузер не открылся — откройте URL

uv run freeproxy
# ручной запуск с уже настроенным .env
# UI:      http://127.0.0.1:8080/ui
# Swagger: http://127.0.0.1:8080/docs
```

UI не нужно включать отдельным флагом и он не попадает в OpenAPI, чтобы не
менять OpenAI-контракт.

## Доступ

По умолчанию `uv run freeproxy-up` готовит keyless loopback UI: очищает
`FP_ADMIN_API_KEY` в `.env` (для существующего файла — с бэкапом) и записывает
`FP_LOCAL_UI=1`; после успешного запуска UI открывается в браузере
автоматически, а если браузер не открылся — откройте
`http://127.0.0.1:8080/ui` вручную. Если админ-ключ настроен вручную (и шлюз
запущен через `uv run freeproxy`), `GET /ui` показывает форму входа. Режимы
повторяют правила `/admin/*`:

1. **`FP_ADMIN_API_KEY` задан.** `GET /ui` показывает форму входа. Ключ
   проверяется через `secrets.compare_digest`; при успехе серверный session ID
   **ротируется** (старая pre-auth сессия удаляется), а cookie `fp_ui_session`
   выдаётся заново. Неверный ключ возвращает `401` с общим сообщением без эха
   введённого значения. Неудачные попытки ограничены: 5 ошибок за 60 секунд на
   peer IP. При `FP_TRUST_PROXY_HEADERS=true`, заданном admin key и прямом
   peer из `FP_TRUSTED_PROXIES` ключом throttle становится правый непустой хоп
   `X-Forwarded-For` (добавленный ближайшим прокси); `X-Real-IP` используется
   только если `X-Forwarded-For` отсутствует или пуст. Значения проверяются
   как IP, невалидный `X-Forwarded-For` даёт fallback на прямой peer (без
   перехода к `X-Real-IP`). Без флага, без admin key или если peer не входит
   в `FP_TRUSTED_PROXIES` forwarding-заголовки для throttle не используются.
   Тот же throttle применяется к `/admin/*` (5 неверных `X-Admin-Key` → `429`,
   scope `admin`); успешный ключ очищает счётчик.
2. **`FP_ADMIN_API_KEY` пуст и `FP_LOCAL_UI=1`.** UI и `/admin/*` доступны
   только с loopback (`127.0.0.1`, `::1`, `localhost`). Запросы с `Forwarded`,
   `X-Forwarded-For`, `X-Real-IP`, `CF-Connecting-IP`, `True-Client-IP`,
   `X-Client-IP` или не-loopback `Host` отклоняются с `403`;
   `X-Forwarded-Proto` не запрещён, но игнорируется (схема берётся из самого
   запроса). Для safe-запросов (`GET`/`HEAD`/`OPTIONS`) переданный `Origin`
   должен совпадать с `scheme://Host[:port]` запроса (схема — из самого
   запроса, без `X-Forwarded-Proto`); чужой `Origin` и `Origin: null`
   отклоняются с `403`, запрос без `Origin` обрабатывается как раньше. Формы
   `POST` (`login`/`logout`) используют прежнюю CSRF/`Origin`-политику.
3. **`FP_ADMIN_API_KEY` пуст и `FP_LOCAL_UI` выключен.** UI и `/admin/*`
   отвечают `403`: без ключа эти поверхности закрыты, даже с loopback.

Ключ без режима `local` остаётся сетевым барьером. Keyless-режим для одной
доверенной loopback-машины включается по умолчанию командой
`uv run freeproxy-up`: она очищает `FP_ADMIN_API_KEY` в `.env` (с бэкапом для
существующего файла), записывает `FP_LOCAL_UI=1` и после успешного запуска
автоматически открывает UI `http://127.0.0.1:8080/ui` в браузере (если браузер
не открылся — откройте URL вручную). Изменение `.env` применяется к уже
запущенному gateway только после его перезапуска.

Команда отказывается работать, если `FP_ADMIN_API_KEY` задан в окружении
процесса или там явно задан ложный `FP_LOCAL_UI` (`false`/`0`/`no`/`off`):
значение `FP_LOCAL_UI` в окружении процесса перекрывает `.env`. Без `--force`
она также откажется, если `FP_HOST` в `.env` или в окружении процесса либо
хост из `--base-url` не loopback, либо при `FP_TRUST_PROXY_HEADERS=true`;
`--force` обходит только эту unsafe-проверку с предупреждением, но не отказы
из-за process environment. Один и тот же хост reverse proxy не определяется и
может подставить loopback `Host`, поэтому на общем или проксируемом хосте
admin key обязателен: задайте `FP_ADMIN_API_KEY` и `FP_LOCAL_UI=false` в `.env`
и запускайте `uv run freeproxy` напрямую (`freeproxy-up` на loopback по
умолчанию снова очистит ключ). На форме входа та же подсказка.

Все страницы `/ui/*` и все `/ui/api/*`, кроме `/ui/static/*`, используют
серверную сессию. `/ui/static/*` отдаётся без сессии (только CSS/JS пакета),
но в loopback-режиме подчиняется той же проверке `Host`, `Forwarded`,
`X-Forwarded-For`, `X-Real-IP`, `CF-Connecting-IP`, `True-Client-IP`,
`X-Client-IP` и `Origin` для safe-методов; при заданном admin key ассеты
доступны до входа, чтобы загрузилась страница логина.

## Сессии, CSRF и cookie

- Сессии in-memory: абсолютный TTL 8 часов и idle TTL 30 минут, не более 256
  штук. `get` обновляет `last_seen_at`; просроченные по любому TTL удаляются при
  обращении. При переполнении сначала вытесняются только pre-auth сессии
  (`authenticated=false`); если все слоты заняты authenticated-сессиями, новая
  сессия не создаётся, а UI отвечает безопасным `503 ui_capacity`. Это
  осознанно: несколько воркеров uvicorn не разделяют сессии и ring buffer
  логов, запускайте один процесс.
- Cookie: `fp_ui_session`, `HttpOnly`, `SameSite=Lax`, `Path=/ui`,
  `Max-Age=28800`, `Secure` при HTTPS. В admin-key режиме
  `X-Forwarded-Proto: https` учитывается только при
  `FP_TRUST_PROXY_HEADERS=true` и прямом peer из `FP_TRUSTED_PROXIES`; без
  флага он игнорируется даже от loopback. Берётся правый непустой хоп
  `http|https`. Включение `FP_TRUST_PROXY_HEADERS=true` без доверенного peer в
  списке forwarding-доверия не даёт: удалённый reverse proxy нужно добавить в
  `FP_TRUSTED_PROXIES` (CIDR), локальный loopback-прокси входит в default
  `127.0.0.0/8,::1/128`. Флаг включайте только для доверенного reverse proxy,
  который сам вычищает клиентские
  `X-Forwarded-Proto`/`X-Forwarded-For`/`X-Real-IP`.
- CSRF-токен хранится на сервере и рендерится в `<meta name="csrf-token">` и
  hidden input формы. Для изменяющих запросов нужен `X-CSRF-Token` (JSON/fetch)
  или поле `csrf_token` (HTML-форма). Сравнение — constant-time.
- Для изменяющих запросов дополнительно проверяются `Origin` (если передан) и
  `Sec-Fetch-Site`: разрешены только same-origin и `none`.
  `cross-site`/`same-site` и чужой `Origin` дают `403`. Литерал `Origin: null`
  считается отсутствием проверяемого origin (нативный form POST при
  `no-referrer`, opaque/sandboxed контексты), но CSRF-токен всё равно
  обязателен; произвольные значения `Origin` запрещены. В режиме admin key
  `X-Forwarded-Proto` учитывается для сверки схемы за TLS reverse proxy только
  при `FP_TRUST_PROXY_HEADERS=true` и прямом peer из `FP_TRUSTED_PROXIES`; без
  admin key или флага он игнорируется. В loopback-режиме `X-Forwarded-Proto`
  игнорируется, а `Forwarded`/`X-Forwarded-For`/proxy-marker заголовки
  запрещены. Проверка `Origin` для safe-запросов в keyless loopback-режиме
  описана в разделе «Доступ».
- `POST /ui/logout` требует CSRF, удаляет серверную сессию и cookie.
- Форма login/logout читается с лимитом 64 КБ и `FP_BODY_READ_TIMEOUT_SECONDS`;
  превышение — `413 payload_too_large`, таймаут — `408 request_timeout`.
  Проверка размера выполняется до добавления чанка в буфер.
- UI пишет audit-события `ui.login` (success/failure/blocked), `ui.logout`,
  `ui.rate_limit`, `ui.provider_reset`, `ui.auth_export`, `ui.gateway_pause` в
  `freeproxy.audit`: только `event`, `status`, `state`, `actor="ui"`,
  profile/provider и `request_id`, без ключей, токенов, prompt и IP.
  Некорректный `provider_id` в reset отклоняется до сброса и пишется в audit
  как `provider=invalid`, а управляющие символы в audit-полях экранируются в
  текстовом логе.
- CSRF-токен не является секретом, но и он, и session ID не пишутся в логи.

## Заголовки безопасности

Для каждого ответа под `/ui` (включая `/ui/static/*`) выставляются:

```text
Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'
X-Content-Type-Options: nosniff
Referrer-Policy: no-referrer
X-Frame-Options: DENY
Permissions-Policy: camera=(), microphone=(), geolocation=()
Cross-Origin-Opener-Policy: same-origin
Cross-Origin-Resource-Policy: same-origin
Cache-Control: no-store
```

Middleware — чистый ASGI, поэтому SSE не буферизуется. На `/docs`, `/redoc`,
`/openapi.json`, `/v1/*` и `/admin/*` CSP не навешивается. Даже 500-е ответы
`/ui` (HTML и JSON) получают эти заголовки явно, потому что exception handler
находится вне UI-middleware. Error-страницы с активной сессией получают
реальный CSRF-токен, поэтому logout-форма на них работает.

HTML-шаблоны используют Jinja autoescape; динамические значения не помечаются
`|safe`. JS вставляет данные через `textContent`/`createElement`, без
`innerHTML`, `eval` и inline-обработчиков.

## Страницы

| Путь | Назначение |
|---|---|
| `/ui` | dashboard: статус-строка, пауза шлюза, сводка, предупреждения, лимиты |
| `/ui/login` | форма admin key (в loopback-режиме редиректит на `/ui`) |
| `/ui/logout` | `POST` + CSRF, завершение сессии |
| `/ui/providers` | health, breaker, RPM/квоты/concurrency, сброс провайдера, read-only egress-карточка |
| `/ui/models` | алиасы, fallback-цепочки, доступные модели |
| `/ui/auth` | auth-статус, GigaChat credentials, экспорт auth-файлов |
| `/ui/logs` | ring buffer логов с фильтрами и polling |
| `/ui/playground` | «Чат» (бывший Playground): многоходовой тестовый чат через SSE |
| `/ui/opencode` | генератор `opencode.jsonc` (без ключа) |

В верхнем меню первой идёт акцентная кнопка с иконкой **«Чат»** (маршрут
`/ui/playground`, прежнее название «Playground»); остальные разделы — обычные
ссылки. Переименование не меняет URL, внутренние имена `playground` и ключи
`freeproxy.playground.*`.

Страницы dashboard/providers/models/auth/opencode рендерят начальные данные
сервером и полезны без JS. Вход и выход работают нативными HTML-формами без
JavaScript; JS добавляет inline-ошибки и удобство. Для переключения профиля
лимитов, сброса провайдера, экспорта, polling логов, SSE-теста и
копирования/скачивания конфига JS нужен. Каждый шаблон получает
`admin_key_required` (по умолчанию из `FP_ADMIN_API_KEY`), чтобы скрыть или
переименовать бейдж локального доступа и кнопку выхода в loopback-режиме.

### Чувствительные действия

- «Сбросить breaker и счётчики» показывается только для включённого
  провайдера с открытым breaker. Действие очищает breaker, RPM и суточный
  счётчик; модели, авторизацию и конфигурацию не меняет.
- «Экспортировать auth-файлы» — вторичная кнопка. Перед `POST` UI просит
  подтверждение; экспорт создаёт копии auth-файлов и не печатает значения
  токенов.

### Пауза шлюза

В статус-строке dashboard есть переключатель «Пауза шлюза». Это не остановка
процесса: новые клиентские запросы (`/v1`, `/v1/*`, `/chat/completions`,
`/responses`, `/models`) получают `503`. UI-страницы, `/health`, `/admin`,
логи и переключение темы работают; раздел «Чат» (test chat) ходит через
`/v1/chat/completions` и получает `503` как клиент. Состояние показывается как
«Шлюз работает» / «Шлюз на паузе»; при паузе статус-строка использует
предупреждающий цвет, а подпись под switch напоминает про `503` для клиентских
API и `/readyz`. Предупреждения dashboard (breaker, auth, деградация провайдеров,
ожидающие проверки, pending-лимиты) рендерятся внутри этой же статус-строки
отдельным списком, и в состоянии warn строка получает предупреждающий акцент
слева.

UI вызывает `POST /ui/api/gateway-pause` с JSON `{"paused": true|false}`
(strict boolean) и CSRF-заголовком; ответ — `{"paused": bool}`. Backend ставит
флаг только в памяти процесса, поэтому после перезапуска шлюз снова работает
(несколько worker'ов флаг не разделяют). Блокируются новые запросы ко всем
клиентским алиасам: `/v1`, `/models`, `/chat/completions`, `/responses` и их
подпути (`503 gateway_paused`, `Retry-After: 30`, `Cache-Control: no-store`);
текущие стримы не обрываются. `/ui`, `/health`, `/admin/*` и `/docs` остаются
доступны, `/health` отдаёт `paused: true`, а `/readyz` — `503` со статусом
`paused`. Пока запрос выполняется, switch disabled и показывает `aria-busy`;
при ошибке он возвращается в прежнее положение и показывает inline-ошибку и
toast.

### Sticky chat

Если хотя бы у одного native-провайдера включён `chat_reuse`, статус-строка
dashboard показывает sticky-chat записи (`entries / max_entries`) и число
активных lease'ов. Без `chat_reuse` выводится «выключен»; список записей,
conversation key, upstream chat ID, salt и путь хранилища в UI не попадают.

## Оформление и темы

Интерфейс построен как «линованный регистр»: значения живут в строках с
тонкими правилами, а не в плитках. Нет градиентов, стеклянных панелей, мягких
теней на контенте и пастельных pill-бейджей. Цвет — это состояние: нейтральная
основа, один акцент для действия, фокуса и выбранной навигации, плюс точки
`ok` / `warn` / `bad`.

Токены определены в `src/freeproxy/static/ui/app.css`:

| Токен | Светлая | Тёмная | Роль |
|---|---|---|---|
| `--bg` | `#f2f3f5` | `#0f1216` | фон страницы |
| `--surface` | `#ffffff` | `#161a1f` | строки, панели |
| `--surface-2` | `#f7f8fa` | `#1c2127` | шапка таблиц, код |
| `--ink` / `--ink-2` / `--muted` | `#14181d` / `#3d4653` / `#5b6675` | `#e6e9ee` / `#b8c0ca` / `#8d97a3` | основной, вторичный, подсказки |
| `--border` / `--border-strong` | `#d8dce2` / `#b9c0c9` | `#2a3038` / `#3c444e` | правила и края полей |
| `--accent` / `--accent-ink` / `--accent-weak` | `#1f5fbf` / `#ffffff` / `#e8effb` | `#7aa7ff` / `#10151b` / `#1b2534` | действие, фокус, выбор |
| `--ok` / `--warn` / `--bad` | `#157347` / `#8a5a00` / `#b42318` | `#57c98d` / `#e8b45a` / `#ff8f86` | состояния |

Типографика — self-hosted **IBM Plex Sans** (variable 400–600) для прозы и
**IBM Plex Mono** (400/500) для id, алиасов, счётчиков, лимитов, команд и
времени. Файлы лежат в `src/freeproxy/static/ui/fonts/`, подключаются через
`@font-face` с `font-display: swap` и `unicode-range` для кириллицы и латиницы;
CSP `font-src 'self'` не меняется. Лицензия SIL OFL 1.1 — в
`fonts/LICENSE-IBMPlex.txt`; внешних `@import`, CDN и Google Fonts нет.
Sans variable предзагружается двумя subset-файлами через
`<link rel="preload" as="font" crossorigin>` — это разрешено текущим CSP
`font-src 'self'`.
Размеры заданы токенами:

| Токен | Размер | Назначение |
|---|---|---|
| `--text-2xs` | 11 px | микро-подписи, mono-заголовки таблиц |
| `--text-xs` | 12 px | подсказки, вторичные строки |
| `--text-sm` | 13 px | ячейки и значения |
| `--text-md` | 15 px | основной текст |
| `--text-lg` | 16 px | поля форм на узких экранах |
| `--text-xl` | 18 px | заголовки панелей и статус-строки |
| `--text-2xl` | 24 px | `h1` |

Идентификаторы и числовые колонки дополнительно используют
`font-variant-numeric: tabular-nums`. Глиф `∞` отсутствует в
поставляемых subset-файлах IBM Plex и берётся из системного mono-fallback.
Единственное исключение из «цвет = состояние» — подсветка JSON в OpenCode:
`--info` / `--ok` / `--warn` там обозначают типы токенов, а не health.

Структурные токены: `--space-1` … `--space-7` = 4 / 8 / 12 / 16 / 24 / 32 /
48 px и `--radius-control` / `--radius-panel` / `--radius-overlay` /
`--radius-round` = 4 / 6 / 8 px / 50%. Они используются в сетке страницы,
шапке, карточках, таблицах, статус-строке, формах и оверлеях. Токен
`--shadow-overlay` уже был; единственная тень применяется к
тостам, контент разделяется рамкой и шагом фона. Ширина контейнера — 1200 px,
боковые поля `--space-5` на десктопе и `--space-4` на мобильном. Профиль
лимитов (`safe` / `balanced` / `max`) переключается компактным
segmented-контролем в статус-строке дашборда; рядом видны
pending-concurrency, статус применения и действующие лимиты. На десктопе
(от 721 px) статус применения живёт в слоте фиксированной ширины 9em, чтобы
переключатель паузы не сдвигался при смене текста: видимая подпись короткая
(«Применяем…», «Готово: balanced», «Частично», «Ошибка»), полное предложение
лежит в `title` на этой подписи (она `aria-hidden`, поэтому `title` не
попадает в accessible name региона) и в скрытой части `role="status"`-региона,
которую читают экранные дикторы. Ниже 721 px слот занимает отдельную строку на
всю ширину контрола и показывает то же полное предложение вместо подписи.

Тема по умолчанию — `system`: оформление следует `prefers-color-scheme`.
Переключатель в шапке (включая страницу входа) проходит три положения
`system → dark → light`; выбор хранится в `localStorage["fp-ui-theme"]`, а
`theme-init.js` подключается до CSS, чтобы не было вспышки неверной темы.
Без JS остаётся системная тема. На ширине до 1000 px навигация сворачивается
в меню, провайдеры до 1024 px становятся карточками, остальные таблицы до
760 px — стопкой с подписями; широкие таблицы прокручиваются внутри
контейнера и не создают горизонтальную прокрутку страницы.
`:focus-visible` виден на ссылках, кнопках, полях, чипах и radio-профилях, а
`prefers-reduced-motion` отключает анимации и плавную прокрутку.
Busy-спиннер кнопок построен на `:has()`; его поддерживают Chromium 105+,
Firefox 121+ и Safari 15.4+, а более старые движки показывают кнопку без
спиннера, сохраняя базовые стили `aria-busy`.

Над списком провайдеров выводится **read-only карточка «Egress-прокси»**:

- режим пула (`off|egress|all`), число здоровых/cooldown/непроверенных
  endpoints и badge «активен»/«выключен»;
- при выключенном пуле — пояснение, что запросы идут напрямую, и где
  настраивается egress (`FP_PROXY_MODE` в `.env`,
  `egress_proxy`/`egress_browser` в `config/providers.json`);
- endpoints: `safe_url` (без userinfo), схема, регион, health-статус, latency,
  failures, остаток cooldown и последняя санитизированная ошибка (усечена,
  полный текст — в `title`);
- opted-in провайдеры: для native Qwen/Arena — HTTP `control/catalog`
  (служебный трафик, не chat; chat идёт в browser-контексте отдельно) и
  Browser `через пул`/`direct`; для остальных провайдеров — HTTP `через пул`
  без строки Browser. Также регион, allowlist и `Auth = direct`
  (`freeproxy-auth`/`freeproxy-verify` не используют пул: свой браузер CLI
  запускает с `--no-proxy-server`, а флаг `--cdp-url` у `freeproxy-auth login` —
  внешний Chrome); усечённый список хостов раскрывается в `title`;
- предупреждения о browser egress (cookies/localStorage/WAF через прокси),
  Auth/verification вне пула (свой браузер CLI запускает с
  `--no-proxy-server`, флаг `--cdp-url` у `freeproxy-auth login` — внешний
  Chrome; login IP может отличаться от chat через прокси), SOCKS5 только для
  HTTP-транспортов, fail closed без здоровых endpoints и напоминание, что
  карточка ничего не меняет.

Форм и кнопок редактирования egress в UI нет: источник истины — `.env` и
`config/providers.json`. Карточка рендерится сервером, JS не требуется;
статусы передаются текстом, а не только цветом.

## Скриншоты

Снимки сделаны с локальным stub-провайдером: реальные аккаунты, `.env` и сеть
не используются. Desktop — 1440×900, mobile — 390×844; исключение —
`providers-mobile` (390×1400), чтобы read-only egress-карточка помещалась
целиком.

### Обзор

![Обзор, desktop](images/ui/dashboard-desktop.png)

![Обзор, mobile](images/ui/dashboard-mobile.png)

![Обзор, тёмная тема](images/ui/dashboard-dark.png)

### Вход

![Вход, desktop](images/ui/login-desktop.png)

![Вход, mobile](images/ui/login-mobile.png)

### Провайдеры

![Провайдеры, desktop](images/ui/providers-desktop.png)

![Провайдеры, mobile](images/ui/providers-mobile.png)

### Модели

![Модели, desktop](images/ui/models-desktop.png)

![Модели, mobile](images/ui/models-mobile.png)

### Авторизация

![Авторизация, desktop](images/ui/auth-desktop.png)

![Авторизация, mobile](images/ui/auth-mobile.png)

### Логи

![Логи, desktop](images/ui/logs-desktop.png)

![Логи, mobile](images/ui/logs-mobile.png)

### Чат (Playground)

![Чат, desktop](images/ui/playground-desktop.png)

![Чат, mobile](images/ui/playground-mobile.png)

### OpenCode

![OpenCode, desktop](images/ui/opencode-desktop.png)

![OpenCode, mobile](images/ui/opencode-mobile.png)

Пересборка:

```bash
uv run playwright install chromium  # один раз
uv run python scripts/ui_screenshots.py
```

Скрипт поднимает приложение на свободном loopback-порту, снимает desktop
1440×900 (все страницы в светлой теме и dashboard в тёмной), mobile 390×844
для всех страниц, кроме `/ui/providers` (390×1400, чтобы read-only
egress-карточка помещалась целиком), и сохраняет 17 PNG в `docs/images/ui/`.

## Проверка стабильности вёрстки

Отдельный скрипт измеряет геометрию элементов до, во время и после смены
состояний и падает с ненулевым кодом, если контролы или колонки сдвинулись
по горизонтали, а зарезервированные строки статуса изменили высоту:

```bash
uv run playwright install chromium  # один раз
uv run python scripts/check_ui_layout.py
```

Проверяются тема (system → dark → light в светлой и тёмной схеме ОС), пауза
шлюза, смена профиля лимитов и pending-бейдж, фильтр провайдеров, сброс
breaker, статус экспорта auth-файлов и счётчик логов. Прогон идёт на 360, 600,
768 и 1440 px. Скрипт использует тот же stub-провайдер, что и генератор
скриншотов, и не читает `.env` и реальные auth-файлы. Для быстрой локальной
проверки можно ограничить набор: `--viewport 1440 --scheme light`.

Проверка запускается вручную и по расписанию в workflow `UI layout`
(`.github/workflows/ui-layout.yml`); в PR CI она не входит, чтобы не ставить
Chromium на каждый коммит. Перед релизом workflow можно запустить через
`workflow_dispatch`. Без браузера скрипт печатает команду установки и
завершается с кодом 1; локально его стоит запускать перед изменениями вёрстки.

## JSON API

JSON API отвечает JSON; единственное исключение — `POST /ui/api/test-chat`,
который отдаёт SSE. Ошибки имеют вид:

```json
{"error": {"message": "Текст для оператора", "code": "machine_code"}}
```

До FastAPI/Pydantic и до CSRF-зависимостей `POST`/`PUT`/`PATCH` на
`/ui/api/*` и `/admin/*` проходят ASGI body-limit с лимитом
`min(FP_CONTROL_MAX_BODY_BYTES, FP_MAX_BODY_BYTES)` (по умолчанию 512 КБ):
`Content-Length` больше лимита или поток с превышением лимита/числа чанков
даёт `413 payload_too_large`, таймаут чтения — `408 request_timeout`. `/v1/*`
использует `FP_MAX_BODY_BYTES` и собственный `read_limited_body` и не
затронут. Исключение — `/ui/api/test-chat`: у него route-specific лимит
тела 4 MiB (по-прежнему ограничен `FP_MAX_BODY_BYTES`). История из 256 000
CJK/эмодзи-символов может занимать больше 512 КБ в UTF-8, и этот запас
позволяет вернуть контрактный `422 messages_too_long` из роутера, а не
ранний `413` от middleware. Тело больше 4 MiB для `/ui/api/test-chat`
по-прежнему получает `413 payload_too_large`. 413/408 для `/ui/api` получает
CSP и `no-store`; для `/admin` — без UI CSP. `FP_CORS_ORIGINS` применяется
только к клиентскому API (`/v1/*` и остальным не-operator путям): `/admin`,
`/admin/*`, `/ui`, `/ui/*` CORS-заголовки не получают, включая preflight
`OPTIONS` и ранние `413`/`408`.

Early `413`/`408` (включая форму `/ui/login` и body-read timeout `/v1`)
отдают `Connection: close` для HTTP/1.x, чтобы uvicorn/httptools закрыл
транспорт и освободил соединение/слот. HTTP/2 запрещает этот заголовок: h2
терминируется на reverse proxy, который должен закрыть/reset-нуть stream сам.

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/ui/api/session` | `authenticated`, `admin_key_required`, `csrf_token`, `expires_at`; требуется сессия, pre-auth создаёт страница входа |
| `GET` | `/ui/api/overview` | service/version/environment/uptime, alias, limits, `gateway_paused`, сводка провайдеров/auth/verification, metrics |
| `GET` | `/ui/api/providers` | санитизированный список провайдеров и сводка egress |
| `POST` | `/ui/api/providers/{id}/reset` | сброс breaker/RPM/суточной квоты |
| `GET` | `/ui/api/models` | alias'ы, `available_models()`, `default_alias`, `strict_models` |
| `GET` | `/ui/api/auth` | статус auth store, профили, GigaChat, безопасный путь store |
| `POST` | `/ui/api/auth/export` | экспорт auth-файлов; возвращает только basename |
| `GET` | `/ui/api/logs` | `after`, `limit` (1..200), `level`, `provider` |
| `POST` | `/ui/api/rate-limit` | `{"profile": "safe|balanced|max"}`; `202` при pending concurrency |
| `POST` | `/ui/api/gateway-pause` | `{"paused": true\|false}`; ответ `{"paused": bool}`; пауза клиентов, не процесса |
| `POST` | `/ui/api/test-chat` | SSE-тест многоходового чата |
| `GET` | `/ui/api/opencode-config` | готовый `opencode.jsonc` |

`providers` не отдают `health.detail`, `breaker.last_error`, upstream-ключи и
cookies; `base_url` проходит через `safe_url` (userinfo удаляется). Auth API
не отдаёт абсолютный путь store: под CWD путь относительный, под домашним
каталогом — `~/...`, иначе basename. GigaChat показывает только
`SET|INCOMPLETE|MISSING` и наличие CA bundle, без значений. Для Yandex auth API
отдаёт только `has_api_key`/`has_folder_id`, `profile_present: false` и
`source` (`env`/`config`/`store`); значения `api_key`/`folder_id` не выводятся.

`GET /ui/api/models` показывает все enabled-модели, включая `yandex/...`, если
провайдер включён через token store или `YANDEX_*`/`auto_enable`. `/readyz`,
включая `503` из-за роли `ai.models.viewer`, не фильтрует этот список:
раздел «Чат» отправляет запрос и показывает реальную ошибку upstream.

Ответ `/ui/api/providers` также содержит объект `egress`: `enabled`, `mode`,
`endpoints_count` (сохранён для обратной совместимости), `healthy_count`,
`cooldown_count`, `unchecked_count`, `regions` (`safe_url -> region`) и
`endpoints`. Элемент `endpoints` содержит `index`, `safe_url`, `scheme`,
`region`, `healthy`, `latency_ms`, `failures`, `cooldown_remaining` и
`last_error`. `safe_url` — только `scheme://host:port` без userinfo;
`last_error` санитизируется пулом (URL с credentials редактируются), поэтому
payload можно показывать оператору без дополнительной очистки. У каждого
провайдера в `providers` есть `egress_auth: "direct"`: auth/verification не
используют пул; при самостоятельном запуске браузера CLI передаёт
`--no-proxy-server`, а `freeproxy-auth login <provider> --cdp-url` подключается
к внешнему Chrome.

## Чат (SSE-тест, бывший Playground)

Раздел «Чат» (маршрут `/ui/playground`) — многоходовой чат: он отправляет
полную историю и стабильный `conversation_id`, поэтому модели доступен
предыдущий контекст.

### Форматирование ответов

Ответы ассистента в чате рендерят базовый markdown: `**жирный**`,
`__жирный__`, `*курсив*` и `_курсив_`, включая вложенные комбинации и `***`.
HTML-теги, inline-скрипты и ссылки не интерпретируются и не выполняются.
Сообщения пользователя показываются как plain text и не форматируются.
Копирование ответа и сохранённая в `sessionStorage` история хранят исходный
текст с разметкой, а не HTML.

```json
{
  "model": "deepseek/deepseek-chat",
  "messages": [
    {"role": "user", "content": "Привет"},
    {"role": "assistant", "content": "Здравствуйте!"},
    {"role": "user", "content": "Продолжи"}
  ],
  "conversation_id": "ui-8f14e45f-ceea-4a7b-9a2d-1b2c3d4e5f60",
  "max_tokens": 256
}
```

Правила:

- `model` — alias или ID из `GET /v1/models`; иначе `400 invalid_model`;
- `messages` — от 1 до 100 сообщений; последнее должно быть `user`.
  `user` и `system` не могут быть пустыми, `assistant` может быть пустым.
  Одно сообщение — до 32 000 символов, вся история — до 256 000;
- `role` — `system`, `user` или `assistant`. Endpoint принимает `system` для
  совместимости с OpenAI-контрактом, но UI отправляет только `user` и
  `assistant`: системного промпта в чате нет;
- `prompt` — устаревший one-shot fallback: ровно одно из полей `prompt` или
  `messages`. UI всегда отправляет `messages`;
- `conversation_id` — 1–128 символов из `[A-Za-z0-9._:-]`. Сервер передаёт его
  во внутренний `/v1/chat/completions` как `X-FreeProxy-Session`; gateway
  выводит из него sticky-chat ключ и не отправляет заголовок upstream;
- `max_tokens` — от 1 до `min(FP_MAX_OUTPUT_TOKENS, 1024)`; если поле не
  передано, используется `min(256, этот лимит)`. Явное превышение —
  `422 invalid_max_tokens` (без молчаливого clamp).

Лимиты 256 000 символов и 100 сообщений — транспортные для UI и этого
эндпоинта, а не окно контекста модели. 256 000 CJK/эмодзи-символов занимают
до ~1 МБ в UTF-8, поэтому у маршрута отдельный лимит тела 4 MiB (см. JSON
API); тела сверх него по-прежнему получают `413 payload_too_large`.
Native-провайдеры формуют историю в
prompt и могут его компактить (ориентир — около 80 000 символов), поэтому в
очень длинных диалогах старые ходы могут не дойти до модели. Для длинного
контекста начинайте новый диалог или сокращайте историю.

Сервер сам вызывает `POST /v1/chat/completions` с `stream: true` через
`StreamingASGITransport`, с первым клиентским ключом из `FP_API_KEYS`. Если
ключей нет, но включён `FP_ALLOW_ANONYMOUS=true`, заголовок не отправляется.
Admin key как клиентский ключ не используется и в браузер не попадает.
Поэтому все операторы «Чата» используют один `client_id` (sha256 первого
ключа), а значит делят sticky-namespace и клиентские лимиты (RPM, суточную
квоту, concurrency) этого ключа. Для изоляции запустите отдельный инстанс
gateway с отдельным `FP_API_KEYS`.

Нормализованный SSE:

```text
event: meta
data: {"provider":"deepseek","model":"deepseek-chat","request_id":"...","max_tokens":256,"chat_reused":true}

event: delta
data: {"content":"..."}

event: reasoning
data: {"content":"..."}

event: usage
data: {"prompt_tokens":1,"completion_tokens":2,"total_tokens":3}

event: done
data: {"finish_reason":"stop"}

event: error
data: {"message":"Безопасный текст","code":"rate_limit_exceeded"}
```

В `meta` поле `chat_reused` описано так: `true` — сервер продолжил
существующий upstream-чат, `false` — начал новый, `null` — провайдер не
сообщил sticky-статус. «Чат» показывает это как «продолжение»,
«новый чат» или «sticky: —»; короткий id диалога (последние 8 символов)
виден рядом с `request_id`.

Sticky-продолжение гарантировано только у провайдеров с `chat_reuse`. Для
проверки DeepSeek выбирайте явный `deepseek/deepseek-chat`, а не `auto`:
алиас может уйти на другого провайдера, и следующий запрос не продолжит
тот же чат.

История чата, `conversation_id`, выбранная модель и `max_tokens`
хранятся в `sessionStorage` вкладки под ключами с префиксом
`freeproxy.playground.`. Эти ключи очищаются при успешном login, при logout
(включая ответ `403` для уже истёкшей сессии) и при истечении сессии
(`401 session_required`), в том числе для стримингового запроса чата
`/ui/api/test-chat`, но только в той вкладке, которая выполняет
login/logout или получила `401`: соседние вкладки сохраняют свой
`sessionStorage` и будут очищены собственной сессией. `sessionStorage`
привязан к вкладке и не является tenant-границей: на общем профиле браузера
для строгого разделения операторов используйте отдельный профиль или
отдельный инстанс с отдельным `FP_API_KEYS` (см. выше). «Новый диалог»
очищает transcript и генерирует новый `ui-<uuid>`; подтверждение
спрашивается, если есть история и/или непустой черновик, а текст говорит,
что именно будет очищено. Смена модели при непустой истории использует то же
подтверждение и тоже начинает новый диалог. При ошибке, отмене или потоке
без терминального события незавершённая реплика assistant удаляется,
последняя реплика user возвращается в поле ввода, а набранный во время
стрима черновик сохраняется после возвращённого вопроса через пустую строку
(ничего не теряется). Если ход превысил транспортные лимиты, `saveState`
не перезаписывает последнюю валидную историю: после reload останется
предыдущий валидный диалог, а не пустой transcript. «Скопировать последний
ответ» копирует только последнюю assistant-реплику, не весь transcript.

Ровно одно терминальное событие: `done` или `error`. `done` отправляется
только после EOF inner-gateway и завершения cleanup (sticky commit,
`chat_session/delete`, `aclose()`); поэтому после upstream `[DONE]` стрим
может оставаться открытым до конца cleanup. Это осознанно: рано закрытый
поток отменил бы commit, success-метрики и cleanup. Ошибка upstream
превращается в `error` с безопасным текстом; пустой поток — `error` с
`upstream_stream_empty`; поток с контентом, но без `[DONE]`/`finish_reason` —
`error` с `upstream_stream_incomplete`; `httpx.ReadTimeout`/общий таймаут —
`upstream_timeout`, сетевая ошибка — `upstream_unavailable`. In-stream
error-кадр не закрывает поток сразу: сервер дочитывает inner-ответ до EOF
(чтобы завершились cleanup провайдера и метрики шлюза) и отдаёт ровно один
`error` после этого. Таймаут/сетевая ошибка после уже принятого решения
(полный ответ) не меняют исход: `done` остаётся `done`, а в лог пишется
`status="completed"`, а не `failed`. Таймауты: connect 5 с, read 120 с,
общий cap 180 с; cleanup при закрытии ограничен 10 с, после чего cleanup
отменяется. Заголовки ответа: `text/event-stream`, `Cache-Control: no-store`,
`X-Accel-Buffering: no`.

Cleanup: `UITestChatResponse` в `finally` вызывает идемпотентный
`UITestChatStream.aclose()`, поэтому upstream response и inner
`httpx.AsyncClient` закрываются и при нормальном завершении, и при обрыве
клиента на `await send`; in-flight inner-запрос отменяется. Запрос не
логируется — ни prompt, ни ответ. Обычный access log
`POST /v1/chat/completions` содержит метод, путь, статус, длительность и
корреляционные поля (`request_id`, `client`, `provider`, `model`, `route`,
`rate_limit_profile`, `provider_rate_limit_profile`), но не prompt, ответ или
тело запроса; self-poll `/ui/api/logs` в ring buffer не попадает (см. ниже).

## Логи

`configure_logging` создаёт `LogBuffer`: `deque(maxlen=500)`, монотонный `seq`,
`threading.Lock`, handler в root logger. Запись содержит `ts`, `level`,
`logger`, redacted `message`, `seq`, allowlisted extras (`request_id`,
`provider`, `status_code`, `route`, `duration_ms`, `event`, `verification_id`,
`reason`, `action`, `status`, `actor`, `attempt`, `rate_limit_profile` и др.) и
`exception_type` **без traceback**. Тела запросов, промпты и `exc_info` не
сохраняются.

`redact_text` удаляет `Authorization`/`Cookie` заголовки, `Bearer ...`,
`authorization=Bearer <token>`, `token: Bearer <token>`, `token=`,
`cookie=`, `api_key=`, `client_key=`, `authorization=`,
`access_token`/`refresh_token`/`id_token`, JSON-формы `{"token":"..."}` и
quoted-значения с пробелами (`{"token": "short secret"}`), `secret=`,
`password=`, `sk-...` и длинные токены. Абсолютные файловые пути
(`/Users/...`, `/home/...`, `/usr/...`, `/Library/...`, `/Applications/...`,
`/workspace/...`, `/app/...`, `/data/...`, `/tmp/...`, `C:\...`,
`\\server\share\...` и другие известные корни) заменяются на `[path]`;
`/tmpfoo` и `/homepage` не считаются путями. API-пути (`/v1/...`, `/ui/...`,
`/admin/...`, `/health`, `/readyz`, `/docs`, `/openapi.json`, `/models`) и URL
не затрагиваются. Поля `request_id` и `verification_id` не считаются «голыми»
токенами и сохраняются для корреляции; сообщения и остальные extras
редактируются полностью.

Те же правила применяются к stdout-форматтерам `JsonFormatter` и
`TextFormatter`: message и extras, а также traceback (поле `exception` в JSON)
проходят через `redact_text`; `TextFormatter` так же редактирует `stack_info`.
`request_id`/`verification_id` и там сохраняются как структурированные ID;
`TextFormatter` после редактирования по-прежнему экранирует управляющие символы
в extras. `LogBuffer` по-прежнему хранит только `exception_type` без traceback.

`LogBuffer.page` возвращает entries, `next_after` и
`size` из одного locked snapshot, поэтому между ними не теряется свежая
запись. Фильтрация API: `after` (строго больше `seq`), `limit`, `level`,
`provider`.

Access log самого polling-запроса `GET /ui/api/logs` не записывается в ring
buffer, чтобы 2-секундный polling не вытеснял полезные записи. В stdout
access log при этом остаётся.

В UI счётчик `N в снимке` считается по уже отрисованным `.log-row` и
обновляется после начальной загрузки, polling, смены фильтра и «Очистить вид».
Провайдер фильтруется одним точным значением; placeholder показывает
`например, glm`. На мобильном строка лога двухстрочная: `seq · время ·
уровень`, затем логгер и сообщение без per-row подписей. Список ограничен по
высоте и прокручивается внутри, поэтому 500 строк не растягивают страницу.

## OpenCode-конфиг

`GET /ui/api/opencode-config` возвращает `opencode.jsonc` с комментарием, что
ключ не включён:

- `model: "freeproxy/<default_alias>"` (обычно `freeproxy/auto`);
- `env: ["FREEPROXY_API_KEY"]`;
- `settings.baseURL` из `FP_HOST/FP_PORT`; `0.0.0.0`/`::` заменяются на
  `127.0.0.1`;
- `compatibility.maxTokensField = "max_tokens"`, `streamUsage: false`;
- `models` по текущим alias'ам.

При анонимном режиме добавляется комментарий, что можно задать
`FREEPROXY_API_KEY=local`, но сам ключ не вставляется. Поле ответа
`anonymous_mode` (`true` только когда `FP_API_KEYS` пуст и
`FP_ALLOW_ANONYMOUS=true`) позволяет frontend показать эту подсказку. `.env`
не читается.

## Ограничения

- Сессии и ring buffer живут в памяти одного процесса; при рестарте они
  пропадают. Multi-worker не поддерживается.
- Логин в провайдеры остаётся CLI-шагом: `freeproxy-auth login ...`.
  Капча/WAF не автоматизируются, UI не открывает браузерные профили.
- In-memory сессии и throttle логина рассчитаны на локальный
  однопользовательский сценарий; для публичного доступа нужен TLS reverse proxy
  и admin key. Pre-auth сессии могут вытесняться при активном flood (256+
  `GET /ui`): уже открытая форма входа в этом случае попросит обновить страницу
  (`403`). Authenticated-сессии не вытесняются: при заполнении только ими
  действует описанный выше `503 ui_capacity`. Для публичного/reverse-proxy
  развёртывания рекомендуется rate limit на прокси и/или ограничение доступа к
  `/ui` на сетевом уровне: по умолчанию in-memory throttle считает peer IP и не
  доверяет `Forwarded`/`X-Forwarded-For`/proxy-marker заголовкам (за прокси все
  клиенты могут выглядеть одним IP). `FP_TRUST_PROXY_HEADERS=true` переключает
  ключ на правый непустой хоп `X-Forwarded-For` (fallback `X-Real-IP`, только
  если `X-Forwarded-For` отсутствует или пуст), но только при заданном admin
  key и прямом peer из `FP_TRUSTED_PROXIES`; включение флага без доверенного
  peer в списке forwarding-доверия не даёт, удалённый reverse proxy нужно
  добавить в CIDR. Прокси должен сам очищать клиентские заголовки.
- Если admin key задан, а `FP_HOST` не loopback, gateway при старте пишет
  warning: UI/admin доступны по HTTP, нужен TLS reverse proxy.
- UI не делает destructive clear-all авторизации: только статус и экспорт.
- Скриншоты лежат в `docs/images/ui/`; генератор — `scripts/ui_screenshots.py`
  (Playwright + stub-провайдер, без реальных аккаунтов).

## Известные ограничения / follow-up

- Static `Cache-Control: no-store`: имена `app.css`/`app.js` не хэшированы,
  поэтому кэширование может оставить stale JS после обновления. Хэширование
  ассетов и долгий cache — отдельная задача.
- Redaction выполняется на записи (write-time), чтобы raw-секреты не попадали
  ни в ring buffer, ни в stdout. Read-time redaction — возможная оптимизация, но
  не текущее поведение.
- `FP_UI_ENABLED`/`FP_UI_ALLOW_INSECURE` не добавлены; есть только startup
  warning для non-loopback HTTP. Kill switch для UI — follow-up.
