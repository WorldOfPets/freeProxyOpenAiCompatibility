# Авторизация в браузере

FreeProxyAPI не хранит пароли и не обходит captcha, включая GLM: автобход не поддерживается, `captcha_verify_param` не
выдаётся. `freeproxy-auth` открывает обычный Chrome, ждёт **подтверждения Enter** и забирает токен из
`localStorage`/cookies в `secrets/tokens.json`; нативные провайдеры читают этот файл напрямую.

| Провайдер | Что забираем | Куда пишем |
|---|---|---|
| DeepSeek | `token`, cookies, `x-hif-dliq`/`x-hif-leim`, wasm URL | `secrets/tokens.json` |
| Qwen | JWT из `localStorage.token`, cookies, Baxia-заголовки | `secrets/tokens.json` |
| GLM / Z.AI | `ZAI_TOKEN` (JWT из `localStorage.token`), `user_id` из JWT | `secrets/tokens.json` |
| Arena.ai (эксперим.) | только cookies `arena-auth-prod-v1.*`; токена в `localStorage` нет | `secrets/tokens.json` |
| YandexGPT | API-ключ сервисного аккаунта + folder ID вручную (`getpass`/`input`) | `secrets/tokens.json` |

## 1. Подготовка
```bash
uv sync
uv run playwright install chromium   # не нужно, если установлен Google Chrome
```

`FP_AUTH_BROWSER_CHANNEL=chrome` (по умолчанию) запускает обычный Chrome через DevTools-порт — без `--no-sandbox` и
automation-флагов Playwright; для Access Verification это важно (слайдер в automation-браузере может не проходить).
Chrome/Edge в нестандартном месте: `FP_AUTH_CHROME_PATH=D:/Apps/Chrome/chrome.exe`.

`freeproxy-doctor` ищет Chrome по стандартным путям macOS/Windows/Linux и в `FP_AUTH_CHROME_PATH`. Кэш bundled Chromium
— из `PLAYWRIGHT_BROWSERS_PATH`, без переменной — `~/Library/Caches/ms-playwright` (macOS) или `~/.cache/ms-playwright`
(Linux). Оба пути читает общий `AuthPaths` из `.env` и env процесса. `freeproxy-auth` экспортирует найденный
`PLAYWRIGHT_BROWSERS_PATH` перед запуском Playwright; шлюз и Docker получают его только из env процесса
(в образе задан в `Dockerfile`).

## 2. Вход
```bash
uv run freeproxy-auth login deepseek
uv run freeproxy-auth login qwen
uv run freeproxy-auth login glm
uv run freeproxy-auth login arena   # экспериментальный Arena.ai
uv run freeproxy-auth login yandex  # API-ключ + folder ID, без браузерной сессии
uv run freeproxy-auth login all     # все провайдеры
```

`--browser` принимает только `chrome` (по умолчанию) или `chromium`, `--timeout` — целое `> 0`; иначе exit code `2`.

`login all` проходит DeepSeek, Qwen, GLM, Arena и Yandex. Для Arena нужны cookies `arena-auth-prod-v1.0`/`.1`.
Cloudflare/reCAPTCHA проходится вручную в открытом окне; после входа отправьте тестовое сообщение и нажмите Enter. С
`login all --headless` Arena пропускается (нужен видимый Chrome; одиночный `login arena --headless` не блокируется).
Yandex в headless не пропускается: браузер не открывается, ключ и folder ID вводятся в терминале. Подробности:
[providers/arena-experimental.md](providers/arena-experimental.md).

Что происходит:
1. Открывается Chrome с persistent-профилем `secrets/browser/<provider>`.
2. Вы входите в аккаунт и открываете чат.
3. Для Qwen/GLM отправьте тестовое сообщение — фронтенд обновит токен и Baxia/device-заголовки.
4. Нажмите **Enter** в терминале — только после этого CLI читает токен (чтобы не захватить старую/пустую сессию).
5. Токен, cookies и заголовки сохраняются в `secrets/tokens.json` (0600); значения **не печатаются**.

YandexGPT без browser-сессии: `login yandex` открывает `https://console.yandex.cloud/`, затем скрыто спрашивает API-ключ (`getpass`) и folder ID (`input`); в store пишутся только `api_key`/`folder_id`. Пустой ввод в `login all` пропускает Yandex; явный `login yandex` с пустым ключом — ошибка.

Автоматический режим без Enter (уже авторизованный профиль): `uv run freeproxy-auth login qwen --no-confirm`.

### Профиль браузера
Профили — `secrets/browser/<provider>`. Для входа в другой аккаунт закройте браузер и удалите профиль провайдера.

### Уже запущенный Chrome
```bash
chrome.exe --remote-debugging-port=9222
uv run freeproxy-auth login qwen --cdp-url http://127.0.0.1:9222
```

## 3. Что появляется на диске
Путь задаёт `FP_AUTH_STORE_PATH` (по умолчанию `secrets/tokens.json`); шлюз и `freeproxy-auth` читают одну настройку. `FP_AUTH_STORE` — устаревший псевдоним, `FP_AUTH_STORE_PATH` важнее. Env процесса важнее `.env`; пустое/пробельное значение = путь по умолчанию.

`secrets/tokens.json`:
```json
{
  "version": 1,
  "providers": {
    "deepseek": {"token": "...", "cookie": "...", "hif_dliq": "...", "wasm_url": "..."},
    "qwen": {"token": "...", "cookies": [], "baxia_headers": {}},
    "glm": {"token": "...", "zai_token": "..."},
    "arena": {"token": "", "cookies": [{"name": "arena-auth-prod-v1.0", "value": "..."}, {"name": "arena-auth-prod-v1.1", "value": "..."}]},
    "yandex": {"api_key": "...", "folder_id": "..."}
  }
}
```

- **DeepSeek:** нативный PoW/SSE читает файл на каждый запрос.
- **Qwen:** Playwright-сеанс подставляет cookies и `localStorage.token`.
- **GLM:** HTTP читает токен и декодирует `user_id` из JWT.
- **Arena:** Playwright читает только cookies `arena-auth-prod-v1.*`; `expires_at` не выставляется.
- **Yandex:** HTTP читает `api_key`/`folder_id` из store (env `YANDEX_*` важнее); `auto_enable` включает провайдера при старте, если есть оба значения.

Старые `deepseek-auth.json`, `session/`, `upstream.env` нужны только для `freeproxy-auth export`; нативные провайдеры их не используют.

При `freeproxy-auth export` Qwen account id из `session/tokens.json` становится именем каталога в `session/accounts`:
- допустимы ASCII `[A-Za-z0-9._-]{1,64}` без завершающей точки, не `.`/`..` и не Windows reserved (`CON`, `NUL`, `COM1`…);
- невалидный dict-id сохраняется целиком с новым безопасным `acc_<ms>`; не-объекты отбрасываются;
- при санитизации рядом создаётся `tokens.json.bak-*`, `tokens.json` перезаписывается; экспорт отказывается писать, если `session`, `session/accounts` или каталог аккаунта — symlink/junction либо путь выходит за `session/accounts`.

## 4. Проверка
```bash
uv run freeproxy-auth status
uv run python scripts/check_upstreams.py
```

`status` показывает длину токена и срок действия, без самого токена:
```text
Auth store: secrets/tokens.json
  deepseek  : ok, token=1234 chars, expires=2026-12-01 10:00 UTC, cookies=True
  qwen      : ok, token=987 chars, expires=2026-11-22 12:30 UTC, cookies=True
  glm       : ok, token=1100 chars, expires=2026-12-01 10:00 UTC, cookies=True
  arena     : ok, session cookies=True
  yandex    : api_key=yes, folder=yes, source=env
```

## 5. Обновление токенов
| Провайдер | Что учесть | Что делать |
|---|---|---|
| Qwen | токен ~15 минут; провайдер читает актуальный `localStorage.token` со страницы | при истёкшей сессии `uv run freeproxy-auth login qwen` |
| DeepSeek | токен живёт дольше; store читается на каждый запрос | после `401/403` повторите вход; перезапуск не нужен |
| GLM | `ZAI_TOKEN` истекает по JWT `exp`; читается на каждый запрос | перезапуск не нужен; про captcha — [providers.md](providers.md) |
| Yandex | API-ключ не истекает по расписанию | при `401/403` проверьте ключ, folder ID и роли; после `login yandex` перезапустите шлюз (config overlay применяется при старте) |

## 6. Капча Access Verification
Если Qwen/GLM показывает слайдер **Access Verification**:
1. Убедитесь, что в логе `Запускаю обычный Chrome: ...`, а не Playwright Chromium.
2. Пройдите слайдер вручную.
3. Отправьте тестовое сообщение и нажмите Enter в терминале.
4. Если слайдер не проходит, попробуйте `--cdp-url` с запущенным Chrome.
5. Для GLM автоматическое решение не поддерживается, HITL не выдаёт `captcha_verify_param`; после логина native GLM отвечает fail-closed (`503 captcha_failed`). Используйте DeepSeek, Qwen или другого провайдера.

### Автоматическая пауза запроса (HITL)
С issue #13 шлюз может создать сессию ручной верификации при `503 captcha_required`, `waf_challenge` или `auth_required` (заголовки `X-FreeProxy-Verification`, `X-FreeProxy-Verification-Reason`):
```bash
uv run freeproxy-verify --list
uv run freeproxy-verify --provider qwen
# или: uv run freeproxy-verify --session ver_...
```

CLI вызывает `/admin/verifications/{id}/prepare`, показывает инструкцию и после `y` открывает **тот же** профиль `secrets/browser/<provider>`. Пароль/капчу проходите вручную, подтверждаете Enter; CLI сохраняет токен в `secrets/tokens.json` и вызывает `complete`. Ожидающий запрос повторяется.

Для GLM HITL-сессия не создаётся: captcha и auth приходят с `verification_action=none`
(login не делает native GLM chat-capable после удаления legacy solver). `--dry-run`/`--no-open` браузер не открывают.
`FP_VERIFICATION_MODE=off` возвращает старое поведение (fallback/breaker), `async` сразу возвращает `503` с
`verification_id`. Матрица, audit и ограничения: [verification.md](verification.md).

## 7. Отзыв доступа и очистка
`freeproxy-auth clear` явно удаляет креденшелы. Без `--yes` печатает план и ждёт подтверждения: `yes` для одного провайдера и `clear all` для `--provider all`. `EOF` или иной ввод отменяет операцию без изменений.

| Команда | Что удаляет |
|---|---|
| `freeproxy-auth clear --provider glm` | запись `glm`, `secrets/browser/glm`, `secrets/exports/glm`, `secrets/upstream.env`, `glm.bak-*` в `secrets/` |
| `freeproxy-auth clear --provider qwen` | запись `qwen`, профиль, экспорты Qwen и `qwen.bak-*` в `secrets/` |
| `freeproxy-auth clear --provider deepseek` | запись `deepseek`, профиль, экспорты DeepSeek и `deepseek.bak-*` в `secrets/` |
| `freeproxy-auth clear --provider arena` | запись `arena`, профиль, экспорты Arena и `arena.bak-*` в `secrets/` |
| `freeproxy-auth clear --provider yandex` | запись `yandex`; профилей/экспортов нет. `YANDEX_*` в `.env` не удаляются и важнее store |
| `freeproxy-auth clear --provider giga` | `GIGA_AUTH_KEY`, `GIGA_CLIENT_ID`, `GIGA_CLIENT_SECRET`, `GIGA_CA_BUNDLE` из `.env`/`--env-file` |
| `freeproxy-auth clear --provider giga --include-ca` | также файл из `GIGA_CA_BUNDLE` |
| `freeproxy-ca remove` | CA bundle: `--path`, иначе `GIGA_CA_BUNDLE` из `.env`/env; `--all` — ещё root/sub; `--dry-run`, `--yes`, `--json` |
| `freeproxy-auth clear --provider all` | всё для `glm`/`qwen`/`deepseek`/`arena`/`yandex`, `.bak-*`, `secrets/*.vault`, `tokens.json.bak-*`, `.env.bak-*`, `.vault-export-*`/`.vault-import-*`, `GIGA_*` и `FP_AUTH_PASSPHRASE` из `.env`; GigaChat в store не хранится |
| `freeproxy-auth clear ... --dry-run` | ничего не удаляет, показывает план |
| `freeproxy-auth clear ... --yes` | без подтверждения |

`GIGA_*` в `.env` распознаются без учёта регистра, с `export`, BOM и inline-комментарием.

Где `clear` ищет файлы:
- настроенные auth-каталоги (по умолчанию `secrets/`) и `.env`; файлы, записанные `freeproxy-auth export` в `../FreeDeepseekAPI`, `../FreeQwenApi`, `../GLM-Free-API`, не трогаются;
- `<provider>.bak-*` и `secrets/*.vault` — только внутри `secrets/` (включая `secrets/browser` и литеральный `secrets/`), даже если `--store`/`FP_AUTH_STORE_PATH` указывают иначе; бэкапы token store и `.env` — рядом с ними;
- staging-каталоги для `clear all` — в `secrets/` и рядом с token store; каталог профилей вне `secrets/` не сканируется: `.bak-*` убирайте вручную.

Пустые/пробельные `FP_AUTH_BROWSER_DIR`, `FP_DEEPSEEK_REPO`, `FP_QWEN_REPO`, `FP_GLM_REPO` = незаданные
(значения по умолчанию `secrets/browser` и `../Free*` от CWD); пустая env процесса не подхватывает `.env`. `clear`
никогда не использует CWD или предков как корень профилей: берёт `secrets/browser`, поэтому посторонний `deepseek/` в
корне не удалит. Старые `./deepseek`, `./qwen`, `./glm` в корне не сканируются — удалите вручную.

### Правила безопасности
- **Запись и вывод.** token store и `.env` переписываются атомарно; перед записью — `.bak-YYYYmmdd-HHMMSS` (`0600`). В stdout только пути, провайдеры и имена ключей, никогда значения. Отсутствующие файлы — `not found`, код `0`.
- **Ошибки `.env`.** `.env` не переписывается частично: нечитаемый/недекодируемый файл или многострочное значение ключа — код `1`. Для `--provider all` store/profile/export могут быть удалены до ошибки `.env`. `--include-ca` не удаляет `tokens.json`, `upstream.env`, `deepseek-auth.json`, `.env`.
- **Занятый профиль.** OSError/EBUSY пропускается с предупреждением и кодом `0`; браузер/шлюз не завершаются, чужие файлы не удаляются. Предупреждения без ошибок → audit `partial`.
- **Ссылки.** `clear` не удаляет через симлинки/junction: если auth-каталог (`secrets/`), корень профилей
  `secrets/browser` (включая `FP_AUTH_BROWSER_DIR`), корень экспортов, профиль или бэкап — ссылка, удаление отклоняется
  с кодом `1`, бэкапы запуска остаются. Исключение: `FP_AUTH_BROWSER_DIR` на CWD/предке (в т.ч. через ссылку) заменяется
  на `secrets/browser`; CWD не удаляется.
- **CA bundle и Yandex.** CA bundle удаляется только с `--include-ca` и только сам файл; root/sub и каталог остаются.
  CA-часть = `freeproxy-ca remove` (`--all` — ещё root/sub), плюс удаление `GIGA_*` из `.env`. `clear --provider yandex`
  удаляет только запись store; `YANDEX_API_KEY`/`YANDEX_FOLDER_ID` в `.env` важнее store — команда предупреждает и не
  удаляет их молча.
- **Best-effort.** `rmtree`/`unlink` освобождают имена, но ФС/снапшоты/SSD могут хранить блоки; для гарантии — шифрование диска или `shred`/secure erase вне репозитория.
- **Парольная фраза.** `clear all` удаляет `FP_AUTH_PASSPHRASE` из `.env`/`--env-file` вместе с `GIGA_*`; одиночный `clear` и `clear --provider giga` её не трогают. Не держите фразу рядом с архивом.
- **Бэкапы и staging.** `clear all` удаляет бэкапы прошлых запусков (`tokens.json.bak-*`, `.env.bak-*`) и
  staging-каталоги без возрастного ограничения. Бэкап текущего запуска удаляется только при успехе без
  ошибок/предупреждений. Одиночный `clear` оставляет `tokens.json.bak-*` (там токены других провайдеров).
  `clear all` и preflight/export/import удаляют все оставшиеся `.vault-export-*`/`.vault-import-*` в каталоге
  token store (по умолчанию `secrets/`) независимо от возраста — открытый текст не остаётся после `hard kill`;
  symlink/junction и обычные файлы с этими префиксами не удаляются. Параллельный export/import в одном каталоге
  не поддерживается: второй запуск может удалить активный staging первого, и операция упадёт; запускайте
  vault-команды последовательно.
- **Аудит и коды.** Каждый разобранный запуск `clear` (включая `--dry-run`, отмену, `Ctrl+C`) пишет строку audit; ошибка
  argparse — код `2` до записи. Секреты не пишутся; ошибка журнала не отменяет очистку. Коды: `0` успех/отмена; `1`
  runtime-ошибка, отказ, формат/`.env`, `--dry-run` с ошибками; `2` аргументы; `130` `Ctrl+C`.

## 8. Шифрованный экспорт и импорт профиля
`freeproxy-auth profile` переносит авторизацию одним зашифрованным файлом. Старый `freeproxy-auth export` по-прежнему пишет открытые файлы для bridge-прокси и здесь не используется.
```bash
# закрыть Chrome/Edge перед экспортом и импортом
uv run freeproxy-auth profile export --provider all --out secrets/auth-profile.vault
# на другой машине:
uv run freeproxy-auth profile import --in secrets/auth-profile.vault
# на машине, где профиль уже есть:
uv run freeproxy-auth profile import --in secrets/auth-profile.vault --force
```

`--provider`: `deepseek`, `qwen`, `glm`, `yandex` или `all`. В архив попадают только провайдеры с данными: запись из
`secrets/tokens.json`, каталог `secrets/browser/<provider>`, файлы `secrets/exports/<provider>`; Yandex — только
token-only (`api_key`/`folder_id`). Исключаются кеши и lock-файлы
(`Cache`, `Code Cache`, `GPUCache`, `ShaderCache`, `DawnCache`, `SingletonLock`, `lockfile`, `DevToolsActivePort` и подобные);
cookies, `Local Storage`, `Preferences`, `Network`, `Login Data` сохраняются. GigaChat в архив не попадает
(только `.env` `GIGA_*`; `--provider giga` — ошибка). Также не переносятся `.env`, CA-сертификаты и `secrets/audit.log`.

### Парольная фраза
Задаётся `FP_AUTH_PASSPHRASE` (env/`.env`) или скрыто вводится: дважды при экспорте, один раз при импорте. Минимум 12 символов. Пустая переменная = незадана. Фраза не печатается, не хранится в архиве и не попадает в журнал. До запроса фразы CLI проверяет наличие архива и данных у провайдеров.

### Формат и защита
- **Контейнер.** Magic `FPVAULT` + версия. Открыто: версия, параметры scrypt (случайная соль), nonce AES-256-GCM;
  остальное — шифротекст. Внутри — ZIP с манифестом `vault.json`; манифест, пути, размеры, токены и профили
  аутентифицируются GCM; заголовок входит в AAD. Новые соль/nonce на архив; scrypt `N=2^17, r=8, p=1`.
- **Ошибки.** Неверная фраза, изменённый шифротекст/заголовок, обрезанный хвост (даже 1 байт) → код `3`; GCM-тег не сходится, профили/store не меняются (audit-запись о неуспехе). Оборванные magic/заголовок/длина — ошибка формата, код `1`.
- **Потоковая запись.** Архив пишется/читается потоково; большой профиль не грузится в память. Импорт пишет ZIP в
  staging `0700` ещё до проверки тега; рядом с `--out` — только зашифрованный временный файл. Временные каталоги
  убираются при успехе/ошибке/`Ctrl+C`; при сбое очистки CLI печатает путь. Preflight/export/import удаляют все
  оставшиеся `.vault-export-*`/`.vault-import-*` в каталоге token store независимо от возраста (symlink/junction и
  обычные файлы не трогают); параллельные vault-команды в одном каталоге не поддерживаются.
- **scrypt при импорте.** Из заголовка: `N` до `2^18`, `r` до 32, `p` до 16, комбинация `N`/`r` ограничена 512 МиБ памяти. Худший случай (`N=2^18`, `r=16`, `p=16`) — ~512 МиБ и десятки секунд CPU; не импортируйте недоверенные архивы.
- **Ссылки и OneDrive.** export/import не работают через ссылки: auth-каталог (`secrets/`), корень профилей
  `secrets/browser`/`FP_AUTH_BROWSER_DIR` или корень экспортов `secrets/exports` — симлинк/junction → ошибка с просьбой
  заменить каталог. Ссылки внутри профиля/на уровне провайдера пропускаются, наружу не ведут; export печатает путь в
  stderr. Placeholder-файлы OneDrive (Files On-Demand) — reparse points, не ссылки: пакуются как обычные файлы, профиль
  не становится пустым.
- **Запрещённые `--out`.** Отклоняются `.env`, `.env.*`, `tokens.json`, `upstream.env`, `deepseek-auth.json`,
  `providers.local.json`, `auth_token.txt`, `token.txt`, `cookies.json`, `baxia.json`, любые `*-auth.json`,
  `*.sqlite`/`*.sqlite3` и их `.bak-*` независимо от каталога; на Windows имя сравнивается без хвостовых точек/пробелов
  (`tokens.json.` тоже отклоняется). Нельзя писать внутрь `--deepseek-repo`, `--qwen-repo` и legacy `--glm-repo`
  (checkout'ы рядом); GLM export пишет `secrets/upstream.env` и `--glm-repo` не использует. Обычный путь вроде
  `secrets/auth.vault` разрешён.
- **Лимиты и пути.** Манифест до 16 МиБ, до 100 000 записей, до 4 ГиБ распакованных данных; проверяются при экспорте и
  распаковке. В ZIP отклоняются абсолютные пути, `..`, обратные слэши, symlink-записи, Windows-reserved имена и
  регистронезависимые совпадения; запись только внутрь `browser_dir`, `export_dir` и каталога token store
  (по умолчанию `secrets/`); поддерживаются `FP_AUTH_BROWSER_DIR` и `--store`.
- **Имена и перезапись.** Экспорт пропускает записи вроде `a:b`/`CON` и печатает количество пропущенных. Существующий `--out` перезаписывается с сообщением `Overwriting existing archive: ...`.

### Что делает импорт
- записи выбранных провайдеров **заменяют** одноимённые в token store целиком (без мержа); остальные не удаляются;
- браузерный профиль заменяется целиком; `exports/<provider>` заменяется целиком; прежний каталог и профиль сохраняются как `<provider>.bak-YYYYmmdd-HHMMSS`.

Существующий профиль без `--force` — отказ. С `--force` старый каталог переименовывается в
`<provider>.bak-YYYYmmdd-HHMMSS`, затем распаковывается новый; при ошибке старый профиль/экспорт возвращается. Занятый
профиль (открыт Chrome/Edge) — ошибка, данные не тронуты. Можно ограничить: `--provider qwen`. `Ctrl+C` → audit
`interrupted`, код `130`.

Коды: `0` успех; `1` ошибка/отказ/занятый профиль/неподдерживаемый формат; `2` аргументы; `3` неверная фраза или изменённый шифротекст (GCM); `130` `Ctrl+C`.

### Что важно знать про переносимость
- Windows Chrome шифрует cookies через DPAPI (привязка к учётной записи/машине; новые версии — app-bound): после импорта часть cookies может не расшифроваться, сайт попросит войти.
- Токены из `tokens.json` переносятся как есть до истечения срока, но Qwen-токен живёт ~15 минут, а DeepSeek/GLM могут отклонить сессию из-за привязки к устройству/IP; тогда нужен `freeproxy-auth login <provider>`.
- Экспортируйте при закрытом браузере: открытый Chrome держит файлы, возможна ошибка или несогласованное состояние.

### Журнал аудита
Очистка, экспорт и импорт дописывают JSON-строки в журнал аудита.
- **Где.** По умолчанию `secrets/audit.log`; при `FP_AUTH_STORE_PATH` — рядом с token store. Права `0600`, на Windows best-effort.
- **Что.** UTC-время, действие (`clear`, `profile export`, `profile import`), провайдеры, `dry_run`, результат, пути
  относительно `secrets/`/репозитория. Результаты: `ok`, `partial`, `errors`, `error`, `auth-failed`, `interrupted`,
  `dry-run`, `cancelled`, `nothing`. Токены, cookies, фраза и содержимое файлов не пишутся.
- **Ошибки и ссылки.** Ошибка записи → stderr, операция не отменяется; `--dry-run` тоже пишет строку. Журнал не пишется, если `audit.log` или его непосредственный каталог — симлинк/junction; более высокие предки не блокируют.
- **Кто пишет.** `clear` и `profile export`/`profile import`; старый `freeproxy-auth export` не аудируется.

### Ограничения
- Windows `chmod` не настраивает ACL (только read-only): `0600`/`0700` best-effort. Держите `secrets/` вне синхронизации и чужих резервных копий.
- Жёсткие ссылки не определяются: файл с несколькими именами пакуется как обычный, `clear` удаляет только указанное имя.

## 9. Безопасность
- `secrets/` — секретный каталог, он в `.gitignore`.
- `secrets/tokens.json`, `deepseek-auth.json`, `session/` и browser-профили нельзя коммитить, копировать в образ или показывать в логах.
- На сервере без GUI выполните вход на машине с браузером и перенесите `secrets/tokens.json`.
