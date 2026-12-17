# Авторизация в браузере

FreeProxyAPI пароли не хранит, captcha не обходит (GLM: `captcha_verify_param` не выдаётся, автобход не поддерживается). `freeproxy-auth`: Chrome → **Enter** → токен из `localStorage`/cookies в `secrets/tokens.json`; native читают его напрямую.

|Провайдер|Что забираем|
|---|---|
|DeepSeek|`token`/cookies/`x-hif-dliq`/`x-hif-leim`/wasm URL|
|Qwen|JWT из `localStorage.token`/cookies/Baxia-заголовки|
|GLM / Z.AI|`ZAI_TOKEN` (JWT из `localStorage.token`)/`user_id` из JWT|
|Arena.ai (эксперим.)|cookies `arena-auth-prod-v1.*`; токена в `localStorage` нет|
|YandexGPT|API-ключ сервисного аккаунта + folder ID вручную (`getpass`/`input`)|

## 1. Подготовка
```bash
uv sync
uv run playwright install chromium   # не нужно при Chrome; обязательно для режима playwright
```

`FP_AUTH_BROWSER_CHANNEL=chrome` (дефолт): Chrome через DevTools-порт, без `--no-sandbox`/automation-флагов Playwright (Access Verification: слайдер может не проходить); путь — `FP_AUTH_CHROME_PATH=D:/Apps/Chrome/chrome.exe`.
`FP_AUTH_BROWSER_CHANNEL` валидируется runtime: допустимы `chrome`, `chromium`, `playwright`, `bundled`, иначе ошибка значения;
`freeproxy-doctor` предупреждает о неизвестном канале (`Unknown FP_AUTH_BROWSER_CHANNEL=...`). Отсутствующий/неисполняемый
`FP_AUTH_CHROME_PATH` (в том числе каталог или файл без `x`) игнорируется runtime с откатом на автоопределение/Chromium; doctor
выводит WARN `ignored, runtime falls back to auto-detected browsers` и продолжает проверку остальных кандидатов.
`FP_AUTH_BROWSER_CHANNEL=playwright` (в env также алиас `bundled`) или `uv run freeproxy-auth --browser playwright login qwen` запускает
bundled Chromium через Playwright и **пропускает** системный Google Chrome (нужен `uv run playwright install chromium`). Режим
`chromium` (`--browser chromium` / env) лишь предпочитает системный Chromium и не форсирует Playwright. Automation-браузер Playwright
может не пройти Qwen Access Verification/капчу — включайте режим осознанно; для ручных проверок обычно надёжнее обычный Chrome.
`freeproxy-doctor`: стандартные пути macOS/Windows/Linux + `FP_AUTH_CHROME_PATH`; найденный Chrome/Chromium проверяется коротким
headless-запуском с временным профилем и allowlist env (только PATH/HOME/locale/display и т.п., без унаследованных `FP_*`/`GIGA_*`/proxy-секретов),
`--no-proxy-server` и `--host-resolver-rules=MAP * ~NOTFOUND`; процесс запускается в отдельной группе/сессии и при таймауте или `Ctrl+C`
(`KeyboardInterrupt`) завершается вместе с потомками (неработающий бинарник/отсутствующий executable в кэше → WARN с подсказкой
`uv run playwright install chromium`). Bundled Chromium — `PLAYWRIGHT_BROWSERS_PATH`, иначе `~/Library/Caches/ms-playwright`
(macOS)/`~/.cache/ms-playwright` (Linux); `AuthPaths` читает `.env`/env процесса. `freeproxy-auth` экспортирует его перед Playwright;
шлюз/Docker — только env (`Dockerfile`).

## 2. Вход
```bash
uv run freeproxy-auth login deepseek
uv run freeproxy-auth login qwen
uv run freeproxy-auth login glm     # fail-closed на captcha, для работы нужен DeepSeek/Qwen
uv run freeproxy-auth login arena
uv run freeproxy-auth login yandex
# или DeepSeek, Qwen и GLM сразу:
uv run freeproxy-auth login all
```

`--browser` — глобальная опция до подкоманды `login`: `chrome` (дефолт), `chromium` или `playwright`
(`uv run freeproxy-auth --browser playwright login qwen` = bundled Chromium без системного Chrome; нужен
`uv run playwright install chromium`; `chromium` лишь предпочитает системный Chromium). `--timeout`: целое `> 0`; иначе exit code `2`.

`login all` авторизует DeepSeek, Qwen и GLM; `login all --headless` идёт по тем же трём провайдерам без спец-пропусков. Arena и YandexGPT
в него не входят: Arena — только явный `login arena` (cookies `arena-auth-prod-v1.0`/`.1`, Cloudflare/reCAPTCHA вручную, после входа
тест-сообщение + Enter; `login arena --headless` не блокируется, но для Cloudflare/reCAPTCHA нужен видимый Chrome), Yandex — только явный
`login yandex` (браузер не открывается, ключ/folder ID в терминале). [providers/arena-experimental.md](providers/arena-experimental.md).

Chrome с persistent-профилем `secrets/browser/<provider>`; вход, чат; Qwen/GLM — тест-сообщение обновляет токен/Baxia/device-заголовки; **Enter** — затем CLI читает токен (не старую/пустую сессию); токен/cookies/заголовки → `secrets/tokens.json` (0600), значения **не печатаются**.

`login yandex` (без браузера): `https://console.yandex.cloud/`, скрыто API-ключ (`getpass`)/folder ID (`input`); в store — только `api_key`/`folder_id`. `login all` Yandex не затрагивает; явный `login yandex` с пустым ключом — ошибка.

Без Enter (профиль авторизован): `uv run freeproxy-auth login qwen --no-confirm`.

### Профиль браузера
Профили — `secrets/browser/<provider>`; другой аккаунт — закрыть браузер, удалить профиль.

### Занятый профиль Qwen
Профиль `secrets/browser/qwen` общий для gateway (native Qwen держит его, пока работает) и `freeproxy-auth login qwen`. Если gateway уже
использовал Qwen-браузер или другое окно Chrome/Chromium держит профиль, повторный `login qwen` получит понятную ошибку о занятом
профиле с PID и подсказкой (вместо сырого `ProcessSingleton`/`SingletonLock: File exists`). Остановите gateway, войдите и запустите снова:

```bash
uv run freeproxy-down
uv run freeproxy-auth login qwen
uv run freeproxy-up
```

Для HITL-сессии `uv run freeproxy-verify --provider qwen` сам освобождает и возвращает профиль. CLI различает владельца по команде:
gateway/Playwright (`freeproxy`/Python) → остановите gateway; окно Chrome/Chromium → закройте окно; неизвестный процесс показывается с PID.
Lock с несуществующим, zombie или переиспользованным посторонним PID либо огромным PID CLI считает устаревшим и очищает автоматически;
некорректный/нечитаемый `SingletonLock` не блокирует вход и не удаляется. Перед удалением PID перепроверяется, чтобы не удалить lock,
который только что взял новый браузер (TOCTOU). Удалять профиль/lock вручную не нужно.

### Уже запущенный Chrome
```bash
chrome.exe --remote-debugging-port=9222
uv run freeproxy-auth login qwen --cdp-url http://127.0.0.1:9222
```

## 3. Что появляется на диске
`FP_AUTH_STORE_PATH` (дефолт `secrets/tokens.json`) — общий для шлюза/`freeproxy-auth`; `FP_AUTH_STORE` устарел, `FP_AUTH_STORE_PATH` важнее; env процесса важнее `.env`; пустое/пробельное = дефолт.

`secrets/tokens.json`:
```json
{
  "version":1,
  "providers":{
    "deepseek":{"token":"...","cookie":"...","hif_dliq":"...","wasm_url":"..."},
    "qwen":{"token":"...","cookies":[],"baxia_headers":{}},
    "glm":{"token":"...","zai_token":"..."},
    "arena":{"token":"","cookies":[{"name":"arena-auth-prod-v1.0","value":"..."},{"name":"arena-auth-prod-v1.1","value":"..."}]},
    "yandex":{"api_key":"...","folder_id":"..."}
  }
}
```

- **DeepSeek:** native PoW/SSE читает файл каждый запрос.
- **Qwen:** Playwright — cookies/`localStorage.token`.
- **GLM:** HTTP — токен, `user_id` из JWT.
- **Arena:** Playwright — cookies `arena-auth-prod-v1.*`; `expires_at` нет.
- **Yandex:** HTTP — `api_key`/`folder_id` (env `YANDEX_*` важнее); `auto_enable` включает при старте при обоих.

Старые `deepseek-auth.json`, `session/`, `upstream.env` — только `freeproxy-auth export`; native их не используют.

`freeproxy-auth export`: Qwen account id из `session/tokens.json` → каталог в `session/accounts`:
- ASCII `[A-Za-z0-9._-]{1,64}`, без завершающей точки, не `.`/`..`, не Windows reserved (`CON`, `NUL`, `COM1`…);
- невалидный dict-id → целиком, новый безопасный `acc_<ms>`; не-объекты отброшены;
- санитизация: `tokens.json.bak-*` рядом, перезапись `tokens.json`; отказ при `session`/`session/accounts`/каталоге аккаунта — symlink/junction или путь вне `session/accounts`.

## 4. Проверка
```bash
uv run freeproxy-auth status
uv run python scripts/check_upstreams.py
```

`status`: длина токена/срок, без токена (`Auth store: secrets/tokens.json`; `deepseek`/`qwen`/`glm`/`arena`/`yandex`: `ok`/`token=... chars`/`expires=... UTC`/`cookies=True`, либо `api_key=yes`/`folder=yes`/`source=env`).

## 5. Обновление токенов
|Провайдер|Что учесть|Что делать|
|---|---|---|
|Qwen|токен ~15 минут; `localStorage.token` со страницы|истёк → `uv run freeproxy-auth login qwen`|
|DeepSeek|дольше; store на каждый запрос|`401/403` → вход заново; перезапуск не нужен|
|GLM|`ZAI_TOKEN` по JWT `exp`; на каждый запрос|перезапуск не нужен; captcha — [providers.md](providers.md)|
|Yandex|не истекает|`401/403` → ключ/folder ID/роли; после `login yandex` перезапуск шлюза (config overlay при старте)|

## 6. Капча Access Verification
Qwen/GLM показывает слайдер **Access Verification**: лог `Запускаю обычный Chrome: ...` (не Playwright Chromium); слайдер вручную;
тест-сообщение + Enter; не проходит — `--cdp-url` с запущенным Chrome; GLM: автобход не поддерживается, HITL не выдаёт
`captcha_verify_param`; native GLM fail-closed (`503 captcha_failed`) → DeepSeek/Qwen/другой.

### Автоматическая пауза запроса (HITL)
С issue #13 шлюз создаёт сессию ручной верификации при `503 captcha_required`, `waf_challenge`, `auth_required` (`X-FreeProxy-Verification`, `X-FreeProxy-Verification-Reason`):
```bash
uv run freeproxy-verify --list
uv run freeproxy-verify --provider qwen
# или: uv run freeproxy-verify --session ver_...
```

CLI: `/admin/verifications/{id}/prepare` + инструкция; после `y` — **тот же** профиль `secrets/browser/<provider>`; пароль/капча вручную, Enter; токен в `secrets/tokens.json`, `complete`. Ожидающий запрос повторяется.

GLM: HITL нет; captcha/auth — `verification_action=none` (login не делает native GLM chat-capable после удаления legacy solver).
`provider_not_configured` (нет токена/кредов) — non-parkable: запрос не ждёт `FP_VERIFICATION_HOLD_SECONDS` и не создаёт HITL-сессию;
при следующем кандидате alias сразу уходит в fallback, на последнем получает `503` без `verification.id`.

`--dry-run`/`--no-open` браузер не открывают; `FP_VERIFICATION_MODE=off` — старое поведение (fallback/breaker), `async` — сразу `503` с
`verification_id`. [verification.md](verification.md).

## 7. Отзыв доступа и очистка
`freeproxy-auth clear` удаляет креденшелы; без `--yes` — план и подтверждение (`yes` — один провайдер, `clear all` — `--provider all`); `EOF`/иной ввод отменяет без изменений.

|Команда|Что удаляет|
|---|---|
|`freeproxy-auth clear --provider glm`|`glm`: запись, `secrets/browser/glm`, `secrets/exports/glm`, `secrets/upstream.env`, `glm.bak-*`|
|`freeproxy-auth clear --provider qwen`|`qwen`: запись, профиль, экспорты, `qwen.bak-*`|
|`freeproxy-auth clear --provider deepseek`|`deepseek`: запись, профиль, экспорты, `deepseek.bak-*`|
|`freeproxy-auth clear --provider arena`|`arena`: запись, профиль, экспорты, `arena.bak-*`|
|`freeproxy-auth clear --provider yandex`|запись `yandex`; профилей/экспортов нет; `YANDEX_*` в `.env` не удаляются (важнее store)|
|`freeproxy-auth clear --provider giga`|`GIGA_AUTH_KEY`/`GIGA_CLIENT_ID`/`GIGA_CLIENT_SECRET`/`GIGA_CA_BUNDLE` из `.env`/`--env-file`|
|`freeproxy-auth clear --provider giga --include-ca`|также файл из `GIGA_CA_BUNDLE`|
|`freeproxy-ca remove`|CA bundle: `--path`, иначе `GIGA_CA_BUNDLE` из `.env`/env; `--all` — ещё root/sub; `--dry-run`, `--yes`, `--json`|
|`freeproxy-auth clear --provider all`|всё `glm`/`qwen`/`deepseek`/`arena`/`yandex`, `.bak-*`, `secrets/*.vault`/`tokens.json.bak-*`/`.env.bak-*`/`.vault-export-*`/`.vault-import-*`, `GIGA_*`/`FP_AUTH_PASSPHRASE` из `.env`; GigaChat в store не хранится|
|`freeproxy-auth clear ... --dry-run`|ничего не удаляет, показывает план|
|`freeproxy-auth clear ... --yes`|без подтверждения|

Пути и `.bak-*` — в `secrets/`. `GIGA_*` в `.env`: регистр не важен, `export`, BOM, inline-комментарий.

Поиск файлов `clear`:
- auth-каталоги (дефолт `secrets/`)/`.env`; экспорт `freeproxy-auth export` в `../FreeDeepseekAPI`, `../FreeQwenApi`, `../GLM-Free-API` не трогается;
- `<provider>.bak-*`, `secrets/*.vault` — только в `secrets/` (включая `secrets/browser` и литеральный `secrets/`), даже при других `--store`/`FP_AUTH_STORE_PATH`; бэкапы token store/`.env` — рядом;
- staging `clear all` — в `secrets/` и рядом с token store; профили вне `secrets/` не сканируются (`.bak-*` вручную).

Пустые/пробельные `FP_AUTH_BROWSER_DIR`/`FP_DEEPSEEK_REPO`/`FP_QWEN_REPO`/`FP_GLM_REPO` = незаданные (дефолты `secrets/browser`, `../Free*`
от CWD); пустая env процесса не подхватывает `.env`. Корень профилей `clear` — `secrets/browser` (не CWD/предки), посторонний `deepseek/` в
корне цел; старые `./deepseek`/`./qwen`/`./glm` не сканируются (вручную).

### Правила безопасности
- **Запись:** token store/`.env` атомарно; `.bak-YYYYmmdd-HHMMSS` (`0600`) перед записью; stdout — пути/провайдеры/имена ключей, не значения; нет файлов → `not found`, код `0`.
- **`.env`:** без частичной перезаписи; нечитаемый/недекодируемый файл или многострочный ключ → код `1`. `--provider all` может удалить store/profile/export до ошибки `.env`. `--include-ca` не удаляет `tokens.json`/`upstream.env`/`deepseek-auth.json`/`.env`.
- **Профиль:** OSError/EBUSY → предупреждение, код `0`; браузер/шлюз живы, чужие файлы целы; предупреждения без ошибок → audit `partial`.
- **Ссылки:** symlink/junction запрещены: auth-каталог (`secrets/`)/корень профилей `secrets/browser` (включая
  `FP_AUTH_BROWSER_DIR`)/экспортов/профиль/бэкап — ссылка → отказ, код `1`, бэкапы запуска остаются. Исключение: `FP_AUTH_BROWSER_DIR` на
  CWD/предке (в т.ч. через ссылку) → `secrets/browser`; CWD не удаляется.
- **CA/Yandex:** CA bundle — только `--include-ca`, только файл; root/sub/каталог остаются. CA-часть = `freeproxy-ca remove` (`--all` — ещё
  root/sub) + `GIGA_*` из `.env`. `clear --provider yandex` — только store; `YANDEX_API_KEY`/`YANDEX_FOLDER_ID` в `.env` важнее store →
  предупреждение, не удаление.
- `rmtree`/`unlink` освобождают имена; ФС/снапшоты/SSD могут хранить блоки; гарантия — шифрование диска или `shred`/secure erase вне репозитория.
- **Фраза:** `clear all` удаляет `FP_AUTH_PASSPHRASE` из `.env`/`--env-file` с `GIGA_*`; одиночный `clear`/`clear --provider giga` — нет. Фразу — не рядом с архивом.
- **Staging:** `clear all` удаляет бэкапы прошлых запусков (`tokens.json.bak-*`/`.env.bak-*`) и staging-каталоги без возрастного лимита;
  текущий бэкап — только при успехе без ошибок/предупреждений. Одиночный `clear` оставляет `tokens.json.bak-*` (токены других провайдеров).
  `clear all` и preflight/export/import удаляют остатки `.vault-export-*`/`.vault-import-*` в каталоге token store (дефолт `secrets/`)
  независимо от возраста — открытый текст не остаётся после `hard kill`; symlink/junction и обычные файлы не трогаются. Параллельные
  export/import в одном каталоге — нет: второй может удалить staging первого → падение; vault-команды последовательно.
- **Аудит:** каждый разобранный запуск `clear` (включая `--dry-run`, отмену, `Ctrl+C`) → audit; ошибка argparse → код `2` до записи. Секреты
  не пишутся; ошибка журнала очистку не отменяет. Коды: `0` успех/отмена; `1` runtime-ошибка, отказ, формат/`.env`, `--dry-run` с ошибками;
  `2` аргументы; `130` `Ctrl+C`.

## 8. Шифрованный экспорт и импорт профиля
`freeproxy-auth profile` — авторизация одним зашифрованным файлом; старый `freeproxy-auth export` (открытые файлы для bridge-прокси) здесь не используется.
```bash
uv run freeproxy-auth profile export --provider all --out secrets/auth-profile.vault
uv run freeproxy-auth profile import --in secrets/auth-profile.vault
uv run freeproxy-auth profile import --in secrets/auth-profile.vault --force
```

`--provider`: `deepseek`/`qwen`/`glm`/`yandex`/`all`. Архив — только с данными: запись
`secrets/tokens.json`/`secrets/browser/<provider>`/`secrets/exports/<provider>`; Yandex — token-only (`api_key`/`folder_id`). Кеши/lock
исключены (`Cache`/`Code Cache`/`GPUCache`/`ShaderCache`/`DawnCache`/`SingletonLock`/`lockfile`/`DevToolsActivePort`, …); сохранены
cookies/`Local Storage`/`Preferences`/`Network`/`Login Data`. GigaChat нет (только `.env` `GIGA_*`; `--provider giga` — ошибка). Не
переносятся `.env`/CA-сертификаты/`secrets/audit.log`.

### Парольная фраза
`FP_AUTH_PASSPHRASE` (env/`.env`) или скрытый ввод: дважды экспорт, раз импорт; минимум 12 символов; пустая = незадана. Не печатается, не в архиве/журнале; CLI сначала проверяет архив и данные.

### Формат и защита
- **Контейнер:** Magic `FPVAULT` + версия; открыто — версия, scrypt (случайная соль), nonce AES-256-GCM, далее шифротекст. Внутри ZIP с `vault.json`; манифест, пути, размеры, токены, профили — GCM; заголовок — AAD. Соль/nonce новые; scrypt `N=2^17, r=8, p=1`.
- **Ошибки:** неверная фраза, изменённый шифротекст/заголовок, обрезанный хвост (даже 1 байт) → код `3`; GCM-тег не сошёлся → профили/store целы, audit о неуспехе. Оборванные magic/заголовок/длина — формат, код `1`.
- **Поток:** большой профиль не в памяти; импорт пишет ZIP в staging `0700` до проверки тега; рядом с `--out` — только зашифрованный временный файл; временные каталоги удаляются при успехе/ошибке/`Ctrl+C`, сбой очистки → CLI печатает путь. Staging/vault-остатки — §7.
- **scrypt:** при импорте `N` ≤ `2^18`, `r` ≤ 32, `p` ≤ 16; `N`/`r` — ≤ 512 МиБ памяти. Худший (`N=2^18`, `r=16`, `p=16`): ~512 МиБ, десятки секунд CPU; недоверенные архивы не импортировать.
- **Ссылки:** export/import через ссылки запрещены: `secrets/`, `secrets/browser`/`FP_AUTH_BROWSER_DIR`, `secrets/exports` —
  симлинк/junction → ошибка (замените каталог). Ссылки внутри профиля/уровня провайдера пропускаются, наружу не ведут; export печатает путь
  в stderr. OneDrive placeholders (Files On-Demand) — reparse points, не ссылки: пакуются как обычно, профиль не пустеет.
- **`--out`:** запрещены
  `.env`/`.env.*`/`tokens.json`/`upstream.env`/`deepseek-auth.json`/`providers.local.json`/`auth_token.txt`/`token.txt`/`cookies.json`/`baxia.json`/любые
  `*-auth.json`/`*.sqlite`/`*.sqlite3`/их `.bak-*` — любой каталог; Windows — без хвостовых точек/пробелов (`tokens.json.` отклоняется).
  Нельзя внутрь `--deepseek-repo`/`--qwen-repo`/legacy `--glm-repo` (checkout'ы рядом); GLM export — `secrets/upstream.env`, `--glm-repo` не
  использует. `secrets/auth.vault` можно.
- **Лимиты:** манифест ≤16 МиБ/≤100 000 записей/≤4 ГиБ распакованных (проверка при экспорте/распаковке). В ZIP запрещены абсолютные
  пути/`..`/обратные слэши/symlink-записи/Windows-reserved имена/регистронезависимые совпадения; запись только в
  `browser_dir`/`export_dir`/каталог token store (дефолт `secrets/`); работают `FP_AUTH_BROWSER_DIR` и `--store`.
- **Имена:** экспорт пропускает `a:b`/`CON`, печатает число пропущенных. Существующий `--out` перезаписывается: `Overwriting existing archive: ...`.

### Что делает импорт
- записи выбранных провайдеров **заменяют** одноимённые в token store целиком (без мержа); остальные целы;
- браузерный профиль и `exports/<provider>` — целиком; прежние каталог/профиль — `<provider>.bak-YYYYmmdd-HHMMSS`.

Без `--force` существующий профиль — отказ; с `--force` старый каталог → `<provider>.bak-YYYYmmdd-HHMMSS`, распаковка нового; при ошибке старый профиль/экспорт возвращается. Занятый профиль (Chrome/Edge) — ошибка, данные целы. Ограничить: `--provider qwen`. `Ctrl+C` → audit `interrupted`, код `130`.

Коды: `0` успех; `1` ошибка/отказ/занятый профиль/формат; `2` аргументы; `3` фраза/шифротекст (GCM); `130` `Ctrl+C`.

### Что важно знать про переносимость
- Windows Chrome шифрует cookies через DPAPI (привязка к учётной записи/машине; новые версии — app-bound): после импорта часть cookies может не расшифроваться, сайт попросит войти.
- Токены из `tokens.json` переносятся как есть до срока, но Qwen-токен живёт ~15 минут, DeepSeek/GLM могут отклонить сессию (привязка к устройству/IP); тогда — `freeproxy-auth login <provider>`.
- Экспорт при закрытом браузере: открытый Chrome держит файлы (ошибка/несогласованное состояние).

### Журнал аудита
Очистка/экспорт/импорт пишут JSON-строки.
- **Где:** дефолт `secrets/audit.log`, при `FP_AUTH_STORE_PATH` — рядом с token store; `0600`, Windows best-effort.
- **Что:** UTC-время, действие (`clear`/`profile export`/`profile import`), провайдеры, `dry_run`, результат, пути от `secrets/`/репозитория. Результаты: `ok`/`partial`/`errors`/`error`/`auth-failed`/`interrupted`/`dry-run`/`cancelled`/`nothing`. Токены/cookies/фраза/файлы — нет.
- **Ошибки/ссылки:** ошибка записи → stderr, операция идёт; `--dry-run` тоже пишет. Записи нет, если `audit.log` или его каталог — симлинк/junction; высшие предки не блокируют.
- **Кто:** `clear`/`profile export`/`profile import`; `freeproxy-auth export` — нет.

### Ограничения
- Windows `chmod` не настраивает ACL: `0600`/`0700` best-effort; `secrets/` — вне синхронизации/чужих бэкапов. Жёсткие ссылки не определяются: файл с несколькими именами пакуется как обычный; `clear` удаляет только указанное имя.

## 9. Безопасность
- `secrets/` — секретный каталог, в `.gitignore`.
- `secrets/tokens.json`, `deepseek-auth.json`, `session/`, browser-профили — не коммитить, не копировать в образ, не показывать в логах.
- Сервер без GUI: вход на машине с браузером, затем перенос `secrets/tokens.json`.
