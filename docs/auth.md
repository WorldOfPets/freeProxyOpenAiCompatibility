# Авторизация в браузере

FreeProxyAPI не хранит пароли и не обходит captcha. `freeproxy-auth` открывает
обычный Chrome, ждёт, пока вы войдёте в веб-чат, и **после подтверждения Enter**
забирает токен из `localStorage`/cookies в `secrets/tokens.json`. Нативные
провайдеры читают этот файл напрямую.

| Провайдер | Что забираем | Куда пишем |
|---|---|---|
| DeepSeek | `token`, cookies, `x-hif-dliq`/`x-hif-leim`, wasm URL | `secrets/tokens.json` |
| Qwen | JWT из `localStorage.token`, cookies, Baxia-заголовки | `secrets/tokens.json` |
| GLM / Z.AI | `ZAI_TOKEN` (JWT из `localStorage.token`), `user_id` из JWT | `secrets/tokens.json` |
| Arena.ai (эксперим.) | только cookies `arena-auth-prod-v1.*`; токена в `localStorage` нет | `secrets/tokens.json` |

## 1. Подготовка

```bash
uv sync
uv run playwright install chromium   # не нужно, если установлен Google Chrome
```

`FP_AUTH_BROWSER_CHANNEL=chrome` (по умолчанию) использует обычный Chrome через
DevTools-порт, без `--no-sandbox` и automation-флагов Playwright. Это важно для
Aliyun Access Verification: слайдер в automation-браузере может не проходить.

Если Chrome/Edge лежит нестандартно:

```dotenv
FP_AUTH_CHROME_PATH=D:/Apps/Chrome/chrome.exe
```

`freeproxy-doctor` ищет Chrome по стандартным путям macOS/Windows/Linux и в
`FP_AUTH_CHROME_PATH`; кэш bundled Chromium он берёт из
`PLAYWRIGHT_BROWSERS_PATH`, а по умолчанию — из `~/Library/Caches/ms-playwright`
(macOS) или `~/.cache/ms-playwright` (Linux).

Оба пути читает общий `AuthPaths` из `.env` и окружения процесса: для
`freeproxy-auth` найденный `PLAYWRIGHT_BROWSERS_PATH` экспортируется в процесс
перед запуском Playwright. Gateway и Docker должны получить
`PLAYWRIGHT_BROWSERS_PATH` как переменную процесса (в образе она задана в
`Dockerfile`), иначе Playwright будет искать кэш по умолчанию.

## 2. Вход

```bash
uv run freeproxy-auth login deepseek
uv run freeproxy-auth login qwen
uv run freeproxy-auth login glm
uv run freeproxy-auth login arena   # экспериментальный Arena.ai
# или все провайдеры сразу:
uv run freeproxy-auth login all
```

`login all` включает DeepSeek, Qwen, GLM и Arena. Для Arena нужны только
cookies `arena-auth-prod-v1.0`/`.1`; токена в `localStorage` нет. Cloudflare/
reCAPTCHA проходится вручную в открытом окне; после входа отправьте тестовое
сообщение и нажмите Enter в терминале. При `login all --headless` Arena
пропускается: для Cloudflare/reCAPTCHA нужен видимый Chrome (одиночный
`login arena --headless` не блокируется). Подробности:
[providers/arena-experimental.md](providers/arena-experimental.md).

Что происходит:

1. Открывается обычный Chrome с persistent-профилем
   `secrets/browser/<provider>`.
2. Вы входите в аккаунт и открываете чат.
3. Для Qwen/GLM отправьте тестовое сообщение — фронтенд обновит токен и
   Baxia/device-заголовки.
4. Вернитесь в терминал и нажмите **Enter**. Только после этого CLI читает
   токен. Это защищает от захвата старой/пустой сессии.
5. Токен, cookies и заголовки сохраняются в `secrets/tokens.json` (0600).

Токены **не печатаются** в консоль.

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

Путь к хранилищу задаётся `FP_AUTH_STORE_PATH` (по умолчанию
`secrets/tokens.json`); шлюз и `freeproxy-auth` читают одну и ту же настройку.
Устаревшее имя `FP_AUTH_STORE` тоже поддерживается, но при одновременном
задании обоих побеждает `FP_AUTH_STORE_PATH`.

`secrets/tokens.json`:

```json
{
  "version": 1,
  "providers": {
    "deepseek": {"token": "...", "cookie": "...", "hif_dliq": "...", "wasm_url": "..."},
    "qwen": {"token": "...", "cookies": [], "baxia_headers": {}},
    "glm": {"token": "...", "zai_token": "..."},
    "arena": {"token": "", "cookies": [{"name": "arena-auth-prod-v1.0", "value": "..."}, {"name": "arena-auth-prod-v1.1", "value": "..."}]}
  }
}
```

- **DeepSeek:** нативный PoW/SSE читает этот файл при каждом запросе.
- **Qwen:** нативный Playwright-сеанс подставляет cookies и `localStorage.token`.
- **GLM:** нативный HTTP читает токен и декодирует `user_id` из JWT.
- **Arena:** нативный Playwright читает только cookies `arena-auth-prod-v1.*`;
  токена в store нет, поэтому `expires_at` не выставляется.

Старые файлы `deepseek-auth.json`, `session/`, `upstream.env` нужны только для
`freeproxy-auth export`; нативные провайдеры их не используют.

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
```

## 5. Обновление токенов

- **Qwen:** токен короткоживущий (~15 минут). Нативный провайдер читает
  актуальный `localStorage.token` из страницы; если сессия истекла, повторите
  `uv run freeproxy-auth login qwen`.
- **DeepSeek:** токен живёт дольше; после `401/403` повторите вход. Провайдер
  читает store при каждом запросе, перезапуск не нужен.
- **GLM:** `ZAI_TOKEN` истекает по JWT `exp`; после входа перезапуск не нужен,
  потому что токен читается из store на каждый запрос. Для captcha см.
  [providers.md](providers.md).

## 6. Капча Access Verification

Если Qwen/GLM показывает слайдер **Access Verification**:

1. Убедитесь, что в логе есть строка `Запускаю обычный Chrome: ...`, а не
   Playwright Chromium.
2. Пройдите слайдер вручную.
3. Отправьте тестовое сообщение и нажмите Enter в терминале.
4. Если слайдер не проходит, попробуйте `--cdp-url` с уже запущенным Chrome.
5. Для GLM встроенный генератор captcha может получить risk-отказ Aliyun
   (`F001`). Надёжный путь — один раз собрать `tokens.sqlite` legacy-коллектором
   и указать `FP_GLM_TOKENS_DB` (в `.env` или окружении; значение применяется к
   работающему gateway и имеет приоритет над путями по умолчанию).

## 7. Отзыв доступа и очистка

`freeproxy-auth clear` явно удаляет сохранённые креденшелы. Без `--yes` команда
печатает план и ждёт подтверждения: `yes` для одного провайдера и `clear all`
для `--provider all`. Ввод `EOF` или любого другого текста отменяет операцию
без изменений.

| Команда | Что удаляет |
|---|---|
| `freeproxy-auth clear --provider glm` | запись `glm` в token store, `secrets/browser/glm`, `secrets/exports/glm`, `secrets/upstream.env` |
| `freeproxy-auth clear --provider qwen` | запись `qwen`, браузерный профиль и экспорты Qwen |
| `freeproxy-auth clear --provider deepseek` | запись `deepseek`, браузерный профиль и экспорты DeepSeek |
| `freeproxy-auth clear --provider arena` | запись `arena`, браузерный профиль и экспорты Arena |
| `freeproxy-auth clear --provider giga` | `GIGA_AUTH_KEY`, `GIGA_CLIENT_ID`, `GIGA_CLIENT_SECRET`, `GIGA_CA_BUNDLE` из `.env` (или `--env-file`) |
| `freeproxy-auth clear --provider giga --include-ca` | дополнительно файл, на который указывает `GIGA_CA_BUNDLE` |
| `freeproxy-ca remove` | CA bundle: `--path`, иначе `GIGA_CA_BUNDLE` из `.env`/окружения; `--all` — ещё root/sub; `--dry-run`, `--yes`, `--json` |
| `freeproxy-auth clear --provider all` | всё для `glm`/`qwen`/`deepseek`/`arena` плюс `GIGA_*` из `.env`; GigaChat в token store не хранится |
| `freeproxy-auth clear ... --dry-run` | ничего; только показывает, что было бы удалено |
| `freeproxy-auth clear ... --yes` | без интерактивного подтверждения |

Команда работает только с `secrets/` и `.env`. Файлы, которые
`freeproxy-auth export` успел записать в checkout'ы `../FreeDeepseekAPI`,
`../FreeQwenApi` или `../GLM-Free-API`, она не трогает — удалите их вручную,
если они больше не нужны.

Правила безопасности:

- token store (`secrets/tokens.json`) и `.env` перезаписываются атомарно;
  перед записью рядом создаётся копия `.bak-YYYYmmdd-HHMMSS` с правами `0600`;
- в stdout попадают только пути, имена провайдеров и ключей, никогда — значения
  токенов или ключей;
- отсутствующие файлы и каталоги отмечаются как `not found`, команда
  завершается с кодом `0`;
- занятый браузерный профиль (OSError/EBUSY) пропускается с предупреждением;
  команда не завершает браузер, шлюз и не удаляет чужие файлы;
- CA bundle удаляется только с `--include-ca` и только сам файл: общие
  root/sub-сертификаты и каталог остаются; CA-часть эквивалентна
  `freeproxy-ca remove` (с `--all` она дополнительно удаляет root/sub), но
  `clear --include-ca` ещё и убирает GIGA-ключи из `.env`;
- удаление файлов — best-effort: `rmtree`/`unlink` освобождают имена, но
  журналируемые ФС, снапшоты и SSD могут сохранять старые блоки. Для
  гарантированного уничтожения используйте шифрование диска или
  `shred`/secure erase вне репозитория;
- `FP_GLM_TOKENS_DB` — отдельный harvested-пул, команда его не удаляет;
  удалите вручную, если он больше не нужен;
- коды выхода: `0` — успех/`--dry-run`/отмена, `1` — ошибка записи, `2` —
  ошибка аргументов.

## 8. Безопасность

- `secrets/` — секретный каталог; он в `.gitignore`.
- `secrets/tokens.json`, `deepseek-auth.json`, `session/`, browser-профили и
  `tokens.sqlite` нельзя коммитить, копировать в образ или показывать в логах.
- На сервере без GUI выполните вход на машине с браузером и перенесите
  `secrets/tokens.json` (и `tokens.sqlite` для GLM).
