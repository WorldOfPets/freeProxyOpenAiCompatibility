# Portable-релизы (Windows и Linux)

Portable-архив — готовый набор с бинарным `uv`, лаунчером и wheel FreeProxyAPI.
Без прав администратора, `sudo`, отдельной установки Python/Node.js/Go;
изменяемое состояние остаётся в домашнем каталоге пользователя.

## Запуск

1. Скачайте из Releases `freeproxyapi-<version>-windows-x64-core.zip` (Windows) или `freeproxyapi-<version>-linux-x64-core.tar.gz` (Linux) и `SHA256SUMS`.
2. Проверьте checksum: `Get-FileHash -Algorithm SHA256 <файл>` (Windows) или `sha256sum -c SHA256SUMS` (Linux).
3. Распакуйте в доступный на запись каталог и запустите `freeproxy-up.cmd` (Windows) / `./freeproxy-up` (Linux).
4. Данные — в `%LOCALAPPDATA%\FreeProxyAPI` (Windows) или `~/.local/share/freeproxy` (Linux); `secrets/` пуст до `freeproxy-auth login <provider>`. Проверьте `/health` и тестовое сообщение (чек-лист ниже); остановка и логи — `freeproxy-down`, `freeproxy-logs`.

`core` не содержит Chromium: `./install-browser` (`install-browser.cmd`) ставит его в `$FP_HOME/ms-playwright` (или используется системный Chrome). `browser` содержит Chromium для машин без интернета в корне архива `ms-playwright/`.

Chromium из `browser`-архива лежит в корне архива (`$ROOT/ms-playwright`): лаунчеры предпочитают его и не копируют в `FP_HOME`. В `core`-архиве `./install-browser` ставит Chromium в `$FP_HOME/ms-playwright`.

## Почему uv-bootstrap + wheel

Рассматривались PyInstaller one-folder, Nuitka и Briefcase; выбран uv-bootstrap +
wheel: одинаковый код на Windows/Linux, hash-locked зависимости. Лаунчер при
первом запуске берёт закреплённый `uv` из архива (или `FP_UV`), создаёт venv и
установку Python в `FP_HOME`, ставит wheel и зависимости из `requirements.txt` с
проверкой SHA-256 и запускает нужный модуль (`python -m freeproxy...`). `uv`,
Python и кэш — в `FP_HOME`; повторные запуски используют готовый venv и не
требуют сети.

## Где лежат данные

| ОС | По умолчанию | Переопределение |
| --- | --- | --- |
| Windows | `%LOCALAPPDATA%\FreeProxyAPI` | `FP_HOME` |
| Linux | `$XDG_DATA_HOME/freeproxy` (`~/.local/share/freeproxy`) | `FP_HOME` |
| Любая | каталог запуска (режим разработки) | `FP_HOME` |

На Windows ничего не пишется в `Program Files`, UAC не нужен. Внутри `FP_HOME`:

```text
.env                     конфигурация (создаётся freeproxy-up)
.env.example             шаблон
config/providers.json    каталог провайдеров
secrets/tokens.json      токены провайдеров (после логина)
secrets/browser/         профили браузера
state/gateway.pid        PID фонового шлюза
state/gateway.log        лог шлюза
venv/                    приватное Python-окружение
python/                  управляемая версия Python
uv-cache/                кэш uv и wheel-файлов
ms-playwright/           Chromium для Qwen после ./install-browser (core-архив)
```

`FP_STATE_DIR` переопределяет только `state/`; `XDG_STATE_HOME` на Linux продолжает работать.

Лаунчер не экспортирует `FP_PROVIDERS_FILE`, `FP_AUTH_STORE_PATH`, `FP_AUTH_BROWSER_DIR` — пути берутся из
`$FP_HOME/.env` или дефолтов Python от `FP_HOME`. `PLAYWRIGHT_BROWSERS_PATH`: непустая переменная процесса → непустое
значение из `$FP_HOME/.env` (простой разбор строки `KEY=value`, без выполнения shell-кода и раскрытия переменных) →
встроенный `ms-playwright` или `$FP_HOME/ms-playwright`.

## Сборка

```bash
uv run python packaging/build_portable.py --core      # только core
uv run python packaging/build_portable.py             # core + browser
uv run python packaging/build_portable.py --browser   # только browser
```

Архивы в `dist/portable/`: `freeproxyapi-<version>-{windows-x64,linux-x64}-{core,browser}.zip|.tar.gz` (Windows — zip, Linux — tar.gz).

## Проверка архива

```bash
uv run python packaging/smoke_portable.py dist/portable/*-core.tar.gz
```

Скрипт распаковывает архив во временный каталог, задаёт `FP_HOME` и запускает
`freeproxy-doctor --help` через штатный лаунчер — проверяет first-run путь
(bundled `uv`, venv, хэши, wheel, импорт). Ошибки путей, path traversal/небезопасных членов и повреждённых архивов —
`error: ...` в stderr с кодом `1`, неверные аргументы — код `2`, без traceback.

### Чек-лист на чистой виртуальной машине

1. Чистая VM без Python/uv/Node.js и без прав администратора.
2. Скачать `*-core.zip`/`*-core.tar.gz` и `SHA256SUMS`, проверить checksum.
3. Распаковать в доступный на запись каталог, запустить `freeproxy-up.cmd` / `./freeproxy-up`.
4. Убедиться, что создан `%LOCALAPPDATA%\FreeProxyAPI` или `~/.local/share/freeproxy`, а `secrets/` пуст до `freeproxy-auth login <provider>`.
5. Отправить тестовое сообщение:

   ```bash
   curl -H "Authorization: Bearer <ключ>" \
        -H "Content-Type: application/json" \
        -d '{"model":"auto","messages":[{"role":"user","content":"ping"}]}' \
        http://127.0.0.1:8080/v1/chat/completions
   ```

6. Проверить `freeproxy-down` и `freeproxy-logs`; на Linux — `./install-systemd.sh` и `systemctl --user status freeproxy.service`.

На Windows PowerShell нужен для запуска и защиты данных. `FP_HOME` (по умолчанию `%LOCALAPPDATA%\FreeProxyAPI`) должен
быть на NTFS: exFAT/FAT32 не поддерживают нужные ACL. При нестандартном `FP_HOME` выберите NTFS-путь; если
PowerShell/ACL заблокированы политикой, лаунчер остановится, а не запустит приложение с незащищёнными секретами.

## Systemd --user (Linux)

`install-systemd.sh` пишет unit в `~/.config/systemd/user/freeproxy.service` (абсолютный путь к лаунчеру и `FP_HOME`), затем `systemctl --user enable --now`. Root не нужен. Логи: `journalctl --user -u freeproxy.service -f`.

## Безопасность

- В архивах нет `.env`, токенов и ключей; `secrets/` создаётся при первом логине; в `config/providers.json` пустые `api_key`.
- `freeproxy-up` создаёт `.env`/бэкапы с правами `0600` (POSIX); каталог состояния создаётся/приводится к `0700`,
  `gateway.log` — к `0600`, без следования symlink (symlink, не-каталог и не-обычный файл отклоняются). Windows mode
  bits не применяет; portable launcher защищает ACL корня `FP_HOME` и рекурсивно нормализует ACL дочерних файлов
  при первом запуске; reparse points отклоняются.
- Команды завершения процессов проверяют командную строку (`/proc/<pid>/cmdline` или `Win32_Process`), чужие процессы не затрагиваются.

## CI и релизы

`.github/workflows/release.yml` на тег `v*` (Windows + Linux): lint/format/тесты, core- и browser-архивы, smoke
core-архива, публикация архивов, `SHA256SUMS` и CycloneDX SBOM в GitHub Release. `ci.yml` прогоняет тесты и проверяет
core-архивы на обеих ОС; POSIX-тесты помечены `requires_posix`. Версионирование, CHANGELOG и пересборка portable
snapshot — [CONTRIBUTING.md](../CONTRIBUTING.md#releases).
