# Авторизация в браузере

FreeProxyAPI не хранит пароли и не обходит captcha, включая GLM: автоматическое
решение captcha не поддерживается, `captcha_verify_param` не выдаётся.
`freeproxy-auth` открывает обычный Chrome, ждёт, пока вы войдёте в веб-чат, и
**после подтверждения Enter** забирает токен из `localStorage`/cookies в
`secrets/tokens.json`. Нативные провайдеры читают этот файл напрямую.

| Провайдер | Что забираем | Куда пишем |
|---|---|---|
| DeepSeek | `token`, cookies, `x-hif-dliq`/`x-hif-leim`, wasm URL | `secrets/tokens.json` |
| Qwen | JWT из `localStorage.token`, cookies, Baxia-заголовки | `secrets/tokens.json` |
| GLM / Z.AI | `ZAI_TOKEN` (JWT из `localStorage.token`), `user_id` из JWT | `secrets/tokens.json` |
| Arena.ai (эксперим.) | только cookies `arena-auth-prod-v1.*`; токена в `localStorage` нет | `secrets/tokens.json` |
| YandexGPT | API-ключ сервисного аккаунта + folder ID вводятся вручную (`getpass`/`input`) | `secrets/tokens.json` |

## 1. Подготовка

```bash
uv sync
uv run playwright install chromium   # не нужно, если установлен Google Chrome
```

`FP_AUTH_BROWSER_CHANNEL=chrome` (по умолчанию) запускает обычный Chrome через
DevTools-порт — без `--no-sandbox` и automation-флагов Playwright. Для Access
Verification это важно: слайдер в automation-браузере может не проходить.

Chrome/Edge в нестандартном месте:

```dotenv
FP_AUTH_CHROME_PATH=D:/Apps/Chrome/chrome.exe
```

`freeproxy-doctor` ищет Chrome по стандартным путям macOS/Windows/Linux и в
`FP_AUTH_CHROME_PATH`. Кэш bundled Chromium берётся из
`PLAYWRIGHT_BROWSERS_PATH`, а без переменной — из
`~/Library/Caches/ms-playwright` (macOS) или `~/.cache/ms-playwright` (Linux).

Оба пути читает общий `AuthPaths` из `.env` и окружения процесса. Для
`freeproxy-auth` найденный `PLAYWRIGHT_BROWSERS_PATH` экспортируется в процесс
перед запуском Playwright. Gateway и Docker получают его только как переменную
процесса (в образе она задана в `Dockerfile`), иначе Playwright ищет кэш по
умолчанию.

## 2. Вход

```bash
uv run freeproxy-auth login deepseek
uv run freeproxy-auth login qwen
uv run freeproxy-auth login glm
uv run freeproxy-auth login arena   # экспериментальный Arena.ai
uv run freeproxy-auth login yandex  # API-ключ + folder ID, без браузерной сессии
# или все провайдеры сразу:
uv run freeproxy-auth login all
```

`--browser` принимает только `chrome` (по умолчанию) или `chromium`,
`--timeout` — целое число больше нуля. Иначе команда завершается с ошибкой
аргументов (exit code `2`).

`login all` проходит DeepSeek, Qwen, GLM, Arena и Yandex. Для Arena нужны
только cookies `arena-auth-prod-v1.0`/`.1` — токена в `localStorage` нет.
Cloudflare/reCAPTCHA проходится вручную в открытом окне; после входа отправьте
тестовое сообщение и нажмите Enter в терминале. С `login all --headless` Arena
пропускается: для Cloudflare/reCAPTCHA нужен видимый Chrome (одиночный
`login arena --headless` не блокируется). Yandex в headless-режиме не
пропускается: браузер не открывается, но ключ и folder ID по-прежнему вводятся
в терминале. Подробности:
[providers/arena-experimental.md](providers/arena-experimental.md).

Что происходит:

1. Открывается обычный Chrome с persistent-профилем
   `secrets/browser/<provider>`.
2. Вы входите в аккаунт и открываете чат.
3. Для Qwen/GLM отправьте тестовое сообщение — фронтенд обновит токен и
   Baxia/device-заголовки.
4. Вернитесь в терминал и нажмите **Enter**. Только после этого CLI читает
   токен — так он не захватит старую или пустую сессию.
5. Токен, cookies и заголовки сохраняются в `secrets/tokens.json` (0600).

Токены **не печатаются** в консоль.

YandexGPT обходится без browser-сессии: `login yandex` открывает
`https://console.yandex.cloud/` для ручного входа, затем скрыто спрашивает
API-ключ (`getpass`) и folder ID (`input`). В token store попадают только
`api_key`/`folder_id`, значения не печатаются. Пустой ввод в `login all`
пропускает Yandex без ошибки; явный `login yandex` с пустым ключом завершается
ошибкой.

Автоматический режим без Enter (для уже авторизованного профиля):

```bash
uv run freeproxy-auth login qwen --no-confirm
```

### Профиль браузера

Профили лежат в `secrets/browser/<provider>`. Чтобы войти в другой аккаунт,
закройте браузер и удалите профиль провайдера.

### Уже запущенный Chrome

Можно подключиться к обычному Chrome, который вы открыли сами:

```bash
chrome.exe --remote-debugging-port=9222
uv run freeproxy-auth login qwen --cdp-url http://127.0.0.1:9222
```

## 3. Что появляется на диске

Путь к хранилищу задаёт `FP_AUTH_STORE_PATH` (по умолчанию
`secrets/tokens.json`); шлюз и `freeproxy-auth` читают одну настройку.
Устаревшее имя `FP_AUTH_STORE` тоже работает, но `FP_AUTH_STORE_PATH` важнее.
Переменные процесса важнее `.env`; пустое или пробельное значение означает
путь по умолчанию и не откатывается к другому источнику.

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

- **DeepSeek:** нативный PoW/SSE читает этот файл при каждом запросе.
- **Qwen:** нативный Playwright-сеанс подставляет cookies и `localStorage.token`.
- **GLM:** нативный HTTP читает токен и декодирует `user_id` из JWT.
- **Arena:** нативный Playwright читает только cookies `arena-auth-prod-v1.*`;
  токена в store нет, поэтому `expires_at` не выставляется.
- **Yandex:** HTTP-провайдер читает `api_key` и `folder_id` из store (или из
  `YANDEX_*` в окружении — оно важнее). `auto_enable` включает провайдера при
  старте, если есть оба значения.

Старые файлы `deepseek-auth.json`, `session/`, `upstream.env` нужны только для
`freeproxy-auth export`; нативные провайдеры их не используют.

При `freeproxy-auth export` для Qwen account id из `session/tokens.json` становится
именем каталога в `session/accounts`:

- допустимы только ASCII-идентификаторы `[A-Za-z0-9._-]{1,64}` без
  завершающей точки, не `.`/`..` и не Windows reserved device names (`CON`,
  `NUL`, `COM1`…);
- dict-запись с невалидным id сохраняется целиком, но получает новый
  безопасный `acc_<ms>`; не-объекты отбрасываются;
- если файл пришлось санитизировать, рядом создаётся `tokens.json.bak-*`, а
  `tokens.json` перезаписывается уже безопасными записями;
- экспорт отказывается писать, если `session`, `session/accounts` или каталог
  аккаунта — symlink/junction либо путь выходит за пределы `session/accounts`.

## 4. Проверка

```bash
uv run freeproxy-auth status
uv run python scripts/check_upstreams.py
```

`status` показывает только длину токена и срок действия, без самого токена:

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
| Qwen | токен живёт ~15 минут; нативный провайдер читает актуальный `localStorage.token` со страницы | при истёкшей сессии повторите `uv run freeproxy-auth login qwen` |
| DeepSeek | токен живёт дольше; store читается на каждый запрос | после `401/403` повторите вход; перезапуск не нужен |
| GLM | `ZAI_TOKEN` истекает по JWT `exp`; токен читается из store на каждый запрос | перезапуск после входа не нужен; про captcha — [providers.md](providers.md) |
| Yandex | API-ключ не истекает по расписанию | при `401/403` проверьте ключ, folder ID и роли сервисного аккаунта; после `login yandex` перезапустите работающий шлюз — config overlay применяется при старте |

## 6. Капча Access Verification

Если Qwen/GLM показывает слайдер **Access Verification**:

1. Проверьте, что в логе есть `Запускаю обычный Chrome: ...`, а не Playwright
   Chromium.
2. Пройдите слайдер вручную.
3. Отправьте тестовое сообщение и нажмите Enter в терминале.
4. Если слайдер не проходит, попробуйте `--cdp-url` с уже запущенным Chrome.
5. Для GLM автоматическое решение captcha не поддерживается, а HITL не выдаёт
   `captcha_verify_param`. После логина native GLM отвечает fail-closed
   (`503 captcha_failed`). Используйте DeepSeek, Qwen или другого провайдера.

### Автоматическая пауза запроса (HITL)

С issue #13 шлюз умеет не просто вернуть ошибку, а создать сессию ручной
верификации. Она появляется при `503 captcha_required`, `waf_challenge` или
`auth_required` (в заголовках — `X-FreeProxy-Verification` и
`X-FreeProxy-Verification-Reason`):

```bash
uv run freeproxy-verify --list
uv run freeproxy-verify --provider qwen
# или: uv run freeproxy-verify --session ver_...
```

CLI вызовет `/admin/verifications/{id}/prepare`, покажет инструкцию и после
вашего `y` откроет **тот же** профиль `secrets/browser/<provider>`. Пароль и
капчу вы проходите вручную, затем подтверждаете Enter; CLI сохраняет токен в
`secrets/tokens.json` и вызывает `complete`. Ожидающий запрос повторяется.

Для GLM HITL-сессия не создаётся: captcha и auth приходят с
`verification_action=none`, потому что login не делает native GLM
chat-capable после удаления legacy solver.

`--dry-run`/`--no-open` браузер не открывают. `FP_VERIFICATION_MODE=off`
возвращает старое поведение (fallback/breaker), `async` сразу возвращает `503`
с `verification_id`. Полная матрица провайдеров, audit и ограничения:
[verification.md](verification.md).

## 7. Отзыв доступа и очистка

`freeproxy-auth clear` явно удаляет сохранённые креденшелы. Без `--yes` команда
печатает план и ждёт подтверждения: `yes` для одного провайдера и `clear all`
для `--provider all`. `EOF` или любой другой ввод отменяет операцию без
изменений.

| Команда | Что удаляет |
|---|---|
| `freeproxy-auth clear --provider glm` | запись `glm` в token store, `secrets/browser/glm`, `secrets/exports/glm`, `secrets/upstream.env`, а также `glm.bak-*` внутри `secrets/` |
| `freeproxy-auth clear --provider qwen` | запись `qwen`, браузерный профиль, экспорты Qwen и их `qwen.bak-*` внутри `secrets/` |
| `freeproxy-auth clear --provider deepseek` | запись `deepseek`, браузерный профиль, экспорты DeepSeek и их `deepseek.bak-*` внутри `secrets/` |
| `freeproxy-auth clear --provider arena` | запись `arena`, браузерный профиль, экспорты Arena и их `arena.bak-*` внутри `secrets/` |
| `freeproxy-auth clear --provider yandex` | запись `yandex` в token store; браузерных профилей/экспортов нет. `YANDEX_*` в `.env` не удаляются и имеют приоритет |
| `freeproxy-auth clear --provider giga` | `GIGA_AUTH_KEY`, `GIGA_CLIENT_ID`, `GIGA_CLIENT_SECRET`, `GIGA_CA_BUNDLE` из `.env` (или `--env-file`) |
| `freeproxy-auth clear --provider giga --include-ca` | дополнительно файл, на который указывает `GIGA_CA_BUNDLE` |
| `freeproxy-ca remove` | CA bundle: `--path`, иначе `GIGA_CA_BUNDLE` из `.env`/окружения; `--all` — ещё root/sub; `--dry-run`, `--yes`, `--json` |
| `freeproxy-auth clear --provider all` | всё для `glm`/`qwen`/`deepseek`/`arena`/`yandex`, их `.bak-*`, `secrets/*.vault`, `tokens.json.bak-*`, `.env.bak-*`, временные `.vault-export-*`/`.vault-import-*`, `GIGA_*` и `FP_AUTH_PASSPHRASE` из `.env`; GigaChat в token store не хранится |
| `freeproxy-auth clear ... --dry-run` | ничего; только показывает, что было бы удалено |
| `freeproxy-auth clear ... --yes` | без интерактивного подтверждения |

Ключи `GIGA_*` в `.env` распознаются без учёта регистра, с префиксом `export`,
BOM в начале файла и inline-комментарием после значения.

Где `clear` ищет файлы:

- настроенные auth-каталоги (по умолчанию `secrets/`) и `.env`; файлы, которые
  `freeproxy-auth export` записал в checkout'ы `../FreeDeepseekAPI`,
  `../FreeQwenApi` или `../GLM-Free-API`, не трогаются — удалите их вручную;
- бэкапы `<provider>.bak-*` и архивы `secrets/*.vault` — только внутри
  `secrets/`, включая стандартный `secrets/browser` и литеральный `secrets/`,
  даже если `--store`/`FP_AUTH_STORE_PATH` указывают в другое место;
- бэкапы token store и `.env` — рядом с этими файлами;
- staging-каталоги для `clear all` — в `secrets/` и рядом с token store;
- каталог профилей вне `secrets/` не сканируется: его `.bak-*` убирайте
  вручную.

Пустые или пробельные значения `FP_AUTH_BROWSER_DIR`, `FP_DEEPSEEK_REPO`,
`FP_QWEN_REPO` и `FP_GLM_REPO` считаются незаданными и дают значения по
умолчанию (`secrets/browser` и `../Free*` относительно текущего рабочего
каталога); пустая переменная процесса не подхватывает значение из `.env`.
`clear` никогда не использует CWD (корень проекта) или его предков как корень
браузерных профилей — он берёт `secrets/browser`, поэтому посторонний
`deepseek/` в корне не удалит. Если старый баг уже создал `./deepseek`,
`./qwen` или `./glm` в корне, `clear` их больше не сканирует — удалите вручную
после проверки.

### Правила безопасности

- **Запись и вывод.** token store (`secrets/tokens.json`) и `.env`
  переписываются атомарно; перед записью рядом создаётся копия
  `.bak-YYYYmmdd-HHMMSS` с правами `0600`. В stdout попадают только пути,
  имена провайдеров и ключей — никогда значения токенов или ключей.
  Отсутствующие файлы и каталоги отмечаются как `not found`, код выхода `0`.
- **Ошибки `.env`.** `.env` не переписывается частично: нечитаемый или
  недекодируемый файл либо многострочное значение удаляемого ключа дают код
  `1`. Для `--provider all` цели store/profile/export могут быть удалены до
  ошибки `.env`. `--include-ca` не удаляет защищённые credential-файлы
  (`tokens.json`, `upstream.env`, `deepseek-auth.json`, `.env`).
- **Занятый профиль.** OSError/EBUSY пропускается с предупреждением и кодом
  выхода `0`; команда не завершает браузер, шлюз и не удаляет чужие файлы.
  Были предупреждения без ошибок — в журнал аудита пишется `partial`. Это не
  то же самое, что отказ из-за ссылки.
- **Ссылки.** `clear` не удаляет через симлинки и Windows junction: если
  настроенный auth-каталог (`secrets/`, то есть каталог token store), корень
  профилей `secrets/browser` (включая `FP_AUTH_BROWSER_DIR`), корень экспортов,
  профиль провайдера или его бэкап — ссылка, удаление отклоняется с кодом `1`,
  а бэкапы этого запуска остаются для восстановления. Файлы за ссылкой не
  трогаются. Исключение: `FP_AUTH_BROWSER_DIR`, указывающий на CWD или предка
  (в том числе через ссылку), заменяется на `secrets/browser` с заметкой;
  CWD/предок не удаляется.
- **CA bundle.** Удаляется только с `--include-ca` и только сам файл: общие
  root/sub-сертификаты и каталог остаются. CA-часть эквивалентна
  `freeproxy-ca remove` (с `--all` дополнительно удаляет root/sub), но
  `clear --include-ca` ещё и убирает GIGA-ключи из `.env`.
- **Best-effort удаление.** `rmtree`/`unlink` освобождают имена, но
  журналируемые ФС, снапшоты и SSD могут сохранять старые блоки. Для
  гарантированного уничтожения используйте шифрование диска или
  `shred`/secure erase вне репозитория.
- **Yandex.** `clear --provider yandex` удаляет только запись из token store.
  `YANDEX_API_KEY`/`YANDEX_FOLDER_ID` в `.env` важнее store, поэтому команда
  предупреждает о них и не удаляет значения молча; отредактируйте `.env`
  вручную.
- **Парольная фраза.** `clear --provider all` удаляет `FP_AUTH_PASSPHRASE` из
  `.env` (или `--env-file`) вместе с `GIGA_*`; одиночный `clear` и
  `clear --provider giga` её не трогают. Всё равно лучше не держать фразу в одной
  папке с архивом: `clear` не заменяет шифрование диска и удаление старых копий.
- **Бэкапы и staging.** `clear --provider all` удаляет и бэкапы прошлых
  запусков (`tokens.json.bak-*`, `.env.bak-*`), и временные staging-каталоги.
  Бэкап текущего запуска удаляется только если запуск прошёл без ошибок и
  предупреждений; при ошибке или предупреждении (например, занятый профиль)
  остаётся для восстановления. Одиночный `clear` специально оставляет
  `tokens.json.bak-*`: там могут быть токены других провайдеров. Staging-каталоги
  при `clear all` удаляются без возрастного ограничения — это явное действие
  пользователя; обычный export/import убирает только каталоги старше 60 минут.
- **Аудит и коды выхода.** Каждый успешно разобранный запуск `clear` (включая
  `--dry-run`, отмену подтверждения и `Ctrl+C`) дописывает строку в журнал
  аудита; ошибка аргументов завершается кодом `2` до создания записи. Значения
  токенов и ключей туда не попадают. Если журнал не записать, CLI печатает
  предупреждение, но очистку не отменяет. Коды выхода: `0` — успех/отмена;
  `1` — любая runtime-ошибка, отказ, ошибка формата или `.env`, а также
  `--dry-run` при непустом списке ошибок; `2` — ошибка аргументов; `130` —
  `Ctrl+C`.

## 8. Шифрованный экспорт и импорт профиля

`freeproxy-auth profile` переносит сохранённую авторизацию на другую машину
одним зашифрованным файлом. Это отдельная команда: старый `freeproxy-auth
export` по-прежнему пишет открытые файлы для bridge-прокси и здесь не
используется.

```bash
# закрыть Chrome/Edge перед экспортом и импортом
uv run freeproxy-auth profile export --provider all --out secrets/auth-profile.vault
# на другой машине:
uv run freeproxy-auth profile import --in secrets/auth-profile.vault
# на той же машине, где профиль уже существует:
uv run freeproxy-auth profile import --in secrets/auth-profile.vault --force
```

`--provider` принимает `deepseek`, `qwen`, `glm`, `yandex` или `all`. В архив
попадают только провайдеры, у которых есть данные:

- запись провайдера из `secrets/tokens.json`;
- каталог браузерного профиля `secrets/browser/<provider>`;
- файлы `secrets/exports/<provider>`, если они есть.

Yandex переносится только как token-only запись (`api_key`/`folder_id`):
браузерного профиля и export-каталога у него нет.

Из профиля исключаются кеши и служебные lock-файлы (`Cache`, `Code Cache`,
`GPUCache`, `ShaderCache`, `DawnCache`, `SingletonLock`, `lockfile`,
`DevToolsActivePort` и подобные). Cookies, `Local Storage`, `Preferences`,
`Network`, `Login Data` и остальное состояние сохраняются.

GigaChat в архив не попадает: он настраивается только через `.env` (`GIGA_*`),
и `--provider giga` завершается понятной ошибкой. Также не переносятся `.env`,
CA-сертификаты и `secrets/audit.log`.

### Парольная фраза

Парольная фраза задаётся `FP_AUTH_PASSPHRASE` (в окружении или `.env`; удобно
для автоматизации) или вводится скрыто: два раза при экспорте и один раз при
импорте. Минимальная длина — 12 символов. Пустая переменная считается
незаданной: CLI спросит фразу. Фраза не печатается, не сохраняется в архиве и
не попадает в журнал. До запроса фразы CLI проверяет, что архив существует, а у
выбранных провайдеров есть данные, поэтому опечатка не стоит двух скрытых
вводов.

### Формат и защита

- **Контейнер.** Файл начинается с magic-байтов `FPVAULT` и номера версии.
  Открыто лежат только версия формата, параметры scrypt (случайная соль) и
  nonce AES-256-GCM; остальное — шифротекст. Внутри зашифрованного контейнера —
  ZIP с манифестом `vault.json`. Манифест, пути, размеры, записи токенов и
  профили лежат внутри шифротекста и аутентифицируются GCM. Заголовок входит в
  AAD, поэтому его изменение ломает аутентификацию. Каждый архив получает новую
  соль и nonce; scrypt использует `N=2^17, r=8, p=1`.
- **Ошибки.** Неверная фраза, изменённый, но целый шифротекст/заголовок и
  архив с обрезанным хвостом (даже на один байт) дают код выхода `3`: GCM-тег
  не сходится, профили и token store не меняются (в журнал аудита пишется
  неуспешная попытка). Если контейнер оборван так, что нельзя прочитать
  magic-байты, заголовок или длину шифротекста, это ошибка формата с кодом
  `1`.
- **Потоковая запись.** Архив пишется и читается потоково через временные
  файлы, поэтому большой профиль Chrome не грузится в память целиком. При
  импорте незашифрованный ZIP пишется в staging-каталог с правами `0700` ещё до
  проверки GCM-тега; рядом с `--out` создаётся лишь зашифрованный временный
  файл. Временные каталоги убираются при успехе, ошибке и `Ctrl+C`, а при сбое
  очистки CLI печатает путь. Следующий export/import удаляет только старые
  `.vault-export-*`/`.vault-import-*` старше 60 минут, чтобы не задеть
  параллельную работу.
- **Параметры scrypt при импорте.** Берутся из заголовка архива: допускаются
  `N` до `2^18`, `r` до 32, `p` до 16, но комбинация `N`/`r` ограничена
  512 МиБ памяти. Худший допустимый случай (`N=2^18`, `r=16`, `p=16`) — около
  512 МиБ памяти и десятки секунд CPU, поэтому не импортируйте архивы из
  недоверенных источников.
- **Ссылки.** export и import не работают через ссылки: если сам auth-каталог
  (`secrets/`, то есть каталог token store), настроенный корень профилей
  `secrets/browser` (или `FP_AUTH_BROWSER_DIR`) либо корень экспортов
  `secrets/exports` — симлинк или Windows junction, команда завершается
  понятной ошибкой и просит заменить его настоящим каталогом. Ссылки на уровне
  отдельного провайдера и внутри профиля не разбираются: такие каталоги и
  файлы пропускаются, наружу не ведут, а export печатает в stderr одну строку с
  путём пропущенного каталога.
- **OneDrive.** Облачные placeholder-файлы Windows (OneDrive Files On-Demand) —
  это reparse points, но не ссылки: они пакуются как обычные файлы и не
  считаются симлинками, поэтому профиль под OneDrive не превращается в пустой
  архив.
- **Запрещённые `--out`.** Нельзя указать креденшел-файл или его бэкап: `.env`,
  имена, начинающиеся с `.env.`, `tokens.json`, `upstream.env`,
  `deepseek-auth.json`, `providers.local.json`, Qwen-файлы `auth_token.txt`,
  `token.txt`, `cookies.json`, `baxia.json`, любые `*-auth.json`,
  `*.sqlite`/`*.sqlite3` и их `.bak-*`-варианты отклоняются независимо от
  каталога. На Windows имя ещё сравнивается без хвостовых точек и пробелов,
  поэтому `tokens.json.` тоже отклоняется. Нельзя писать архив и внутрь
  соседних каталогов из `--deepseek-repo`, `--qwen-repo` и legacy `--glm-repo`
  (по умолчанию это checkout'ы рядом с репозиторием). Эти пути защищают vault и
  показываются в admin-статусе, а GLM export пишет `secrets/upstream.env` и
  `--glm-repo` не использует. Обычный путь вроде `secrets/auth.vault` или
  `.vault` вне `secrets/` разрешён.
- **Лимиты.** Манифест до 16 МиБ, до 100 000 записей и до 4 ГиБ распакованных
  данных на архив; те же лимиты проверяются при экспорте и распаковке.
- **Пути внутри ZIP.** При импорте проверяются все пути: абсолютные пути, `..`,
  обратные слэши, symlink-записи, Windows-reserved имена и
  регистронезависимые совпадения отклоняются. Запись разрешена только внутрь
  настроенных каталогов: `browser_dir`, `export_dir` и каталога token store
  (по умолчанию `secrets/`); `FP_AUTH_BROWSER_DIR` и `--store`
  поддерживаются.
- **Неподдерживаемые имена.** Если имя файла в профиле импортёр всё равно не
  примет (например, `a:b` или `CON`), экспорт пропускает запись и печатает одну
  строку с количеством пропущенных.
- **Перезапись.** Существующий `--out` перезаписывается; CLI явно печатает
  `Overwriting existing archive: ...`.

### Что делает импорт

- записи выбранных провайдеров **заменяют** одноимённые записи в текущем token
  store целиком (не мержатся по полям); остальные провайдеры не удаляются;
- браузерный профиль заменяется целиком;
- каталог `exports/<provider>` заменяется целиком; прежний каталог сохраняется
  как `<provider>.bak-YYYYmmdd-HHMMSS`, как и профиль.

Если целевой профиль уже существует, импорт отказывается работать. С `--force`
старый каталог переименовывается в `<provider>.bak-YYYYmmdd-HHMMSS`, затем
распаковывается новый. Если замена не удалась, старый профиль (и каталог
экспорта) возвращается на место. Занятый профиль (открыт Chrome/Edge) даёт
понятную ошибку, данные остаются нетронутыми. Импорт можно ограничить:
`--provider qwen`. При `Ctrl+C` в журнал пишется `interrupted`, затем CLI
завершается с кодом `130`.

Коды выхода: `0` — успех; `1` — ошибка, отказ, занятый профиль или
неподдерживаемый формат; `2` — ошибка аргументов; `3` — неверная фраза или
изменённый шифротекст (ошибка аутентификации GCM); `130` — `Ctrl+C`.

### Что важно знать про переносимость

Архив защищает данные при хранении и передаче, но не делает сессию
универсальной:

- на Windows Chrome шифрует cookies через DPAPI, привязанный к учётной записи
  Windows и машине (а новые версии Chrome могут использовать app-bound
  шифрование). После импорта на другой компьютер часть cookies может не
  расшифроваться, и сайт попросит войти заново;
- токены из `secrets/tokens.json` переносятся как есть и могут работать до
  истечения срока, но Qwen-токен живёт около 15 минут, а DeepSeek/GLM могут
  отклонить сессию из-за привязки к устройству или IP. В этом случае нужен
  повторный `freeproxy-auth login <provider>`;
- профиль стоит экспортировать при закрытом браузере: открытый Chrome держит
  часть файлов, и операция может завершиться ошибкой или получить
  несогласованное состояние.

### Журнал аудита

Очистка, экспорт и импорт дописывают JSON-строки в журнал аудита.

- **Где лежит.** По умолчанию `secrets/audit.log`. При `FP_AUTH_STORE_PATH`
  журнал лежит рядом с token store и переезжает вместе с ним. Права `0600`, на
  Windows — best-effort.
- **Что внутри.** UTC-время, действие (`clear`, `profile export`,
  `profile import`), провайдеры, признак `dry_run`, результат и пути
  относительно `secrets/`/репозитория. Результаты: `ok`, `partial` (были
  предупреждения без ошибок), `errors`, `error`, `auth-failed`, `interrupted`,
  `dry-run`, `cancelled`, `nothing`. Значения токенов, cookies, парольная фраза и
  содержимое файлов туда не пишутся.
- **Ошибки и ссылки.** Ошибка записи журнала печатается в stderr и не отменяет
  основную операцию. `--dry-run` тоже оставляет строку аудита. Журнал не
  пишется, если сам файл `audit.log` или его непосредственный каталог —
  симлинк/junction; более высокие предки (например, `/tmp` на macOS или
  перенаправленный профиль Windows) запись не блокируют.
- **Кто пишет.** `clear` и команды `profile export`/`profile import`. Старый
  `freeproxy-auth export` (открытые файлы для bridge-прокси) не аудируется.

### Ограничения

- на Windows `chmod` не настраивает ACL: он меняет только признак read-only,
  поэтому права `0600`/`0700` там best-effort и не заменяют настройку доступа
  средствами Windows. Каталог `secrets/` всё равно держите вне синхронизации
  и резервных копий, которые доступны другим пользователям;
- жёсткие ссылки (hard links) не определяются: файл с несколькими именами
  пакуется как обычный файл, а `clear` удаляет только указанное имя.

## 9. Безопасность

- `secrets/` — секретный каталог; он в `.gitignore`.
- `secrets/tokens.json`, `deepseek-auth.json`, `session/` и browser-профили
  нельзя коммитить, копировать в образ или показывать в логах.
- На сервере без GUI выполните вход на машине с браузером и перенесите
  `secrets/tokens.json`.
